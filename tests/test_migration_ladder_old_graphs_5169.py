"""#5169: an old graph walks the whole migration ladder to the latest schema, and a rung
that fails says so.

Written BEFORE the change (contract-first). The bug: ``_run_db_one_time_setup`` has an
always-run block that rebuilds a stale ``nodes_fts`` to the canonical columns through
``engram_backup.rebuild_fts_index`` (which leaves retracted and superseded rows out of
the index) BEFORE the migration ladder. Rungs 1, 2 and 3 then do FTS work written for the
OLD index shape (a ``'delete'`` of rows that are no longer indexed, a column list the
index no longer has), fail or corrupt, and swallow the error. A graph at version 2 stalls
at 2 for good.

EVERY fixture here is a FILE on disk: the self-heal that causes the bug is skipped for an
in-memory connection, so an in-memory fixture cannot reproduce it.

Cells, for each of version 0, 1 and 2:

  C1  setup reaches LATEST_SCHEMA_VERSION
  C2  FTS5 'integrity-check' raises nothing
  C3  the FTS rowid set equals the set ``engram_backup.rebuild_fts_index`` produces on a
      copy of the migrated file, and equals the independently computed set of rows that
      are current and not retracted
  C4  node and edge counts unchanged; trigger set and table set equal a fresh DB's
  C5  superseding a current node through ``_supersede_impl`` removes it from the index
      and the integrity check still passes (catches an old-column supersede trigger)
  C6  a second setup on the migrated DB changes nothing (version, rowid set, integrity)

  C8  on an index setup already made canonical, rungs 1-3 run no FTS statement written for an
      older index shape (traced at the SQL level: rung 4 rebuilds the index and its triggers and
      so heals a wrong rung 1-3 in the END state, which C1-C6 therefore cannot see)

  C7  a rung among 1, 2, 3 forced to fail: one stderr line naming that migration number
      and the error, ``user_version`` stays at target - 1, and a second start prints the
      line again.

Fixture fidelity (see ``_downshape``): the node COLUMNS are today's (an old graph gets the
newer ones from always-run ALTERs, so the end state is the same); the ``nodes_fts`` shape,
its content, the FTS sync triggers and ``user_version`` are the historical ones, taken
from the rung code; the tables and triggers that later rungs create are dropped.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "engram"))

from conftest import fresh_module  # noqa: E402

import engram_backup  # noqa: E402
import engram_core  # noqa: E402
import engram_revision  # noqa: E402

# "0c" is user_version 0 over an ALREADY-CANONICAL index (a restored or rebuilt graph that was never
# stamped): the self-heal does not fire for it, and it is the only on-disk way rung 1 runs at all,
# because the self-heal's rebuild stamps user_version 1 on any stale-indexed version-0 graph.
VERSIONS = ("0", "1", "2", "0c")

# id, type, claim, status, is_current, evidence_id
_NODES = [
    ("seed-ev1", "evidence", "evidence about otters", "active", 1, None),
    ("seed-cur1", "observation", "current observation about quokkas", "active", 1, "seed-ev1"),
    ("seed-cur2", "observation", "current observation about wombats", "active", 1, "seed-ev1"),
    ("seed-sup1", "observation", "superseded observation about narwhals", "active", 0, "seed-ev1"),
    ("seed-ret1", "observation", "retracted observation about ocelots", "retracted", 1, "seed-ev1"),
    ("seed-retsup", "observation", "retracted and superseded about lemurs", "retracted", 0, "seed-ev1"),
    ("seed-tosup", "observation", "current observation to supersede about tapirs", "active", 1, "seed-ev1"),
    ("seed-succ", "observation", "the successor observation about pangolins", "active", 1, "seed-ev1"),
]
_EDGES = [
    ("seed-cur1", "seed-ev1", "supported_by"),
    ("seed-cur2", "seed-ev1", "supported_by"),
    ("seed-sup1", "seed-cur1", "superseded_by"),
    ("seed-tosup", "seed-ev1", "supported_by"),
]

# What later rungs create. Dropped from the fixture so the ladder has to put them back.
_LATER_TABLES = ("metadata_quarantine", "cascade_markers")
_LATER_TRIGGERS = (
    "nodes_fts_supersede_remove",
    "nodes_fts_rewrite_resync",
    "nodes_text_nul_guard_insert",
    "nodes_text_nul_guard_update",
    "nodes_metadata_json_guard_insert",
    "nodes_metadata_json_guard_update",
)


# ---------------------------------------------------------------- the historical shapes


def _hist_cols(version: int) -> list[str]:
    """The nodes_fts columns of a graph at this user_version (rung 2 added the last two)."""
    base = ["claim", "quoted_text", "interpretation"]
    return base if version < 2 else base + ["reported_state", "trigger_text"]


def _hist_triggers(version: int) -> list[str]:
    """The FTS sync triggers of that era, with the column list of that era."""
    cols = _hist_cols(version)
    cs = ", ".join(cols)
    new = ", ".join(f"new.{c}" for c in cols)
    old = ", ".join(f"old.{c}" for c in cols)
    oldc = ", ".join(f"COALESCE(OLD.{c}, '')" for c in cols)
    return [
        f"CREATE TRIGGER nodes_fts_insert AFTER INSERT ON nodes BEGIN "
        f"INSERT INTO nodes_fts(rowid, {cs}) VALUES (new.rowid, {new}); END",
        f"CREATE TRIGGER nodes_fts_delete AFTER DELETE ON nodes BEGIN "
        f"INSERT INTO nodes_fts(nodes_fts, rowid, {cs}) VALUES ('delete', old.rowid, {old}); END",
        "CREATE TRIGGER nodes_retract_remove_from_fts AFTER UPDATE OF status ON nodes "
        "WHEN NEW.status = 'retracted' AND COALESCE(OLD.status, '') != 'retracted' "
        "AND OLD.is_current = 1 BEGIN "
        f"INSERT INTO nodes_fts(nodes_fts, rowid, {cs}) VALUES ('delete', OLD.rowid, {oldc}); END",
    ]


def _hist_population_where(version: int) -> str:
    """Which rows the index of that era holds. v0 indexes every row; v1 left out
    retracted ones (rung 1); v2 is rung 2's backfill (non-retracted, superseded included)."""
    return "1=1" if version == 0 else "status != 'retracted'"


def _downshape(db_path: str, version: int, canonical: bool = False) -> None:
    if canonical:
        conn = sqlite3.connect(db_path)
        try:
            for name in _LATER_TRIGGERS:
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            for t in _LATER_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {t}")
            conn.commit()
        finally:
            conn.close()
        engram_backup.rebuild_fts_index(db_path)  # the canonical index, as setup would leave it
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(f"PRAGMA user_version = {version}")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        return
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        for t in ("nodes_fts_vocab", "nodes_fts"):
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        for name in engram_core._FTS_SYNC_TRIGGER_NAMES + _LATER_TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        for t in _LATER_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        cols = _hist_cols(version)
        conn.execute(
            f"CREATE VIRTUAL TABLE nodes_fts USING fts5({', '.join(cols)}, "
            "content='nodes', content_rowid='rowid')"
        )
        sel = ", ".join(f"COALESCE({c}, '')" for c in cols)
        conn.execute(
            f"INSERT INTO nodes_fts(rowid, {', '.join(cols)}) SELECT rowid, {sel} FROM nodes "
            f"WHERE {_hist_population_where(version)}"
        )
        for sql in _hist_triggers(version):
            conn.execute(sql)
        if version == 2:
            # rung 2 ends by recreating the vocab table over the new index
            from engram_idf import ensure_vocab_table

            ensure_vocab_table(conn)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _seed(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        for nid, typ, claim, status, cur, ev in _NODES:
            conn.execute(
                "INSERT INTO nodes(id, type, claim, created_at, status, is_current, evidence_id, "
                "quoted_text, interpretation) VALUES (?,?,?,?,?,?,?,?,?)",
                (nid, typ, claim, "2026-04-01T00:00:00Z", status, cur, ev,
                 f"quoted text for {nid}", f"interpretation for {nid}"),
            )
        conn.execute("UPDATE nodes SET superseded_by='seed-cur1' WHERE id IN ('seed-sup1','seed-retsup')")
        for s, t, r in _EDGES:
            conn.execute(
                "INSERT INTO edges(source_id, target_id, relation, created_at) VALUES (?,?,?,?)",
                (s, t, r, "2026-04-01T00:00:00Z"),
            )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------- helpers


def _new_core(monkeypatch, home: Path):
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", "1")
    rev = fresh_module(engram_revision)
    core = sys.modules["engram_core"]
    core._configure_paths(str(home))
    core._ensure_data_dir()
    return core, rev


def _fresh_shape(core, home: Path):
    """(tables, triggers) of a database made by today's code, with nothing old about it."""
    core._configure_paths(str(home))
    core._ensure_data_dir()
    core._db_setup_done_paths.clear()
    core._get_db().close()
    c = sqlite3.connect(str(core.DB_PATH))
    try:
        return _objects(c)
    finally:
        c.close()
        core._db_setup_done_paths.clear()


def _objects(c):
    # sqlite_stat* are ANALYZE bookkeeping, not schema. nodes_fts_vocab is a derived helper over the
    # index: rung 4's rebuild drops it and the NEXT start's ensure_vocab_table recreates it (true of
    # a fresh DB too, and not what #5169 is about), so its presence says nothing about the ladder.
    tables = {
        r[0]
        for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if not r[0].startswith("sqlite_stat") and r[0] != "nodes_fts_vocab"
    }
    trigs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    return tables, trigs


def _counts(c):
    return (
        c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
        c.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
    )


def _indexed_rowids(c) -> set[int]:
    return {r[0] for r in c.execute("SELECT id FROM nodes_fts_docsize")}


def _expected_rowids(c) -> set[int]:
    return {
        r[0]
        for r in c.execute("SELECT rowid FROM nodes WHERE status != 'retracted' AND is_current = 1")
    }


def _integrity(c) -> None:
    """The plain FTS5 integrity-check, plus a ranked query for every word in the seeded text.

    The plain check alone is a known false negative for this class: a 'delete' of a row that is
    not in an external-content index leaves it clean, and only RANKING the poisoned term raises
    (engram_backup.check_fts_integrity's design history, #2678). So the ranked probe is what
    makes this a check that can fail on the corrupt-index outcome #5169 is about."""
    c.execute("INSERT INTO nodes_fts(nodes_fts) VALUES('integrity-check')")
    words = set()
    for (claim, quoted, interp) in c.execute("SELECT claim, quoted_text, interpretation FROM nodes"):
        for text in (claim, quoted, interp):
            words.update(re.findall(r"[a-z0-9]+", (text or "").lower()))
    assert words
    for w in sorted(words):
        c.execute(f"SELECT rowid FROM nodes_fts WHERE nodes_fts MATCH '\"{w}\"' ORDER BY rank").fetchall()


def _open_raw(core):
    return sqlite3.connect(str(core.DB_PATH))


def _setup_again(core) -> int:
    """A second start: forget the per-process 'setup done' memo, open the DB as the server does."""
    core._db_setup_done_paths.clear()
    conn = core._get_db()
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def old_graph(tmp_path, monkeypatch):
    """Factory: an on-disk graph at the given user_version, plus the shape of a fresh DB."""

    def make(kind: str):
        version, canonical = int(kind[0]), kind.endswith("c")
        ref_core, _ = _new_core(monkeypatch, tmp_path / "ref")
        fresh_tables, fresh_trigs = _fresh_shape(ref_core, tmp_path / "ref")
        home = tmp_path / f"home{kind}"
        core, rev = _new_core(monkeypatch, home)
        core._get_db().close()  # a database made by today's code ...
        core._db_setup_done_paths.clear()
        _seed(str(core.DB_PATH))  # ... seeded ...
        _downshape(str(core.DB_PATH), version, canonical)  # ... and put back into its old shape
        c = _open_raw(core)
        try:
            assert c.execute("PRAGMA user_version").fetchone()[0] == version
            if canonical:
                assert engram_backup._existing_fts_columns(c) == list(engram_backup.NODES_FTS_COLUMNS)
            else:
                assert engram_backup._existing_fts_columns(c) == _hist_cols(version)
            before = _counts(c)
            pre_rows = {r[0] for r in c.execute("SELECT rowid FROM nodes")}
        finally:
            c.close()
        assert before == (len(_NODES), len(_EDGES))
        return core, rev, before, (fresh_tables, fresh_trigs), pre_rows

    return make


def _migrate(core) -> int:
    core._db_setup_done_paths.clear()
    conn = core._get_db()
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- C1 .. C6


@pytest.mark.parametrize("version", VERSIONS)
def test_C1_reaches_latest_schema_version(old_graph, version):
    core, _rev, *_ = old_graph(version)
    assert _migrate(core) == core.LATEST_SCHEMA_VERSION


@pytest.mark.parametrize("version", VERSIONS)
def test_C2_fts_integrity_check_raises_nothing(old_graph, version):
    core, *_ = old_graph(version)
    _migrate(core)
    c = _open_raw(core)
    try:
        _integrity(c)
    finally:
        c.close()


@pytest.mark.parametrize("version", VERSIONS)
def test_C3_fts_rowids_equal_a_rebuild(old_graph, version, tmp_path):
    core, *_ = old_graph(version)
    _migrate(core)
    c = _open_raw(core)
    try:
        migrated = _indexed_rowids(c)
        expected = _expected_rowids(c)
        copy = str(tmp_path / f"copy{version}.db")
        dst = sqlite3.connect(copy)
        c.backup(dst)
        dst.close()
    finally:
        c.close()
    assert engram_backup.rebuild_fts_index(copy) is True
    d = sqlite3.connect(copy)
    try:
        rebuilt = _indexed_rowids(d)
    finally:
        d.close()
    assert rebuilt, "the rebuild indexed nothing: the control is vacuous"
    assert migrated == rebuilt
    assert migrated == expected  # and that set is the current, non-retracted rows


@pytest.mark.parametrize("version", VERSIONS)
def test_C4_counts_and_schema_objects(old_graph, version):
    core, _rev, before, (fresh_tables, fresh_trigs), _ = old_graph(version)
    _migrate(core)
    c = _open_raw(core)
    try:
        assert _counts(c) == before
        tables, trigs = _objects(c)
        assert engram_backup._existing_fts_columns(c) == list(engram_backup.NODES_FTS_COLUMNS)
    finally:
        c.close()
    assert tables == fresh_tables
    assert trigs == fresh_trigs


@pytest.mark.parametrize("version", VERSIONS)
def test_C5_supersede_removes_from_index_and_index_stays_sound(old_graph, version):
    core, rev, *_ = old_graph(version)
    assert _migrate(core) == core.LATEST_SCHEMA_VERSION
    c = _open_raw(core)
    try:
        rid = c.execute("SELECT rowid FROM nodes WHERE id='seed-tosup'").fetchone()[0]
        assert rid in _indexed_rowids(c)
    finally:
        c.close()
    import json

    out = json.loads(rev._supersede_impl(
        old_node_id="seed-tosup", new_node_id="seed-succ", supersede_reason="test"))
    assert out.get("status") == "superseded", out
    c = _open_raw(core)
    try:
        assert rid not in _indexed_rowids(c)
        _integrity(c)
    finally:
        c.close()


@pytest.mark.parametrize("version", VERSIONS)
def test_C6_second_setup_changes_nothing(old_graph, version):
    core, *_ = old_graph(version)
    _migrate(core)
    c = _open_raw(core)
    try:
        rows1, objs1 = _indexed_rowids(c), _objects(c)
    finally:
        c.close()
    assert _setup_again(core) == core.LATEST_SCHEMA_VERSION
    c = _open_raw(core)
    try:
        assert _indexed_rowids(c) == rows1
        assert _objects(c) == objs1
        _integrity(c)
    finally:
        c.close()


# ---------------------------------------------------------------- C8: no statement for an older index shape


def _trace_setup_sql(monkeypatch) -> list[str]:
    """Record every statement run on the connection `_get_db` opens (recognised by its row_factory),
    triggers' bodies included. The end states of C1-C6 cannot see a rung that wrongly runs its
    old-shape FTS work on a canonical index, because rung 4 rebuilds the index and its triggers
    from scratch and heals whatever rungs 1-3 did; the statements themselves are the evidence."""
    real_connect = sqlite3.connect
    seen: list[str] = []

    def connect(*a, **kw):
        conn = real_connect(*a, **kw)

        def trace(stmt):
            if conn.row_factory is sqlite3.Row:
                seen.append(stmt)

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return seen


@pytest.mark.parametrize("version", VERSIONS)
def test_C8_no_fts_statement_for_an_older_index_shape(old_graph, monkeypatch, version):
    core, *_ = old_graph(version)
    seen = _trace_setup_sql(monkeypatch)
    assert _migrate(core) == core.LATEST_SCHEMA_VERSION
    canonical = ", ".join(engram_backup.NODES_FTS_COLUMNS)
    assert any("nodes_fts" in st for st in seen), "traced nothing: the control is vacuous"
    bad = []
    for st in seen:
        flat = " ".join(st.split())
        if "nodes_fts" not in flat:
            continue
        if "reported_state" in flat:  # a column of the 5-column index; the canonical index has none
            bad.append(flat)
            continue
        m = re.search(r"INSERT INTO nodes_fts\((?:nodes_fts, )?(?:rowid, )?([^)]*)\)", flat)
        if m and m.group(1).strip() and m.group(1).strip() != canonical:
            bad.append(flat)
    assert not bad, bad[:3]


# ---------------------------------------------------------------- C7: a failed rung is loud


def _deny_version_write(monkeypatch, core, value: int):
    """The least invasive failure: make `PRAGMA user_version = <value>` raise
    sqlite3.DatabaseError ('not authorized') on the connection `_get_db` opens (the one the
    rungs run on, recognised by its row_factory), via an authorizer. Every statement of the
    rung runs for real; only its closing version bump is refused, which is the exact spot
    a rung's try block ends at and its handler guards."""
    real_connect = sqlite3.connect

    def connect(*a, **kw):
        conn = real_connect(*a, **kw)

        def auth(action, arg1, arg2, dbname, source):
            if (
                action == sqlite3.SQLITE_PRAGMA
                and arg1 == "user_version"
                and arg2 is not None
                and str(arg2) == str(value)
                and conn.row_factory is sqlite3.Row
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(auth)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)


@pytest.mark.parametrize("version,rung", [("0c", 1), ("1", 2), ("2", 3)])
def test_C7_failed_rung_is_loud_on_every_start(old_graph, monkeypatch, capfd, version, rung):
    core, *_ = old_graph(version)
    _deny_version_write(monkeypatch, core, rung)
    pat = re.compile(rf"migration {rung}\b.*FAILED.*will retry on next startup.*")
    for start in (1, 2):
        capfd.readouterr()
        live = _migrate(core)
        err = capfd.readouterr().err
        hits = [ln for ln in err.splitlines() if pat.search(ln)]
        assert len(hits) == 1, (start, err)
        assert "not authorized" in hits[0] or "DatabaseError" in hits[0] or "Error" in hits[0], hits[0]
        assert live == rung - 1, (start, live)


# ---------------------------------------------------------------- C9: the canonical check raises


def test_c9_canonical_check_raises_does_not_skip_rungs(old_graph, monkeypatch, capfd):
    """When the ladder's canonical-index check itself raises, the index state is unknown, so
    setup must NOT skip rungs 1-3's old FTS statements. On the version-2 graph (whose index
    is canonical after the always-run self-heal) rung 3's old statements then fail: the
    failure is printed exactly once and user_version stays 2, so the rung retries.

    Only the ladder's own read (`_fts_canonical = ...`) may raise; setup calls
    `_existing_fts_columns` at two other places (self-heal, trigger recreate) and those get
    the real answer. The wrapper recognises the ladder read by its calling frame: the
    function is `_run_db_one_time_setup` and the calling source line assigns `_fts_canonical`.
    A frame check rather than a call count, so it does not silently move if setup gains or
    loses another call to the helper."""
    import linecache

    core, *_ = old_graph("2")
    # setup does `import engram_backup` itself; fresh_module may have swapped the module object
    # since this file imported it, so patch the one in sys.modules, not the file's own name.
    backup = sys.modules["engram_backup"]
    real = backup._existing_fts_columns
    raised = []

    def flaky(conn):
        frame = sys._getframe(1)
        line = linecache.getline(frame.f_code.co_filename, frame.f_lineno)
        if frame.f_code.co_name == "_run_db_one_time_setup" and "_fts_canonical" in line:
            raised.append(line.strip())
            raise sqlite3.OperationalError("simulated canonical-check failure")
        return real(conn)

    monkeypatch.setattr(backup, "_existing_fts_columns", flaky)
    capfd.readouterr()
    live = _migrate(core)
    err = capfd.readouterr().err
    assert len(raised) == 1, raised  # the patched check really raised, once: not vacuous
    pat = re.compile(r"\[_run_db_one_time_setup\] migration 3 \(.*FAILED, will retry on next startup:")
    hits = [ln for ln in err.splitlines() if pat.search(ln)]
    assert len(hits) == 1, err
    assert live == 2, live
