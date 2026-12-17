"""Contract cells 9 and 10 of the #2652 S-3 design note (unit S-3a, issue #5297, phase 0).

This phase builds ONE primitive: a way for a caller to lend a connection to
``engram_core._get_db``. It adds no owner op, no transport, no flag, and moves no tool body.
Nothing but these cells calls the primitive yet.

The contract (written before the implementation; each cell names the ONE guard it pins):

  Seam
    * ``lend_connection(provider)`` sets a ContextVar and resets its TOKEN in ``finally``
      (per call, not per thread: owner handler threads are reused).
    * With a provider set, ``_get_db()`` returns ``provider()`` and does nothing else (no
      setup, no lock, no walguard, no connect, no missing-DB check).
    * With the provider unset, ``_get_db`` is today's function.
  The lent connection (``LentConnection``)
    * ``close()`` is a no-op; ``commit()`` is a COUNTED no-op that does not end the
      transaction; ``rollback()`` raises ``LentConnectionRollback``; ``with conn:`` maps to the
      counted commit on success and to the raising rollback on exception.
    * The read lender is built with ``PRAGMA query_only=ON`` (layer one) AND refuses a
      statement whose first keyword is a write verb (layer two), ``executescript`` included.

  9a  per-call scope           pins: the reset in ``finally``
  9b  provider unset           pins: the unset path is today's
  9c  close is a no-op         pins: ``close()``
  9d  commit is counted        pins: ``commit()`` (and ``with conn:`` success)
  9e  rollback raises          pins: ``rollback()`` (and ``with conn:`` on exception)
  9f  provider before checks   pins: the provider check is the FIRST statement of ``_get_db``
  9g  provider does nothing    pins: no connect / setup / walguard / data-dir work
  10a query_only              pins: layer one only (the probe statement passes layer two)
  10b verb check              pins: layer two only (layer one is switched off by the cell)
  10c reads work              pins: a SELECT through the wrapper equals the raw connection
  11  the 11 pure-read tools  pins: they only read, through ``_get_db``
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

def _core():
    return sys.modules["engram_core"]


@pytest.fixture(scope="module")
def srv():
    """Full real server wired to a scratch store, with a few nodes. Embeddings off."""
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    os.environ["ENGRAM_NO_POLARITY"] = "1"
    import server
    tmp = tempfile.mkdtemp(prefix="engram_test_s3a_seam_5297_")
    server._configure_paths(tmp)
    server._ensure_data_dir()
    ids = []
    for i in range(3):
        r = json.loads(server.engram_add_observation(payload_json=json.dumps({
            "url": f"https://example.com/seam{i}",
            "title": "Seam source",
            "quoted_text": f"Seam claim number {i}.",
            "interpretation": "Test interpretation.",
            "claim": f"Seam claim number {i}.",
            "quote_type": "attributed_analysis",
        })))
        assert "observation_id" in r, r
        ids.append(r["observation_id"])
    server._seam_test_ids = ids
    # a self person (scan_emergence), a focused node and a saved set (the focus reads), set up before any lend
    assert json.loads(server.engram_add_person(payload_json=json.dumps({"name": "Seam", "is_self": True})))
    server.engram_focus(payload_json=json.dumps({"node_ids": ids[0], "reason": "seam"}))
    server.engram_focus_save(payload_json=json.dumps({"name": "seamset"}))
    yield server
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_provider_leaks_between_tests():
    """A provider that leaked out of one test (the very defect cell 9a pins) would turn every later
    cell red too. Clear the ContextVar around each test so a leak shows up in 9a only, and never
    cascades: this does not touch the token logic 9a itself exercises, which runs inside one test."""
    def clear():
        mod = sys.modules.get("engram_core")
        var = getattr(mod, "_LENT_PROVIDER", None)
        if var is not None:
            var.set(None)
    clear()
    yield
    clear()


@pytest.fixture
def plain_db(tmp_path):
    """A tiny standalone WAL store, independent of the server: a `nodes` table with 3 rows."""
    path = str(tmp_path / "plain.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, claim TEXT)")
    conn.executemany("INSERT INTO nodes VALUES (?, ?)", [("a", "one"), ("b", "two"), ("c", "three")])
    conn.commit()
    yield conn
    try:
        conn.close()
    except sqlite3.Error:
        pass


def _count(conn):
    return conn.execute("SELECT count(*) FROM nodes").fetchone()[0]


class FakeReal:
    """A connection-like object that records what a lender must never forward."""

    def __init__(self):
        self.calls = []
        self.in_transaction = True
        self.row_factory = None
        self.total_changes = 0

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def close(self):
        self.calls.append("close")

    def execute(self, sql, *a):
        self.calls.append(("execute", sql))
        return self


# ---------------------------------------------------------------------------
# cell 9: the seam
# ---------------------------------------------------------------------------

def test_9a_provider_is_reset_per_call_even_when_the_body_raises(srv):
    core = _core()
    sentinel = object()
    with pytest.raises(RuntimeError, match="body failed"):
        with core.lend_connection(lambda: sentinel):
            assert core._get_db() is sentinel  # the provider is live inside the call
            raise RuntimeError("body failed")
    # second call, same thread, no lend: the normal path, not the first call's provider
    conn = core._get_db()
    try:
        assert conn is not sentinel
        assert isinstance(conn, sqlite3.Connection)
    finally:
        conn.close()


def test_9b_provider_unset_opens_a_real_connection_the_normal_way(srv, monkeypatch):
    core = _core()
    real_connect = sqlite3.connect
    seen = []

    def spy(*a, **k):
        seen.append(a[0] if a else k.get("database"))
        return real_connect(*a, **k)

    monkeypatch.setattr(sqlite3, "connect", spy)
    conn = core._get_db()
    try:
        assert isinstance(conn, sqlite3.Connection)
        assert conn.row_factory is sqlite3.Row
        assert seen == [str(core.DB_PATH)]
    finally:
        conn.close()


def test_9c_close_on_the_lent_connection_leaves_the_real_one_usable(plain_db):
    core = _core()
    lent = core.LentConnection(plain_db)
    lent.close()
    lent.close()  # twice is still a no-op
    assert _count(plain_db) == 3  # the real connection is not closed


def test_9d_commit_is_counted_and_does_not_end_the_transaction(plain_db):
    core = _core()
    lent = core.LentConnection(plain_db)
    plain_db.execute("BEGIN")
    plain_db.execute("SELECT count(*) FROM nodes").fetchone()
    assert plain_db.in_transaction
    before = lent.commit_count
    lent.commit()
    assert lent.commit_count == before + 1
    assert plain_db.in_transaction  # not ended
    lent.commit()
    assert lent.commit_count == before + 2


def test_9d_with_block_success_is_one_counted_commit_never_the_real_one():
    core = _core()
    fake = FakeReal()
    lent = core.LentConnection(fake)
    with lent:
        pass
    assert lent.commit_count == 1
    assert "commit" not in fake.calls


def test_9e_rollback_raises_and_never_reaches_the_real_connection():
    core = _core()
    fake = FakeReal()
    lent = core.LentConnection(fake)
    with pytest.raises(core.LentConnectionRollback):
        lent.rollback()
    assert "rollback" not in fake.calls


def test_9e_with_block_on_exception_raises_the_rollback_error_not_the_real_rollback():
    core = _core()
    fake = FakeReal()
    lent = core.LentConnection(fake)
    with pytest.raises(core.LentConnectionRollback) as info:
        with lent:
            raise ValueError("body failed")
    assert isinstance(info.value.__context__, ValueError)  # the original error stays visible
    assert "rollback" not in fake.calls
    assert "commit" not in fake.calls


def test_9f_provider_check_comes_before_the_missing_db_check(monkeypatch, tmp_path):
    """The provider wins even where today's function would refuse (DB file missing, guards on).
    Pins: the provider check is the first statement of `_get_db`."""
    core = _core()
    monkeypatch.delenv("ENGRAM_NO_DB_GUARDS", raising=False)
    monkeypatch.delenv("ENGRAM_BOOTSTRAP", raising=False)
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "does-not-exist.db")
    sentinel = object()
    with core.lend_connection(lambda: sentinel):
        assert core._get_db() is sentinel
    with pytest.raises(RuntimeError):  # unset: today's refusal, unchanged
        core._get_db()


def test_9g_provider_set_does_no_other_work(srv, monkeypatch):
    core = _core()
    boom = AssertionError("_get_db did work beyond provider()")

    def refuse(*a, **k):
        raise boom

    for name in ("_ensure_data_dir", "_run_walguard_check", "_acquire_db_setup_lock",
                 "_load_vec_extension", "_bootstrap_mode"):
        monkeypatch.setattr(core, name, refuse)
    monkeypatch.setattr(sqlite3, "connect", refuse)
    sentinel = object()
    with core.lend_connection(lambda: sentinel):
        assert core._get_db() is sentinel
        assert core._get_db(setup_wait="hook") is sentinel  # the argument is accepted and ignored


def test_9h_the_provider_is_per_context_not_per_process(srv):
    """A lend in one thread is invisible to another thread (a ContextVar, not a global)."""
    core = _core()
    sentinel = object()
    other = {}

    def run():
        conn = core._get_db()
        other["conn"] = conn
        other["is_sentinel"] = conn is sentinel
        conn.close()

    with core.lend_connection(lambda: sentinel):
        t = threading.Thread(target=run)
        t.start()
        t.join()
    assert other["is_sentinel"] is False


# ---------------------------------------------------------------------------
# cell 10: the read-only guarantee
# ---------------------------------------------------------------------------

def test_10a_query_only_layer_refuses_a_write_at_that_statement(plain_db):
    """Pins layer one ONLY: the probe is a CTE-prefixed INSERT, whose first keyword is WITH, so
    the verb check (layer two) does not see a write verb. Only `PRAGMA query_only` stops it."""
    core = _core()
    lent = core.LentConnection.for_read(plain_db)
    before = _count(plain_db)
    with pytest.raises(sqlite3.OperationalError):
        lent.execute("WITH c(x) AS (SELECT 'z') INSERT INTO nodes SELECT x, x FROM c")
    assert _count(plain_db) == before
    assert _count(plain_db) == 3


def test_10b_verb_check_refuses_writes_with_query_only_switched_off(plain_db):
    """Pins layer two ONLY: layer one is forced OFF on the underlying connection."""
    core = _core()
    lent = core.LentConnection.for_read(plain_db)
    plain_db.execute("PRAGMA query_only=OFF")
    assert plain_db.execute("PRAGMA query_only").fetchone()[0] == 0
    statements = [
        "INSERT INTO nodes VALUES ('x', 'x')",
        "  insert into nodes values ('x', 'x')",
        "/* lead */ UPDATE nodes SET claim = 'q'",
        "-- lead\nDELETE FROM nodes",
        "REPLACE INTO nodes VALUES ('a', 'q')",
        "CREATE TABLE t2 (x)",
        "DROP TABLE nodes",
        "ALTER TABLE nodes ADD COLUMN q",
        "PRAGMA query_only = OFF",
        "PRAGMA user_version = 7",
        "VACUUM",
        "ATTACH DATABASE ':memory:' AS m",
        "DETACH DATABASE m",
        "REINDEX",
        "ANALYZE",
    ]
    for sql in statements:
        with pytest.raises(core.LentConnectionWriteRefused):
            lent.execute(sql)
    with pytest.raises(core.LentConnectionWriteRefused):
        lent.executemany("INSERT INTO nodes VALUES (?, ?)", [("x", "x")])
    with pytest.raises(core.LentConnectionWriteRefused):
        lent.cursor().execute("INSERT INTO nodes VALUES ('x', 'x')")
    with pytest.raises(core.LentConnectionWriteRefused):
        lent.executescript("INSERT INTO nodes VALUES ('x', 'x')")
    assert _count(plain_db) == 3
    assert len(lent.refused_writes) >= len(statements)


def test_10b_verb_check_lets_reads_and_read_pragmas_through(plain_db):
    core = _core()
    lent = core.LentConnection.for_read(plain_db)
    plain_db.execute("PRAGMA query_only=OFF")
    assert lent.execute("SELECT count(*) FROM nodes").fetchone()[0] == 3
    assert lent.execute("  select 1").fetchone()[0] == 1
    assert lent.execute("WITH c(x) AS (SELECT 1) SELECT x FROM c").fetchone()[0] == 1
    assert lent.execute("PRAGMA table_info(nodes)").fetchall()
    assert lent.refused_writes == []


def test_10c_reads_through_the_wrapper_equal_the_raw_connection(plain_db):
    core = _core()
    lent = core.LentConnection.for_read(plain_db)
    sql = "SELECT id, claim FROM nodes ORDER BY id"
    raw = plain_db.execute(sql).fetchall()
    via = lent.execute(sql).fetchall()
    assert [tuple(r) for r in via] == [tuple(r) for r in raw]
    assert isinstance(via[0], sqlite3.Row)
    cur = lent.cursor()
    cur.execute(sql)
    assert [tuple(r) for r in cur.fetchall()] == [tuple(r) for r in raw]
    assert [tuple(r) for r in lent.execute(sql)] == [tuple(r) for r in raw]  # iteration works
    lent.row_factory = None
    assert plain_db.row_factory is None  # the setter reaches the real connection
    assert lent.row_factory is None
    assert lent.in_transaction == plain_db.in_transaction
    assert lent.total_changes == plain_db.total_changes
    lent.create_function("seam_const", 0, lambda: 41)
    assert lent.execute("SELECT seam_const()").fetchone()[0] == 41


# ---------------------------------------------------------------------------
# cell 11: the 11 pure-read tools are pure at runtime
# ---------------------------------------------------------------------------

# (tool, payload, opens_a_connection_in_the_body). `engram_sign` reads config and the transcript, never
# the store: it is pure, but its body makes no `_get_db` call, so it is exempt from the "asked for a
# connection" assertion only.
PURE_READ_TOOLS = [
    ("engram_surface", {"query": "seam claim", "semantic": False}, True),
    ("engram_cascade_frontier", {}, True),
    ("engram_stats", {}, True),
    ("engram_sign", {}, False),
    ("engram_diagnose", None, True),
    ("engram_scan_emergence", {}, True),
    ("engram_list_focused", None, True),
    ("engram_focus_sets", None, True),
    ("engram_list", {}, True),
    ("engram_query_pattern", {"pattern_name": "stale_load_bearing"}, True),
    ("engram_embedding_cluster", {"node_ids": "@ids"}, True),
]

# FINDINGS (#5297 phase 0 runtime trace): these two tools are not pure read at the statement level.
# Both reach `_get_embedding_restore_flag`, which runs `CREATE TABLE IF NOT EXISTS
# embedding_restore_state` on every call. The table exists after setup, so the statement is a no-op
# that `PRAGMA query_only=ON` lets through, but the verb check (layer two) refuses it, as it must: a
# read lender cannot tell a no-op CREATE from a real one. Until that call is moved out of the read
# path, these two bodies cannot run on a read lender. strict=True: when the call is fixed, the
# cell turns XPASS and fails, forcing this table to be updated.
_NOT_PURE_AT_STATEMENT_LEVEL = {
    "engram_stats": "stats reaches _get_embedding_restore_flag -> CREATE TABLE IF NOT EXISTS",
    "engram_diagnose": "diagnose reaches _get_embedding_restore_flag -> CREATE TABLE IF NOT EXISTS",
}


def _params():
    out = []
    for name, payload, opens in PURE_READ_TOOLS:
        marks = []
        if name in _NOT_PURE_AT_STATEMENT_LEVEL:
            marks.append(pytest.mark.xfail(strict=True, raises=RuntimeError,
                                           reason=_NOT_PURE_AT_STATEMENT_LEVEL[name]))
        out.append(pytest.param(name, payload, opens, marks=marks, id=name))
    return out


@pytest.mark.parametrize("name,payload,opens", _params())
def test_11_pure_read_tool_only_reads_through_get_db(srv, name, payload, opens):
    core = _core()
    real = core._get_db()  # the normal path: a fully set-up connection
    lent = core.LentConnection.for_read(real)
    calls = []

    def provider():
        calls.append(1)
        return lent

    if payload is not None and payload.get("node_ids") == "@ids":
        payload = dict(payload, node_ids=list(srv._seam_test_ids))
    fn = getattr(srv, name)
    try:
        with core.lend_connection(provider):
            out = fn() if payload is None else fn(payload_json=json.dumps(payload))
    finally:
        real.close()
    assert isinstance(out, str)
    assert lent.refused_writes == [], f"{name} issued a write: {lent.refused_writes}"
    assert lent.rollback_attempts == 0
    assert lent.commit_count == 0, f"{name} committed on a read lender"
    if opens:
        assert calls, f"{name} never asked for a connection through _get_db"
    json.loads(out)  # a JSON reply, not a refusal traceback
