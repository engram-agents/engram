"""Tests for viz.agents discovery (discover_agents + merge) over a snapshot root
(engram-alpha#2555 PR A retarget; rewritten for engram#5100 slice 4).

Discovery used to glob `/home/*/.engram*` and read each home's config.json and
knowledge.db. It no longer opens any home: it lists the immediate subdirectories of
the snapshot root, one seat per directory, and registers each under its directory
name with the path of its `latest.db`. Uses tmp_path-style temp dirs only.

Test inventory:
1. Discovery: each seat directory of the root is registered under its own name,
   carrying a `snapshot` path (`<root>/<seat>/latest.db`) and no `db` key.
2. Names that fail the seat-name pattern, and entries that are not real
   directories, are registered as unavailable with the reason (or skipped), never
   opened.
3. Graceful: a missing, unreadable or unsafe root is an empty result, no raise.
4. Merge/override: discovery base + explicit config that (a) overrides a label,
   (b) sets default, (c) excludes one, (d) skips an undiscovered name, and
   (e) REFUSES a `db` key.
5. Default-selection: _pick_default prefers the own agent from $ENGRAM_HOME
   config.json; falls back to sorted-first when absent or unknown.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))  # #2565: append, not insert(0)

from viz import agents as viz_agents
from viz.agents import discover_agents, _merge_config_over_discovered, _pick_default


def _make_root(base: Path, *seats: str) -> Path:
    """A snapshot root (0755, owned by this uid) with one real directory per seat name."""
    root = base / "snaproot"
    root.mkdir()
    os.chmod(str(root), 0o755)
    for seat in seats:
        (root / seat).mkdir()
    return root


class _Tmp(unittest.TestCase):
    prefix = "engram_disc_"

    def setUp(self):
        self.tmpdir = Path(os.path.realpath(tempfile.mkdtemp(prefix=self.prefix)))
        os.chmod(str(self.tmpdir), 0o755)

    def tearDown(self):
        for root, dirs, _files in os.walk(self.tmpdir):
            for d in dirs:
                try:
                    os.chmod(os.path.join(root, d), 0o755)
                except OSError:
                    pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 1. Basic discovery
# ---------------------------------------------------------------------------

class TestDiscoverBasic(_Tmp):

    def test_two_seats_both_discovered(self):
        root = _make_root(self.tmpdir, "ariadne-calvino", "borges-agent")
        result = discover_agents(snapshot_root=str(root))
        self.assertEqual(sorted(result), ["ariadne-calvino", "borges-agent"])

    def test_snapshot_path_points_to_latest_db_and_no_db_key(self):
        root = _make_root(self.tmpdir, "mira-agent")
        result = discover_agents(snapshot_root=str(root))
        entry = result["mira-agent"]
        self.assertEqual(entry["snapshot"], str(root / "mira-agent" / "latest.db"))
        self.assertNotIn("db", entry)
        self.assertTrue(os.path.isabs(entry["snapshot"]))

    def test_discovery_opens_no_file(self):
        """Listing the root registers directories; it must open no file inside one."""
        root = _make_root(self.tmpdir, "quiet")
        (root / "quiet" / "latest.db").write_bytes(b"not a database")
        (root / "quiet" / "config.json").write_text('{"agent_name": "someone-else"}')
        opened = []
        real_open = open

        def spy(path, *a, **kw):
            opened.append(str(path))
            return real_open(path, *a, **kw)

        with unittest.mock.patch("builtins.open", spy):
            result = discover_agents(snapshot_root=str(root))
        self.assertEqual(list(result), ["quiet"], "the name is the directory name, not config.json's")
        self.assertEqual([p for p in opened if str(root) in p], [])

    def test_no_root_is_empty(self):
        with unittest.mock.patch.object(viz_agents, "SNAPSHOT_ROOT", None):
            self.assertEqual(discover_agents(), {})


# ---------------------------------------------------------------------------
# 2. Directory shapes
# ---------------------------------------------------------------------------

class TestDiscoverDirShapes(_Tmp):

    def test_a_plain_file_in_the_root_is_not_a_seat(self):
        root = _make_root(self.tmpdir, "real-seat")
        (root / "README").write_text("not a seat")
        result = discover_agents(snapshot_root=str(root))
        self.assertEqual(list(result), ["real-seat"])

    def test_a_symlinked_seat_dir_is_never_followed(self):
        root = _make_root(self.tmpdir, "real-seat")
        target = self.tmpdir / "elsewhere"
        target.mkdir()
        os.symlink(str(target), str(root / "linked"))
        result = discover_agents(snapshot_root=str(root))
        entry = result.get("linked")
        if entry is not None:
            self.assertTrue(entry["unavailable"], "a symlinked seat directory must carry its refusal")
        self.assertEqual(result["real-seat"]["unavailable"], None)

    def test_a_name_outside_the_pattern_carries_its_reason(self):
        root = _make_root(self.tmpdir, "good-seat", "Bad Name")
        result = discover_agents(snapshot_root=str(root))
        self.assertEqual(result["good-seat"]["unavailable"], None)
        bad = result.get("Bad Name")
        if bad is not None:
            self.assertEqual(bad["unavailable"], "name")


# ---------------------------------------------------------------------------
# 3. Graceful: the root itself unusable
# ---------------------------------------------------------------------------

class TestDiscoverGracefulRoot(_Tmp):

    def test_missing_root_is_empty_no_raise(self):
        self.assertEqual(discover_agents(snapshot_root=str(self.tmpdir / "nope")), {})

    def test_group_writable_root_is_empty_no_raise(self):
        root = _make_root(self.tmpdir, "seat-a")
        os.chmod(str(root), 0o775)
        self.assertEqual(discover_agents(snapshot_root=str(root)), {})

    def test_unreadable_root_is_empty_no_raise(self):
        if os.getuid() == 0:
            self.skipTest("Running as root: chmod 000 has no effect")
        root = _make_root(self.tmpdir, "seat-a")
        os.chmod(str(root), 0o000)
        try:
            result = discover_agents(snapshot_root=str(root))
        except Exception as exc:  # pragma: no cover - the assertion is that nothing raises
            self.fail(f"discover_agents raised on an unreadable root: {exc}")
        self.assertEqual(result, {})

    def test_root_that_is_a_symlink_is_empty(self):
        real = _make_root(self.tmpdir, "seat-a")
        link = self.tmpdir / "rootlink"
        os.symlink(str(real), str(link))
        self.assertEqual(discover_agents(snapshot_root=str(link)), {})


# ---------------------------------------------------------------------------
# 4. Merge / override semantics
# ---------------------------------------------------------------------------

class TestMergeConfig(_Tmp):
    prefix = "engram_disc_merge_"

    def _make_discovered(self) -> dict:
        self.root = _make_root(self.tmpdir, "alpha-agent", "beta-agent")
        return discover_agents(snapshot_root=str(self.root))

    def _write_config(self, cfg: dict) -> str:
        path = self.tmpdir / "agents.json"
        path.write_text(json.dumps(cfg))
        return str(path)

    def test_label_override(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({"agents": [{"name": "alpha-agent", "label": "Alpha (pretty)"}]})
        agents, _default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertEqual(agents["alpha-agent"]["label"], "Alpha (pretty)")
        self.assertEqual(agents["beta-agent"]["label"], "beta-agent")

    def test_explicit_default_wins(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({"agents": [], "default": "beta-agent"})
        _agents, default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertEqual(default, "beta-agent")

    def test_merge_does_not_mutate_caller_discovered(self):
        discovered = self._make_discovered()
        original_label = discovered["alpha-agent"]["label"]
        original_snapshot = discovered["alpha-agent"]["snapshot"]
        cfg_path = self._write_config({"agents": [{"name": "alpha-agent", "label": "Mutated"}]})
        agents, _default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertEqual(agents["alpha-agent"]["label"], "Mutated")
        self.assertEqual(discovered["alpha-agent"]["label"], original_label)
        self.assertEqual(discovered["alpha-agent"]["snapshot"], original_snapshot)

    def test_exclude_removes_agent(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({"exclude": ["alpha-agent"], "agents": []})
        agents, _default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertNotIn("alpha-agent", agents)
        self.assertIn("beta-agent", agents)

    def test_an_entry_naming_an_undiscovered_seat_is_skipped(self):
        """There is no live store to add it by: it is skipped with a warning."""
        discovered = self._make_discovered()
        cfg_path = self._write_config({"agents": [{"name": "ghost-agent", "label": "Ghost"}]})
        agents, _default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertNotIn("ghost-agent", agents)

    def test_a_db_key_in_an_entry_is_refused_naming_snapshot_root(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({
            "agents": [{"name": "gamma-agent", "db": "/elsewhere/knowledge.db", "label": "Gamma"}]})
        with self.assertRaises(ValueError) as cm:
            _merge_config_over_discovered(discovered, cfg_path)
        self.assertIn("--snapshot-root", str(cm.exception))
        self.assertIn("db", str(cm.exception))

    def test_a_db_key_on_a_discovered_name_is_refused_too(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({
            "agents": [{"name": "alpha-agent", "db": "/elsewhere/knowledge.db"}]})
        with self.assertRaises(ValueError):
            _merge_config_over_discovered(discovered, cfg_path)

    def test_merged_registry_preserves_both_detected(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({"agents": [{"name": "alpha-agent", "label": "Alpha (pretty)"}]})
        agents, _default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertIn("alpha-agent", agents)
        self.assertIn("beta-agent", agents)

    def test_default_sorted_first_when_no_explicit_default_and_own_absent(self):
        """Hermetic: `_own_agent_name` is patched to '' so the result does not depend on the
        real $ENGRAM_HOME/config.json of the machine running the test."""
        discovered = self._make_discovered()
        cfg_path = self._write_config({"agents": []})
        with unittest.mock.patch.object(viz_agents, "_own_agent_name", return_value=""):
            _agents, default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertEqual(default, "alpha-agent")

    def test_invalid_default_raises(self):
        discovered = self._make_discovered()
        cfg_path = self._write_config({"agents": [], "default": "nonexistent-agent"})
        with self.assertRaises(ValueError):
            _merge_config_over_discovered(discovered, cfg_path)

    def test_label_default_exclude_combined(self):
        root = _make_root(self.tmpdir, "alpha-agent", "beta-agent", "gamma-agent")
        discovered = discover_agents(snapshot_root=str(root))
        cfg_path = self._write_config({
            "exclude": ["gamma-agent"],
            "default": "beta-agent",
            "agents": [
                {"name": "alpha-agent", "label": "Alpha (renamed)"},
                {"name": "delta-agent", "label": "Delta"},
            ],
        })
        agents, default = _merge_config_over_discovered(discovered, cfg_path)
        self.assertEqual(agents["alpha-agent"]["label"], "Alpha (renamed)")
        self.assertEqual(default, "beta-agent")
        self.assertNotIn("gamma-agent", agents)
        self.assertNotIn("delta-agent", agents)


# ---------------------------------------------------------------------------
# 5. Default-selection: _pick_default prefers own-agent from $ENGRAM_HOME
# ---------------------------------------------------------------------------

class TestPickDefault(_Tmp):
    prefix = "engram_pick_default_"

    def setUp(self):
        super().setUp()
        self.fake_engram_home = self.tmpdir / ".engram"
        self.fake_engram_home.mkdir()

    def _write_own_config(self, agent_name: str) -> None:
        (self.fake_engram_home / "config.json").write_text(
            json.dumps({"agent_name": agent_name, "schema_version": 2})
        )

    def _agents(self, *names) -> dict:
        return {name: {"name": name, "label": name, "snapshot": f"/fake/{name}/latest.db"} for name in names}

    def test_own_agent_preferred_over_alphabetical_first(self):
        self._write_own_config("kepler")
        agents = self._agents("borges", "kepler", "zara")
        with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.fake_engram_home)}):
            default = _pick_default(agents)
        self.assertEqual(default, "kepler")

    def test_fallback_to_sorted_first_when_own_agent_absent(self):
        self._write_own_config("phantom")
        agents = self._agents("ariadne", "borges")
        with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.fake_engram_home)}):
            default = _pick_default(agents)
        self.assertEqual(default, "ariadne")

    def test_fallback_to_sorted_first_when_config_missing(self):
        agents = self._agents("ariadne", "borges")
        with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.fake_engram_home)}):
            default = _pick_default(agents)
        self.assertEqual(default, "ariadne")

    def test_fallback_when_engram_home_not_set(self):
        agents = self._agents("ariadne", "borges")
        env = {k: v for k, v in os.environ.items() if k != "ENGRAM_HOME"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            default = _pick_default(agents)
        self.assertIn(default, agents)

    def test_empty_agents_returns_empty_string(self):
        self._write_own_config("kepler")
        with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.fake_engram_home)}):
            self.assertEqual(_pick_default({}), "")

    def test_merge_fallback_uses_own_agent(self):
        root = _make_root(self.tmpdir, "borges", "kepler")
        self._write_own_config("kepler")
        discovered = discover_agents(snapshot_root=str(root))
        cfg_path = self.tmpdir / "agents.json"
        cfg_path.write_text(json.dumps({"agents": []}))
        with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.fake_engram_home)}):
            _agents, default = _merge_config_over_discovered(discovered, str(cfg_path))
        self.assertEqual(default, "kepler")

    def test_merge_explicit_default_still_wins(self):
        root = _make_root(self.tmpdir, "borges", "kepler")
        self._write_own_config("kepler")
        discovered = discover_agents(snapshot_root=str(root))
        cfg_path = self.tmpdir / "agents.json"
        cfg_path.write_text(json.dumps({"agents": [], "default": "borges"}))
        with unittest.mock.patch.dict(os.environ, {"ENGRAM_HOME": str(self.fake_engram_home)}):
            _agents, default = _merge_config_over_discovered(discovered, str(cfg_path))
        self.assertEqual(default, "borges")


if __name__ == "__main__":
    unittest.main()
