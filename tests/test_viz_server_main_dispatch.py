"""Tests for viz.server.main() CLI-argument dispatch (engram-alpha#2555 PR A
retarget; rewritten for engram#5100 slice 4).

main() lives in viz.server, but the AGENTS/DEFAULT_AGENT registry it populates and
the discover_agents/_load_config/_merge_config_over_discovered/_pick_default
helpers it calls live in viz.agents -- main() reaches them via ``viz_agents.X``
attribute access, so mocks here patch the SAME module main() calls through:
ThreadingHTTPServer on viz.server, everything else on viz.agents.

The startup modes are now three (the registry never holds a live store):

1. (no flag)                      -> own view only (mode ``own_only``)
2. --snapshot-root DIR            -> discovery of the root's seats (``discover``)
3. --snapshot-root DIR --config P -> discovery + the config's label/default/exclude
4. --no-autodetect --config P     -> only the seats the config names (``config``)

Refused at startup, naming the flag and ``--snapshot-root``:

5. --db <anything>                -> parser.error (a directory, a .db file, a snapshot file)
6. a config entry with a 'db' key -> parser.error

Plus the old mutual-exclusion guard is gone: --config and --db together is just the
--db refusal.

Everything that could bind a port or touch a home is mocked; AGENTS and DEFAULT_AGENT
are saved and restored around each test.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))  # #2565: append, not insert(0)

from viz import agents as viz_agents
from viz import server as viz_server
from viz.server import main


def _entry(name, own=False):
    return {"name": name, "label": name, "snapshot": f"/fake/{name}/latest.db",
            "unavailable": None, "own": own}


class _MainDispatchBase(unittest.TestCase):
    """Saves and restores the viz.agents globals main() sets."""

    _GLOBALS = ("AGENTS", "DEFAULT_AGENT", "SNAPSHOT_ROOT", "_AGENT_STARTUP_MODE",
                "_AGENT_STARTUP_CONFIG", "_AGENT_CACHE_TS")

    def setUp(self):
        self._saved = {k: getattr(viz_agents, k) for k in self._GLOBALS}
        self.tmpdir = Path(os.path.realpath(tempfile.mkdtemp(prefix="engram_main_dispatch_")))
        os.chmod(str(self.tmpdir), 0o755)
        self.root = self.tmpdir / "snaproot"
        self.root.mkdir()
        os.chmod(str(self.root), 0o755)
        # An empty ENGRAM_HOME config: no own agent name, so only discovery shapes the registry.
        self.home = self.tmpdir / "home"
        self.home.mkdir()

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(viz_agents, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run_main(self, argv_tail, extra_patches=None):
        """Run main() with a mocked server so no port is bound; returns the server instance."""
        server = MagicMock()
        server.serve_forever.side_effect = KeyboardInterrupt()
        with patch.object(sys, "argv", ["viz_server"] + list(argv_tail)):
            with patch.object(viz_server, "ThreadingHTTPServer", MagicMock(return_value=server)):
                with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.home)}):
                    with contextlib.ExitStack() as stack:
                        for attr, val in (extra_patches or {}).items():
                            stack.enter_context(patch.object(viz_agents, attr, val))
                        try:
                            main()
                        except KeyboardInterrupt:
                            pass
        return server

    def _seat(self, name):
        (self.root / name).mkdir()


# ---------------------------------------------------------------------------
# 1. No flag: own view only
# ---------------------------------------------------------------------------

class TestMainOwnOnly(_MainDispatchBase):

    def test_no_flag_registers_only_the_own_seat(self):
        self._run_main([])
        self.assertEqual(viz_agents._AGENT_STARTUP_MODE, "own_only")
        self.assertEqual([n for n, e in viz_agents.AGENTS.items() if not e["own"]], [])
        self.assertTrue(all(e["own"] for e in viz_agents.AGENTS.values()))

    def test_no_flag_scans_nothing(self):
        spy = MagicMock(return_value={})
        self._run_main([], {"discover_agents": spy})
        # `discover_agents(None)` is the only call, and with no root it returns {} without a scan.
        for c in spy.call_args_list:
            self.assertFalse(c.args and c.args[0], f"scanned a root with no --snapshot-root: {c}")

    def test_no_autodetect_alone_is_own_only_too(self):
        self._run_main(["--no-autodetect"])
        self.assertEqual(viz_agents._AGENT_STARTUP_MODE, "own_only")


# ---------------------------------------------------------------------------
# 2. --snapshot-root: discovery
# ---------------------------------------------------------------------------

class TestMainDiscover(_MainDispatchBase):

    def test_seats_of_the_root_are_registered(self):
        self._seat("alpha")
        self._seat("beta")
        self._run_main(["--snapshot-root", str(self.root)])
        self.assertEqual(viz_agents._AGENT_STARTUP_MODE, "discover")
        self.assertEqual(viz_agents.SNAPSHOT_ROOT, str(self.root))
        self.assertEqual({"alpha", "beta"} <= set(viz_agents.AGENTS), True)

    def test_default_is_sorted_first_when_own_absent(self):
        self._seat("beta")
        self._seat("alpha")
        self._run_main(["--snapshot-root", str(self.root)],
                       {"_own_agent_name": MagicMock(return_value="")})
        self.assertEqual(viz_agents.DEFAULT_AGENT, "alpha")

    def test_default_is_own_when_present(self):
        self._seat("alpha")
        self._seat("zed")
        (self.home / "config.json").write_text(json.dumps({"agent_name": "zed"}))
        self._run_main(["--snapshot-root", str(self.root)])
        self.assertEqual(viz_agents.DEFAULT_AGENT, "zed")
        self.assertTrue(viz_agents.AGENTS["zed"]["own"])

    def test_discover_called_with_the_root_and_merge_not_called_without_config(self):
        self._seat("alpha")
        spy_merge = MagicMock()
        spy_discover = MagicMock(return_value={"alpha": _entry("alpha")})
        self._run_main(["--snapshot-root", str(self.root)],
                       {"discover_agents": spy_discover, "_merge_config_over_discovered": spy_merge})
        spy_discover.assert_called_with(str(self.root))
        spy_merge.assert_not_called()

    def test_bad_root_is_refused_at_startup_naming_the_flag(self):
        with self.assertRaises(SystemExit) as cm:
            self._run_main(["--snapshot-root", str(self.tmpdir / "missing")])
        self.assertEqual(cm.exception.code, 2)


# ---------------------------------------------------------------------------
# 3. --snapshot-root + --config: merge
# ---------------------------------------------------------------------------

class TestMainDiscoverWithConfig(_MainDispatchBase):

    def _cfg(self, body):
        path = self.tmpdir / "agents.json"
        path.write_text(json.dumps(body))
        return str(path)

    def test_merge_called_with_discovered_and_config_path(self):
        self._seat("alpha")
        cfg = self._cfg({"agents": []})
        found = {"alpha": _entry("alpha")}
        spy = MagicMock(return_value=(found, "alpha"))
        self._run_main(["--snapshot-root", str(self.root), "--config", cfg],
                       {"discover_agents": MagicMock(return_value=found),
                        "_merge_config_over_discovered": spy})
        spy.assert_called_once()
        self.assertEqual(spy.call_args.args[1], cfg)

    def test_label_and_exclude_from_the_config_apply(self):
        self._seat("alpha")
        self._seat("beta")
        cfg = self._cfg({"agents": [{"name": "alpha", "label": "Alpha!"}], "exclude": ["beta"]})
        self._run_main(["--snapshot-root", str(self.root), "--config", cfg])
        self.assertEqual(viz_agents.AGENTS["alpha"]["label"], "Alpha!")
        self.assertNotIn("beta", viz_agents.AGENTS)

    def test_load_config_not_called_in_discover_mode(self):
        self._seat("alpha")
        cfg = self._cfg({"agents": []})
        spy = MagicMock(return_value=({}, ""))
        self._run_main(["--snapshot-root", str(self.root), "--config", cfg], {"_load_config": spy})
        spy.assert_not_called()


# ---------------------------------------------------------------------------
# 4. --no-autodetect --config: only the seats the config names
# ---------------------------------------------------------------------------

class TestMainNoAutodetectWithConfig(_MainDispatchBase):

    def test_only_named_seats_of_the_root_are_registered(self):
        self._seat("alpha")
        self._seat("beta")
        cfg = self.tmpdir / "agents.json"
        cfg.write_text(json.dumps({"agents": [{"name": "alpha", "label": "A"}], "default": "alpha"}))
        self._run_main(["--snapshot-root", str(self.root), "--no-autodetect", "--config", str(cfg)])
        self.assertEqual(viz_agents._AGENT_STARTUP_MODE, "config")
        self.assertIn("alpha", viz_agents.AGENTS)
        self.assertNotIn("beta", viz_agents.AGENTS)
        self.assertEqual(viz_agents.DEFAULT_AGENT, "alpha")

    def test_discover_agents_still_lists_only_to_find_the_named_seats(self):
        self._seat("alpha")
        cfg = self.tmpdir / "agents.json"
        cfg.write_text(json.dumps({"agents": [{"name": "alpha"}]}))
        spy = MagicMock(return_value={"alpha": _entry("alpha")})
        self._run_main(["--snapshot-root", str(self.root), "--no-autodetect", "--config", str(cfg)],
                       {"discover_agents": spy})
        spy.assert_called()


# ---------------------------------------------------------------------------
# 5. --db and a config 'db' entry: refused at startup
# ---------------------------------------------------------------------------

class TestMainDbRefused(_MainDispatchBase):

    def _refused(self, argv_tail):
        with self.assertRaises(SystemExit) as cm:
            self._run_main(argv_tail)
        self.assertEqual(cm.exception.code, 2)

    def test_db_directory_is_refused(self):
        self._refused(["--db", str(self.tmpdir)])

    def test_db_file_is_refused(self):
        db = self.tmpdir / "knowledge.db"
        db.write_bytes(b"")
        self._refused(["--db", str(db)])

    def test_db_naming_a_snapshot_file_is_refused_too(self):
        snap = self.tmpdir / "latest.db"
        snap.write_bytes(b"")
        self._refused(["--db", str(snap)])

    def test_db_and_config_together_is_the_db_refusal(self):
        cfg = self.tmpdir / "agents.json"
        cfg.write_text("{}")
        self._refused(["--db", str(self.tmpdir), "--config", str(cfg)])

    def test_db_refusal_names_the_flag_and_snapshot_root(self):
        self.assertIn("--db", viz_agents.DB_REFUSAL)
        self.assertIn("--snapshot-root", viz_agents.DB_REFUSAL)

    def test_registry_untouched_when_db_is_refused(self):
        before = dict(viz_agents.AGENTS)
        self._refused(["--db", str(self.tmpdir)])
        self.assertEqual(viz_agents.AGENTS, before)

    def test_config_with_a_db_entry_is_refused(self):
        self._seat("alpha")
        cfg = self.tmpdir / "agents.json"
        cfg.write_text(json.dumps({"agents": [{"name": "alpha", "db": "/x/knowledge.db"}]}))
        self._refused(["--snapshot-root", str(self.root), "--config", str(cfg)])


if __name__ == "__main__":
    unittest.main()
