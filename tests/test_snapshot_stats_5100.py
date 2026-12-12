"""engram#5100 slice 5b: the stats panels as aggregates published in the snapshot files (writer side).

Contract (cells written before the implementation, each seen red where the module did not exist;
the PR's mutant table shows each cell going red against a plausible wrong implementation):

S1  The source allow-list: the index connection's authorizer admits exactly the (table, column)
    pairs the stats page reads, deny by default.
S2  Name strings: a hook or tool name outside `[a-z0-9_.-]{1,64}` counts under `other` in every view.
S3  `data`, `sessionId`, `tool_use_id` and `uuid` are DENIED at the source (refused by name),
    not merely left unselected.
S4  Canary: a marker in a tool's `data` (and in `sessionId`, `tool_use_id`, `uuid`) is absent
    from every file's bytes and from every message the build logs or derives.
S5  Panel 5 rows exist in the own view only; the shared views carry per-name error counts that
    equal the own rows grouped by name (same build).
S6  The error predicate matches the page's, and never depends on a carried column.
S7  Every window is measured from the build time passed in, and each file names its windows.
S8  No index, no events table and no L1 events are named states, never zero counts, and the
    graph views still publish.
S9  A stats failure leaves the graph views published and is logged by name at every publish.
S10 `level = 1` in every query, panel 4's subquery included.
S11 The schema versions and the reader's acceptance rule; the full view's disclosure names the
    new tables; the index is opened read-only and left as it was.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_log_indexer as indexer  # noqa: E402
import engram_snapshot_narrow as nr  # noqa: E402
import engram_snapshot_stats as sx  # noqa: E402
import engram_snapshot_views as views  # noqa: E402
import engramd_owner as eo  # noqa: E402
from test_snapshot_narrow_5100 import NOW, _rows, _schema_of  # noqa: E402
from test_snapshot_publish_5100 import _mkdir  # noqa: E402
from test_snapshot_views_5100 import (  # noqa: E402
    LOCAL_FS, _by_view, _home, _plan, _run, _shared_block)
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: E402,F401

pytestmark = pytest.mark.owner_publish_thread_real  # opts out of the conftest default: the owner cells construct an owner and drive its publish tick directly (no thread is started)

CANARY = "CNRY-stats-5b7c10-DO-NOT-LEAK"
HOOK = "engram.hook.fire"
TOOL = "engram.tool.engram_call"
SURFACE = "engram.surface.fire"

STATE_TABLES = ("stats_state", "stats_window")
SHARED_DATA = ("stats_total", "stats_surface", "stats_hooks", "stats_tools", "stats_cohort",
               "stats_error_counts")
OWN_DATA = ("stats_total", "stats_surface", "stats_hooks", "stats_tools", "stats_cohort",
            "stats_errors")
ALL_DATA = frozenset(SHARED_DATA) | frozenset(OWN_DATA)


@pytest.fixture(autouse=True)
def _local_fs(monkeypatch):
    monkeypatch.setattr(views, "_fs_type", lambda path: LOCAL_FS)


# --- helpers -------------------------------------------------------------------------------


def _index(home, create_events=True):
    d = Path(home) / "logs"
    d.mkdir(exist_ok=True)
    path = d / "index.db"
    ic = track(sqlite3.connect(path))
    if create_events:
        ic.execute(indexer._CREATE_EVENTS_TABLE)
    ic.commit()
    return path, ic


def _ts(ago):
    t = NOW - ago
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


_N = [0]


def _ev(ic, ago, event_type, *, level=1, turn=1, data=None, session="sess", tool_use_id=None,
        uuid=None, **cols):
    _N[0] += 1
    row = {"uuid": uuid or f"u{_N[0]}", "sessionId": session, "turn": turn, "ts": _ts(ago),
           "event_type": event_type, "tool_use_id": tool_use_id, "level": level,
           "data": json.dumps(data if data is not None else {})}
    row.update(cols)
    ic.execute(f"INSERT INTO events ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
               list(row.values()))


def _hook(ic, ago, name, exit_code=0, ms=10, **kw):
    _ev(ic, ago, HOOK, hook_name=name, hook_exit_code=exit_code, hook_duration_ms=ms, **kw)


def _tool(ic, ago, name, status="ok", **kw):
    _ev(ic, ago, TOOL, tool_name=name, result_status=status, **kw)


_STATS_ERROR = re.compile(r"stats_error\b")  # not `stats_error_counts`, a table the disclosure names
H = timedelta(hours=1)
D = timedelta(days=1)


def _publish(tmp_path, home, c, *, shared="narrow", own=True, name="pub", **kw):
    """Publish the shared `shared` view (and the own view when `own`); -> ({view: result}, pub)."""
    pub = _mkdir(tmp_path, name)
    blk = _shared_block(pub, view=shared)
    if not own:
        blk["own_view"] = False
    plan = _plan(home, blk)
    return _by_view(_run(plan, c, **kw)), pub


def _all_three(tmp_path, home, c, **kw):
    """The own, narrow and full files of one seat state: {'own': path, 'narrow': path, 'full': path}."""
    r1, pub1 = _publish(tmp_path, home, c, shared="narrow", own=True, name="pub-n", **kw)
    r2, pub2 = _publish(tmp_path, home, c, shared="full", own=False, name="pub-f", **kw)
    assert r1["narrow"].ok and r1["own"].ok and r2["full"].ok, (r1, r2)
    return {"own": r1["own"].path, "narrow": r1["narrow"].path, "full": r2["full"].path}


def _tables(path):
    return set(_schema_of(path)[0])


def _state(path):
    return _rows(path, "stats_state")[0]["state"]


def _owner(home, db):
    owner = eo.EngramdOwner(home)
    owner._owner_conn = conn = track(sqlite3.connect(db, check_same_thread=False))
    conn.set_authorizer(eo._owner_internal_authorizer)
    owner._publish_clock = lambda: 1000.0
    assert owner._publish_configure() is True
    return owner, conn


def _seed_mixed(ic):
    _tool(ic, 1 * H, "engram_observe", "error")
    _tool(ic, 2 * H, "engram_observe", "rejected")
    _tool(ic, 2 * H, "engram_query", "ok")
    _hook(ic, 3 * H, "pre_tool", 2)
    _hook(ic, 3 * H, "pre_tool", 0)
    _ev(ic, 3 * H, SURFACE, daemon_latency_ms=40, fallback_to_fts=1)
    ic.commit()


# --- S1 / S3: the source allow-list ----------------------------------------------------------

SPEC_ALLOW = frozenset(("events", c) for c in (
    "level", "event_type", "daemon_latency_ms", "fallback_to_fts", "ts", "hook_name",
    "hook_duration_ms", "hook_exit_code", "tool_name", "result_status", "turn"))
NEVER_READ = ("data", "sessionId", "tool_use_id", "uuid")


def _open(tmp_path):
    home = tmp_path / "idxhome"
    home.mkdir()
    path, ic = _index(home)
    _tool(ic, 1 * H, "engram_observe", "error", data={"q": "x"})
    ic.commit()
    ic.close()
    return track(sx.open_index(str(path)))


def test_s1_the_allowlist_is_exactly_the_pages_columns():
    assert sx.INDEX_ALLOWLIST == SPEC_ALLOW


def test_s1_every_listed_column_reads_and_every_other_column_of_events_is_refused_by_name(
        tmp_path):
    conn = _open(tmp_path)
    mem = track(sqlite3.connect(":memory:"))
    mem.execute(indexer._CREATE_EVENTS_TABLE)
    cols = [r[1] for r in mem.execute("PRAGMA table_info(events)")]
    assert set(NEVER_READ) <= set(cols)
    for col in cols:
        if ("events", col) in SPEC_ALLOW:
            conn.execute(f"SELECT {col} FROM events").fetchall()
        else:
            with pytest.raises(sqlite3.DatabaseError,
                               match=rf"events\.{col} is prohibited|not authorized"):
                conn.execute(f"SELECT {col} FROM events").fetchall()
    conn.close()


@pytest.mark.parametrize("col", NEVER_READ)
def test_s3_a_read_of_a_never_read_column_is_denied_not_merely_unselected(tmp_path, col):
    conn = _open(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE level = 1").fetchone()[0] == 1  # control
    for sql in (f"SELECT {col} FROM events",
                f"SELECT level FROM events WHERE {col} IS NOT NULL",
                f"SELECT level FROM events ORDER BY {col}",
                f"SELECT COUNT({col}) FROM events WHERE level = 1",
                "SELECT * FROM events"):
        with pytest.raises(sqlite3.DatabaseError, match=r"prohibited|not authorized"):
            conn.execute(sql).fetchall()
    conn.close()


def test_s3_nothing_but_the_events_pairs_passes_the_source_authorizer(tmp_path):
    conn = _open(tmp_path)
    for sql in ("SELECT name FROM sqlite_master", "SELECT 1 FROM file_state",
                "SELECT datetime('now')", "SELECT load_extension('x')",
                "ATTACH DATABASE ':memory:' AS x", "CREATE TABLE t (a)",
                "INSERT INTO events (uuid) VALUES ('x')", "PRAGMA journal_mode"):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql).fetchall()
    conn.close()


def test_s3_the_one_pragma_is_table_info_of_events_and_of_no_other_table(tmp_path):
    home = tmp_path / "pragma"
    home.mkdir()
    path, ic = _index(home)
    ic.execute(indexer._CREATE_FILE_STATE_TABLE)  # a second real table, so an allowed read would answer rows
    ic.commit()
    ic.close()
    conn = track(sx.open_index(str(path)))
    assert conn.execute("PRAGMA table_info(events)").fetchall()  # control: the one allowed pragma
    for sql in ("PRAGMA table_info(file_state)", "PRAGMA table_info(sqlite_master)",
                "PRAGMA table_xinfo(events)", "PRAGMA index_list(events)"):
        with pytest.raises(sqlite3.DatabaseError, match=r"not authorized"):
            conn.execute(sql).fetchall()
    conn.close()


def test_s11_the_index_connection_is_read_only(tmp_path):
    home = tmp_path / "ro"
    home.mkdir()
    path, ic = _index(home)
    ic.close()
    before = path.read_bytes()
    conn = track(sx.open_index(str(path)))
    with pytest.raises(sqlite3.Error):
        conn.execute("DELETE FROM events")
    conn.close()
    assert path.read_bytes() == before


def test_s11_the_index_is_opened_immutable(tmp_path, monkeypatch):
    """`open_index` asks the one read-only opener for `immutable=True`; the cell below shows what
    that buys (no sidecar beside a WAL-mode index)."""
    import viz.data.sqlite_ro as ro  # the name `open_index` imports first
    seen = []
    real = ro.connect_ro

    def spy(path, **kw):
        seen.append(kw)
        return real(path, **kw)

    monkeypatch.setattr(ro, "connect_ro", spy)
    home = tmp_path / "imm"
    home.mkdir()
    path, ic = _index(home)
    ic.close()
    sx.open_index(str(path)).close()
    assert seen and all(kw.get("immutable") is True for kw in seen), seen


def test_s11_building_the_stats_leaves_no_sidecar_beside_a_wal_mode_index(tmp_path):
    home = tmp_path / "walhome"
    home.mkdir()
    path, ic = _index(home)
    ic.execute("PRAGMA journal_mode=WAL")
    _tool(ic, 1 * H, "engram_observe", "error", data={"q": "x"})
    ic.commit()
    ic.close()
    for suffix in ("-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    before = sorted(os.listdir(path.parent))
    assert before == ["index.db"]
    conn = track(sx.open_index(str(path)))
    conn.execute("SELECT level FROM events").fetchall()
    conn.close()
    assert sorted(os.listdir(path.parent)) == before


# --- S4: the canary ----------------------------------------------------------------------------


def _plant_canary_events(ic):
    _tool(ic, 1 * H, "engram_observe", "error", data={"query": CANARY, "args": [CANARY]},
          session=CANARY + "-sess", tool_use_id=CANARY + "-tu", uuid=CANARY + "-uuid")
    _hook(ic, 2 * H, "pre_tool", 3, data={"stderr": CANARY}, session=CANARY + "-sess2",
          uuid=CANARY + "-uuid2")
    _tool(ic, 3 * H, "engram_query", "ok", data={"query": CANARY})
    ic.commit()


def test_s4_a_canary_in_data_and_the_ids_is_absent_from_every_files_bytes(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _plant_canary_events(ic)
    paths = _all_three(tmp_path, home, c)
    # the control: the events were read (panel 5 holds the error events), so absence is not emptiness
    assert _state(paths["own"]) == "ok"
    own_errs = _rows(paths["own"], "stats_errors")
    assert {r["event_type"] for r in own_errs} == {HOOK, TOOL}, own_errs
    for view, p in paths.items():
        data = Path(p).read_bytes()
        assert CANARY.encode() not in data, view
        assert b"CNRY" not in data, view
        assert _state(p) == "ok", view


def test_s4_a_canary_is_absent_from_every_message_the_build_logs_or_derives(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    path, ic = _index(home)
    _plant_canary_events(ic)
    from test_snapshot_views_5100 import _set_config
    _set_config(home, _shared_block(pub, view="full"))
    owner, conn = _owner(home, db)
    with caplog.at_level(logging.DEBUG):
        assert owner._publish_tick() == "published"
    assert CANARY not in "\n".join(r.getMessage() + repr(r.args) for r in caplog.records)
    conn.close()


def test_s4_a_stats_error_message_is_built_from_the_class_name_never_from_the_text(
        tmp_path, caplog, monkeypatch):
    """SQLite error texts can echo a value; the build must derive its message from the class name."""
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    path, ic = _index(home)
    _plant_canary_events(ic)

    def boom(conn, now):
        raise sqlite3.OperationalError(f"datatype mismatch near {CANARY}")

    monkeypatch.setattr(sx, "_read_panels", boom)
    from test_snapshot_views_5100 import _set_config
    _set_config(home, _shared_block(pub, view="full"))
    owner, conn = _owner(home, db)
    with caplog.at_level(logging.DEBUG):
        assert owner._publish_tick() == "published"
    logged = "\n".join(r.getMessage() + repr(r.args) for r in caplog.records)
    assert _STATS_ERROR.search(logged) and "OperationalError" in logged
    assert CANARY not in logged
    for f in (Path(pub) / "latest.db", Path(home) / "snapshots" / "own.db"):
        assert CANARY.encode() not in f.read_bytes()
        assert _state(str(f)) == "error"
    res = sx.collect(str(path), NOW)
    assert res.state == "error" and CANARY not in repr(res)
    conn.close()


# --- S2: names --------------------------------------------------------------------------------

BAD_NAMES = ("bad\nname", "‮hook", "a" * 65)


def _seed_names(ic):
    for i, n in enumerate(BAD_NAMES):
        _hook(ic, 2 * H, n, 1, ms=10 * (i + 1))
        _tool(ic, 2 * H, n, "error")
    _hook(ic, 2 * H, "good-hook.1", 0)
    _tool(ic, 2 * H, "good_tool", "ok")
    ic.commit()


def test_s2_a_name_outside_the_bound_counts_under_other_in_every_view(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _seed_names(ic)
    paths = _all_three(tmp_path, home, c)
    for view, p in paths.items():
        hooks = {r["hook_name"]: r for r in _rows(p, "stats_hooks")}
        assert set(hooks) == {"good-hook.1", "other"}, (view, hooks)
        assert hooks["other"]["fires"] == 3 and hooks["other"]["error_count"] == 3
        assert hooks["other"]["avg_duration_ms"] == 20.0  # (10 + 20 + 30) / 3, merged by weight
        tools = {(r["tool_name"], r["result_status"]): r["n"] for r in _rows(p, "stats_tools")}
        assert tools == {("good_tool", "ok"): 1, ("other", "error"): 3}, (view, tools)
        raw = Path(p).read_bytes()
        assert b"bad\nname" not in raw and "‮".encode() not in raw, view
        assert b"a" * 65 not in raw, view
    for view in ("narrow", "full"):
        counts = {(r["kind"], r["name"]): r["count"]
                  for r in _rows(paths[view], "stats_error_counts")}
        assert counts == {("hook", "other"): 3, ("tool", "other"): 3}, (view, counts)
    own = _rows(paths["own"], "stats_errors")
    assert len(own) == 6
    for r in own:
        assert r["hook_name"] in (None, "other") and r["tool_name"] in (None, "other"), r


def test_s2_the_bound_itself():
    assert sx.bound_name("a.b-c_9") == "a.b-c_9"
    assert sx.bound_name("a" * 64) == "a" * 64
    for bad in ("a" * 65, "", "Upper", "x y", "x\n", "\n", "a​b", "‮", "é", 5, b"ab"):
        assert sx.bound_name(bad) == "other", repr(bad)
    assert sx.bound_name(None) is None


# --- S5: panel 5 differs by view ---------------------------------------------------------------


def _seed_errors(ic):
    _tool(ic, 1 * H, "engram_observe", "error")
    _tool(ic, 2 * H, "engram_observe", "blocked_stale")
    _tool(ic, 3 * H, "engram_query", "rejected")
    _hook(ic, 4 * H, "pre_tool", 2)
    _hook(ic, 5 * H, "pre_tool", 5)
    _hook(ic, 6 * H, "stop", 1)
    ic.commit()


def test_s5_panel_5_rows_are_in_the_own_view_only_and_the_shared_counts_match_them(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _seed_errors(ic)
    paths = _all_three(tmp_path, home, c)
    assert "stats_errors" in _tables(paths["own"])
    assert "stats_error_counts" not in _tables(paths["own"])
    with contextlib.closing(sqlite3.connect(f"file:{paths['own']}?mode=ro", uri=True)) as ro:
        cols = [r[1] for r in ro.execute("PRAGMA table_info(stats_errors)")]
    assert cols == ["ts", "event_type", "hook_name", "tool_name", "result_status",
                    "hook_exit_code"]
    own = _rows(paths["own"], "stats_errors")
    assert len(own) == 6
    assert [r["ts"] for r in own] == sorted((r["ts"] for r in own), reverse=True)
    by_name: dict = {}
    for r in own:
        kind = "hook" if r["event_type"] == HOOK else "tool"
        name = r["hook_name"] if kind == "hook" else r["tool_name"]
        by_name[(kind, name)] = by_name.get((kind, name), 0) + 1
        assert (r["hook_name"] is None) != (r["tool_name"] is None)
    codes = sorted(r["hook_exit_code"] for r in own if r["event_type"] == HOOK)
    assert codes == [1, 2, 5]
    for view in ("narrow", "full"):
        t = _tables(paths[view])
        assert "stats_errors" not in t, view
        counts = {(r["kind"], r["name"]): r["count"]
                  for r in _rows(paths[view], "stats_error_counts")}
        assert counts == by_name, (view, counts, by_name)
        for table in t:
            with contextlib.closing(sqlite3.connect(f"file:{paths[view]}?mode=ro", uri=True)) as ro:
                assert "hook_exit_code" not in [
                    r[1] for r in ro.execute(f"PRAGMA table_info({table})")]


def test_s5_the_own_rows_are_capped_at_25_and_the_counts_are_not(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    for i in range(30):
        _tool(ic, timedelta(minutes=i + 1), "engram_observe", "error")
    ic.commit()
    paths = _all_three(tmp_path, home, c)
    assert len(_rows(paths["own"], "stats_errors")) == 25
    assert _rows(paths["narrow"], "stats_error_counts") == [
        {"kind": "tool", "name": "engram_observe", "count": 30}]


# --- S6: the error predicate -------------------------------------------------------------------


def test_s6_the_error_predicate_matches_each_kind_and_skips_the_non_matching(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    for status in ("error", "blocked_tainted", "blocked_stale", "rejected"):
        _tool(ic, 1 * H, "t-" + status.replace("_", "-"), status)
    _tool(ic, 1 * H, "t-ok", "ok")
    _tool(ic, 1 * H, "t-null", None)
    _hook(ic, 1 * H, "h-err", 1)
    _hook(ic, 1 * H, "h-zero", 0)
    _hook(ic, 1 * H, "h-null", None)
    # the same statuses on another event type are not tool errors
    _ev(ic, 1 * H, SURFACE, tool_name="s-skip", result_status="error")
    ic.commit()
    paths = _all_three(tmp_path, home, c)
    want = {("tool", "t-error"): 1, ("tool", "t-blocked-tainted"): 1,
            ("tool", "t-blocked-stale"): 1, ("tool", "t-rejected"): 1, ("hook", "h-err"): 1}
    for view in ("narrow", "full"):
        counts = {(r["kind"], r["name"]): r["count"]
                  for r in _rows(paths[view], "stats_error_counts")}
        assert counts == want, (view, counts)  # no carried exit code, and h-err is still an error
    assert len(_rows(paths["own"], "stats_errors")) == 5
    for view in paths:
        hooks = {r["hook_name"]: r["error_count"] for r in _rows(paths[view], "stats_hooks")}
        assert hooks == {"h-err": 1, "h-zero": 0, "h-null": 0}, (view, hooks)


def test_s6_the_predicate_is_named_in_one_place():
    assert sx.TOOL_ERROR_EVENT == TOOL and sx.HOOK_ERROR_EVENT == HOOK
    assert sx.TOOL_ERROR_STATUSES == ("error", "blocked_tainted", "blocked_stale", "rejected")


# --- S7: windows from the build time -----------------------------------------------------------


def test_s7_every_window_is_measured_from_the_build_time(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    inside7, outside7 = 6 * D + 23 * H, 7 * D + 1 * H
    _ev(ic, inside7, SURFACE, daemon_latency_ms=10)
    _ev(ic, outside7, SURFACE, daemon_latency_ms=99)
    _hook(ic, inside7, "h-in", 0)
    _hook(ic, outside7, "h-out", 0)
    _tool(ic, inside7, "t-in", "ok")
    _tool(ic, outside7, "t-out", "ok")
    _tool(ic, 23 * H, "e-in", "error")
    _tool(ic, 25 * H, "e-out", "error")
    _hook(ic, 23 * H, "he-in", 7)
    _hook(ic, 25 * H, "he-out", 7)
    ic.commit()
    paths = _all_three(tmp_path, home, c)
    for view, p in paths.items():
        surf = _rows(p, "stats_surface")[0]
        assert surf["fires"] == 1 and surf["latency_max_ms"] == 10, (view, surf)
        assert {r["hook_name"] for r in _rows(p, "stats_hooks")} == {"h-in", "he-in", "he-out"}
        assert {r["tool_name"] for r in _rows(p, "stats_tools")} == {
            "t-in", "e-in", "e-out"}, view
        win = {r["name"]: r for r in _rows(p, "stats_window")}
        assert win["build"]["window_start"] == "2026-12-09T12:00:00.000Z"
        assert win["last_7_days"]["window_start"] == "2026-12-02T12:00:00.000Z"
        assert win["last_7_days"]["window_end"] == "2026-12-09T12:00:00.000Z"
        assert win["last_24_hours"]["window_start"] == "2026-12-08T12:00:00.000Z"
        assert win["last_24_hours"]["window_end"] == "2026-12-09T12:00:00.000Z"
        assert "last_10_turns" in win
    for view in ("narrow", "full"):
        counts = {(r["kind"], r["name"]) for r in _rows(paths[view], "stats_error_counts")}
        assert counts == {("tool", "e-in"), ("hook", "he-in")}, (view, counts)
    assert {r["tool_name"] or r["hook_name"] for r in _rows(paths["own"], "stats_errors")} == {
        "e-in", "he-in"}


# --- S8: the named states ----------------------------------------------------------------------


def _no_index(home):
    pass


def _no_events_table(home):
    d = Path(home) / "logs"
    d.mkdir()
    ic = track(sqlite3.connect(d / "index.db"))
    ic.execute("CREATE TABLE file_state (path TEXT, size INTEGER)")
    ic.commit()
    ic.close()


def _no_events(home):
    path, ic = _index(home)
    _tool(ic, 1 * H, "engram_observe", "error", level=2, turn=900)  # an L2 event is not an L1 event
    ic.commit()
    ic.close()


@pytest.mark.parametrize("state,setup", [("no_index", _no_index),
                                         ("no_events_table", _no_events_table),
                                         ("no_events", _no_events)])
def test_s8_a_missing_or_empty_index_is_a_named_state_never_zero_counts(tmp_path, state, setup):
    home, db, c = _home(tmp_path)
    setup(home)
    paths = _all_three(tmp_path, home, c)
    for view, p in paths.items():
        assert _state(p) == state, view
        assert _tables(p) & ALL_DATA == set(), (view, _tables(p))
        assert STATE_TABLES[1] in _tables(p)
        assert _rows(p, "stats_window")  # the file still names its windows
        assert len(_rows(p, "nodes")) > 0  # the graph views are unaffected
    assert not (Path(home) / "logs" / "index.db").exists() or state != "no_index"


def test_s8_a_seat_with_events_publishes_ok_and_the_data_tables(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _seed_mixed(ic)
    paths = _all_three(tmp_path, home, c)
    assert _state(paths["narrow"]) == _state(paths["full"]) == _state(paths["own"]) == "ok"
    assert set(SHARED_DATA) <= _tables(paths["narrow"]) & _tables(paths["full"])
    assert set(OWN_DATA) <= _tables(paths["own"])
    assert _rows(paths["own"], "stats_total") == [{"events": 6}]


# --- S9: a stats failure never stops the graph views ----------------------------------------------


def _garbage_index(home):
    d = Path(home) / "logs"
    d.mkdir()
    (d / "index.db").write_bytes(b"this is not a database " * 200)


def test_s9_a_stats_read_error_leaves_the_graph_views_published(tmp_path):
    home, db, c = _home(tmp_path)
    _garbage_index(home)
    paths = _all_three(tmp_path, home, c)
    for view, p in paths.items():
        assert _state(p) == "error", view
        assert _tables(p) & ALL_DATA == set()
        assert len(_rows(p, "nodes")) > 0


def test_s9_the_error_is_logged_by_name_at_every_publish(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    _garbage_index(home)
    from test_snapshot_views_5100 import _set_config
    _set_config(home, _shared_block(pub, view="full"))
    owner, conn = _owner(home, db)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        for _ in range(3):
            assert owner._publish_build(owner._publish_cfg)[2] is True  # the views published
    lines = [r.getMessage() for r in caplog.records if _STATS_ERROR.search(r.getMessage())]
    assert len(lines) == 3, lines
    assert all("DatabaseError" in m for m in lines), lines
    assert (Path(pub) / "latest.db").exists() and (Path(home) / "snapshots" / "own.db").exists()
    conn.close()


def test_s9_a_good_publish_logs_no_stats_error(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    path, ic = _index(home)
    _seed_mixed(ic)
    from test_snapshot_views_5100 import _set_config
    _set_config(home, _shared_block(pub, view="full"))
    owner, conn = _owner(home, db)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert owner._publish_tick() == "published"
    assert not [r for r in caplog.records if _STATS_ERROR.search(r.getMessage())]
    conn.close()


# --- S10: level = 1 everywhere ------------------------------------------------------------------


def test_s10_an_l2_event_with_a_higher_turn_does_not_move_the_last_10_turns_window(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    for turn in range(1, 13):
        _ev(ic, 1 * H, SURFACE, turn=turn, daemon_latency_ms=5)
    _tool(ic, 1 * H, "t-l1", "ok", turn=12)
    _hook(ic, 1 * H, "h-l1", 0, turn=12)
    # L2 events: a higher turn, a hook, a tool, an error
    _hook(ic, 1 * H, "h-l2", 9, level=2, turn=500)
    _tool(ic, 1 * H, "t-l2", "error", level=2, turn=500)
    _ev(ic, 1 * H, SURFACE, level=2, turn=500, daemon_latency_ms=7777)
    ic.commit()
    paths = _all_three(tmp_path, home, c)
    for view, p in paths.items():
        cohort = _rows(p, "stats_cohort")
        assert [r["turn"] for r in cohort] == list(range(12, 2, -1)), (view, cohort)
        assert sum(r["events"] for r in cohort) == 12  # ten turns of one L1 event, turn 12 holds three
        assert cohort[0] == {"turn": 12, "events": 3, "surface_fires": 1, "tool_calls": 1,
                             "hook_fires": 1}
        win = {r["name"]: r for r in _rows(p, "stats_window")}
        assert (win["last_10_turns"]["first_turn"], win["last_10_turns"]["last_turn"]) == (3, 12)
        assert _rows(p, "stats_total") == [{"events": 14}]
        assert _rows(p, "stats_surface")[0]["latency_max_ms"] == 5
        assert {r["hook_name"] for r in _rows(p, "stats_hooks")} == {"h-l1"}
    assert _rows(paths["own"], "stats_errors") == []
    assert _rows(paths["narrow"], "stats_error_counts") == []


def test_s10_every_query_on_events_carries_level_1_and_the_subquery_too():
    sqls = {k: v for k, v in vars(sx).items() if k.startswith("_SQL") and isinstance(v, str)}
    assert sqls
    for name, sql in sqls.items():
        if "FROM events" in sql:
            assert sql.count("level = 1") >= sql.count("FROM events"), name
    assert sx._SQL_COHORT.count("FROM events") == 2 and sx._SQL_COHORT.count("level = 1") == 2


# --- S11: versions, disclosure, acceptance -------------------------------------------------------


def test_s11_the_schema_versions_are_bumped_and_the_reader_rule_is_written_down(tmp_path):
    home, db, c = _home(tmp_path)
    paths = _all_three(tmp_path, home, c)
    assert nr.SCHEMA_VERSION == 3 and views.OWN_SCHEMA_VERSION == 2 == views.FULL_SCHEMA_VERSION
    for view, p in paths.items():
        meta = _rows(p, "snapshot_meta")[0]
        assert meta["schema_version"] == {"narrow": 3, "own": 2, "full": 2}[view], view
    doc = sx.__doc__
    for phrase in ("A reader must accept", "narrow schema_version 2", "narrow schema_version 3",
                   "stats_state", "not available from this snapshot", "no_index", "no_events_table",
                   "no_events"):
        assert phrase in doc, phrase
    assert set(sx.STATES) == {"ok", "no_index", "no_events_table", "no_events", "error"}


def test_s11_the_full_disclosure_line_names_every_new_table():
    line = views.first_publish_message("full", "/p/latest.db", "/h")
    carries = line.partition("It does not carry")[0]
    for table in STATE_TABLES + SHARED_DATA:
        assert table in views.FULL_AGGREGATE_TABLES, table
        assert table in carries, table
    assert "stats_errors" not in views.FULL_AGGREGATE_TABLES  # the shared view carries no panel 5 rows


def test_s11_the_index_is_left_exactly_as_it_was_and_no_sidecar_appears(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _seed_mixed(ic)
    ic.close()
    before = path.read_bytes()
    _all_three(tmp_path, home, c)
    assert path.read_bytes() == before
    assert sorted(os.listdir(path.parent)) == ["index.db"]


def test_s11_the_stats_read_is_a_second_connection_after_the_graph_read(tmp_path):
    """The graph views still come from the owner's one connection: nothing of the index is
    attached to it."""
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _seed_mixed(ic)
    _all_three(tmp_path, home, c)
    assert [r[1] for r in c.execute("PRAGMA database_list")] == ["main"]


# --- round 2: the status bound, the deadline, NULL names, and a canary in the carried columns ----

BAD_STATUSES = ("bad\nstatus", "‮ok", "a" * 65)


def test_s2_a_result_status_outside_the_bound_counts_under_other_in_every_view(tmp_path):
    """`result_status` is the one carried column whose value comes from a tool's output."""
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    for status in BAD_STATUSES:
        _tool(ic, 2 * H, "good_tool", status)
    _tool(ic, 2 * H, "good_tool", "ok")
    _tool(ic, 2 * H, "err_tool", "error")  # the control: an error status is kept, and in panel 5
    ic.commit()
    paths = _all_three(tmp_path, home, c)
    for view, p in paths.items():
        tools = {(r["tool_name"], r["result_status"]): r["n"] for r in _rows(p, "stats_tools")}
        assert tools == {("good_tool", "other"): 3, ("good_tool", "ok"): 1,
                         ("err_tool", "error"): 1}, (view, tools)
        raw = Path(p).read_bytes()
        assert b"bad\nstatus" not in raw and "‮".encode() not in raw, view
        assert b"a" * 65 not in raw, view
    # panel 5 admits only the four error statuses at the source, so an unbounded status never
    # reaches an own row: every row's status is one of them
    own = _rows(paths["own"], "stats_errors")
    assert [r["result_status"] for r in own] == ["error"], own


def test_s2_a_null_name_in_an_error_count_is_other_and_the_error_is_never_dropped(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _tool(ic, 1 * H, None, "error")
    _hook(ic, 1 * H, None, 3)
    _tool(ic, 1 * H, "named_tool", "error")
    ic.commit()
    paths = _all_three(tmp_path, home, c)
    for view in ("narrow", "full"):
        counts = {(r["kind"], r["name"]): r["count"]
                  for r in _rows(paths[view], "stats_error_counts")}
        assert counts == {("tool", "other"): 1, ("hook", "other"): 1,
                          ("tool", "named_tool"): 1}, (view, counts)
    # the own rows keep the NULL (one row per event); only the counts say `other`
    own = _rows(paths["own"], "stats_errors")
    assert len(own) == 3
    assert sorted(((r["hook_name"], r["tool_name"]) for r in own), key=repr) == [
        (None, "named_tool"), (None, None), (None, None)]


def _big_index(home, rows=2000):
    path, ic = _index(home)
    for i in range(rows):
        _tool(ic, timedelta(minutes=i % 600 + 1), f"t{i % 7}", "ok")
    ic.commit()
    return path, ic


def test_s9_a_read_past_its_deadline_is_a_named_error_and_a_deadline_ahead_reads(tmp_path):
    import time
    home, db, c = _home(tmp_path)
    path, ic = _big_index(home)
    ok = sx.collect(str(path), NOW, deadline=time.monotonic() + 60)  # the control
    assert ok.state == "ok" and ok.total == 2000
    late = sx.collect(str(path), NOW, deadline=time.monotonic() - 1)
    assert late.state == "error" and late.error == "OperationalError"
    assert late.total == 0 and late.hooks == () and late.tools == ()


def test_s9_a_stats_read_past_its_budget_leaves_the_graph_views_published(tmp_path, monkeypatch):
    import time
    home, db, c = _home(tmp_path)
    path, ic = _big_index(home)
    monkeypatch.setattr(views, "_stats_deadline", lambda deadline: time.monotonic() - 1)
    started = time.monotonic()
    pub = _mkdir(tmp_path)
    plan = _plan(home, _shared_block(pub, view="full"))
    results = _by_view(_run(plan, c, deadline=time.monotonic() + 60))
    assert time.monotonic() - started < 30  # within the overall deadline
    assert results["full"].ok and results["own"].ok, results
    for r in results.values():
        assert r.stats_error == "OperationalError"
        assert _state(r.path) == "error"
        assert len(_rows(r.path, "nodes")) > 0


def test_s9_the_stats_read_gets_a_third_of_what_is_left_of_the_deadline(monkeypatch):
    monkeypatch.setattr(views.time, "monotonic", lambda: 100.0)
    assert views._stats_deadline(None) is None
    assert views._stats_deadline(130.0) == pytest.approx(110.0)
    assert views._stats_deadline(90.0) == pytest.approx(100.0)  # already past: no time, never negative


def test_s9_publish_plan_hands_the_stats_read_that_third_not_the_whole_deadline(tmp_path,
                                                                               monkeypatch):
    import time
    home, db, c = _home(tmp_path)
    seen = {}
    real = sx.collect

    def spy(index_path, now, *, deadline=None):
        seen["deadline"] = deadline
        return real(index_path, now, deadline=deadline)

    monkeypatch.setattr(sx, "collect", spy)
    start = time.monotonic()
    overall = start + 60
    _plan(home, None)
    _run(views.plan_from_home(Path(home)), c, deadline=overall)
    assert start < seen["deadline"] <= start + 25, (seen["deadline"] - start)  # ~20 s, not 60 s


CARRIED_CANARY_NAME = "CNRY-Carried-5b7c10"  # uppercase: outside `[a-z0-9_.-]`, so it must bound to `other`


def _plant_carried_canary(ic):
    """The canary in the three columns a view carries (hook_name, tool_name, result_status)."""
    _hook(ic, 1 * H, CARRIED_CANARY_NAME, 3)
    _hook(ic, 2 * H, CARRIED_CANARY_NAME, 0)
    _tool(ic, 1 * H, CARRIED_CANARY_NAME, "error")
    _tool(ic, 2 * H, "good_tool", CARRIED_CANARY_NAME)
    _tool(ic, 3 * H, CARRIED_CANARY_NAME, CARRIED_CANARY_NAME)
    ic.commit()


def test_s4_a_canary_in_the_carried_columns_is_absent_from_every_files_bytes(tmp_path):
    home, db, c = _home(tmp_path)
    path, ic = _index(home)
    _plant_carried_canary(ic)
    paths = _all_three(tmp_path, home, c)
    # the control: the events were read, and the carried columns hold `other` where the canary was
    assert {r["hook_name"] for r in _rows(paths["own"], "stats_hooks")} == {"other"}
    assert ("other", "other") in {(r["tool_name"], r["result_status"])
                                  for r in _rows(paths["own"], "stats_tools")}
    assert len(_rows(paths["own"], "stats_errors")) == 2
    for view, p in paths.items():
        data = Path(p).read_bytes()
        assert CARRIED_CANARY_NAME.encode() not in data, view
        assert b"CNRY" not in data and b"Carried" not in data, view


def test_s4_a_canary_in_the_carried_columns_is_absent_from_every_logged_message(tmp_path, caplog):
    home, db, c = _home(tmp_path)
    pub = _mkdir(tmp_path)
    path, ic = _index(home)
    _plant_carried_canary(ic)
    from test_snapshot_views_5100 import _set_config
    _set_config(home, _shared_block(pub, view="full"))
    owner, conn = _owner(home, db)
    with caplog.at_level(logging.DEBUG):
        assert owner._publish_tick() == "published"
    assert caplog.records  # the control: the publish logged
    logged = "\n".join(r.getMessage() + repr(r.args) for r in caplog.records)
    assert "CNRY" not in logged and "Carried" not in logged
    for f in (Path(pub) / "latest.db", Path(home) / "snapshots" / "own.db"):
        assert b"CNRY" not in f.read_bytes()
    conn.close()
