"""Tests for the drowsiness-display-levels change (cj_0054 / 2026-05-12).

Per design directive (cj_0054): hide raw drowsiness percentages below the urgent
threshold; show level words only ("refreshed" / "energetic" / "a little
drowsy"). At or above urgent, render the raw percentage. Thresholds are
configurable per context-window mode (200K vs 1M defaults differ; 200K
needs more buffer for nap headroom).

These tests exercise the level-mapping function and the format_drowsiness
renderer at every threshold boundary, for both 1M and 200K mode defaults.

TestCeilingOverride covers the new cadence.drowsiness_ceiling_tokens
single-value path plus the one-upgrade-cycle migration fallback from
cadence.drowsiness_ceiling_max (the #314 per-mode shape). The bool-subclass-
int regression tests are preserved — they guard against isinstance(True, int)
returning True and clamping the ceiling to 1, producing astronomical
usage_pct from the first token of every session.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Make the hook module importable.
HOOKS_DIR = Path(__file__).parent.parent / "src" / "engram" / "hooks" / "claude"
sys.path.insert(0, str(HOOKS_DIR))

import context_tracker as ct


class TestDrowsinessLevelMapping(unittest.TestCase):
    """Boundary tests for drowsiness_level()."""

    def setUp(self):
        self.th_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        self.th_200k = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["200k"]

    def test_1m_refreshed_range(self):
        """1M: 0.00–0.4999 should map to 'refreshed'."""
        for pct in [0.0, 0.10, 0.30, 0.49, 0.4999]:
            self.assertEqual(ct.drowsiness_level(pct, self.th_1m), "refreshed",
                             msg=f"pct={pct} should be 'refreshed' in 1m mode")

    def test_1m_energetic_range(self):
        """1M: 0.50–0.7999 should map to 'energetic'."""
        for pct in [0.50, 0.65, 0.75, 0.79, 0.7999]:
            self.assertEqual(ct.drowsiness_level(pct, self.th_1m), "energetic",
                             msg=f"pct={pct} should be 'energetic' in 1m mode")

    def test_1m_a_little_drowsy_range(self):
        """1M: 0.80–0.8999 should map to 'a little drowsy'."""
        for pct in [0.80, 0.85, 0.89, 0.8999]:
            self.assertEqual(ct.drowsiness_level(pct, self.th_1m), "a little drowsy",
                             msg=f"pct={pct} should be 'a little drowsy' in 1m mode")

    def test_1m_needs_a_nap_range(self):
        """1M: 0.90+ should map to 'needs a nap'."""
        for pct in [0.90, 0.95, 0.99, 1.0, 1.5]:
            self.assertEqual(ct.drowsiness_level(pct, self.th_1m), "needs a nap",
                             msg=f"pct={pct} should be 'needs a nap' in 1m mode")

    def test_200k_thresholds_lower_than_1m(self):
        """200K mode urgent threshold is below 1M's, leaving more nap headroom."""
        self.assertLess(
            self.th_200k["urgent_at_or_above"],
            self.th_1m["urgent_at_or_above"],
            "200K should reach urgent earlier (lower pct) than 1M for nap-headroom",
        )

    def test_200k_boundary_85_is_needs_nap(self):
        """200K: 0.85+ should be 'needs a nap' (urgent threshold is 0.85, not 0.90)."""
        self.assertEqual(ct.drowsiness_level(0.85, self.th_200k), "needs a nap")
        # And 0.84 should still be 'a little drowsy'
        self.assertEqual(ct.drowsiness_level(0.84, self.th_200k), "a little drowsy")

    def test_custom_thresholds(self):
        """drowsiness_level honours custom threshold dicts."""
        custom = {
            "refreshed_below":       0.30,
            "energetic_below":       0.60,
            "a_little_drowsy_below": 0.80,
            "urgent_at_or_above":    0.80,
        }
        self.assertEqual(ct.drowsiness_level(0.29, custom), "refreshed")
        self.assertEqual(ct.drowsiness_level(0.30, custom), "energetic")
        self.assertEqual(ct.drowsiness_level(0.59, custom), "energetic")
        self.assertEqual(ct.drowsiness_level(0.60, custom), "a little drowsy")
        self.assertEqual(ct.drowsiness_level(0.79, custom), "a little drowsy")
        self.assertEqual(ct.drowsiness_level(0.80, custom), "needs a nap")


class TestFormatDrowsinessOutput(unittest.TestCase):
    """End-to-end tests for format_drowsiness()."""

    def _usage(self, pct, mode="1m"):
        limit = 807_500 if mode == "1m" else 152_000
        return {
            "usage_pct": pct,
            "estimated_tokens": int(limit * pct),
            "context_limit": limit,
            "mode": mode,
        }

    @patch("context_tracker.os.path.exists")
    def test_refreshed_hides_percentage(self, exists_mock):
        """Below the refreshed_below threshold, only the level word should appear."""
        exists_mock.return_value = False  # no loop-mode marker
        out = ct.format_drowsiness(self._usage(0.30, mode="1m"))
        self.assertIn("refreshed", out)
        self.assertNotIn("30%", out)
        self.assertNotIn("0.30", out)

    @patch("context_tracker.os.path.exists")
    def test_energetic_hides_percentage(self, exists_mock):
        """Below energetic_below, only the level word should appear."""
        exists_mock.return_value = False
        out = ct.format_drowsiness(self._usage(0.65, mode="1m"))
        self.assertIn("energetic", out)
        self.assertNotIn("65%", out)

    @patch("context_tracker.os.path.exists")
    def test_a_little_drowsy_has_level_plus_warning(self, exists_mock):
        """At a_little_drowsy threshold, level word + warning text (no percentage)."""
        exists_mock.return_value = False
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            out = ct.format_drowsiness(self._usage(0.85, mode="1m"))
        self.assertIn("a little drowsy", out)
        self.assertIn("Plan a nap soon", out)
        self.assertNotIn("85%", out)

    @patch("context_tracker.os.path.exists")
    def test_needs_a_nap_shows_percentage(self, exists_mock):
        """At urgent threshold, percentage is shown explicitly (calibration signal)."""
        exists_mock.return_value = False
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            out = ct.format_drowsiness(self._usage(0.92, mode="1m"))
        self.assertIn("needs a nap", out)
        self.assertIn("92%", out)
        self.assertIn("Stop current work", out)

    @patch("context_tracker.os.path.exists")
    def test_200k_mode_urgent_at_85(self, exists_mock):
        """200K mode: urgent fires at 85% not 90% (more nap-headroom buffer)."""
        exists_mock.return_value = False
        out = ct.format_drowsiness(self._usage(0.85, mode="200k"))
        self.assertIn("needs a nap", out)
        self.assertIn("85%", out)

    @patch("context_tracker.os.path.exists")
    def test_loop_mode_below_urgent_hides_percentage(self, exists_mock):
        """Loop mode + below urgent: calm level word, no percentage, no loop annotation."""
        exists_mock.return_value = True  # loop-mode marker exists
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            out = ct.format_drowsiness(self._usage(0.65, mode="1m"))
        self.assertIn("energetic", out)
        self.assertNotIn("65%", out)
        self.assertNotIn("loop mode", out)
        self.assertNotIn("compaction", out)

    @patch("context_tracker.os.path.exists")
    def test_loop_mode_at_urgent_shows_percentage(self, exists_mock):
        """Loop mode + urgent: percentage shown, past-burst-capture directive
        (Lei's 2026-08-16 revision — capture the COMPLETED burst, not the
        in-flight one), no 'compaction will auto-fire'.
        """
        exists_mock.return_value = True
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            out = ct.format_drowsiness(self._usage(0.93, mode="1m"))
        self.assertIn("93%", out)
        self.assertIn("loop mode", out)
        self.assertIn("compaction", out)
        self.assertIn("capture the LAST one", out, msg="must instruct capture of the PAST/completed burst")
        self.assertNotIn("needs a nap", out)
        self.assertNotIn("compaction will auto-fire", out)

    @patch("context_tracker.os.path.exists")
    def test_loop_mode_urgent_banner_instructs_past_burst_capture(self, exists_mock):
        """WS4 revision (Lei, 2026-08-16): the urgent loop-mode banner must
        instruct capture of the PAST/completed burst, not the in-flight one —
        assert on a distinctive marker string, not on length.
        """
        exists_mock.return_value = True
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            out = ct.format_drowsiness(self._usage(0.93, mode="1m"))
        self.assertIn(
            "BEFORE starting this burst, capture the LAST one", out,
            msg="banner must point at the completed burst, not protect the in-flight one",
        )
        self.assertIn("lost at the boundary, not deferred", out)
        self.assertNotIn("nap ONCE", out, msg="old current-burst-protection wording must be gone")

    def _urgent_banner(self, exists_mock, loop):
        exists_mock.return_value = loop
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            return ct.format_drowsiness(self._usage(0.93, mode="1m"))

    def _assert_nap_order(self, out):
        """Contract: both urgent banners name the nap order, checkpoint first,
        then the warm briefing, and state the consequence of the wrong order."""
        self.assertIn("engram-nap skill", out)
        self.assertIn("engram_checkpoint", out)
        self.assertIn("warm briefing", out)
        # Pin the order inside the nap instruction itself: in the text after the
        # first "engram-nap skill", the checkpoint is named before the first
        # "warm briefing". (Not against the LAST "warm briefing": the non-loop
        # consequence sentence names the briefing after the checkpoint whatever
        # the instruction says.)
        after_skill = out[out.index("engram-nap skill"):]
        self.assertIn("engram_checkpoint", after_skill)
        self.assertIn("warm briefing", after_skill)
        self.assertLess(
            after_skill.index("engram_checkpoint"), after_skill.index("warm briefing"),
            msg="the nap instruction must name engram_checkpoint before the warm-briefing rewrite",
        )
        self.assertIn("refuse", out, msg="the consequence of the wrong order must be stated")

    @patch("context_tracker.os.path.exists")
    def test_loop_mode_urgent_banner_names_nap_order(self, exists_mock):
        """Loop urgent banner: checkpoint first, then warm briefing; a briefing
        written before the checkpoint makes the automatic compaction refuse."""
        self._assert_nap_order(self._urgent_banner(exists_mock, loop=True))

    @patch("context_tracker.os.path.exists")
    def test_non_loop_urgent_banner_names_nap_order(self, exists_mock):
        """Non-loop urgent banner: same order, and no briefing-first step
        before the nap step."""
        out = self._urgent_banner(exists_mock, loop=False)
        self._assert_nap_order(out)
        self.assertIn("needs a nap", out)
        self.assertNotIn(
            "warm briefing", out[: out.index("engram-nap skill")],
            msg="the old briefing-first step must be gone",
        )

    @patch("context_tracker.os.path.exists")
    def test_loop_mode_below_urgent_is_bare_level_word(self, exists_mock):
        """Below urgent in loop mode, the banner is exactly the bare level
        word — identical to non-loop mode, no per-turn Stop-path enforcer to
        defer to anymore (that escalation is retired).
        """
        exists_mock.return_value = True  # loop-mode marker exists
        defaults_1m = ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"]
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=defaults_1m):
            out = ct.format_drowsiness(self._usage(0.65, mode="1m"))
        self.assertEqual(out, "[Drowsiness: energetic]")

    @patch("context_tracker.os.path.exists")
    def test_200k_a_little_drowsy_band(self, exists_mock):
        """200K mode: 0.70–0.8499 should render as 'a little drowsy' + warning."""
        exists_mock.return_value = False
        for pct in [0.70, 0.75, 0.80, 0.84]:
            usage = self._usage(pct, mode="200k")
            out = ct.format_drowsiness(usage)
            self.assertIn("a little drowsy", out, msg=f"pct={pct} 200K should be 'a little drowsy'")
            self.assertIn("Plan a nap soon", out, msg=f"pct={pct} 200K should warn 'Plan a nap soon'")
            self.assertNotIn(f"{int(pct*100)}%", out, msg=f"pct={pct} 200K should hide raw percentage")

    @patch("context_tracker.os.path.exists")
    def test_partial_config_gap_band_still_warns(self, exists_mock):
        """Round-2 blocker fix: when urgent > a_little_drowsy_below (partial config),
        the gap band must still fire the drowsy warning, not silently fall through
        to a bare level-word line. Round-3 label-accuracy fix: the banner shows
        the computed level word ('needs a nap' in this scenario, because pct=0.92
        is at or above a_little_drowsy_below=0.90), not a hardcoded string."""
        exists_mock.return_value = False
        # Simulate config that pushed urgent up to 0.95 but left a_little_drowsy at default 0.90.
        # At pct=0.92: urgent=False (<0.95), level="needs a nap" (>=0.90), so the
        # banner reads "needs a nap" with the drowsy-tier warning (not the urgent
        # multi-line block).
        mismatched_thresholds = {
            "refreshed_below":       0.50,
            "energetic_below":       0.80,
            "a_little_drowsy_below": 0.90,
            "urgent_at_or_above":    0.95,  # pushed up via partial config
        }
        with patch.object(ct, "_load_drowsiness_thresholds", return_value=mismatched_thresholds):
            usage = self._usage(0.92, mode="1m")
            out = ct.format_drowsiness(usage)
        self.assertIn("needs a nap", out, msg="Banner should reflect the computed level (round-3 label-accuracy fix)")
        self.assertIn("Plan a nap soon", out, msg="Gap-band must still fire drowsy warning, not swallow it silently")
        self.assertNotIn("Stop current work", out, msg="Should not fire urgent warning yet — we're below urgent_at_or_above")
        self.assertNotIn("92%", out, msg="Raw percentage should still be hidden below urgent_at_or_above")


class TestConfigOverride(unittest.TestCase):
    """Tests that config.json thresholds override defaults."""

    def test_config_override_replaces_defaults(self):
        """Custom thresholds in config.json should be used; defaults filled in for missing keys."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, "config.json")
            with open(config_path, "w") as f:
                json.dump(
                    {
                        "drowsiness_display": {
                            "1m": {
                                "refreshed_below": 0.40,
                                # energetic_below + a_little_drowsy_below + urgent_at_or_above
                                # left out — should fall back to defaults
                            }
                        }
                    },
                    f,
                )
            with patch.object(ct, "ENGRAM_HOME", tmp):
                th = ct._load_drowsiness_thresholds("1m")
            self.assertEqual(th["refreshed_below"], 0.40)
            self.assertEqual(th["energetic_below"], 0.80)  # default
            self.assertEqual(th["a_little_drowsy_below"], 0.90)  # default
            self.assertEqual(th["urgent_at_or_above"], 0.90)  # default

    def test_missing_config_returns_defaults(self):
        """No config.json → defaults."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(ct, "ENGRAM_HOME", tmp):
                th = ct._load_drowsiness_thresholds("1m")
            self.assertEqual(th, ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"])

    def test_malformed_config_returns_defaults(self):
        """Malformed config.json → defaults (no exception)."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, "config.json")
            with open(config_path, "w") as f:
                f.write("{ this is not json")
            with patch.object(ct, "ENGRAM_HOME", tmp):
                th = ct._load_drowsiness_thresholds("1m")
            self.assertEqual(th, ct.DEFAULT_DROWSINESS_THRESHOLDS_BY_MODE["1m"])


class TestCeilingOverride(unittest.TestCase):
    """Tests for _read_drowsiness_ceiling_tokens and compute_ceiling.

    Mirrors TestConfigOverride pattern: tempfile.TemporaryDirectory +
    patch.object(ct, "ENGRAM_HOME", tmp).

    Also resets the module-level _migration_notice_emitted flag before each
    test so migration-notice tests don't bleed into each other.

    FALLBACK: when no cadence config is present, compute_ceiling returns
    HARDCODED_FALLBACK_CEILING (152_000).
    """

    FALLBACK = ct.HARDCODED_FALLBACK_CEILING  # 152_000

    def setUp(self):
        # Reset the one-time-emit flag so each test starts clean.
        ct._migration_notice_emitted = False

    def _write_config(self, tmp: str, cadence: dict) -> None:
        config_path = os.path.join(tmp, "config.json")
        with open(config_path, "w") as f:
            json.dump({"cadence": cadence}, f)

    # ── Path 1: new single-value field ────────────────────────────────────────

    def test_new_field_returns_value(self):
        """cadence.drowsiness_ceiling_tokens present → compute_ceiling returns it."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": 600_000})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, 600_000)

    def test_new_field_no_migration_notice(self):
        """When new field is present, no migration notice is emitted."""
        import io
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": 600_000})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                    ct.compute_ceiling()
                    self.assertEqual(mock_err.getvalue(), "")

    # ── Path 2: migration fallback from #314 per-mode shape ──────────────────

    def test_migration_fallback_prefers_1m(self):
        """cadence.drowsiness_ceiling_max present (no new field) → uses 1m value."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_max": {"1m": 500_000, "200k": None}})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, 500_000)

    def test_migration_fallback_emits_notice_once(self):
        """Migration fallback emits a one-time stderr notice."""
        import io
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_max": {"1m": 500_000}})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                    ct.compute_ceiling()
                    ct.compute_ceiling()  # second call — notice must NOT repeat
                    stderr_text = mock_err.getvalue()
        self.assertIn("drowsiness_ceiling_max is deprecated", stderr_text)
        # Notice appears exactly once (not twice).
        self.assertEqual(stderr_text.count("drowsiness_ceiling_max is deprecated"), 1)

    def test_migration_fallback_falls_through_to_200k(self):
        """When 1m value is null, migration falls back to 200k value."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_max": {"1m": None, "200k": 140_000}})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, 140_000)

    def test_new_field_takes_precedence_over_legacy(self):
        """When both new field and legacy map exist, new field wins."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {
                "drowsiness_ceiling_tokens": 700_000,
                "drowsiness_ceiling_max": {"1m": 500_000},
            })
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, 700_000)

    # ── Path 3: hardcoded fallback ────────────────────────────────────────────

    def test_no_config_returns_hardcoded_fallback(self):
        """No config.json present → compute_ceiling returns HARDCODED_FALLBACK_CEILING."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK)

    def test_empty_cadence_returns_hardcoded_fallback(self):
        """Empty cadence block → compute_ceiling returns HARDCODED_FALLBACK_CEILING."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK)

    def test_missing_field_notice_emitted_once(self):
        """No usable ceiling config → one-time notice asking user to set the field."""
        import io
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(ct, "ENGRAM_HOME", tmp):
                with patch("sys.stderr", new_callable=io.StringIO) as mock_err:
                    ct.compute_ceiling()
                    ct.compute_ceiling()  # second call — notice must NOT repeat
                    stderr_text = mock_err.getvalue()
        self.assertIn("drowsiness_ceiling_tokens is not set", stderr_text)
        self.assertEqual(stderr_text.count("drowsiness_ceiling_tokens is not set"), 1)

    # ── Bool-subclass-int regression tests (preserved from #314) ─────────────

    def test_bool_true_rejected(self):
        """bool True (int subclass, value=1) must be rejected as a ceiling value.

        Regression test for the Blocker: before the fix, isinstance(True, int)
        returned True, so the config reader returned True (= 1), and the
        ceiling was set to 1, producing astronomical usage_pct from the
        first token of every session.
        """
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": True})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK,
                         "True must be rejected — bool is not a valid int ceiling")

    def test_bool_false_rejected(self):
        """bool False (int subclass, value=0) must be rejected — not treated as int 0."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": False})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK,
                         "False must be rejected — bool is not a valid int ceiling")

    def test_negative_int_rejected(self):
        """Negative int → falls through to hardcoded fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": -1})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK)

    def test_string_rejected(self):
        """String value → falls through to hardcoded fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": "600000"})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK)

    def test_null_value_falls_through(self):
        """null config value → falls through to hardcoded fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write_config(tmp, {"drowsiness_ceiling_tokens": None})
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK)

    def test_cadence_block_wrong_type_no_crash(self):
        """cadence is a non-dict value → falls through gracefully, returns fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            config_path = os.path.join(tmp, "config.json")
            with open(config_path, "w") as f:
                json.dump({"cadence": "not_a_dict"}, f)
            with patch.object(ct, "ENGRAM_HOME", tmp):
                result = ct.compute_ceiling()
        self.assertEqual(result, self.FALLBACK)


class TestEstimateUsageModeDerivation(unittest.TestCase):
    """Direct coverage for the mode-derivation step in estimate_usage().

    estimate_usage() at hooks/claude/context_tracker.py:360 sets:
        mode = "200k" if ceiling <= 250_000 else "1m"

    End-to-end path through format_drowsiness is covered elsewhere; this class
    exercises the assignment itself by mocking compute_ceiling() and
    read_current_tokens() so the only live code path is the mode assignment.
    """

    def _call_with_ceiling(self, ceiling: int) -> dict:
        """Call estimate_usage() with a controlled ceiling and a non-zero token count."""
        with patch.object(ct, "compute_ceiling", return_value=ceiling):
            with patch.object(ct, "read_current_tokens", return_value=1000):
                return ct.estimate_usage()

    def test_200k_typical_ceiling(self):
        # 152_000 = post-safety-factor 200k ceiling
        result = self._call_with_ceiling(152_000)
        self.assertEqual(result["mode"], "200k")

    def test_200k_inclusive_boundary(self):
        # 250_000 is the inclusive boundary — still 200k
        result = self._call_with_ceiling(250_000)
        self.assertEqual(result["mode"], "200k")

    def test_1m_just_above_boundary(self):
        # 250_001 — first value that flips to 1m
        result = self._call_with_ceiling(250_001)
        self.assertEqual(result["mode"], "1m")

    def test_1m_typical_ceiling(self):
        # 807_500 = typical 1m mode ceiling after old safety factor
        result = self._call_with_ceiling(807_500)
        self.assertEqual(result["mode"], "1m")


if __name__ == "__main__":
    unittest.main()
