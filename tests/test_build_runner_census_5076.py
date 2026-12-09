"""#5076 item 3: a census keeps the `src/build/` row of test-map.json complete.

The row's note says "The list is a floor, not a census: a new test that runs the build adds
itself here." Nothing enforced that, and a new build-running test that forgot the row was not
selected when `src/build/` changed (dev went red after #5071). This file enforces it:

  * census(): scan every `tests/test_*.py` for the ways a test can start a build.
  * Every hit is either matched by the row's `test_globs` (the REAL map, glob semantics as the
    selector uses them) or listed in EXCLUSIONS below with a reason read from the file.
  * A stale exclusion (file gone, no longer a hit, or now in the row) fails, so the list cannot rot.
  * A planted control proves the census can find something.

A text search cannot see a build started through another wrapper or a path assembled at runtime.
`build_installed_layout` (tools/engramd_a6_latency.py) taught that: three tests built the plugin
through it, named none of the first three patterns, and sat outside the row until a hand read
found them. The pattern list is a floor too: a new way to start a build adds its pattern here.

The census looks for tests that START a build. A test that imports `src/build/engine` code and calls
it in-process without building (an engine step or flow unit test) is not a hit here; whether such a
test is selected for a `src/build/` change is the import-graph layer's job, not this row's.

This file joins the guard set of PR-MERGE-POLICY "Owner merge" item 4, because a new test file
elsewhere does not select it.

Stdlib + pytest only.
"""

from __future__ import annotations

import copy
import glob
import json
import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO / "tests"
MAP_PATH = REPO / "src" / "engram" / "packaging" / "test-map.json"
ROW_PREFIX = "src/build/"
SELF = "tests/test_build_runner_census_5076.py"

# Each pattern is one way a test can start a build (or call the build in-process).
PATTERNS = [
    r"build-plugin\.sh",  # the build wrapper script (tools/build-plugin.sh -> src/build/build-plugin.sh)
    r"tools[./]engine[./]cli\b",  # the engine CLI module: `python -m tools.engine.cli`, dotted import, or tools/engine/cli.py
    r"build_plugin\(",  # the engine's in-process build function (tools.engine.build.build_plugin)
    r"build_installed_layout\(",  # tools/engramd_a6_latency.py: runs build-plugin.sh into a scratch dir
    r"from tools\.engine import [^\n]*\bcli\b",  # in-process engine CLI (cli.main / build_command)
    r"(?<!un)install-local-marketplace\.sh",  # the installer; it runs the build unless --skip-build
]
_COMPILED = [re.compile(p) for p in PATTERNS]

# Hits that are not in the src/build/ row, each with the reason read from the file's matching lines.
# A key that is no longer a hit, no longer a file, or now in the row fails test_2 below.
# Line numbers in the reasons are as read when each entry was written. Nothing checks them and they
# will drift; the reason text is what a reader should re-check.
EXCLUSIONS = {
    # The census file names every pattern, so it matches itself. Excluded explicitly, not by accident.
    SELF: "this census names the patterns in order to search for them; it starts no build",
    # --- from #5082's 11 (each re-read) ---
    "tests/test_bootstrap_fresh_db.py": "prose: one comment (line 630) names build-plugin.sh",
    "tests/test_development_md_node_id_excludes_sync.py": "prose: a docstring (line 83) names build-plugin.sh as an EXCLUDES item",
    "tests/test_hook_emitter_path_resolution.py": "prose: a comment (line 129) names the build-plugin.sh output",
    "tests/test_plugin_manifest_import_sync.py": "prose and comments only: it mirrors build-plugin.sh's copy rules in Python and never runs the script",
    "tests/test_readme_agent_no_mode_4255.py": "reads the README's fenced blocks that contain build-plugin.sh as text (lines 186-187); starts no build",
    "tests/test_tier_build_filter.py": "comments only: its predicate mirrors build-plugin.sh logic in Python",
    "tests/test_engramd_a6_layout_timeout_3755.py": "stub: build_installed_layout is monkeypatched to a fake_build that raises TimeoutExpired (line 135)",
    "tests/test_install_local_marketplace.py": "installer runs use --skip-build, or a stub tools/build-plugin.sh in a scratch repo (lines 616-631, 1870, 3171)",
    "tests/test_resolve_runtime_dir_plugin.py": "comments and docstrings: it builds a plugin tree by hand that mirrors build-plugin.sh's layout",
    "tests/test_run_touched_tests.py": "stub: lines 751-772 use tools/build-plugin.sh as a symlinked path in a scratch repo for the selector; no build runs",
    "tests/test_tiers_manifest.py": "the BUILD_PLUGIN_SH constant (line 113) is defined and never used; the file reads tiers.json and walks source dirs",
    # --- new hits from the added patterns ---
    "tests/test_engine_engram_home_6c_3863.py": "imports the engine CLI for ENGRAM_HOME refusal cells: cli._build_ctx_from_env and cli.main(['plan'/'run'.., 'upgrade']) return 1 before any step runs",
    "tests/test_engram_home_parity_3863.py": "imports the engine CLI for the same refusal cells (cli._build_ctx_from_env, cli.main(['plan', 'upgrade']) == 1); no build",
    "tests/test_claude_config_diff_4628.py": (
        "test_c8_codex_target_takes_no_snapshot runs a real codex-target build through the installer "
        "(no --skip-build), but asserts only absences (no claude-config line, no install-backups, no cc dir) "
        "and not the exit code, so a src/build/ change cannot redden it; its other installer call uses "
        "--skip-build and a fake tree. If it ever asserts on the build itself, move it into the row"
    ),
    "tests/test_launchers_relative_engram_home_3863.py": "probes the installer with --skip-build (line 344)",
    "tests/test_install_sh_4097.py": "writes a stub install-local-marketplace.sh into a sandbox (line 127); the real installer does not run",
    "tests/test_install_sh_sandbox_4097.py": "docstrings and a deploy_tag import; its installer is a sandbox stub that logs argv as market-args",
    "tests/test_never_clobber_contract.py": "reads the installer's text for a static write-site scan; never runs it",
    "tests/test_prose_tail_6c_venv.py": "reads the installer's text for expected log lines (line 44); never runs it",
    "tests/test_install_selfcheck_stat_4299.py": "the name appears only in expected FAIL message strings (lines 196-217)",
    "tests/test_set_forum_url_3557.py": "a comment (line 466) names the installer; the test calls set_forum_url on a config file",
}


def census(tests_dir: Path) -> set[str]:
    """Names (`tests/<file>`) of every `test_*.py` under tests_dir that matches a build entry pattern."""
    hits = set()
    for path in sorted(Path(tests_dir).glob("test_*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(p.search(text) for p in _COMPILED):
            hits.add(f"tests/{path.name}")
    return hits


def row_globs(test_map: dict) -> list[str]:
    rows = [r for r in test_map["mappings"] if r.get("path_prefix_or_glob") == ROW_PREFIX]
    assert len(rows) == 1, f"expected exactly one {ROW_PREFIX} row in test-map.json, found {len(rows)}"
    return rows[0]["test_globs"]


def row_files(test_map: dict, repo_root: Path) -> set[str]:
    """The files the row selects: the same glob expansion the selector does (glob.glob under repo_root)."""
    out = set()
    for g in row_globs(test_map):
        for m in glob.glob(os.path.join(str(repo_root), g)):
            out.add(os.path.relpath(m, str(repo_root)).replace(os.sep, "/"))
    return out


def unaccounted(tests_dir: Path, test_map: dict, repo_root: Path, exclusions: dict) -> list[str]:
    return sorted(census(tests_dir) - row_files(test_map, repo_root) - set(exclusions))


REAL_MAP = json.loads(MAP_PATH.read_text(encoding="utf-8"))


def test_1_every_build_running_test_is_in_the_row_or_excluded_with_a_reason():
    missing = unaccounted(TESTS_DIR, REAL_MAP, REPO, EXCLUSIONS)
    assert not missing, (
        "tests that start a build are in neither place: "
        + ", ".join(missing)
        + " -- add it to the src/build/ row of test-map.json, or to EXCLUSIONS with a reason"
    )


def test_2_every_exclusion_is_a_real_file_and_still_a_hit_and_not_in_the_row():
    hits = census(TESTS_DIR)
    in_row = row_files(REAL_MAP, REPO)
    stale = []
    for name, reason in sorted(EXCLUSIONS.items()):
        if not (REPO / name).is_file():
            stale.append(f"{name}: no such file")
        elif name not in hits:
            stale.append(f"{name}: no longer matches any pattern")
        elif name in in_row:
            stale.append(f"{name}: now in the src/build/ row")
        elif not reason.strip():
            stale.append(f"{name}: empty reason")
    assert not stale, "stale EXCLUSIONS entries (remove them): " + "; ".join(stale)


def test_3_planted_control_a_fake_build_runner_in_neither_place_is_reported(tmp_path):
    (tmp_path / "test_fake_runs_build.py").write_text(
        'import subprocess\nsubprocess.run(["bash", "tools/build-plugin.sh"])\n', encoding="utf-8"
    )
    (tmp_path / "test_innocent.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    assert census(tmp_path) == {"tests/test_fake_runs_build.py"}
    assert unaccounted(tmp_path, REAL_MAP, tmp_path, {}) == ["tests/test_fake_runs_build.py"]
    # ...and listing it in EXCLUSIONS accounts for it.
    assert unaccounted(tmp_path, REAL_MAP, tmp_path, {"tests/test_fake_runs_build.py": "x"}) == []


def test_4_every_pattern_matches_a_planted_line(tmp_path):
    samples = [
        "bash tools/build-plugin.sh --tier dev",
        "python3 -m tools.engine.cli build",
        "build_plugin(out)",
        "tool.build_installed_layout(d)",
        "from tools.engine import flows, cli",
        "bash tools/install-local-marketplace.sh --skip-add",
    ]
    assert len(samples) == len(PATTERNS)
    for pat, line in zip(_COMPILED, samples):
        assert pat.search(line), f"pattern {pat.pattern!r} misses its own sample"
    assert not any(p.search("tools/uninstall-local-marketplace.sh") for p in _COMPILED)
    # the CLI pattern also catches the path form of the module
    assert _COMPILED[1].search("python3 tools/engine/cli.py build")


def test_5_dropping_one_row_entry_from_a_copy_of_the_map_is_reported():
    m = copy.deepcopy(REAL_MAP)
    row = [r for r in m["mappings"] if r.get("path_prefix_or_glob") == ROW_PREFIX][0]
    victim = "tests/test_engine_unit.py"
    assert victim in row["test_globs"], "victim must be a row entry"
    row["test_globs"].remove(victim)
    # Compare against the unmodified map, so a real violation elsewhere in the tree reddens
    # test_1 only and a red test_5 still means "the copy-of-the-map control broke" (#5130).
    before = set(unaccounted(TESTS_DIR, REAL_MAP, REPO, EXCLUSIONS))
    after = set(unaccounted(TESTS_DIR, m, REPO, EXCLUSIONS))
    # Dropping a row entry can only add to the unaccounted set, never remove from it.
    assert before <= after
    assert after - before == {victim}
    # Trade-off: a census that ignores EXCLUSIONS, or reports an extra hit, no longer reddens this
    # cell (the difference cancels it). test_1 and test_3 cover those; this cell guards the map.
