"""Regression tests for viz.data.stats stats-tab plumbing (engram-alpha#2555
PR A retarget -- was viz_server, now split across viz.agents/viz.data.stats/
viz.data.config; rewritten for engram#5100 slice 4).

The stats page no longer opens a seat's `logs/index.db`: the owner computes the panels at publish
(slice 5b) and writes them into the snapshot, and this reader says "not available from this
snapshot" until the file carries them. The log-index reader's cells (empty states, populated
panels, auto-run, concurrent reader) are gone with the reader; the indexer's own checkpoint
helper keeps its cells at the end of this file. Tier sizes still come from config.json, for the
own seat only.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from engram_log_indexer import _checkpoint_wal
from viz import agents as viz_agents
from viz.data import config as viz_config_data
from viz.data import stats as viz_stats_data
import viz_snapshot_fixtures as fx


class TestResolveAgentConfig(unittest.TestCase):
    """Verify viz_server reads tier sizes from agent's config.json, not
    hardcoded defaults. Regression coverage for the bug flagged
    2026-05-17: viz showed many nodes as tier 3 because TIER2_MAX=1000 was
    hardcoded in JS while production config had tier2_max_nodes=4000."""

    def setUp(self):
        self._saved_agents = viz_agents.AGENTS
        self.tmpdir = tempfile.mkdtemp(prefix="engram_viz_cfg_test_")
        self.engram_home = Path(self.tmpdir) / "agent_dir"
        self.engram_home.mkdir()
        # Tier sizes come from the config.json of the seat viz runs as (ENGRAM_HOME); no other
        # seat's config.json is opened (engram#5100 slice 4).
        self._saved_env_home = os.environ.get("ENGRAM_HOME")
        os.environ["ENGRAM_HOME"] = str(self.engram_home)
        viz_agents.AGENTS = {
            "test": viz_agents._entry("test", label="Test", own=True),
            "peer": viz_agents._entry("peer", label="Peer", snapshot="/x/peer/latest.db"),
        }

    def tearDown(self):
        viz_agents.AGENTS = self._saved_agents
        if self._saved_env_home is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = self._saved_env_home
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_reads_tier_sizes_from_config_json(self):
        # Drop a config.json with production-shaped tier sizes.
        # tier1_max_nodes is retired (#1220) and no longer returned.
        config_path = self.engram_home / "config.json"
        config_path.write_text('{"memory": {"tier2_max_nodes": 4000, "decay_base": 1.014}}')
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertNotIn("tier1_max_nodes", cfg)
        self.assertEqual(cfg["tier2_max_nodes"], 4000)
        self.assertEqual(cfg["decay_base"], 1.014)

    def test_returns_defaults_when_config_missing(self):
        # No config.json file in the engram_home dir
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertNotIn("tier1_max_nodes", cfg)
        self.assertEqual(cfg["tier2_max_nodes"], 10000)  # default
        self.assertEqual(cfg["decay_base"], 1.014)

    def test_returns_defaults_when_config_malformed(self):
        (self.engram_home / "config.json").write_text("not valid json {{")
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertNotIn("tier1_max_nodes", cfg)
        self.assertEqual(cfg["tier2_max_nodes"], 10000)  # default

    def test_returns_defaults_when_memory_section_absent(self):
        (self.engram_home / "config.json").write_text('{"trust_pool": []}')
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertEqual(cfg["tier2_max_nodes"], 10000)

    def test_returns_defaults_for_unknown_agent(self):
        cfg = viz_config_data._resolve_agent_config("nonexistent")
        self.assertEqual(cfg["tier2_max_nodes"], 10000)

    def test_partial_config_falls_back_per_field(self):
        # Only tier2_max_nodes set; decay_base should default
        (self.engram_home / "config.json").write_text('{"memory": {"tier2_max_nodes": 4000}}')
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertNotIn("tier1_max_nodes", cfg)
        self.assertEqual(cfg["tier2_max_nodes"], 4000)  # from config
        self.assertEqual(cfg["decay_base"], 1.014)  # default

    def test_another_seat_gets_defaults_and_never_its_config(self):
        """A seat read from a snapshot has no config.json viz may open: defaults, and the page
        says they are defaults."""
        (self.engram_home / "config.json").write_text('{"memory": {"tier2_max_nodes": 4000}}')
        cfg = viz_config_data._resolve_agent_config("peer")
        self.assertEqual(cfg["tier2_max_nodes"], 10000)
        self.assertEqual(cfg["decay_base"], 1.014)
        self.assertIn("default", cfg["source"])
        self.assertEqual(viz_config_data._resolve_agent_config("test")["source"], "config")


class TestGetStatsDataFromSnapshot(unittest.TestCase):
    """The stats page reads only the snapshot (the owner computes the panels, slice 5b). A file
    without the stats tables says so in words, in every view, and the reader opens no index.db."""

    def setUp(self):
        self.tmpdir = os.path.realpath(tempfile.mkdtemp(prefix="engram_stats_snap_"))
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)

    def _stats(self, snap):
        with snap:
            return viz_stats_data.get_stats_data(snap)

    def test_own_view_from_the_real_writer_with_no_index_says_no_index(self):
        # the fixture publishes through the real writer; its seats have no logs/index.db
        result = self._stats(fx.open_own_snapshot(Path(self.tmpdir)))
        self.assertTrue(result.get("empty"))
        self.assertTrue(result["reason"].startswith("no_index"), result["reason"])

    def test_shared_views_say_the_same(self):
        from viz.data import snapshot_reader as sr
        for k, view in enumerate(("narrow", "full")):
            tmp = Path(self.tmpdir) / f"v{k}"
            tmp.mkdir()
            root = fx.make_root(tmp)
            seat = fx.seed_seat(tmp, root, "zed", view=view)
            self.addCleanup(seat.conn.close)
            result = self._stats(sr.open_shared(root, "zed"))
            self.assertTrue(result.get("empty"), view)
            self.assertTrue(result["reason"].startswith("no_index"), (view, result["reason"]))

    def _own_copy_with(self, *statements):
        """A copy of a real own-view file with `statements` run on it, opened as a bare reader."""
        import sqlite3
        snap = fx.open_own_snapshot(Path(self.tmpdir))
        snap.close()
        copy = Path(self.tmpdir) / "copy.db"
        shutil.copy(snap.path, copy)
        c = sqlite3.connect(copy)
        for st in statements:
            c.execute(st)
        c.commit()
        c.close()

        class _Snap:
            view = "own"
            conn = sqlite3.connect(copy)

        self.addCleanup(_Snap.conn.close)
        return _Snap

    def test_an_older_file_without_the_stats_tables_is_not_available(self):
        # narrow 2 and own/full 1 files, which the reader still accepts, have no stats tables
        result = viz_stats_data.get_stats_data(self._own_copy_with("DROP TABLE stats_state"))
        self.assertTrue(result.get("empty"))
        self.assertIn("not available from this snapshot", result["reason"])

    def test_a_named_stats_state_is_said_in_words(self):
        result = viz_stats_data.get_stats_data(
            self._own_copy_with("UPDATE stats_state SET state = 'error'"))
        self.assertTrue(result.get("empty"))
        self.assertTrue(result["reason"].startswith("error"), result["reason"])

    def test_no_logs_index_is_read(self):
        """The old log-index reader and its AGENTS lookup are gone."""
        self.assertFalse(hasattr(viz_stats_data, "_resolve_logs_index"))


class TestCheckpointBusyIsReported(unittest.TestCase):
    """The busy branch of _checkpoint_wal, exercised directly.

    WHAT THIS COVERS AND WHAT IT DOES NOT, stated because the distinction
    is the whole reason the helper was extracted:

    * COVERED: given a busy pragma result, the helper reports it on stderr
      rather than discarding it, and returns the row.
    * NOT COVERED: that a busy result actually OCCURS under production
      contention. That is not reachable on demand -- it needs a concurrent
      reader holding a snapshot at exactly the right instant -- and the
      sibling test above deliberately asserts the OPPOSITE (that the WAL
      drains to zero with a concurrent reader attached), which is the
      normal case. The busy case was measured by hand instead, on a
      MINIMAL SYNTHETIC RIG rather than on index.db: with a reader
      mid-transaction on the same file, `PRAGMA wal_checkpoint(TRUNCATE)`
      returns busy WITHOUT raising and leaves -wal non-empty. Two
      independently-built rigs agreed on that and disagreed on the
      figures -- (1, 3, 3)/12,392 bytes and (1, 5, 5)/20,632 bytes -- so
      the (1, 3, 3) below is a plausible sample value for the stub, NOT a
      constant any real checkpoint is expected to return.

    So this is a positive control for the handler, not for the trigger. It
    exists because the alternative was shipping a warning line that had
    never once been seen to fire.
    """

    class _StubConn:
        def __init__(self, row):
            self._row = row
            self.sql = None

        def execute(self, sql):
            self.sql = sql
            return self

        def fetchone(self):
            return self._row

    def _run(self, row):
        conn = self._StubConn(row)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            returned = _checkpoint_wal(conn, "/tmp/index.db")
        return conn, err.getvalue(), returned

    def test_busy_result_is_reported_on_stderr(self):
        conn, err, returned = self._run((1, 3, 3))
        self.assertEqual(conn.sql, "PRAGMA wal_checkpoint(TRUNCATE)")
        self.assertEqual(returned, (1, 3, 3))
        self.assertIn("WAL checkpoint busy", err)
        # the numbers themselves must reach the log, not just the word
        self.assertIn("busy=1", err)
        self.assertIn("log_frames=3", err)
        self.assertIn("checkpointed=3", err)
        self.assertIn("/tmp/index.db", err)

    def test_clean_result_is_silent(self):
        """The falsifier for the test above: if this also printed, the
        assertion there would pass on a helper that logs unconditionally."""
        _, err, returned = self._run((0, 0, 0))
        self.assertEqual(returned, (0, 0, 0))
        self.assertEqual(err, "")

    def test_none_row_does_not_raise(self):
        """A pragma returning no row at all must not become a TypeError
        inside the indexer's own finally block."""
        _, err, returned = self._run(None)
        self.assertIsNone(returned)
        self.assertEqual(err, "")


# =====================================================================================================
# engram#5100 slice 4, round 2: the five panels from the published 5b tables. Written BEFORE the
# reader (contract-first). The contract, from the contract author: own view -> panel 5 as ROWS
# (`stats_errors`), shared views -> panel 5 as COUNTS (`stats_error_counts`); a file without the 5b
# tables (narrow 2, own/full 1) says "not available from this snapshot"; a non-ok `stats_state` is
# shown in words and NO panel table is read; each panel table is tested by name and an absent one is
# `None` for that panel only, never a zero; `logs/index.db` is never opened.
# =====================================================================================================

import builtins  # noqa: E402
import io  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402

import pytest  # noqa: E402

_PANEL_TABLES = ("stats_total", "stats_surface", "stats_hooks", "stats_tools", "stats_cohort",
                 "stats_errors", "stats_error_counts")
_ALL_STATS_TABLES = _PANEL_TABLES + ("stats_state", "stats_window")


class _Stub:
    """A bare reader over a modified COPY of a published file (what `get_stats_data` needs)."""

    def __init__(self, conn, view, built_at):
        self.conn, self.view, self.built_at = conn, view, built_at


def _open(sr, tmp_path, view, index="events"):
    """Publish a seat through the real writers (with a real logs/index.db when `index`) and open
    the file of `view` ('own', 'narrow' or 'full')."""
    if view == "own":
        return fx.open_own_snapshot(tmp_path, index=index)
    root = fx.make_root(tmp_path)
    seat = fx.seed_seat(tmp_path, root, "zed", view=view, index=index)
    seat.conn.close()
    return sr.open_shared(root, "zed")


def _raw(snap, table):
    c = sqlite3.connect(snap.path)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(f"SELECT * FROM {table}")]
    finally:
        c.close()


def _modified(snap, tmp_path, *statements, view=None):
    """`snap`'s file copied, `statements` run on the copy, opened as a bare stub."""
    copy = Path(tmp_path) / f"copy-{abs(hash(statements))}.db"
    shutil.copy(snap.path, copy)
    c = sqlite3.connect(copy)
    for st in statements:
        c.execute(st)
    c.commit()
    return _Stub(c, view or snap.view, snap.built_at)


def _traced(snap):
    """The SQL the connection executes from now on, as a list."""
    seen = []
    snap.conn.set_trace_callback(seen.append)
    return seen


@pytest.fixture
def sr():
    from viz.data import snapshot_reader
    return snapshot_reader


VIEWS = ("own", "narrow", "full")


@pytest.mark.parametrize("view", VIEWS)
def test_r2_ok_every_panel_equals_what_the_writer_put_in_the_tables(sr, tmp_path, view):
    with _open(sr, tmp_path, view) as snap:
        d = viz_stats_data.get_stats_data(snap)
        total = _raw(snap, "stats_total")[0]["events"]
        s = _raw(snap, "stats_surface")[0]
        hooks = _raw(snap, "stats_hooks")
        tools = _raw(snap, "stats_tools")
        cohort = _raw(snap, "stats_cohort")
    assert "empty" not in d and "error" not in d, d
    assert d["total_events"] == total == 11  # the L2 event is not counted
    assert d["surface"] == {
        "fires_7d": s["fires"], "latency_min_ms": s["latency_min_ms"],
        "latency_avg_ms": round(s["latency_avg_ms"], 1), "latency_max_ms": s["latency_max_ms"],
        "fallback_count_7d": s["fallback_count"],
        "fallback_pct": 100.0 * s["fallback_count"] / s["fires"]}
    assert (d["surface"]["fires_7d"], d["surface"]["latency_min_ms"],
            d["surface"]["latency_max_ms"], d["surface"]["fallback_count_7d"]) == (3, 10, 60, 1)
    assert d["surface"]["latency_avg_ms"] == 30.0
    assert d["surface"]["fallback_pct"] == pytest.approx(100.0 / 3)
    assert d["hooks"] == [
        {"hook_name": h["hook_name"], "fires_7d": h["fires"],
         "avg_duration_ms": round(h["avg_duration_ms"], 1), "error_count_7d": h["error_count"]}
        for h in sorted(hooks, key=lambda h: (-h["fires"], h["hook_name"]))]
    assert d["hooks"][0] == {"hook_name": "pre_tool", "fires_7d": 2, "avg_duration_ms": 15.0,
                             "error_count_7d": 1}
    assert d["tools"] == [{"tool_name": t["tool_name"], "result_status": t["result_status"],
                           "n": t["n"]}
                          for t in sorted(tools, key=lambda t: (t["tool_name"], -t["n"],
                                                                t["result_status"]))]
    assert {(t["tool_name"], t["result_status"], t["n"]) for t in d["tools"]} == {
        ("engram_observe", "error", 1), ("engram_observe", "ok", 1), ("engram_query", "ok", 1)}
    assert d["cohort"] == [{"turn": c["turn"], "events": c["events"],
                            "surface_fires": c["surface_fires"], "tool_calls": c["tool_calls"],
                            "hook_fires": c["hook_fires"]}
                           for c in sorted(cohort, key=lambda c: -c["turn"])]


def test_r2_own_view_panel_5_is_rows_in_the_old_errors_shape(sr, tmp_path):
    with _open(sr, tmp_path, "own") as snap:
        d = viz_stats_data.get_stats_data(snap)
        raw = _raw(snap, "stats_errors")
    assert "error_counts" not in d
    assert len(d["errors"]) == len(raw) == 3
    assert [e["ts"] for e in d["errors"]] == sorted((r["ts"] for r in raw), reverse=True)
    top = d["errors"][0]
    assert top == {"ts": top["ts"], "event_type": "engram.tool.engram_call",
                   "tool_name": "engram_observe", "hook_name": None, "detail": "error"}
    hook_err = d["errors"][1]
    assert hook_err["event_type"] == "engram.hook.fire" and hook_err["hook_name"] == "pre_tool"
    assert hook_err["detail"] == "exit_code=2"
    # the writer keeps a NULL name as NULL in own rows
    nul = d["errors"][2]
    assert nul["hook_name"] is None and nul["tool_name"] is None and nul["detail"] == "exit_code=1"


@pytest.mark.parametrize("view", ("narrow", "full"))
def test_r2_shared_views_panel_5_is_counts_and_never_rows(sr, tmp_path, view):
    with _open(sr, tmp_path, view) as snap:
        d = viz_stats_data.get_stats_data(snap)
        raw = _raw(snap, "stats_error_counts")
    assert "errors" not in d
    assert d["error_counts"] == [{"kind": r["kind"], "name": r["name"], "count": r["count"]}
                                 for r in sorted(raw, key=lambda r: (r["kind"], -r["count"],
                                                                     r["name"]))]
    # the NULL-named hook error is `other` in counts
    assert {"kind": "hook", "name": "other", "count": 1} in d["error_counts"]
    assert sum(r["count"] for r in d["error_counts"]) == 3


@pytest.mark.parametrize("view", VIEWS)
def test_r2_the_windows_and_as_of_are_carried(sr, tmp_path, view):
    with _open(sr, tmp_path, view) as snap:
        d = viz_stats_data.get_stats_data(snap)
        raw = _raw(snap, "stats_window")
        built = snap.built_at
    assert d["as_of"] == built
    assert {w["name"] for w in d["windows"]} == {"build", "last_7_days", "last_24_hours",
                                                 "last_10_turns"}
    assert d["windows"] == [{"name": w["name"], "window_start": w["window_start"],
                             "window_end": w["window_end"], "first_turn": w["first_turn"],
                             "last_turn": w["last_turn"]} for w in raw]
    ten = next(w for w in d["windows"] if w["name"] == "last_10_turns")
    assert ten["last_turn"] == 3
    assert ten["first_turn"] == next(w["first_turn"] for w in raw if w["name"] == "last_10_turns")


@pytest.mark.parametrize("view", VIEWS)
def test_r2_ok_with_one_panel_table_dropped_is_none_for_that_panel_only(sr, tmp_path, view):
    with _open(sr, tmp_path, view) as snap:
        full = viz_stats_data.get_stats_data(snap)
        part = viz_stats_data.get_stats_data(_modified(snap, tmp_path, "DROP TABLE stats_hooks"))
    assert part["hooks"] is None
    for key in ("total_events", "surface", "tools", "cohort", "as_of", "windows"):
        assert part[key] == full[key] and part[key] is not None, key
    assert part.get("errors") == full.get("errors")
    assert part.get("error_counts") == full.get("error_counts")


@pytest.mark.parametrize("table,key,view", [
    ("stats_total", "total_events", "own"), ("stats_surface", "surface", "narrow"),
    ("stats_tools", "tools", "full"), ("stats_cohort", "cohort", "own"),
    ("stats_errors", "errors", "own"), ("stats_error_counts", "error_counts", "narrow")])
def test_r2_an_absent_panel_table_is_none_never_a_zero(sr, tmp_path, table, key, view):
    with _open(sr, tmp_path, view) as snap:
        d = viz_stats_data.get_stats_data(_modified(snap, tmp_path, f"DROP TABLE {table}"))
    assert d[key] is None
    assert not d.get("empty")


@pytest.mark.parametrize("view", VIEWS)
def test_r3_a_panel_table_recreated_with_the_wrong_columns_is_none_for_that_panel_only(
        sr, tmp_path, view):
    """R-sugg-4: the table is there and its name is right, but its columns are not the published
    ones, so the panel's SELECT raises. That panel is None ("not available"); the others render."""
    with _open(sr, tmp_path, view) as snap:
        full = viz_stats_data.get_stats_data(snap)
        part = viz_stats_data.get_stats_data(_modified(
            snap, tmp_path, "DROP TABLE stats_hooks",
            "CREATE TABLE stats_hooks (not_a_published_column TEXT)",
            "INSERT INTO stats_hooks VALUES ('x')"))
    assert part["hooks"] is None
    for key in ("total_events", "surface", "tools", "cohort", "as_of", "windows"):
        assert part[key] == full[key] and part[key] is not None, key
    assert not part.get("empty")


@pytest.mark.parametrize("view", VIEWS)
def test_r2_empty_panel_tables_with_state_ok_are_empty_lists_not_none(sr, tmp_path, view):
    extra = "stats_errors" if view == "own" else "stats_error_counts"
    key = "errors" if view == "own" else "error_counts"
    with _open(sr, tmp_path, view) as snap:
        d = viz_stats_data.get_stats_data(_modified(
            snap, tmp_path, "DELETE FROM stats_hooks", "DELETE FROM stats_tools",
            "DELETE FROM stats_cohort", f"DELETE FROM {extra}"))
    assert d["hooks"] == [] and d["tools"] == [] and d["cohort"] == [] and d[key] == []


def test_r2_an_empty_one_row_table_is_none_never_a_zero_panel(sr, tmp_path):
    with _open(sr, tmp_path, "narrow") as snap:
        d = viz_stats_data.get_stats_data(_modified(
            snap, tmp_path, "DELETE FROM stats_surface", "DELETE FROM stats_total"))
    assert d["surface"] is None and d["total_events"] is None


@pytest.mark.parametrize("fires,fb,pct", [(3, 1, 100.0 / 3), (4, 1, 25.0), (0, 0, 0.0),
                                          (2, None, 0.0)])
def test_r2_fallback_pct_is_fallback_count_over_the_seven_day_fires(sr, tmp_path, fires, fb, pct):
    fbs = "NULL" if fb is None else fb
    with _open(sr, tmp_path, "narrow") as snap:
        d = viz_stats_data.get_stats_data(_modified(
            snap, tmp_path,
            f"UPDATE stats_surface SET fires = {fires}, fallback_count = {fbs}"))
    assert d["surface"]["fallback_pct"] == pytest.approx(pct)
    assert d["surface"]["fires_7d"] == fires
    assert d["surface"]["fallback_count_7d"] == (fb or 0)


@pytest.mark.parametrize("view", ("own", "narrow"))
@pytest.mark.parametrize("state,mode", [("no_index", None), ("no_events", "no_events"),
                                        ("no_events_table", "no_events_table"),
                                        ("error", "garbage")])
def test_r2_a_non_ok_state_is_words_and_no_panel_table_is_queried(sr, tmp_path, view, state, mode):
    with _open(sr, tmp_path, view, index=mode) as snap:
        assert _raw(snap, "stats_state")[0]["state"] == state
        seen = _traced(snap)
        d = viz_stats_data.get_stats_data(snap)
    assert d["empty"] is True and d["reason"].startswith(state), d
    assert len(d["reason"]) > len(state) + 10  # words, not the bare name
    panel = re.compile(r"\bstats_(total|surface|hooks|tools|cohort|errors|error_counts)\b")
    assert not [q for q in seen if panel.search(q)], seen


@pytest.mark.parametrize("view,version_note", [("narrow", "narrow 2"), ("own", "own 1"),
                                               ("full", "full 1")])
def test_r2_a_file_without_the_5b_tables_says_not_available_from_this_snapshot(
        sr, tmp_path, view, version_note):
    with _open(sr, tmp_path, view) as snap:
        stub = _modified(snap, tmp_path, *[f"DROP TABLE IF EXISTS {t}" for t in _ALL_STATS_TABLES])
        seen = _traced(stub)
        d = viz_stats_data.get_stats_data(stub)
    assert d == {"empty": True, "reason": "not available from this snapshot"}, version_note
    assert not [q for q in seen if re.search(r"\bstats_(?!state)", q) and "sqlite_master" not in q]


def test_r2_own_view_never_reads_the_shared_counts_table_nor_shared_the_rows_table(sr, tmp_path):
    with _open(sr, tmp_path, "own") as snap:
        seen = _traced(snap)
        viz_stats_data.get_stats_data(snap)
    assert not [q for q in seen if "stats_error_counts" in q], seen
    assert [q for q in seen if re.search(r"\bstats_errors\b", q)]
    (tmp_path / "s").mkdir()
    with _open(sr, tmp_path / "s", "narrow") as snap:
        seen = _traced(snap)
        viz_stats_data.get_stats_data(snap)
    assert not [q for q in seen if re.search(r"\bstats_errors\b", q)], seen
    assert [q for q in seen if "stats_error_counts" in q]


@pytest.mark.parametrize("view", VIEWS)
def test_r2_no_path_under_logs_is_ever_opened(sr, tmp_path, view, monkeypatch):
    with _open(sr, tmp_path, view) as snap:
        if view == "own":
            assert (snap.home / "logs" / "index.db").exists()
        opened = []
        real_connect, real_open, real_io, real_osopen = (sqlite3.connect, builtins.open, io.open,
                                                         os.open)

        def spy(real):
            def f(p, *a, **k):
                opened.append(str(p))
                return real(p, *a, **k)
            return f

        monkeypatch.setattr(sqlite3, "connect", spy(real_connect))
        monkeypatch.setattr(builtins, "open", spy(real_open))
        monkeypatch.setattr(io, "open", spy(real_io))
        monkeypatch.setattr(os, "open", spy(real_osopen))
        d = viz_stats_data.get_stats_data(snap)
    assert d["total_events"] == 11
    assert not [p for p in opened if "logs" in p.replace("\\", "/").split("/") or "index.db" in p], opened


if __name__ == "__main__":
    unittest.main()
