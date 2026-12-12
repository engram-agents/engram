"""Tests for viz.agents live agent re-discovery (TTL-cached rescan, issue #1526;
retargeted for engram#5100 slice 4: the modes are own_only / discover / config and the
rescan lists the snapshot root).

Uses fake clock injection (unittest.mock.patch on time.monotonic) and
discover_agents mocking so no filesystem I/O happens and timing is deterministic.
`own_home` is patched to None so the own seat never joins the registry here.

Test inventory:
a. Within TTL -> _refresh_agents_if_stale is a no-op; discover_agents not called.
b. Past TTL -> re-scan fires; a newly-appeared seat shows up in AGENTS.
c. own_only mode (no snapshot root) -> never re-scans regardless of elapsed time.
d. A refresh that raises -> last-good registry retained; no exception propagated.
e. discover mode with no config -> rescans on TTL expiry; an empty scan keeps last-good.
f. discover mode with config -> discover + merge fires on TTL expiry.
g. config mode -> _load_config called on TTL expiry; only config-named seats of the root.
h. Empty string mode (not yet seeded by main) -> no-op.
"""
from __future__ import annotations

import sys
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import MagicMock, patch, call

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))  # #2565: append, not insert(0)

from viz import agents as viz_agents
from viz.agents import _refresh_agents_if_stale


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _agent_entry(name: str, snapshot: str = "/fake/latest.db") -> dict:
    return {"name": name, "label": name, "snapshot": snapshot, "unavailable": None, "own": False}


def _agents(*names) -> dict:
    return {n: _agent_entry(n) for n in names}


class _RefreshBase(unittest.TestCase):
    """Save/restore all module-level cache state around each test."""

    def setUp(self):
        self._saved_agents = dict(viz_agents.AGENTS)
        self._saved_default = viz_agents.DEFAULT_AGENT
        self._saved_mode = viz_agents._AGENT_STARTUP_MODE
        self._saved_config = viz_agents._AGENT_STARTUP_CONFIG
        self._saved_ts = viz_agents._AGENT_CACHE_TS
        self._saved_root = viz_agents.SNAPSHOT_ROOT
        self._no_home = patch.object(viz_agents, "own_home", return_value=None)
        self._no_home.start()

    def tearDown(self):
        viz_agents.AGENTS = self._saved_agents
        viz_agents.DEFAULT_AGENT = self._saved_default
        viz_agents._AGENT_STARTUP_MODE = self._saved_mode
        viz_agents._AGENT_STARTUP_CONFIG = self._saved_config
        viz_agents._AGENT_CACHE_TS = self._saved_ts
        viz_agents.SNAPSHOT_ROOT = self._saved_root
        self._no_home.stop()


# ---------------------------------------------------------------------------
# a. Within TTL — cache hit, discover_agents NOT called
# ---------------------------------------------------------------------------

class TestCacheHitWithinTTL(_RefreshBase):
    """discover_agents is never called when the cache is still fresh."""

    def test_no_rescan_within_ttl(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        # Fake clock: now=1000.0; last scan was at 990.0 → 10s ago → within 45s TTL.
        viz_agents._AGENT_CACHE_TS = 990.0
        viz_agents.AGENTS = _agents("existing-agent")
        viz_agents.DEFAULT_AGENT = "existing-agent"

        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents") as mock_discover:
                _refresh_agents_if_stale(ttl_seconds=45.0)

        mock_discover.assert_not_called()
        self.assertIn("existing-agent", viz_agents.AGENTS)

    def test_exactly_at_ttl_boundary_is_cache_hit(self):
        """now - ts == ttl exactly is within TTL (≤, not <)."""
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_CACHE_TS = 955.0  # exactly 45s before now=1000
        viz_agents.AGENTS = _agents("boundary-agent")
        viz_agents.DEFAULT_AGENT = "boundary-agent"

        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents") as mock_discover:
                _refresh_agents_if_stale(ttl_seconds=45.0)

        mock_discover.assert_not_called()


# ---------------------------------------------------------------------------
# b. Past TTL — re-scan fires; new agent appears in AGENTS
# ---------------------------------------------------------------------------

class TestCacheMissPastTTL(_RefreshBase):
    """Past the TTL, discover_agents is called and the new agent is picked up."""

    def test_new_agent_appears_after_ttl(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        # now=1000.0; last scan at 900.0 → 100s ago → past 45s TTL.
        viz_agents._AGENT_CACHE_TS = 900.0
        viz_agents.AGENTS = _agents("old-agent")
        viz_agents.DEFAULT_AGENT = "old-agent"

        new_registry = _agents("old-agent", "new-agent")
        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value=new_registry):
                with patch.object(viz_agents, "_pick_default", return_value="old-agent"):
                    _refresh_agents_if_stale(ttl_seconds=45.0)

        self.assertIn("new-agent", viz_agents.AGENTS)
        self.assertIn("old-agent", viz_agents.AGENTS)

    def test_rescan_called_exactly_once_past_ttl(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = _agents("alpha")
        viz_agents.DEFAULT_AGENT = "alpha"

        discovered = _agents("alpha", "beta")
        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value=discovered) as mock_d:
                with patch.object(viz_agents, "_pick_default", return_value="alpha"):
                    _refresh_agents_if_stale(ttl_seconds=45.0)

        mock_d.assert_called_once()

    def test_cache_timestamp_updated_after_rescan(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = _agents("alpha")
        viz_agents.DEFAULT_AGENT = "alpha"

        now_val = 12345.0
        discovered = _agents("alpha")
        with patch.object(viz_agents.time, "monotonic", return_value=now_val):
            with patch.object(viz_agents, "discover_agents", return_value=discovered):
                with patch.object(viz_agents, "_pick_default", return_value="alpha"):
                    _refresh_agents_if_stale(ttl_seconds=45.0)

        self.assertEqual(viz_agents._AGENT_CACHE_TS, now_val)


# ---------------------------------------------------------------------------
# c. own_only mode — never re-scans regardless of elapsed time
# ---------------------------------------------------------------------------

class TestOwnOnlyModeNeverRescans(_RefreshBase):
    """In own_only mode (no snapshot root), _refresh_agents_if_stale never calls discover_agents."""

    def test_own_only_no_rescan_even_stale(self):
        viz_agents._AGENT_STARTUP_MODE = "own_only"
        # Timestamp is zero — maximally stale; TTL=0 forces expiry on any other mode.
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = {"default": _agent_entry("default", "/explicit/latest.db")}
        viz_agents.DEFAULT_AGENT = "default"

        with patch.object(viz_agents.time, "monotonic", return_value=9999.0):
            with patch.object(viz_agents, "discover_agents") as mock_discover:
                _refresh_agents_if_stale(ttl_seconds=0.0)

        mock_discover.assert_not_called()
        # Registry unchanged.
        self.assertEqual(
            viz_agents.AGENTS["default"]["snapshot"], "/explicit/latest.db"
        )

    def test_own_only_registry_unchanged(self):
        original = {"default": _agent_entry("default", "/my/latest.db")}
        viz_agents._AGENT_STARTUP_MODE = "own_only"
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = original
        viz_agents.DEFAULT_AGENT = "default"

        with patch.object(viz_agents.time, "monotonic", return_value=99999.0):
            _refresh_agents_if_stale(ttl_seconds=0.0)

        self.assertEqual(viz_agents.AGENTS, original)


# ---------------------------------------------------------------------------
# d. Refresh raises — last-good registry retained; no exception out
# ---------------------------------------------------------------------------

class TestRefreshFailureSafe(_RefreshBase):
    """When the refresh throws, the last-good registry is preserved."""

    def test_exception_keeps_last_good_no_raise(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_CACHE_TS = 0.0
        last_good = _agents("last-good-agent")
        viz_agents.AGENTS = last_good
        viz_agents.DEFAULT_AGENT = "last-good-agent"

        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(
                viz_agents, "discover_agents", side_effect=RuntimeError("disk error")
            ):
                try:
                    _refresh_agents_if_stale(ttl_seconds=0.0)
                except Exception as exc:
                    self.fail(f"_refresh_agents_if_stale raised unexpectedly: {exc}")

        self.assertIn("last-good-agent", viz_agents.AGENTS)
        self.assertNotIn("new-agent", viz_agents.AGENTS)
        # Anti-hammering: the except block bumps the cache TS so the next retry
        # waits a full TTL. Without this assertion, deleting that bump would
        # leave the test green (the gap the reviewer flagged).
        self.assertEqual(viz_agents._AGENT_CACHE_TS, 1000.0)

    def test_exception_in_merge_keeps_last_good(self):
        """Failure in _merge_config_over_discovered also keeps the last-good registry."""
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_STARTUP_CONFIG = "/fake/agents.json"
        viz_agents._AGENT_CACHE_TS = 0.0
        last_good = _agents("stable-agent")
        viz_agents.AGENTS = last_good
        viz_agents.DEFAULT_AGENT = "stable-agent"

        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value=_agents("found")):
                with patch.object(
                    viz_agents,
                    "_merge_config_over_discovered",
                    side_effect=ValueError("bad config"),
                ):
                    try:
                        _refresh_agents_if_stale(ttl_seconds=0.0)
                    except Exception as exc:
                        self.fail(f"_refresh_agents_if_stale raised unexpectedly: {exc}")

        self.assertIn("stable-agent", viz_agents.AGENTS)
        self.assertEqual(viz_agents._AGENT_CACHE_TS, 1000.0)

    def test_empty_discover_in_discover_mode_keeps_last_good(self):
        """An empty scan while the registry holds seats is a transient failure (or a refused
        root, which every open reports per seat): keep last-good and bump the timestamp."""
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_STARTUP_CONFIG = "/fake/agents.json"
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = _agents("discovered-only-agent")
        viz_agents.DEFAULT_AGENT = "discovered-only-agent"
        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value={}):
                with patch.object(
                    viz_agents, "_merge_config_over_discovered", return_value=({}, "")
                ):
                    _refresh_agents_if_stale(ttl_seconds=0.0)
        self.assertIn("discovered-only-agent", viz_agents.AGENTS)
        self.assertEqual(viz_agents.DEFAULT_AGENT, "discovered-only-agent")
        self.assertEqual(viz_agents._AGENT_CACHE_TS, 1000.0)


# ---------------------------------------------------------------------------
# e. discover mode, no config — rescans; new seat picked up
# ---------------------------------------------------------------------------

class TestDiscoverNoConfigMode(_RefreshBase):
    """In discover mode without a config, the root is rescanned on TTL expiry."""

    def test_rescan_picks_up_new_seat(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_CACHE_TS = 0.0
        # Simulates the initial fallback: a "default" sentinel agent.
        viz_agents.AGENTS = {"default": _agent_entry("default")}
        viz_agents.DEFAULT_AGENT = "default"

        newly_found = _agents("ariadne-calvino")
        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value=newly_found):
                with patch.object(viz_agents, "_pick_default", return_value="ariadne-calvino"):
                    _refresh_agents_if_stale(ttl_seconds=0.0)

        self.assertIn("ariadne-calvino", viz_agents.AGENTS)
        self.assertEqual(viz_agents.DEFAULT_AGENT, "ariadne-calvino")

    def test_registry_kept_when_still_nothing_found(self):
        """If discovery still returns empty, the fallback sentinel is preserved."""
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_CACHE_TS = 0.0
        sentinel = {"default": _agent_entry("default")}
        viz_agents.AGENTS = sentinel
        viz_agents.DEFAULT_AGENT = "default"

        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value={}):
                _refresh_agents_if_stale(ttl_seconds=0.0)

        self.assertEqual(viz_agents.AGENTS, sentinel)
        self.assertEqual(viz_agents.DEFAULT_AGENT, "default")


# ---------------------------------------------------------------------------
# f. discover mode with a config — both discover + merge fire on TTL expiry
# ---------------------------------------------------------------------------

class TestDiscoverMergeMode(_RefreshBase):

    def test_discover_and_merge_called_past_ttl(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_STARTUP_CONFIG = "/fake/agents.json"
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = _agents("old")
        viz_agents.DEFAULT_AGENT = "old"

        merged = _agents("old", "new-merged")
        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value=_agents("old")) as mock_d:
                with patch.object(
                    viz_agents, "_merge_config_over_discovered", return_value=(merged, "old")
                ) as mock_m:
                    _refresh_agents_if_stale(ttl_seconds=0.0)

        mock_d.assert_called_once()
        mock_m.assert_called_once_with(_agents("old"), "/fake/agents.json")
        self.assertIn("new-merged", viz_agents.AGENTS)

    def test_discover_not_called_within_ttl_in_merge_mode(self):
        viz_agents._AGENT_STARTUP_MODE = "discover"
        viz_agents._AGENT_STARTUP_CONFIG = "/fake/agents.json"
        # Cache fresh: 10s ago, TTL=45s.
        viz_agents._AGENT_CACHE_TS = 990.0
        viz_agents.AGENTS = _agents("old")
        viz_agents.DEFAULT_AGENT = "old"

        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents") as mock_d:
                _refresh_agents_if_stale(ttl_seconds=45.0)

        mock_d.assert_not_called()


# ---------------------------------------------------------------------------
# g. config mode — _load_config called; discover_agents NOT called
# ---------------------------------------------------------------------------

class TestConfigMode(_RefreshBase):

    def test_config_mode_calls_load_config_and_keeps_only_named_seats_of_the_root(self):
        viz_agents._AGENT_STARTUP_MODE = "config"
        viz_agents._AGENT_STARTUP_CONFIG = "/my/agents.json"
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = _agents("old")
        viz_agents.DEFAULT_AGENT = "old"

        on_root = _agents("config-reloaded", "unnamed")
        named = _agents("config-reloaded")
        with patch.object(viz_agents.time, "monotonic", return_value=1000.0):
            with patch.object(viz_agents, "discover_agents", return_value=on_root):
                with patch.object(
                    viz_agents, "_load_config", return_value=(named, "config-reloaded")
                ) as mock_lc:
                    _refresh_agents_if_stale(ttl_seconds=0.0)

        mock_lc.assert_called_once_with("/my/agents.json")
        self.assertIn("config-reloaded", viz_agents.AGENTS)
        self.assertNotIn("unnamed", viz_agents.AGENTS)
        self.assertEqual(viz_agents.DEFAULT_AGENT, "config-reloaded")


# ---------------------------------------------------------------------------
# h. Uninitialized mode ("") — no-op
# ---------------------------------------------------------------------------

class TestUninitializedMode(_RefreshBase):

    def test_empty_mode_is_noop(self):
        viz_agents._AGENT_STARTUP_MODE = ""
        viz_agents._AGENT_CACHE_TS = 0.0
        viz_agents.AGENTS = _agents("existing")
        viz_agents.DEFAULT_AGENT = "existing"

        with patch.object(viz_agents.time, "monotonic", return_value=9999.0):
            with patch.object(viz_agents, "discover_agents") as mock_d:
                _refresh_agents_if_stale(ttl_seconds=0.0)

        mock_d.assert_not_called()
        self.assertIn("existing", viz_agents.AGENTS)


if __name__ == "__main__":
    unittest.main()
