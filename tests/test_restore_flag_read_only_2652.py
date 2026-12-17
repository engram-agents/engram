"""Contract-first cells: `_get_embedding_restore_flag` is a pure read (part of #2652).

`engram_core._get_embedding_restore_flag(conn)` is the READ helper behind
`engram_stats` and `engram_diagnose`. Those two tools advertise a read-only
hint and are about to run on a read-only connection; the helper used to begin
with a `CREATE TABLE IF NOT EXISTS`, a write statement that a connection with
`PRAGMA query_only=ON` refuses even when it is a no-op.

Contract, on ANY connection including one with `PRAGMA query_only=ON`:
  1. table present, row present -> that row's values (not_fully_restored as
     bool, null_count, cause, updated_at);
  2. table present, no row      -> the all-clear dict;
  3. table ABSENT               -> the all-clear dict, no exception, no table
     created;
  4. zero non-SELECT statements in every case above.
The writers keep their own `_ensure_embedding_restore_state_table` call.

c1..c3 contract arms, c4 writers still self-create, c5 stats/diagnose pass
their restore-flag section on a read-only connection, c6 a real DB error is
NOT swallowed (guards against a broad try/except being added to make c3 pass).
"""

from __future__ import annotations

import ast
import inspect
import json
import shutil
import sqlite3
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from conftest import fresh_module  # noqa: E402
import engram_core  # noqa: E402
import engram_stats  # noqa: E402

ALL_CLEAR = {"not_fully_restored": False, "null_count": 0, "cause": None, "updated_at": None}
TABLE = "embedding_restore_state"

# sqlite authorizer action codes that only read.
_READ_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
}


def _table_exists(path: Path) -> bool:
    c = sqlite3.connect(str(path))
    try:
        return c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)
        ).fetchone() is not None
    finally:
        c.close()


class _Probe:
    """Counts non-SELECT statements and non-read authorizer actions on a conn."""

    def __init__(self, conn: sqlite3.Connection):
        self.statements: list[str] = []
        self.write_actions: list[int] = []
        conn.set_trace_callback(self.statements.append)

        def _auth(action, a1, a2, db, src):
            if action not in _READ_ACTIONS:
                self.write_actions.append(action)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(_auth)

    @property
    def non_select(self) -> list[str]:
        return [
            s for s in self.statements
            if (s.strip().split(None, 1) or [""])[0].upper() != "SELECT"
        ]


@pytest.fixture
def tmp_dir():
    d = Path(tempfile.mkdtemp(prefix="engram_test_2652_"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _make_db(path: Path, *, table: bool, row: dict | None = None) -> None:
    conn = sqlite3.connect(str(path))
    if table:
        conn.execute(engram_core._EMBEDDING_RESTORE_STATE_SCHEMA)
        if row is not None:
            conn.execute(
                "INSERT INTO embedding_restore_state "
                "(singleton_key, not_fully_restored, null_count, cause, updated_at) "
                "VALUES (1, ?, ?, ?, ?)",
                (row["nfr"], row["null_count"], row["cause"], row["updated_at"]),
            )
    else:
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
    conn.commit()
    conn.close()


def _open(path: Path, *, query_only: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    if query_only:
        conn.execute("PRAGMA query_only=ON")
    return conn


ARMS = [pytest.param(False, id="rw"), pytest.param(True, id="query_only")]

ROW = {"nfr": 1, "null_count": 7, "cause": "per-node-failures", "updated_at": "2026-12-17T00:00:00Z"}


@pytest.mark.parametrize("query_only", ARMS)
def test_c1_table_and_row_present(tmp_dir, query_only):
    db = tmp_dir / "k.db"
    _make_db(db, table=True, row=ROW)
    conn = _open(db, query_only=query_only)
    probe = _Probe(conn)
    flag = engram_core._get_embedding_restore_flag(conn)
    assert flag == {
        "not_fully_restored": True,
        "null_count": 7,
        "cause": "per-node-failures",
        "updated_at": "2026-12-17T00:00:00Z",
    }
    assert flag["not_fully_restored"] is True
    assert probe.non_select == []
    assert probe.write_actions == []
    conn.close()


@pytest.mark.parametrize("query_only", ARMS)
def test_c2_table_present_no_row(tmp_dir, query_only):
    db = tmp_dir / "k.db"
    _make_db(db, table=True, row=None)
    conn = _open(db, query_only=query_only)
    probe = _Probe(conn)
    assert engram_core._get_embedding_restore_flag(conn) == ALL_CLEAR
    assert probe.non_select == []
    assert probe.write_actions == []
    conn.close()


@pytest.mark.parametrize("query_only", ARMS)
def test_c3_table_absent(tmp_dir, query_only):
    db = tmp_dir / "k.db"
    _make_db(db, table=False)
    assert not _table_exists(db)
    conn = _open(db, query_only=query_only)
    probe = _Probe(conn)
    assert engram_core._get_embedding_restore_flag(conn) == ALL_CLEAR
    assert probe.non_select == []
    assert probe.write_actions == []
    conn.close()
    assert not _table_exists(db), "read must not create the table"


def test_c3_absent_handled_by_helper_not_by_a_try_block():
    """The all-clear on an absent table must come from the helper's own
    handling, not from a swallowed error: no try/except in the function."""
    src = textwrap.dedent(inspect.getsource(engram_core._get_embedding_restore_flag))
    tree = ast.parse(src)
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Try)], (
        "_get_embedding_restore_flag must not wrap its SELECT in try/except"
    )


def test_c4_writers_still_create_the_table(tmp_dir):
    db = tmp_dir / "k.db"
    _make_db(db, table=False)
    conn = _open(db, query_only=False)
    assert engram_core._set_embedding_restore_flag(
        conn, null_count=3, cause="per-node-failures"
    ) is True
    assert _table_exists(db)
    flag = engram_core._get_embedding_restore_flag(conn)
    assert flag["not_fully_restored"] is True
    assert flag["null_count"] == 3
    assert flag["cause"] == "per-node-failures"
    conn.close()

    # The clear writer self-creates too.
    db2 = tmp_dir / "k2.db"
    _make_db(db2, table=False)
    conn2 = _open(db2, query_only=False)
    assert engram_core._clear_embedding_restore_flag(conn2) is True
    assert _table_exists(db2)
    assert engram_core._get_embedding_restore_flag(conn2)["not_fully_restored"] is False
    conn2.close()


def test_c6_real_db_error_is_not_swallowed(tmp_dir):
    """A table that exists but has a broken shape must still raise."""
    db = tmp_dir / "k.db"
    conn = sqlite3.connect(str(db))
    conn.execute(f"CREATE TABLE {TABLE} (singleton_key INTEGER PRIMARY KEY)")
    conn.commit()
    with pytest.raises(sqlite3.OperationalError):
        engram_core._get_embedding_restore_flag(conn)
    conn.close()


# ---------------------------------------------------------------------------
# c5 -- engram_stats / engram_diagnose on a read-only connection.
# The seam PR's lend_connection / LentConnection is NOT merged at this base
# (grep finds neither name in src or tests), so this uses a plain
# PRAGMA query_only=ON connection returned through a monkeypatched _get_db.
# ---------------------------------------------------------------------------

@pytest.fixture
def store(monkeypatch):
    stats = fresh_module(engram_stats)
    core = sys.modules["engram_core"]
    d = tempfile.mkdtemp(prefix="engram_test_2652_c5_")
    import os
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    core._configure_paths(d)
    core._ensure_data_dir()
    real = core._get_db()
    real.close()
    db_path = Path(d) / "knowledge.db"
    assert db_path.exists()
    opened: list[sqlite3.Connection] = []

    def _ro_get_db(*a, **k):
        c = sqlite3.connect(str(db_path))
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        opened.append(c)
        return c

    monkeypatch.setattr(core, "_get_db", _ro_get_db)
    yield stats, core, db_path
    shutil.rmtree(d, ignore_errors=True)


def _assert_clear(flag: dict, table: bool) -> None:
    """Absent table -> exactly the all-clear dict. Table present -> setup may
    have left a cleared row (with a real updated_at), so compare the three
    state fields only."""
    if table:
        assert flag["not_fully_restored"] is False
        assert flag["null_count"] == 0
        assert flag["cause"] is None
    else:
        assert flag == ALL_CLEAR


def _drop_table(db_path: Path):
    c = sqlite3.connect(str(db_path))
    c.execute(f"DROP TABLE IF EXISTS {TABLE}")
    c.commit()
    c.close()


@pytest.mark.parametrize("table", [True, False], ids=["table_present", "table_absent"])
def test_c5_stats_memory_section_on_read_only_conn(store, table):
    stats, core, db_path = store
    if not table:
        _drop_table(db_path)
    out = json.loads(stats._stats_impl(sections=["memory"]))
    assert "error" not in out, out
    _assert_clear(out["memory"]["embedding_restore"], table)
    assert _table_exists(db_path) is table


@pytest.mark.parametrize("table", [True, False], ids=["table_present", "table_absent"])
def test_c5_diagnose_on_read_only_conn(store, table):
    stats, core, db_path = store
    if not table:
        _drop_table(db_path)
    out = json.loads(stats._diagnose_impl())
    assert "error" not in out, out
    _assert_clear(out["memory"]["embedding_restore"], table)
    assert _table_exists(db_path) is table


# ---------------------------------------------------------------------------
# Review round 1: the absent-table probe's exact matching, and a fresh dict per call
# ---------------------------------------------------------------------------
def test_c7_absent_path_returns_a_fresh_dict_each_call(tmp_dir):
    db = tmp_dir / "k.db"
    _make_db(db, table=False)
    conn = _open(db, query_only=True)
    first = engram_core._get_embedding_restore_flag(conn)
    first["not_fully_restored"] = True  # a caller scribbling on its result
    first["cause"] = "scribble"
    assert engram_core._get_embedding_restore_flag(conn) == ALL_CLEAR
    conn.close()


def test_c8_a_case_variant_table_name_is_the_same_table(tmp_dir):
    # SQLite table names are case-insensitive: a table created as Embedding_Restore_State is THE table,
    # and the helper must read it (an exact-case probe would call it absent and report all-clear).
    db = tmp_dir / "k.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE Embedding_Restore_State (singleton_key INTEGER PRIMARY KEY, not_fully_restored INTEGER, "
        "null_count INTEGER, cause TEXT, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO Embedding_Restore_State VALUES (1, 1, 7, 'per-node-failures', '2026-12-17T00:00:00Z')"
    )
    conn.commit()
    conn.close()
    conn = _open(db, query_only=True)
    flag = engram_core._get_embedding_restore_flag(conn)
    assert flag["not_fully_restored"] is True and flag["null_count"] == 7
    conn.close()


def test_c9_a_lookalike_name_is_not_the_table(tmp_dir):
    # The probe must match the name exactly (no LIKE wildcards: '_' matches any one character).
    db = tmp_dir / "k.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE embeddingXrestoreXstate (singleton_key INTEGER, x TEXT)")
    conn.commit()
    conn.close()
    conn = _open(db, query_only=True)
    assert engram_core._get_embedding_restore_flag(conn) == ALL_CLEAR
    conn.close()
