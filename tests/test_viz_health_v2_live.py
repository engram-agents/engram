"""Tests for /api/health/v2/live and viz.data.health_v2.get_health_v2_live_data
(engram-alpha#2518, live-score slice; rewritten for engram#5100 slice 4).

(Round 2 of slice 4: a seat whose file carries a health_trend row now answers its latest
checkpoint, labelled as of the file's built_at; the cells for that are in
test_viz_health_v2_live_snapshot_5100s4r2.py. The cells here keep the unavailable shape.)

The live score used to be recomputed per request from the requested agent's own knowledge.db,
single-flight per agent. Viz now opens no live store, so there is nothing to recompute from: the
route stays (the page's script still calls it) and answers the fail-honest shape for EVERY seat,
the one viz runs as included, with the reason in words. It never returns a stale stored
snapshot dressed up as live (contract item 6), and it never writes (item 3). The single-flight
cells, the build cells and the embedding-gate cells went with the build they covered.

The same route tests run against BOTH entry points (viz.server and viz.workbench).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from viz import agents as viz_agents  # noqa: E402
from viz import server as viz_server  # noqa: E402
from viz import workbench as viz_workbench  # noqa: E402
from viz.data import health_v2 as viz_health_v2_data  # noqa: E402
import viz_snapshot_fixtures as fx  # noqa: E402


class TestGetHealthV2LiveData(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="engram_health_v2_live_")
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        home = Path(self.tmpdir) / "home"
        home.mkdir()
        self.addCleanup(fx.use_own_seat(home, "test"))
        viz_agents.AGENTS["peer"] = viz_agents._entry("peer", snapshot="/x/peer/latest.db")
        self.home = home

    def test_unknown_agent_is_the_fail_honest_shape(self):
        r = viz_health_v2_data.get_health_v2_live_data("nobody")
        self.assertFalse(r["has_snapshot"])
        self.assertIn("Unknown agent", r["reason"])

    def test_the_own_seat_with_no_published_file_is_not_available_and_says_why(self):
        r = viz_health_v2_data.get_health_v2_live_data("test")
        self.assertFalse(r["available"])
        self.assertFalse(r["has_snapshot"])
        self.assertEqual(r["reason"], "not available from this snapshot")

    def test_another_seat_with_no_readable_file_is_not_available(self):
        r = viz_health_v2_data.get_health_v2_live_data("peer")
        self.assertFalse(r["available"])
        self.assertFalse(r["has_snapshot"])
        self.assertEqual(r["reason"], "not available from this snapshot")

    def test_it_writes_nothing(self):
        before = sorted(str(p) for p in Path(self.tmpdir).rglob("*"))
        viz_health_v2_data.get_health_v2_live_data("test")
        self.assertEqual(sorted(str(p) for p in Path(self.tmpdir).rglob("*")), before)

    def test_a_stored_checkpoint_is_never_returned_as_live(self):
        snaps = self.home / "health-snapshots"
        snaps.mkdir()
        (snaps / "5-nap-20260904T120000Z.json").write_text(json.dumps({"turn": 5}))
        r = viz_health_v2_data.get_health_v2_live_data("test")
        self.assertFalse(r["has_snapshot"])
        self.assertFalse(r["available"])
        self.assertNotIn("provenance", r)

    def test_the_live_build_is_gone(self):
        for name in ("_build_live_health_v2_payload", "_InFlightLiveBuild", "_live_build_inflight"):
            self.assertFalse(hasattr(viz_health_v2_data, name), name)


class _RouteTests:
    HANDLER_CLASS = None

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="engram_health_v2_live_http_")
        home = Path(cls.tmpdir) / "home"
        home.mkdir()
        cls._saved_default = viz_agents.DEFAULT_AGENT
        cls.addClassCleanup(fx.use_own_seat(home, "test_agent"))
        viz_agents.AGENTS["peer"] = viz_agents._entry("peer", snapshot="/x/peer/latest.db")
        viz_agents.DEFAULT_AGENT = "test_agent"
        cls.server = HTTPServer(("127.0.0.1", 0), cls.HANDLER_CLASS)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        viz_agents.DEFAULT_AGENT = cls._saved_default
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _get(self, path):
        try:
            with urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
                return r.status, json.loads(r.read())
        except HTTPError as e:
            return e.code, json.loads(e.read())

    def test_unknown_agent_is_404(self):
        status, body = self._get("/api/health/v2/live?agent=nope")
        self.assertEqual(status, 404)
        self.assertIn("error", body)

    def test_the_own_seat_with_no_file_answers_200_with_the_reason(self):
        status, body = self._get("/api/health/v2/live?agent=test_agent")
        self.assertEqual(status, 200)
        self.assertFalse(body["has_snapshot"])
        self.assertFalse(body["available"])
        self.assertEqual(body["reason"], "not available from this snapshot")
        self.assertEqual(body["agent"], "test_agent")

    def test_another_seat_answers_200_with_the_reason(self):
        status, body = self._get("/api/health/v2/live?agent=peer")
        self.assertEqual(status, 200)
        self.assertFalse(body["has_snapshot"])
        self.assertFalse(body["available"])


class TestLiveRouteViz(_RouteTests, unittest.TestCase):
    HANDLER_CLASS = viz_server.Handler


class TestLiveRouteWorkbench(_RouteTests, unittest.TestCase):
    HANDLER_CLASS = viz_workbench.Handler


if __name__ == "__main__":
    unittest.main()
