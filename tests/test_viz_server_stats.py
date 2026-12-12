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
        self.assertEqual(cfg["tier2_max_nodes"], 1000)  # default
        self.assertEqual(cfg["decay_base"], 1.014)

    def test_returns_defaults_when_config_malformed(self):
        (self.engram_home / "config.json").write_text("not valid json {{")
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertNotIn("tier1_max_nodes", cfg)
        self.assertEqual(cfg["tier2_max_nodes"], 1000)  # default

    def test_returns_defaults_when_memory_section_absent(self):
        (self.engram_home / "config.json").write_text('{"trust_pool": []}')
        cfg = viz_config_data._resolve_agent_config("test")
        self.assertEqual(cfg["tier2_max_nodes"], 1000)

    def test_returns_defaults_for_unknown_agent(self):
        cfg = viz_config_data._resolve_agent_config("nonexistent")
        self.assertEqual(cfg["tier2_max_nodes"], 1000)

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
        self.assertEqual(cfg["tier2_max_nodes"], 1000)
        self.assertEqual(cfg["decay_base"], 1.014)
        self.assertIn("default", cfg["source"])
        self.assertEqual(viz_config_data._resolve_agent_config("test")["source"], "config")


class TestGetStatsDataFromSnapshot(unittest.TestCase):
    """The stats page reads only the snapshot (the owner computes the panels, slice 5b). A file
    without the stats tables says so in words, in every view, and the reader opens no index.db."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="engram_stats_snap_")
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


if __name__ == "__main__":
    unittest.main()
