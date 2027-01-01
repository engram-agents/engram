"""Contract cells for replacing a stored vector IN PLACE in the `vec_nodes` mirror (#5530, part of #2652).

sqlite-vec puts every inserted row into its newest chunk (1024 rows). Replacing a row by DELETE + INSERT therefore moves
it, and now and then opens a chunk or drops one. The prepared-publish op admits neither, and one denial aborts the whole
batch. `UPDATE vec_nodes SET embedding = ? WHERE node_id = ?` leaves the row in its chunk.

Written BEFORE the change (contract-first). The contract of the one helper, `engram_core._put_vec_row(conn, node_id,
serialized)`: it LOOKS first. No row for the node: one INSERT and nothing else, so a create never prepares an UPDATE. A row
is there: one UPDATE, whose OWN cursor must report exactly 1; any other count raises a RuntimeError and inserts nothing.
Every error goes through; it opens no savepoint, commits nothing and logs nothing.

Families: P prepared-publish through a live owner, on stores over and under 1024 vectors; F the fill op; H the helper and
its callers; L the recorded and the listed tuples of the prepared op.

Owner cells carry `requires_linux_owner` like the rest of the owner tests; on a seat the owner does not support they
skip, and a skip is not a pass. The stores are seeded straight into the mirror: no embedder runs here.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import types
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ENGRAM = REPO_ROOT / "src" / "engram"
if str(SRC_ENGRAM) not in sys.path:
    sys.path.insert(0, str(SRC_ENGRAM))

import engram_core as core  # noqa: E402
import engram_embedding_publish as pub  # noqa: E402
import engramd_client as ec  # noqa: E402
import engramd_owner as eo  # noqa: E402
import sqlite_vec  # noqa: E402

KEY = "repair_embeddings_via_owner"
OP = "publish_prepared_embeddings"
MODEL = "all-MiniLM-L6-v2"
EPOCH = {"model": MODEL, "dimension": 384, "normalisation": "model-default"}
HELPER = "_put_vec_row"
CHUNK = 1024
S = sqlite3
VEC_FAMILY = ["vec_nodes", "vec_nodes_chunks", "vec_nodes_rowids", "vec_nodes_info", "vec_nodes_auxiliary",
              "vec_nodes_vector_chunks00", "vec_nodes_metadatachunks00", "vec_nodes_metadatatext00"]
TOOL_PATH = REPO_ROOT / "tools" / "engram-regenerate-embeddings.py"


def vec(seed: float) -> list:
    return [seed + i / 1000 for i in range(384)]


def fvec(vector) -> bytes:
    return sqlite_vec.serialize_float32(vector)


OLD = vec(7.0)
NEW = vec(1.0)


@pytest.fixture(autouse=True)
def _pin_modules(monkeypatch):
    """The owner imports engram_core / engram_embedding_publish by name at call time. Another test file may have
    dropped them from sys.modules, so pin the objects THIS file imported for each cell."""
    global pub
    monkeypatch.setitem(sys.modules, "engram_core", core)
    if getattr(pub, "core", None) is not core:
        monkeypatch.delitem(sys.modules, "engram_embedding_publish", raising=False)
        pub = importlib.import_module("engram_embedding_publish")
    monkeypatch.setitem(sys.modules, "engram_embedding_publish", pub)
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", "1")
    yield


# ---- the real-schema store, seeded straight into the mirror -----------------------------------------------------

def _load_vec(conn) -> None:
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)


def connect(home: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    _load_vec(conn)
    return conn


def write_config(home: Path) -> None:
    cfg = {"embedding": {"model": MODEL}, "memory": {"current_turn": 3}, "engramd": {KEY: True}}
    tmp = home / "config.json.tmp"
    tmp.write_text(json.dumps(cfg), encoding="utf-8")
    os.replace(tmp, home / "config.json")


def make_store(home: Path, *, total: int, target: "int | None", target_id: str = "t0", extra_ids=()) -> Path:
    """Real schema, the nine pinned `nodes` triggers included. `total` mirror rows named v0000.. are seeded straight
    into `vec_nodes` (no `nodes` row, no embedder). If `target` is an index, the row at that position of the insertion
    order is `target_id` (a current observation carrying OLD in both stores); if None, `target_id` is a current
    observation with NO embedding and NO mirror row. `extra_ids` are more such embedding-less observations."""
    home.mkdir(parents=True, exist_ok=True)
    saved = {k: os.environ.get(k) for k in ("ENGRAM_HOME", "ENGRAM_NO_DB_GUARDS")}
    os.environ["ENGRAM_HOME"] = str(home)
    os.environ["ENGRAM_NO_DB_GUARDS"] = "1"
    try:
        conn = sqlite3.connect(str(home / "knowledge.db"))
        conn.row_factory = sqlite3.Row
        _load_vec(conn)
        core._run_db_one_time_setup(conn)
        conn.row_factory = None
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_nodes'").fetchone() is not None, \
            "the real vec_nodes must exist: these cells must run, not skip"
        names = [f"v{i:04d}" for i in range(total)]
        if target is not None:
            names[target] = target_id
        conn.executemany("INSERT INTO vec_nodes(node_id, embedding) VALUES (?, ?)", [(n, fvec(OLD)) for n in names])
        rows = [(target_id, json.dumps(OLD) if target is not None else None)] + [(n, None) for n in extra_ids]
        for nid, emb in rows:
            conn.execute(
                "INSERT INTO nodes (id, type, claim, created_at, metadata, is_current, memory_status, embedding, status)"
                " VALUES (?,?,?,?,?,1,'active',?,NULL)",
                (nid, "observation_factual", f"claim of {nid}", "2026-01-01T00:00:00", "{}", emb))
        conn.commit()
        conn.close()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    write_config(home)
    return home / "knowledge.db"


def layout(home: Path, nid: str) -> dict:
    """Where the mirror holds things: row count, chunk count, rows per chunk and the node's (chunk_id, chunk_offset)."""
    conn = connect(home)
    try:
        return {
            "rows": conn.execute("SELECT count(*) FROM vec_nodes").fetchone()[0],
            "chunks": conn.execute("SELECT count(*) FROM vec_nodes_chunks").fetchone()[0],
            "per_chunk": dict(conn.execute("SELECT chunk_id, count(*) FROM vec_nodes_rowids GROUP BY chunk_id")),
            "place": conn.execute("SELECT chunk_id, chunk_offset FROM vec_nodes_rowids WHERE id = ?", (nid,)).fetchone(),
        }
    finally:
        conn.close()


def mirror_bytes(home: Path, nid: str):
    conn = connect(home)
    try:
        row = conn.execute("SELECT embedding FROM vec_nodes WHERE node_id = ?", (nid,)).fetchone()
        return None if row is None else bytes(row[0])
    finally:
        conn.close()


def column_json(home: Path, nid: str):
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        row = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (nid,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def recipe_sha(home: Path, nid: str) -> str:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        return pub.current_recipe(conn, nid)[1]
    finally:
        conn.close()


def publish_params(home: Path, nid: str, vector) -> dict:
    return {"epoch": dict(EPOCH),
            "items": [{"node_id": nid, "vector": vector, "text_sha256": recipe_sha(home, nid)}]}


# ---- running an owner -------------------------------------------------------------------------------------------

@pytest.fixture
def home():
    d = Path(tempfile.mkdtemp(prefix="p5530-"))
    try:
        yield d / "h"
    finally:
        shutil.rmtree(d, ignore_errors=True)


_rid = [0]


def fresh_rid() -> str:
    _rid[0] += 1
    return f"p5530-rid-{_rid[0]}-{os.getpid()}"


def start(home: Path):
    o = eo.EngramdOwner(home)
    o.start(install_signal_handlers=False)
    return o


def publish(o, params, timeout=60.0):
    return ec.write(OP, params, request_id=fresh_rid(), timeout=timeout, socket_path=o.socket_path)


def ok(res):
    assert isinstance(res, ec.Ok), res
    return res.result


def recording(monkeypatch) -> list:
    """Wrap the prepared op's allowlist: every call it gets is logged as (event, answer), and the answer is the real
    one. The owner reads the function by name at call time, so the patch reaches it."""
    real = eo._publish_prepared_embeddings_allows
    log: list = []

    def recorder(action, a1, a2, db, trig):
        answer = real(action, a1, a2, db, trig)
        log.append(((action, a1, a2, db, trig), answer))
        return answer

    monkeypatch.setattr(eo, "_publish_prepared_embeddings_allows", recorder)
    return log


# ---- the five shapes of the prepared-publish cells --------------------------------------------------------------
# name: (rows seeded, index of the target in the insertion order or None for an absent row)
SHAPES = {
    "P1": (2 * CHUNK, 5),          # the newest chunk is full; replace a row of an older chunk
    "P2": (CHUNK + 1, CHUNK),      # replace the last row of a chunk (the only row of the newest chunk)
    "P3": (2 * CHUNK, None),       # an absent row opens a chunk
    "P4": (CHUNK, 5),              # replace at exactly 1024 rows
    "P5": (0, None),               # an absent row on an empty table
}


def _newest(per_chunk: dict) -> int:
    return max(per_chunk)


def _preconditions(shape: str, before: dict) -> None:
    """The cell must be about what its name says: read from the mirror, not assumed."""
    pc = before["per_chunk"]
    if shape == "P1":
        assert before["rows"] == 2 * CHUNK and pc[_newest(pc)] == CHUNK
        assert before["place"][0] != _newest(pc)
    elif shape == "P2":
        assert before["rows"] == CHUNK + 1 and before["chunks"] == 2
        assert pc[before["place"][0]] == 1 and before["place"][0] == _newest(pc)
    elif shape == "P3":
        assert before["rows"] == 2 * CHUNK and pc[_newest(pc)] == CHUNK and before["place"] is None
    elif shape == "P4":
        assert before["rows"] == CHUNK and before["chunks"] == 1 and before["place"] is not None
    else:
        assert before["rows"] == 0 and before["chunks"] == 0 and before["place"] is None


def drive(home: Path, shape: str, monkeypatch=None, *, log=None):
    """Build the store of `shape`, start an owner, publish NEW to the target through the prepared op; -> (before, after,
    answer). The preconditions are read AFTER the owner started, so anything the start-up does to the mirror shows."""
    total, target = SHAPES[shape]
    make_store(home, total=total, target=target)
    o = start(home)
    try:
        before = layout(home, "t0")
        _preconditions(shape, before)
        answer = ok(publish(o, publish_params(home, "t0", NEW)))
        after = layout(home, "t0")
    finally:
        o.stop()
    assert [(i["node_id"], i["status"], i["reason"]) for i in answer["items"]] == [("t0", "refreshed", None)], answer
    assert mirror_bytes(home, "t0") == fvec(NEW), "the vector is read back from vec_nodes, not taken from the answer"
    assert json.loads(column_json(home, "t0")) == NEW
    return before, after, answer


# =====================================================================================================  the table
def test_the_vec_nodes_definition_and_primary_key_come_from_sqlite_master(home):
    """Asserts the table the cells rely on: a vec0 table keyed by a TEXT primary key `node_id`, one float[384] column
    `embedding`, cosine. At most one row matches an UPDATE by `node_id`, which is what the helper relies on."""
    make_store(home, total=0, target=None)
    conn = connect(home)
    try:
        (sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'vec_nodes'").fetchone()
        flat = " ".join(sql.split()).lower()
        assert "using vec0" in flat, sql
        assert re.search(r"node_id text primary key", flat), sql
        assert re.search(r"embedding float\[384\]", flat) and "distance_metric=cosine" in flat, sql
        conn.execute("INSERT INTO vec_nodes(node_id, embedding) VALUES ('dup', ?)", (fvec(OLD),))
        with pytest.raises(sqlite3.Error):
            conn.execute("INSERT INTO vec_nodes(node_id, embedding) VALUES ('dup', ?)", (fvec(OLD),))
        assert conn.execute("SELECT count(*) FROM vec_nodes WHERE node_id = 'dup'").fetchone()[0] == 1
    finally:
        conn.close()


# =====================================================================================================  P
@requires_linux_owner
@pytest.mark.parametrize("shape", ["P1", "P2", "P4"])
def test_p_a_replaced_row_stays_where_it_is_through_the_prepared_publish(home, shape):
    """P1 the newest chunk is full, P2 the row is the last of its chunk, P4 exactly 1024 rows. The answer is `refreshed`,
    the vector is read back from `vec_nodes`, and nothing moves: same row count, same chunk count, same `chunk_id` and
    `chunk_offset` for the node. Mutants: DELETE + INSERT back (P1 and P2 are denied at the op, P4 moves nothing but
    P1 and P2 do); the helper inserting after the UPDATE (a duplicate-key error)."""
    before, after, _answer = drive(home, shape)
    assert after["rows"] == before["rows"]
    assert after["chunks"] == before["chunks"]
    assert after["place"] == before["place"]
    assert after["per_chunk"] == before["per_chunk"]


@requires_linux_owner
@pytest.mark.parametrize("shape", ["P3", "P5"])
def test_p_an_absent_row_is_added_once_through_the_prepared_publish(home, shape):
    """P3 an absent row that opens a chunk, P5 an absent row on an empty table. Exactly one new row; the node is found
    in the mirror with the new vector. Mutant: a chunk INSERT missing from the op's list (the new chunk is denied)."""
    before, after, _answer = drive(home, shape)
    assert after["rows"] == before["rows"] + 1
    assert after["chunks"] == before["chunks"] + 1  # both shapes open a chunk
    assert after["place"] is not None


def _plant(monkeypatch, statements):
    """Make the owner's prepared op run `statements` (label, sql, params) on its connection just before the primitive,
    recording for each whether it raised and with what. The primitive then runs as usual."""
    outcome: dict = {}
    real = pub.publish_embedding

    def planted(conn, nid, **kw):
        for label, sql, params in statements:
            try:
                conn.execute(sql, params)
                outcome[label] = None
            except sqlite3.Error as exc:
                outcome[label] = str(exc)
        return real(conn, nid, **kw)

    monkeypatch.setattr(pub, "publish_embedding", planted)
    return outcome


CONTROL = ("control", "UPDATE vec_nodes SET embedding = ? WHERE node_id = ?", (fvec(vec(3.0)), "t0"))


@requires_linux_owner
def test_p6_a_planted_delete_on_vec_nodes_is_refused_at_the_statement(home, monkeypatch):
    """The control statement, an in-place UPDATE of the node, is admitted; the DELETE beside it raises 'not authorized'
    at the statement, and the op's list was asked about it and said no. Mutant: DELETE on `vec_nodes` left in the list."""
    make_store(home, total=1030, target=5)
    log = recording(monkeypatch)
    outcome = _plant(monkeypatch, [CONTROL, ("planted", "DELETE FROM vec_nodes WHERE node_id = ?", ("v0100",))])
    o = start(home)
    try:
        publish(o, publish_params(home, "t0", NEW))  # the answer is `write_denied` (the denial is recorded): not read
    finally:
        o.stop()
    assert outcome.get("control") is None, outcome  # a control that is admitted beside it
    assert outcome.get("planted") and "not authorized" in outcome["planted"], outcome
    assert ((S.SQLITE_DELETE, "vec_nodes", None, "main", None), False) in log
    assert mirror_bytes(home, "v0100") == fvec(OLD)  # the row is still there


PLANTED_ON_CHUNKS = [
    (S.SQLITE_DELETE, "vec_nodes_chunks", "DELETE FROM vec_nodes_chunks"),
    (S.SQLITE_DELETE, "vec_nodes_vector_chunks00", "DELETE FROM vec_nodes_vector_chunks00"),
    (S.SQLITE_UPDATE, "vec_nodes_chunks", "UPDATE vec_nodes_chunks SET size = 1024"),
    (S.SQLITE_UPDATE, "vec_nodes_vector_chunks00", "UPDATE vec_nodes_vector_chunks00 SET vectors = x'00'"),
]


@requires_linux_owner
@pytest.mark.parametrize("action,table,statement", PLANTED_ON_CHUNKS, ids=[s for _a, _t, s in PLANTED_ON_CHUNKS])
def test_p7_a_planted_delete_or_update_on_a_chunk_table_is_refused_at_the_statement(
        home, monkeypatch, action, table, statement):
    """Only the INSERT pair is admitted on the chunk tables. The UPDATEs set a constant, so they read no column: a
    refusal of a column READ would read the same. Mutant: DELETE or UPDATE on either chunk table in the list."""
    make_store(home, total=1030, target=5)
    log = recording(monkeypatch)
    outcome = _plant(monkeypatch, [CONTROL, ("planted", statement, ())])
    o = start(home)
    try:
        publish(o, publish_params(home, "t0", NEW))
    finally:
        o.stop()
    assert outcome.get("control") is None, outcome
    assert outcome.get("planted") and "not authorized" in outcome["planted"], outcome
    asked = [(e, a) for e, a in log if e[0] == action and e[1] == table]
    assert asked and all(a is False for _e, a in asked), asked
    conn = connect(home)
    try:
        assert conn.execute("SELECT count(*) FROM vec_nodes_chunks").fetchone()[0] == 2  # nothing was touched
    finally:
        conn.close()


# =====================================================================================================  F
def _fill(o, nid, vector):
    return ec.write("fill_embeddings", {"model": MODEL, "items": [{"node_id": nid, "vector": vector}]},
                    request_id=fresh_rid(), timeout=60.0, socket_path=o.socket_path)


@requires_linux_owner
def test_f1_fill_a_node_with_no_embedding_that_still_has_an_index_row(home):
    """The fill op turns a denied vector write into `vec_mirrored: false` and carries on, so the flag is asserted."""
    make_store(home, total=2 * CHUNK, target=5)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    conn.execute("UPDATE nodes SET embedding = NULL WHERE id = 't0'")  # a node whose index row outlived its embedding
    conn.commit()
    conn.close()
    before = layout(home, "t0")
    assert before["place"] is not None and before["per_chunk"][_newest(before["per_chunk"])] == CHUNK
    o = start(home)
    try:
        result = ok(_fill(o, "t0", NEW))
    finally:
        o.stop()
    assert result["filled"] == 1 and result["vec_mirrored"] is True, result
    assert mirror_bytes(home, "t0") == fvec(NEW)
    after = layout(home, "t0")
    assert after["rows"] == before["rows"] and after["chunks"] == before["chunks"] and after["place"] == before["place"]


@requires_linux_owner
def test_f2_fill_a_node_with_no_index_row_that_opens_a_chunk(home):
    make_store(home, total=2 * CHUNK, target=None)
    before = layout(home, "t0")
    assert before["place"] is None and before["per_chunk"][_newest(before["per_chunk"])] == CHUNK
    o = start(home)
    try:
        result = ok(_fill(o, "t0", NEW))
    finally:
        o.stop()
    assert result["filled"] == 1 and result["vec_mirrored"] is True, result
    assert mirror_bytes(home, "t0") == fvec(NEW)
    after = layout(home, "t0")
    assert after["rows"] == before["rows"] + 1 and after["chunks"] == before["chunks"] + 1


# =====================================================================================================  H
def helper():
    fn = getattr(core, HELPER, None)
    assert fn is not None, f"engram_core.{HELPER} does not exist"
    return fn


def _small_store(home: Path, ids=("p0", "p1", "p2")) -> sqlite3.Connection:
    make_store(home, total=0, target=None)
    conn = connect(home)
    conn.isolation_level = None  # autocommit: the cells open their own savepoints
    for nid in ids:
        conn.execute("INSERT INTO vec_nodes(node_id, embedding) VALUES (?, ?)", (nid, fvec(OLD)))
    return conn


def _row(conn, nid):
    r = conn.execute("SELECT embedding FROM vec_nodes WHERE node_id = ?", (nid,)).fetchone()
    return None if r is None else bytes(r[0])


def _place(conn, nid):
    return conn.execute("SELECT chunk_id, chunk_offset FROM vec_nodes_rowids WHERE id = ?", (nid,)).fetchone()


def test_h1_a_present_row_is_replaced_in_place(home):
    conn = _small_store(home)
    try:
        place = _place(conn, "p1")
        helper()(conn, "p1", fvec(NEW))
        assert _row(conn, "p1") == fvec(NEW)
        assert conn.execute("SELECT count(*) FROM vec_nodes").fetchone()[0] == 3
        assert _place(conn, "p1") == place
        assert _row(conn, "p0") == fvec(OLD) and _row(conn, "p2") == fvec(OLD)
    finally:
        conn.close()


def test_h1_an_absent_row_is_inserted_once(home):
    conn = _small_store(home)
    try:
        helper()(conn, "zz", fvec(NEW))
        assert _row(conn, "zz") == fvec(NEW)
        assert conn.execute("SELECT count(*) FROM vec_nodes").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM vec_nodes WHERE node_id = 'zz'").fetchone()[0] == 1
    finally:
        conn.close()


def test_h1_a_wrong_size_vector_is_refused_and_the_old_value_is_intact(home):
    conn = _small_store(home)
    try:
        with pytest.raises(sqlite3.Error):
            helper()(conn, "p1", fvec([1.0] * 10))
        assert _row(conn, "p1") == fvec(OLD)
        assert conn.execute("SELECT count(*) FROM vec_nodes").fetchone()[0] == 3
        with pytest.raises(sqlite3.Error):  # and the same for a row that is absent: nothing is inserted
            helper()(conn, "zz", fvec([1.0] * 10))
        assert _row(conn, "zz") is None
    finally:
        conn.close()


def test_h1_a_rollback_to_a_savepoint_brings_the_old_vector_back(home):
    conn = _small_store(home)
    try:
        conn.execute("SAVEPOINT s")
        helper()(conn, "p1", fvec(NEW))
        assert _row(conn, "p1") == fvec(NEW)
        conn.execute("ROLLBACK TO s")
        conn.execute("RELEASE s")
        assert _row(conn, "p1") == fvec(OLD)
    finally:
        conn.close()


def test_h1_it_opens_no_savepoint_commits_nothing_and_logs_nothing(home, caplog):
    conn = _small_store(home)
    try:
        seen: list = []
        conn.set_trace_callback(lambda s: seen.append(" ".join(s.split()).upper()))
        with caplog.at_level(logging.DEBUG):
            helper()(conn, "p1", fvec(NEW))
            helper()(conn, "zz", fvec(NEW))
        conn.set_trace_callback(None)
        assert caplog.records == []
        assert not [s for s in seen if "SAVEPOINT" in s or "COMMIT" in s or s.startswith("BEGIN") or "RELEASE" in s], seen
    finally:
        conn.close()


class _Cursor:
    def __init__(self, rowcount=None, row=None):
        self.rowcount = rowcount
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    """Answers the helper's statements from a script: the look (`SELECT`) answers `row` (None = no row), the UPDATE
    answers a cursor whose `rowcount` is `count`; a scripted exception is raised at the statement kind it names.
    Records every statement and every other call (`commit`, ...)."""

    def __init__(self, row=None, count=1, *, raises=None):
        self.row, self.count, self.raises = row, count, raises or {}
        self.statements: list = []
        self.other: list = []

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.statements.append(flat)
        kind = flat.split()[0].upper()
        if kind in self.raises:
            raise self.raises[kind]
        if kind == "SELECT":
            return _Cursor(row=self.row)
        return _Cursor(rowcount=self.count)

    def __getattr__(self, name):
        if name in ("commit", "rollback", "executescript", "executemany", "cursor"):
            def call(*a, **k):
                self.other.append(name)
            return call
        raise AttributeError(name)  # e.g. total_changes: the helper must read the UPDATE's own cursor


def _kinds(conn):
    return [s.split()[0].upper() for s in conn.statements]


def test_h1_it_looks_first_an_absent_row_is_inserted_and_never_updated():
    conn = _FakeConn(row=None)
    helper()(conn, "p1", b"\x00")
    assert _kinds(conn) == ["SELECT", "INSERT"], conn.statements
    assert "VEC_NODES" in conn.statements[0].upper() and "VEC_NODES" in conn.statements[1].upper()
    assert conn.other == []


def test_h1_a_present_row_is_updated_and_nothing_is_inserted():
    conn = _FakeConn(row=(1,), count=1)
    helper()(conn, "p1", b"\x00")
    assert _kinds(conn) == ["SELECT", "UPDATE"], conn.statements
    assert conn.other == []


@pytest.mark.parametrize("odd", [-1, 0, 2, 3, None])
def test_h1_an_odd_rowcount_raises_a_runtime_error_and_inserts_nothing(odd):
    """Not 1: raise. A RuntimeError, never an sqlite3 error: `_store_embedding_vector` swallows OperationalError
    without a warning."""
    conn = _FakeConn(row=(1,), count=odd)
    with pytest.raises(RuntimeError) as caught:
        helper()(conn, "p1", b"\x00")
    assert not isinstance(caught.value, sqlite3.Error)
    assert _kinds(conn) == ["SELECT", "UPDATE"], conn.statements


@pytest.mark.parametrize("where", ["SELECT", "UPDATE", "INSERT"])
def test_h1_every_error_goes_through_the_one_that_was_raised(where):
    err = sqlite3.OperationalError(f"{where} failed")
    conn = _FakeConn(row=None if where == "INSERT" else (1,), raises={where: err})
    with pytest.raises(sqlite3.OperationalError) as caught:
        helper()(conn, "p1", b"\x00")
    assert caught.value is err
    assert _kinds(conn)[-1] == where and conn.other == [], conn.statements


class _Seam:
    """A seam around a real connection: after the helper's look has answered, `between` runs once (another writer's
    step), before the helper's next statement."""

    def __init__(self, real, between):
        self._real, self._between, self.statements = real, between, []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        if self.statements and self.statements[-1].upper().startswith("SELECT") and self._between:
            hook, self._between = self._between, None
            hook()
        self.statements.append(flat)
        return self._real.execute(sql, params)


def test_h1_a_row_that_vanishes_between_the_look_and_the_update_raises_and_inserts_nothing(home):
    conn = _small_store(home)
    try:
        before = {n: _row(conn, n) for n in ("p0", "p2")}
        seam = _Seam(conn, lambda: conn.execute("DELETE FROM vec_nodes WHERE node_id = 'p1'"))
        with pytest.raises(RuntimeError):
            helper()(seam, "p1", fvec(NEW))
        assert [s.split()[0].upper() for s in seam.statements] == ["SELECT", "UPDATE"], seam.statements
        assert _row(conn, "p1") is None  # nothing was inserted
        assert conn.execute("SELECT count(*) FROM vec_nodes").fetchone()[0] == 2
        assert {n: _row(conn, n) for n in ("p0", "p2")} == before
    finally:
        conn.close()


def test_h1_on_real_vec0_a_matching_update_reports_one_row_and_a_missing_one_zero(home):
    make_store(home, total=CHUNK + 6, target=3)
    conn = connect(home)
    try:
        cur = conn.execute("UPDATE vec_nodes SET embedding = ? WHERE node_id = ?", (fvec(NEW), "t0"))
        assert type(cur.rowcount) is int and cur.rowcount == 1
        cur = conn.execute("UPDATE vec_nodes SET embedding = ? WHERE node_id = ?", (fvec(NEW), f"v{CHUNK + 5:04d}"))
        assert cur.rowcount == 1  # a row of the newest chunk
        cur = conn.execute("UPDATE vec_nodes SET embedding = ? WHERE node_id = ?", (fvec(NEW), "nobody"))
        assert cur.rowcount == 0
    finally:
        conn.close()


class _OddCount:
    """A real connection whose UPDATE of `vec_nodes` answers a cursor reporting two rows."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def execute(self, sql, params=()):
        cur = self._real.execute(sql, params)
        if sql.lstrip().upper().startswith("UPDATE VEC_NODES"):
            return _Cursor(rowcount=2)
        return cur


def test_h1_through_store_embedding_vector_the_odd_count_is_logged_not_silent(home, caplog):
    make_store(home, total=3, target=0)
    conn = connect(home)
    try:
        with caplog.at_level(logging.WARNING):
            outcome = core._store_embedding_vector(_OddCount(conn), "t0", NEW)
        assert outcome.status == "embedded" and outcome.vec_mirror_ok is False, outcome
        warned = [r for r in caplog.records if r.levelno >= logging.WARNING and "t0" in r.getMessage()]
        assert warned and "RuntimeError" in warned[0].getMessage(), [r.getMessage() for r in caplog.records]
        assert conn.execute("SELECT count(*) FROM vec_nodes").fetchone()[0] == 3  # nothing inserted
    finally:
        conn.close()


# ---- H2: no DELETE on vec_nodes is left in the three callers (recorded while each runs) --------------------------

def _recorder(log):
    def authorizer(action, a1, a2, db, trig):
        log.append((action, a1, a2, db, trig))
        return S.SQLITE_OK
    return authorizer


def _run_store_embedding_vector(home, present: bool) -> list:
    make_store(home, total=3, target=0 if present else None)
    conn = connect(home)
    log: list = []
    conn.set_authorizer(_recorder(log))
    try:
        outcome = core._store_embedding_vector(conn, "t0", NEW)
        conn.commit()
    finally:
        conn.set_authorizer(None)
        conn.close()
    assert outcome.status == "embedded" and outcome.vec_mirror_ok is True, outcome
    assert mirror_bytes(home, "t0") == fvec(NEW)
    return log


def _run_fill_vec_mirror(home, present: bool) -> list:
    make_store(home, total=3, target=0 if present else None)
    conn = connect(home)
    log: list = []
    conn.set_authorizer(_recorder(log))
    guard = types.SimpleNamespace(denials=[], vec_phase=False)
    try:
        assert eo.EngramdOwner._fill_vec_mirror(None, conn, guard, [("t0", "x", NEW)], sqlite_vec.serialize_float32) is True
        conn.commit()
    finally:
        conn.set_authorizer(None)
        conn.close()
    assert mirror_bytes(home, "t0") == fvec(NEW)
    return log


def _run_regenerate_loop(home, present: bool, server_core=core) -> list:
    spec = importlib.util.spec_from_file_location("engram_regenerate_embeddings_5530_test", str(TOOL_PATH))
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    make_store(home, total=3, target=0 if present else None)
    conn = connect(home)
    conn.row_factory = sqlite3.Row
    conn.execute("UPDATE nodes SET embedding = NULL WHERE id = 't0'")
    conn.commit()
    server = types.SimpleNamespace(
        core=server_core,
        _embedding_text_for_node=lambda c, nid: f"text of {nid}",
        _embedder=types.SimpleNamespace(embed_batch=lambda texts, model: [NEW for _ in texts]))
    log: list = []
    conn.set_authorizer(_recorder(log))
    try:
        counts = tool._backfill_embeddings_core(conn, server, MODEL, True)
    finally:
        conn.set_authorizer(None)
    assert counts["embedded"] == 1, counts
    conn.close()
    assert mirror_bytes(home, "t0") == fvec(NEW)
    return log


@pytest.mark.parametrize("caller", [_run_store_embedding_vector, _run_fill_vec_mirror, _run_regenerate_loop],
                         ids=["store_embedding_vector", "fill_vec_mirror", "regenerate_loop"])
@pytest.mark.parametrize("present", [True, False], ids=["present", "absent"])
def test_h2_no_delete_on_vec_nodes_is_left_in_the_callers(home, caller, present):
    log = caller(home, present)
    deletes = [e for e in log if e[0] == S.SQLITE_DELETE and str(e[1]).startswith("vec_nodes")]
    assert deletes == []
    assert any(e[0] == (S.SQLITE_UPDATE if present else S.SQLITE_INSERT) and e[1] == "vec_nodes" for e in log), \
        "the cell must have seen the write it stands for"
    if not present:  # a new row is only inserted: a create never prepares an UPDATE
        assert [e for e in log if e[0] == S.SQLITE_UPDATE and e[1] == "vec_nodes"] == []


def test_h2_the_regenerate_loop_does_not_run_without_the_helper(home):
    """The loop drops every exception of the mirror step, so a server module that has no helper must stop the run
    before the first node, not leave the index empty in silence."""
    with pytest.raises(AttributeError, match="_put_vec_row"):
        _run_regenerate_loop(home, True, server_core=types.SimpleNamespace())
    conn = connect(home)
    try:
        assert conn.execute("SELECT embedding FROM nodes WHERE id = 't0'").fetchone()[0] is None
    finally:
        conn.close()


# ---- the write lock: no other connection can write when the helper runs --------------------------------------------

def _write_lock_is_held(home) -> bool:
    """True iff a second connection cannot begin a write. An open transaction that has only read does not stop it."""
    other = sqlite3.connect(str(home / "knowledge.db"), timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        assert "locked" in str(exc), exc
        return True
    else:
        other.rollback()
        return False
    finally:
        other.close()


def _watching(monkeypatch, home) -> list:
    seen: list = []
    real = core._put_vec_row

    def watch(conn, node_id, serialized):
        seen.append(_write_lock_is_held(home))
        return real(conn, node_id, serialized)

    monkeypatch.setattr(core, "_put_vec_row", watch)
    return seen


@pytest.mark.parametrize("caller", [_run_store_embedding_vector, _run_regenerate_loop],
                         ids=["store_embedding_vector", "regenerate_loop"])
def test_h5_the_in_process_callers_hold_the_write_lock_when_the_helper_runs(home, monkeypatch, caller):
    seen = _watching(monkeypatch, home)
    caller(home, True)
    assert seen and all(seen), seen


@requires_linux_owner
@pytest.mark.parametrize("which", ["publish", "fill"])
def test_h5_the_owner_ops_hold_the_write_lock_when_the_helper_runs(home, monkeypatch, which):
    seen = _watching(monkeypatch, home)
    make_store(home, total=3, target=0 if which == "publish" else None)
    o = start(home)
    try:
        if which == "publish":
            ok(publish(o, publish_params(home, "t0", NEW)))
        else:
            ok(_fill(o, "t0", NEW))
    finally:
        o.stop()
    assert seen and all(seen), seen


# =====================================================================================================  L
# The vec0 family the prepared op admits, EXACTLY: db `main`, outside any trigger. Measured over P1 to P5 through the op
# (reads and writes) and listed by hand.
EXPECTED_VEC_EVENTS = frozenset({
    (S.SQLITE_READ, "vec_nodes", "embedding", "main", None),
    (S.SQLITE_READ, "vec_nodes", "node_id", "main", None),
    (S.SQLITE_READ, "vec_nodes_chunks", "", "main", None),
    (S.SQLITE_READ, "vec_nodes_chunks", "chunk_id", "main", None),
    (S.SQLITE_READ, "vec_nodes_rowids", "chunk_id", "main", None),
    (S.SQLITE_READ, "vec_nodes_rowids", "chunk_offset", "main", None),
    (S.SQLITE_READ, "vec_nodes_rowids", "id", "main", None),
    (S.SQLITE_READ, "vec_nodes_rowids", "rowid", "main", None),
    (S.SQLITE_READ, "x", "node_id", "main", None),
    (S.SQLITE_UPDATE, "vec_nodes", "embedding", "main", None),
    (S.SQLITE_INSERT, "vec_nodes", None, "main", None),
    (S.SQLITE_INSERT, "vec_nodes_rowids", None, "main", None),
    (S.SQLITE_INSERT, "vec_nodes_chunks", None, "main", None),
    (S.SQLITE_INSERT, "vec_nodes_vector_chunks00", None, "main", None),
    (S.SQLITE_UPDATE, "vec_nodes_rowids", "chunk_id", "main", None),
    (S.SQLITE_UPDATE, "vec_nodes_rowids", "chunk_offset", "main", None),
})


def _is_vec_event(event) -> bool:
    return event[1] in VEC_FAMILY or event[1] == "x"


@requires_linux_owner
def test_l1_the_recorded_vec_tuples_of_the_prepared_op_over_p1_to_p5_equal_its_list(monkeypatch):
    """Reads and writes as the op's own authorizer is asked, over the five shapes, on fresh stores. The recorded set is
    the list, not a subset of it: a tuple the op never asks about must not be on it, and every tuple it asks about must
    be answered yes. Mutants: a chunk INSERT removed (P3 and P5 are denied, so this and those go red); DELETE kept on
    the list (not recorded, so the list check in L2 is the one that catches it)."""
    log = recording(monkeypatch)
    for shape in SHAPES:
        d = Path(tempfile.mkdtemp(prefix="p5530l-"))
        try:
            drive(d / "h", shape)
        finally:
            shutil.rmtree(d, ignore_errors=True)
    asked = {e for e, _a in log if _is_vec_event(e) and e[3] == "main" and e[4] is None}
    refused = sorted((e for e, a in log if not a), key=repr)
    assert refused == []
    assert asked == EXPECTED_VEC_EVENTS, (sorted(asked - EXPECTED_VEC_EVENTS, key=repr),
                                          sorted(EXPECTED_VEC_EVENTS - asked, key=repr))


def test_l2_the_prepared_op_admits_exactly_the_listed_vec_tuples_and_no_delete_or_chunk_update():
    """Over a generated grid of (action, table, column, db, trigger): yes iff the tuple is in the list. No DELETE on any
    vector table, no UPDATE on either chunk table, no column None for an UPDATE, nothing in another db or in a trigger."""
    allows = eo._publish_prepared_embeddings_allows
    for event in sorted(EXPECTED_VEC_EVENTS, key=repr):
        assert allows(*event), event
    tables = VEC_FAMILY + ["x"]
    columns = [None, "", "embedding", "node_id", "chunk_id", "chunk_offset", "id", "rowid", "size", "validity", "rowids",
               "vectors", "other"]
    dbs = ["main", "temp", "attached", None]
    triggers = [None, "nodes_metadata_json_guard_update", "some_other_trigger"]
    wrong: list = []
    for action in (S.SQLITE_READ, S.SQLITE_UPDATE, S.SQLITE_INSERT, S.SQLITE_DELETE):
        for table in tables:
            for column in columns:
                for db in dbs:
                    for trig in triggers:
                        event = (action, table, column, db, trig)
                        if allows(*event) != (event in EXPECTED_VEC_EVENTS):
                            wrong.append(event)
    assert wrong == [], wrong[:12]
    for table in VEC_FAMILY:
        assert not allows(S.SQLITE_DELETE, table, None, "main", None), table
    for table in ("vec_nodes_chunks", "vec_nodes_vector_chunks00"):
        for column in (None, "size", "validity", "rowids", "vectors"):
            assert not allows(S.SQLITE_UPDATE, table, column, "main", None), (table, column)
    assert not allows(S.SQLITE_UPDATE, "vec_nodes", None, "main", None)  # never column None for an UPDATE
