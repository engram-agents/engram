"""#2652 unit S-1: the `tool_timing` table leaves the store and lives in its own file.

Pinned design (the design owner, issue #2652): the server's per-tool-call timing row goes to
`core.DATA_DIR / "tool_timing.db"` (user_version 1, WAL), NOT into knowledge.db. `engram_stats` is the
one reader: it opens that file read-only, never falls back to the old table, and says so in its output
when the file is absent or its user_version is not one it knows.

Contract (written BEFORE the implementation; every cell is red on dev, checked):
  C1  one timing row per tool call lands in tool_timing.db, with the engramd owner UP and with it DOWN
      (the owner is a real `EngramdOwner` in this process, the tool call runs in a separate server
      process, as in production)
  C2  `_get_timing_conn` / `_record_tool_timing` open no knowledge.db (every path handed to
      `sqlite3.connect` is recorded; none names knowledge.db, one names tool_timing.db)
  C3  a sandboxed home gets the row in ITS tool_timing.db and the real home's file is never made;
      a mid-process `_configure_paths` reroute reopens on the new path (cache keyed on the new path)
  C4  `engram_stats` timing metrics on a fixture equal what the old path reported for the same rows
      (expected value built by hand with the old SQL logic): per_tool count/mean/p50/p95/max,
      total_calls, error_calls, the read-tool-contention flagged buckets; no extra key when the file
      is present and valid
  C5  file absent -> zero calls plus an explicit absent marker, no exception, NO fallback to the old
      table (the old table is seeded with rows that must not be counted)
  C6  user_version != 1 (0, 2) -> no rows read, a named reason in the output
  C7  a write failure is swallowed (`_record_tool_timing` returns None)
  C8  the writer never creates the data directory (missing dir -> still missing, no raise)
  C9  old rows left in place: after calls, the old table's row count in knowledge.db is unchanged
  C10 the new file's DDL: the table, both indexes, user_version 1, journal_mode WAL
  C11 the reader opens the file READ-ONLY (a `mode=ro` URI; a write through that handle is refused)
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402
import engram_stats  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ENGRAM = REPO_ROOT / "src" / "engram"

DDL = """
CREATE TABLE IF NOT EXISTS tool_timing (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp   TEXT NOT NULL,
    tool_name   TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    status      TEXT NOT NULL,
    turn        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tool_timing_name_ts ON tool_timing(tool_name, timestamp);
CREATE INDEX IF NOT EXISTS idx_tool_timing_turn ON tool_timing(turn);
"""


# =========================================================================================
# helpers
# =========================================================================================

@pytest.fixture
def work():
    d = Path(tempfile.mkdtemp(prefix="s1-2652-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")


@pytest.fixture(autouse=True)
def _core_paths_restored():
    before = engram_core.DATA_DIR
    yield
    engram_core._configure_paths(before)


def _make_home(work: Path, name: str = ".engram") -> Path:
    home = work / name
    home.mkdir()
    return home


def _seeded_store(home: Path) -> Path:
    """A real-schema knowledge.db (the old `tool_timing` table is part of the one-time setup)."""
    old = os.environ.get("ENGRAM_HOME")
    os.environ["ENGRAM_HOME"] = str(home)
    try:
        db = home / "knowledge.db"
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        engram_core._run_db_one_time_setup(conn)
        conn.row_factory = None
        conn.commit()
        conn.close()
    finally:
        if old is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = old
    return db


def _count(db: Path, table: str = "tool_timing") -> int:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _make_timing_db(path: Path, rows, user_version: int = 1) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(DDL)
    conn.executemany(
        "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) VALUES (?,?,?,?,0)",
        rows)
    conn.execute(f"PRAGMA user_version = {int(user_version)}")
    conn.commit()
    conn.close()


def _child_env(home: Path, fake_home: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_PLUGIN_ROOT", "ENGRAM_RUNTIME_DIR", "PYTHONPATH", "ENGRAM_BOOTSTRAP")}
    env.update({"ENGRAM_HOME": str(home), "HOME": str(fake_home), "ENGRAM_NO_EMBEDDINGS": "1",
                "SRC_ENGRAM": str(SRC_ENGRAM)})
    return env


CHILD_HEAD = textwrap.dedent('''
    import json, os, sqlite3, sys
    sys.path.insert(0, os.environ["SRC_ENGRAM"])
    import server
    out = {}
''')
CHILD_TAIL = "\nprint('CHILD_JSON ' + json.dumps(out))\n"


def _run_child(body: str, home: Path, fake_home: Path) -> dict:
    fake_home.mkdir(exist_ok=True)
    code = CHILD_HEAD + textwrap.dedent(body) + CHILD_TAIL
    r = subprocess.run([sys.executable, "-c", code], env=_child_env(home, fake_home),
                       capture_output=True, text=True, timeout=240, cwd=str(fake_home))
    for line in r.stdout.splitlines():
        if line.startswith("CHILD_JSON "):
            return json.loads(line[len("CHILD_JSON "):])
    raise AssertionError(f"child produced no result (rc={r.returncode})\nstdout={r.stdout}\nstderr={r.stderr}")


# =========================================================================================
# C1 -- one row per tool call lands in tool_timing.db, owner up and owner down
# =========================================================================================

TOOL_CALL_BODY = '''
    server.engram_stats("{}")
    out["done"] = True
'''


def _rows(db: Path):
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute("SELECT tool_name, status FROM tool_timing").fetchall()
    finally:
        conn.close()


def test_c1_owner_down_one_row_per_tool_call_lands_in_tool_timing_db(work):
    home = _make_home(work)
    store = _seeded_store(home)
    before_old = _count(store)
    _run_child(TOOL_CALL_BODY, home, work / "fh")
    rows = _rows(home / "tool_timing.db")
    assert [r[0] for r in rows] == ["engram_stats"], rows
    assert _count(store) == before_old  # and none in the store


def _owner_available() -> bool:
    try:
        from _owner_platform import requires_linux_owner  # noqa: F401
        import engramd_owner as eo
        return eo.platform_unsupported_reason() is None
    except Exception:
        return False


@pytest.mark.skipif(not _owner_available(), reason="engramd owner unsupported on this seat")
def test_c1_owner_up_one_row_per_tool_call_lands_in_tool_timing_db(work):
    import engramd_owner as eo
    home = _make_home(work)
    store = _seeded_store(home)
    before_old = _count(store)
    o = eo.EngramdOwner(home, request_deadline=0.6)
    o.start(install_signal_handlers=False)
    try:
        _run_child(TOOL_CALL_BODY, home, work / "fh")
        rows = _rows(home / "tool_timing.db")
    finally:
        o.stop()
    # exactly the server's one row: the owner (up the whole time) adds none of its own
    assert [r[0] for r in rows] == ["engram_stats"], rows
    assert _count(store) == before_old


# =========================================================================================
# C2 -- the timing writer opens no knowledge.db
# =========================================================================================

def test_c2_timing_writer_opens_no_knowledge_db(work):
    home = _make_home(work)
    _seeded_store(home)
    out = _run_child('''
        import threading
        opened = []
        real = sqlite3.connect
        def spy(*a, **k):
            opened.append(str(a[0]) if a else str(k.get("database")))
            return real(*a, **k)
        sqlite3.connect = spy
        server.sqlite3.connect = spy
        server._record_tool_timing("engram_query", 7, "success")
        out["opened"] = opened
    ''', home, work / "fh")
    assert out["opened"], out  # non-vacuity: the writer did open something
    assert not any("knowledge.db" in p for p in out["opened"]), out["opened"]
    assert any("tool_timing.db" in p for p in out["opened"]), out["opened"]


# =========================================================================================
# C3 -- sandboxed home: the row lands in the sandbox's file, never the real one
# =========================================================================================

def test_c3_sandboxed_home_row_never_reaches_the_real_home(work):
    real_home_dir = work / "fh"
    real_data = real_home_dir / ".engram"
    real_data.mkdir(parents=True)
    sandbox = _make_home(work, "sandbox")
    _seeded_store(sandbox)
    _run_child('''
        server._record_tool_timing("engram_query", 7, "success")
    ''', sandbox, real_home_dir)
    assert _count(sandbox / "tool_timing.db") == 1
    assert not (real_data / "tool_timing.db").exists()
    assert not (real_home_dir / "tool_timing.db").exists()


def test_c3_reroute_mid_process_reopens_on_the_new_path(work):
    a, b = _make_home(work, "a"), _make_home(work, "b")
    out = _run_child(f'''
        server._record_tool_timing("t_a", 1, "success")
        server._configure_paths({str(b)!r})
        server._record_tool_timing("t_b", 2, "success")
        out["ok"] = True
    ''', a, work / "fh")
    assert out["ok"]
    assert [r[0] for r in _rows(a / "tool_timing.db")] == ["t_a"]
    assert [r[0] for r in _rows(b / "tool_timing.db")] == ["t_b"]


# =========================================================================================
# C4 / C5 / C6 / C11 -- the reader
# =========================================================================================

def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _fixture_rows():
    now = datetime.now(timezone.utc)
    h1 = (now - timedelta(days=1)).replace(minute=5, second=0, microsecond=0)
    h2 = (now - timedelta(days=2)).replace(minute=10, second=0, microsecond=0)
    h3 = (now - timedelta(days=3)).replace(minute=15, second=0, microsecond=0)
    rows = []
    # engram_query: a slow hour (mean > 5000) and fast calls
    rows += [(_iso(h1 + timedelta(seconds=i)), "engram_query", 6000 + 10 * i, "success") for i in range(5)]
    rows += [(_iso(h2 + timedelta(seconds=i)), "engram_query", 20 + i, "success") for i in range(7)]
    # engram_inspect: one call > 15000 (max threshold) inside an otherwise fast hour
    rows += [(_iso(h3 + timedelta(seconds=i)), "engram_inspect", 100, "success") for i in range(4)]
    rows += [(_iso(h3 + timedelta(minutes=2)), "engram_inspect", 16000, "success")]
    # write tool, with errors
    rows += [(_iso(h2 + timedelta(minutes=3, seconds=i)), "engram_derive", 50 * (i + 1),
              "error" if i % 2 else "success") for i in range(6)]
    # outside the 7-day window: must not count
    old = now - timedelta(days=10)
    rows += [(_iso(old), "engram_query", 99999, "error"), (_iso(old), "engram_derive", 88888, "success")]
    return rows


READ_TOOLS = ("engram_query", "engram_inspect", "engram_list", "engram_get_subgraph")


def _old_path_expected(rows):
    """The metrics the OLD path computed, rebuilt by hand: same SQL and arithmetic as the pre-S-1
    `_diagnose_impl`, run against an in-memory table holding the same rows."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    conn.executemany(
        "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) VALUES (?,?,?,?,0)", rows)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    trows = conn.execute(
        "SELECT tool_name, duration_ms FROM tool_timing WHERE timestamp >= ? ORDER BY tool_name", (cutoff,)
    ).fetchall()
    buckets: dict = {}
    for r in trows:
        buckets.setdefault(r["tool_name"], []).append(r["duration_ms"])
    per_tool = {}
    for name, ds in buckets.items():
        ds.sort()
        n = len(ds)
        per_tool[name] = {"count": n, "mean_ms": round(sum(ds) / n, 1), "p50_ms": ds[n // 2],
                          "p95_ms": ds[min(int(n * 0.95), n - 1)], "max_ms": ds[-1]}
    err = conn.execute("SELECT COUNT(*) c FROM tool_timing WHERE timestamp >= ? AND status = 'error'",
                       (cutoff,)).fetchone()["c"]
    timing = {"window_days": 7, "total_calls": len(trows), "error_calls": err, "per_tool": per_tool}
    ph = ",".join("?" * len(READ_TOOLS))
    flagged = conn.execute(
        f"""SELECT SUBSTR(timestamp,1,13) AS hour_utc, tool_name, COUNT(*) AS calls,
                   CAST(ROUND(AVG(duration_ms),0) AS INTEGER) AS mean_ms, CAST(MAX(duration_ms) AS INTEGER) AS max_ms
            FROM tool_timing WHERE timestamp >= ? AND tool_name IN ({ph})
            GROUP BY hour_utc, tool_name HAVING AVG(duration_ms) > 5000 OR MAX(duration_ms) > 15000
            ORDER BY mean_ms DESC, max_ms DESC LIMIT 10""", (cutoff, *READ_TOOLS)).fetchall()
    contention = [{"hour": r["hour_utc"], "tool": r["tool_name"], "calls": r["calls"],
                   "mean_ms": r["mean_ms"], "max_ms": r["max_ms"]} for r in flagged]
    return timing, contention


def _fresh_stats(work: Path, name: str = "stats-home"):
    home = _make_home(work, name)
    stats = fresh_module(engram_stats)
    core = sys.modules["engram_core"]
    core._configure_paths(home)
    core._ensure_data_dir()
    core._get_db().close()  # one-time setup: the OLD tool_timing table exists in knowledge.db
    return stats, core, home


def test_c4_reader_matches_the_old_path_on_the_same_rows(work):
    stats, _core, home = _fresh_stats(work)
    rows = _fixture_rows()
    _make_timing_db(home / "tool_timing.db", rows)
    exp_timing, exp_contention = _old_path_expected(rows)
    # non-vacuity: the fixture exercises every metric the cell compares
    assert exp_timing["error_calls"] >= 2 and len(exp_timing["per_tool"]) == 3
    assert {c["tool"] for c in exp_contention} == {"engram_query", "engram_inspect"}, exp_contention
    r = json.loads(stats._diagnose_impl())
    assert r["tool_timing"] == exp_timing  # equality includes "no extra key" on a valid file
    cont = r["read_tool_contention"]
    assert cont["total_flagged_buckets"] == len(exp_contention)
    assert cont["worst"] == exp_contention


def test_c5_absent_file_reports_zero_and_marker_and_never_reads_the_old_table(work):
    stats, core, home = _fresh_stats(work)
    # seed the OLD table with rows that would count (and flag contention) if the reader fell back
    conn = core._get_db()
    old_rows = _fixture_rows()
    conn.executemany(
        "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) VALUES (?,?,?,?,0)", old_rows)
    conn.commit()
    conn.close()
    assert not (home / "tool_timing.db").exists()
    r = json.loads(stats._diagnose_impl())  # no exception
    tt = r["tool_timing"]
    assert tt["total_calls"] == 0 and tt["error_calls"] == 0 and tt["per_tool"] == {}, tt
    assert tt.get("file") == "absent", tt
    assert "read_tool_contention" not in r
    assert not (home / "tool_timing.db").exists()  # the reader never creates it


@pytest.mark.parametrize("uv", [0, 2])
def test_c6_unknown_user_version_reads_no_rows_and_names_the_reason(work, uv):
    stats, _core, home = _fresh_stats(work)
    _make_timing_db(home / "tool_timing.db", _fixture_rows(), user_version=uv)
    r = json.loads(stats._diagnose_impl())
    tt = r["tool_timing"]
    assert tt["total_calls"] == 0 and tt["per_tool"] == {} and tt["error_calls"] == 0, tt
    assert tt.get("file") == "unknown_user_version", tt
    assert "user_version" in tt.get("reason", "") and str(uv) in tt["reason"], tt
    assert "read_tool_contention" not in r


@pytest.mark.parametrize("shape", ["no_table", "missing_columns"])
def test_c12_version_one_file_without_the_table_reads_zero_and_never_raises(work, shape):
    """A user_version-1 file the writer could not have produced (truncated, hand-made) must read
    as `unreadable` with zero calls, not raise out of the whole diagnose call (review round 1)."""
    stats, _core, home = _fresh_stats(work)
    path = home / "tool_timing.db"
    conn = sqlite3.connect(str(path))
    if shape == "missing_columns":
        conn.execute("CREATE TABLE tool_timing (id INTEGER PRIMARY KEY, tool_name TEXT)")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    r = json.loads(stats._diagnose_impl())  # no exception
    tt = r["tool_timing"]
    assert tt["total_calls"] == 0 and tt["error_calls"] == 0 and tt["per_tool"] == {}, tt
    assert tt.get("file") == "unreadable", tt
    assert "tool_timing" in tt.get("reason", ""), tt
    assert "read_tool_contention" not in r


def _assert_unreadable(stats, r):
    tt = r["tool_timing"]
    assert tt["total_calls"] == 0 and tt["error_calls"] == 0 and tt["per_tool"] == {}, tt
    assert tt.get("file") == "unreadable", tt
    assert "tool_timing.db" in tt.get("reason", ""), tt
    assert "read_tool_contention" not in r


def test_c13_corrupt_data_pages_after_a_good_header_read_as_unreadable_not_raise(work):
    """Colleague read (Sol) on 32bb4c60: the reads AFTER the open were outside the `try`; a file whose first
    page is intact (so the open and the user_version read succeed) but whose data pages are garbage raised
    `DatabaseError: database disk image is malformed` out of the whole diagnose call."""
    stats, _core, home = _fresh_stats(work)
    path = home / "tool_timing.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(DDL)
    conn.executemany(
        "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) VALUES (?,?,?,?,0)",
        [(_iso(datetime.now(timezone.utc)), f"tool_{i % 7}", 10 + i, "ok") for i in range(3000)])
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    page = sqlite3.connect(str(path)).execute("PRAGMA page_size").fetchone()[0]
    size = path.stat().st_size
    assert size > 3 * page, "fixture bug: the file must hold several pages"
    with open(path, "r+b") as f:  # keep page 1 (schema, user_version); overwrite every later page
        f.seek(page)
        f.write(b"\xff" * (size - page))
    r = json.loads(stats._diagnose_impl())  # no exception
    _assert_unreadable(stats, r)


@pytest.mark.parametrize("bad", ["'not-a-number'", "NULL"])
def test_c14_a_non_integer_duration_reads_as_unreadable_not_raise(work, bad):
    """Same class, hand-made shape: a version-1 table whose `duration_ms` is text or NULL made
    `durations.sort()` raise TypeError out of the diagnose call."""
    stats, _core, home = _fresh_stats(work)
    conn = sqlite3.connect(str(home / "tool_timing.db"))
    conn.execute("CREATE TABLE tool_timing (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, "
                 "tool_name TEXT NOT NULL, duration_ms, status TEXT NOT NULL, turn INTEGER NOT NULL DEFAULT 0)")
    ts = _iso(datetime.now(timezone.utc))
    conn.execute(f"INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status) VALUES ('{ts}','engram_query',12,'ok')")
    conn.execute(f"INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status) VALUES ('{ts}','engram_query',{bad},'ok')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    r = json.loads(stats._diagnose_impl())  # no exception
    _assert_unreadable(stats, r)


def test_c11_reader_opens_the_file_read_only(work, monkeypatch):
    stats, _core, home = _fresh_stats(work)
    _make_timing_db(home / "tool_timing.db", _fixture_rows())
    seen = []
    real = sqlite3.connect

    def spy(*a, **k):
        seen.append((str(a[0]) if a else "", bool(k.get("uri"))))
        return real(*a, **k)

    monkeypatch.setattr(stats.sqlite3, "connect", spy)
    stats._diagnose_impl()
    timing_opens = [s for s in seen if "tool_timing.db" in s[0]]
    assert timing_opens, seen
    assert all(uri and "mode=ro" in p for p, uri in timing_opens), timing_opens


# =========================================================================================
# C7 / C8 / C9 / C10 -- the writer
# =========================================================================================

def test_c7_write_failure_is_swallowed(work):
    home = _make_home(work)
    out = _run_child('''
        class Boom:
            def execute(self, *a, **k):
                raise sqlite3.OperationalError("disk I/O error")
            def commit(self):
                raise sqlite3.OperationalError("disk I/O error")
        def raising_get():
            raise sqlite3.OperationalError("unable to open database file")
        server._get_timing_conn = raising_get
        out["r1"] = server._record_tool_timing("x", 1, "success")
        server._get_timing_conn = lambda: Boom()
        out["r2"] = server._record_tool_timing("x", 1, "success")
    ''', home, work / "fh")
    assert out == {"r1": None, "r2": None}


def test_c8_writer_never_creates_the_data_directory(work):
    missing = work / "no-such-home"
    out = _run_child(f'''
        server._configure_paths({str(missing)!r})
        out["existed_before"] = os.path.exists({str(missing)!r})
        out["ret"] = server._record_tool_timing("x", 1, "success")
        out["exists_after"] = os.path.exists({str(missing)!r})
    ''', work / "elsewhere", work / "fh")
    assert out["existed_before"] is False, out  # fixture sanity: configure did not create it
    assert out["ret"] is None and out["exists_after"] is False, out
    assert not missing.exists()


def test_c9_old_rows_stay_in_place_and_are_not_added_to(work):
    home = _make_home(work)
    store = _seeded_store(home)
    conn = sqlite3.connect(str(store))
    conn.executemany(
        "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) VALUES (?,?,?,?,0)",
        [("2026-01-01T00:00:00", "legacy", 5, "success")] * 3)
    conn.commit()
    conn.close()
    _run_child('''
        for i in range(4):
            server._record_tool_timing("engram_query", i, "success")
    ''', home, work / "fh")
    assert _count(store) == 3  # the old table is untouched
    assert _count(home / "tool_timing.db") == 4  # and the new calls are in the new file


def test_c10_new_file_ddl_user_version_and_wal(work):
    home = _make_home(work)
    _run_child('server._record_tool_timing("engram_query", 1, "success")', home, work / "fh")
    conn = sqlite3.connect(str(home / "tool_timing.db"))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert {"tool_timing", "idx_tool_timing_name_ts", "idx_tool_timing_turn"} <= names, names
        cols = [r[1] for r in conn.execute("PRAGMA table_info(tool_timing)")]
        assert cols == ["id", "timestamp", "tool_name", "duration_ms", "status", "turn"], cols
    finally:
        conn.close()
