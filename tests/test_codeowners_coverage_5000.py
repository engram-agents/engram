"""#5000: every repo script the workflows run must be owned in CODEOWNERS, or named in a reasoned exclusion list.

tools/codeowners_coverage.py extracts the repo paths the workflows' `run:` blocks invoke, resolves each against .github/CODEOWNERS with GitHub's
semantics, and reports the ones nobody owns (default-deny), with the CODEOWNERS line to add. These are the contract cells, written before the
implementation (phase 1: the tool is a stub, so every cell is red by assertion).

C1  The real workflows (.github/workflows/ at abf13ea7) yield exactly a HAND-LISTED set of paths, with the workflow files that name each. The
    literal was built by reading every `run:` block, not by running a pattern over them; REFERENCES below says what was left out and why.
C2  The LAST matching rule wins: an ownerless rule after an owning one un-owns the path; the reverse order owns it. (S2: the pattern forms.)
C3  Default-deny: a referenced path with no matching rule and no exclusion is reported with the path, the workflow file, the line and the
    suggested line `/<path> @kepler-somnium @borges-funes`. A covered path and an excluded path are not reported.
C4  Planted control: a copy of the real workflows plus one added step `run: python3 tools/new_gate.py` reports exactly that path as newly
    uncovered, and nothing else changes against the unplanted copy.
C5  A workflows directory whose run blocks invoke nothing extractable raises EmptyExtractionError (main exits 2), never reports all-covered.
C6  Unreadable input: an unparseable workflow raises WorkflowParseError naming the file; a missing CODEOWNERS raises CodeownersMissingError
    naming it; main exits 2 for both.
C7  A stale exclusion (an EXCLUSIONS entry no workflow references) is reported and main exits 1.
C8  Invocation forms, one cell each: `python3 tools/a.py`, `"$VENV/bin/python3" tools/b.py`, `bash`, `sh`, `./tools/e.sh`, `tools/f.sh` run
    directly, `pytest tests/test_g.py`, `python3 -m pytest tests/test_h.py`, a later line of a multi-line `run: |`, a path after `&&`.
S1  (supplementary) A directory invocation is reported by extract_directory_invocations and is not a file reference.

C2-C8 and S1/S2 use synthetic directories under tmp_path. C1 and C4 read the real `.github/workflows/`. The command-line shape (`--repo-root`) and
the line number meaning (the line of the workflow file on which the path appears) are this file's reading of the contract; the handoff lists them.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "codeowners_coverage.py"
REAL_WORKFLOWS = ROOT / ".github" / "workflows"
REAL_CODEOWNERS = ROOT / ".github" / "CODEOWNERS"
OWNERS = "@kepler-somnium @borges-funes"


def _load():
    spec = importlib.util.spec_from_file_location("codeowners_coverage", TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # a dataclass in the module resolves its annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


cc = _load()


def _repo(tmp_path, workflows: dict[str, str], codeowners: str | None = f"/.github/ {OWNERS}\n") -> Path:
    """A synthetic repository: .github/workflows/<name> per entry, .github/CODEOWNERS when given, and every path the workflows name as an empty file."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name, text in workflows.items():
        (wf / name).write_text(text)
    if codeowners is not None:
        (tmp_path / ".github" / "CODEOWNERS").write_text(codeowners)
    return tmp_path


def _workflow(*run_lines: str) -> str:
    """A one-job workflow whose single step runs `run_lines` as a `run: |` block."""
    body = "\n".join(f"          {ln}" for ln in run_lines)
    return "name: w\non: pull_request\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - name: s\n        run: |\n" + body + "\n"


def _line_of(text: str, needle: str) -> int:
    """1-based number of the first line of `text` that contains `needle`."""
    for i, ln in enumerate(text.splitlines(), start=1):
        if needle in ln:
            return i
    raise AssertionError(f"{needle!r} not in the synthetic workflow")


def _run_main(argv):
    """main()'s exit code, whether it returns it or raises SystemExit."""
    try:
        return cc.main(argv)
    except SystemExit as e:
        return e.code


def _owners(rule):
    return rule[1] if rule else []


# ---------------------------------------------------------------------------------------------------------------------------------------
# C1: the real workflows, against a hand-listed literal.
#
# Built by reading each `run:` block of the eight workflows at abf13ea7. INCLUDED: a repo FILE the block executes or hands to pytest, in
# whatever form (`python3 X`, `bash X`, `pytest X`, `pytest X::node`, a path passed to `python -c "...pytest.main(argv)"` as an argument, a
# `git show "$SHA:X"` whose output the same block then runs, and a `tool_src = "X"` / `scanner_rel = "X"` string in a heredoc python that
# loads and executes it). Test files a workflow runs ARE in the domain (the design owner's ruling).
#
# LEFT OUT, and why:
#   * Comments (`# ...`) inside run blocks and workflow-level comments: not invocations. Examples: tools/scan-leaks.py (a symlink the
#     name-leak steps warn AGAINST using), src/forum/requirements.txt in prose, .github/ci/nightly_shards.py, tools/engram-generate-
#     tool-capability-index.py, src/engram/server.py, docs/internal/*.md and tests/data/truncating_writes_baseline_4380.txt in comments.
#   * `paths:`-style filters and path regexes that are DATA: the capidx-gate grep pattern (src/engram/server.py, src/engram/
#     tool_capability_index.txt, tools/engram-generate-tool-capability-index.py, tests/test_tool_capability_index.py, pr-checks.yml) and the
#     hooks-diff-check grep (src/engram/hooks/, hooks.json, tests/test_hooks_json_stdout_audit.py): these select changed files, they run nothing.
#   * `env:` values: ATTESTATION_PATH: .github/name-leak-roster.attestation.json (read as data, in two workflows).
#   * Echo / error / issue-body strings: docs/internal/name-leak-gate-trusted-run.md (name-leak-gate), docs/internal/DEVELOPMENT.md (pr-checks
#     echo), CLAUDE.md and tools/claude_md_moves.json (pr-checks error text).
#   * Files a run block READS as input but does not execute: CLAUDE.md (`wc -c < CLAUDE.md`), .coveragerc (read and rewritten by the nightly's
#     combine step), requirements/requirements-dev.txt, src/forum/requirements.txt (`pip install -r`), and the pathspec EXCLUDES of the
#     node-id step (tests/, README.md, docs/CHANGELOG.md, ...). These are inputs to a gate, not scripts: whether they belong in the domain is
#     an open question for the design owner (listed in the handoff), not decided here.
#   * Absolute scratch paths (/tmp/..., $RUNNER_TEMP/..., ${RUN_DIR}/...): not repo paths. This includes ${RUN_DIR}/name_leak_warn_base.py,
#     the COPY of tools/name_leak_warn.py that the steps run; the repo file itself is listed (it is the `git show` source).
#   * team-practice/tools/sync_team_practice.py (pr-checks, private repo only): a path inside a SECOND checkout, not this repository's tree.
#   * Directory invocations: tests/ and src/forum/tests/ (tests.yml, nightly.yml), tests/cascade_scenarios (pr-checks). Not files.
#   * Scripts a listed script runs in turn (nightly_run_shards.sh runs nightly_shards.py): transitive, not named in any workflow.
#   * `python3 -m coverage ...`, `pip`, `gh`, `git`, `jq`, `wc`, `df`, `du`, `tee`, `tr`, `sed`, `grep`: not repo files.
# ---------------------------------------------------------------------------------------------------------------------------------------
_ALL4 = {"affected-tests.yml", "tests.yml", "nightly.yml", "pr-checks.yml"}
_PRC = {"pr-checks.yml"}
_TESTS_PRC = {"tests.yml", "pr-checks.yml"}

REFERENCES: dict[str, set[str]] = {
    # --- scripts and tools
    "tools/check_no_cuda_wheels.py": _ALL4,
    "src/engram/tools/run_touched_tests.py": {"affected-tests.yml"},
    "tools/release_issues.py": {"fixed-in-dev.yml", "pr-checks.yml"},
    "tools/name_leak_gate.py": {"name-leak-gate.yml", "name-leak-sweep.yml"},
    "tools/name_leak_warn.py": {"name-leak-gate.yml", "pr-checks.yml"},
    "src/engram/tools/scan-leaks.py": {"name-leak-gate.yml", "name-leak-sweep.yml"},
    ".github/ci/nightly_run_shards.sh": {"tests.yml", "nightly.yml"},
    ".github/ci/nightly_shard_summary.py": {"nightly.yml"},
    "tools/stray_master_ref_check.py": _PRC,
    "tools/stray_baton_path_check.py": _PRC,
    "tools/check_2652_ledger.py": _PRC,
    "tools/home_path_gate.py": _PRC,
    "tools/raw_home_read_gate.py": _PRC,
    "tools/test_id_set_check.py": _PRC,
    "tools/check_stubbed_signatures.py": _PRC,
    # --- test files under tests/
    "tests/test_name_leak_warn.py": {"tests.yml", "nightly.yml", "pr-checks.yml"},
    "tests/test_scan_leaks.py": _PRC,
    "tests/test_skill_frontmatter_lint.py": _PRC,
    "tests/test_engramd_read_scan.py": _PRC,
    "tests/test_edge_liveness_ssot_3542.py": _PRC,
    "tests/test_supersede_resolution_recompute_3586.py": _PRC,
    "tests/test_forum_process_spawn_ratchet_3518.py": _PRC,
    "tests/test_truncating_writes_ratchet_4380.py": _PRC,
    "tests/test_health_measurements.py": _PRC,
    "tests/test_health_version_gate.py": _PRC,
    "tests/test_tiers_manifest.py": _PRC,
    "tests/test_run_touched_tests.py": _PRC,
    "tests/test_instruction_manifestation_pilots.py": _PRC,
    "tests/test_tool_capability_index.py": _PRC,
    "tests/test_check_claude_md_drift.py": _PRC,
    "tests/test_plugin_manifest_import_sync.py": _PRC,
    "tests/test_tool_policy_sync.py": _PRC,
    "tests/test_upgrade_drift_sources.py": _PRC,
    "tests/test_build_plugin_hooks_consistency.py": _PRC,
    "tests/test_claude_md_moves.py": _PRC,
    "tests/test_prev_release_hooks_gate.py": _PRC,
    "tests/test_docs_layout_guard.py": _PRC,
    "tests/test_ci_wiring_guard.py": _PRC,
    "tests/test_home_path_gate.py": _PRC,
    "tests/test_skill_home_paths_3863.py": _PRC,
    "tests/test_walguard_home_path_3863.py": _PRC,
    "tests/test_tools_engram_home_3863.py": _PRC,
    "tests/test_shell_engram_home_3863.py": _PRC,
    "tests/test_cascade_playbox.py": _PRC,
    "tests/test_test_id_set_check.py": _PRC,
    "tests/test_hooks_json_stdout_audit.py": _PRC,
    "tests/test_codeowners_gate_scope.py": _PRC,
    # --- test files under tools/ and src/engram/tools/
    "tools/test_backup_claude_projects.py": _TESTS_PRC,
    "tools/test_backup_session_logs.py": _TESTS_PRC,
    "tools/test_forum_backup.py": _TESTS_PRC,
    "tools/test_forum_backup_alarm.py": _TESTS_PRC,
    "tools/test_forum_backup_stamp.py": _TESTS_PRC,
    "tools/test_forum_cli.py": _TESTS_PRC,
    "tools/test_forum_status_backup.py": _TESTS_PRC,
    "tools/test_pre_dispatch_check.py": _TESTS_PRC,
    "tools/test_live_forum_guard.py": {"tests.yml"},
    "src/engram/tools/test_tripwire.py": _TESTS_PRC,
}


def test_c1_real_workflows_yield_exactly_the_hand_listed_paths():
    """C1. Mutation: an extractor that drops one invocation form (the heredoc string, the `git show` source, the python -c argument list, a
    `::node` suffix), or that also takes comment / `paths:` / env / echo mentions, turns this red."""
    for path in REFERENCES:  # the literal itself: repo-relative FILE paths that exist in this tree, so it cannot drift into naming something absent
        assert not path.startswith(("/", "./")) and not path.endswith("/"), path
        assert (ROOT / path).exists(), path
    refs = cc.extract_references(REAL_WORKFLOWS)
    assert set(refs) == set(REFERENCES), {"missing": sorted(set(REFERENCES) - set(refs)), "extra": sorted(set(refs) - set(REFERENCES))}
    for path, expected_workflows in REFERENCES.items():
        places = refs[path]
        assert {wf for wf, _ in places} == expected_workflows, (path, places)
        for wf, line in places:
            assert isinstance(line, int) and line >= 1, (path, wf, line)
            text = (REAL_WORKFLOWS / wf).read_text().splitlines()
            assert line <= len(text) and path in text[line - 1], (path, wf, line)


# ---------------------------------------------------------------------------------------------------------------------------------------
# C2 (+ S2): last match wins.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_c2_the_last_matching_rule_wins_and_an_ownerless_match_unowns():
    """C2. Mutation: first-match-wins, or skipping a rule with no owners, turns this red."""
    ownerless_last = [("/tools/", ["@a"]), ("/tools/gate.py", [])]
    owner_last = [("/tools/gate.py", []), ("/tools/", ["@a"])]
    assert _owners(cc.owning_rule("tools/gate.py", ownerless_last)) == []
    assert _owners(cc.owning_rule("tools/gate.py", owner_last)) == ["@a"]
    assert cc.owning_rule("tools/gate.py", ownerless_last) != cc.owning_rule("tools/gate.py", owner_last)
    # the ownerless rule un-owns only the path it names
    assert _owners(cc.owning_rule("tools/other.py", ownerless_last)) == ["@a"]


@pytest.mark.parametrize(
    "pattern,path,matches",
    [
        ("/tools/", "tools/a.py", True),  # a trailing / matches the directory and everything under it
        ("/tools/", "tools/sub/b.py", True),
        ("/tools/", "other/tools/a.py", False),  # a leading / anchors at the root
        ("/gate.py", "gate.py", True),
        ("/gate.py", "tools/gate.py", False),
        ("gate.py", "tools/gate.py", True),  # no leading / matches at any depth
        ("gate.py", "gate.py", True),
        ("/tools/*.py", "tools/a.py", True),  # * stays inside one segment
        ("/tools/*.py", "tools/sub/a.py", False),
        ("/src/**/x.py", "src/a/b/x.py", True),  # ** crosses segments
    ],
)
def test_s2_pattern_forms(pattern, path, matches):
    """S2. Mutation: an unanchored `/tools/`, a `*` that crosses `/`, or a `**` that does not, turns the matching row red."""
    got = cc.owning_rule(path, [(pattern, ["@a"])])
    assert (got is not None and got[1] == ["@a"]) is matches, (pattern, path, got)


# ---------------------------------------------------------------------------------------------------------------------------------------
# C3: default-deny.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_c3_an_unowned_referenced_path_is_reported_with_workflow_line_and_the_line_to_add(tmp_path):
    """C3. Mutation: report only the path, drop the line number, suggest the wrong owners, or treat an unmatched path as covered -> red."""
    text = _workflow("echo start", "python3 tools/new_thing.py", "bash .github/ci/inside.sh")
    repo = _repo(tmp_path, {"w.yml": text})
    report = cc.check(repo)
    want = ("tools/new_thing.py", "w.yml", _line_of(text, "tools/new_thing.py"), f"/tools/new_thing.py {OWNERS}")
    assert report.uncovered == [want], report.uncovered  # .github/ci/inside.sh is owned by /.github/ and is not reported


def test_c3_an_excluded_path_is_not_reported_and_is_not_stale_while_referenced(tmp_path, monkeypatch):
    """C3. Mutation: ignore EXCLUSIONS, or call a referenced exclusion stale -> red."""
    repo = _repo(tmp_path, {"w.yml": _workflow("python3 tools/new_thing.py")})
    monkeypatch.setattr(cc, "EXCLUSIONS", {"tools/new_thing.py": "a stand-in reason"})
    report = cc.check(repo)
    assert report.uncovered == [] and report.stale_exclusions == []
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_c3_a_covered_path_alone_exits_zero(tmp_path):
    """C3 control, the 'all covered' answer must be reachable: a referenced path under an owning rule reports nothing and exits 0."""
    repo = _repo(tmp_path, {"w.yml": _workflow("python3 tools/new_thing.py")}, codeowners=f"/.github/ {OWNERS}\n/tools/ {OWNERS}\n")
    assert cc.check(repo).uncovered == []
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_c3_main_exits_one_and_prints_workflow_line_and_the_line_to_add(tmp_path, capsys):
    """C3. Mutation: print nothing, or exit 0, on an uncovered path -> red."""
    text = _workflow("python3 tools/new_thing.py")
    repo = _repo(tmp_path, {"w.yml": text})
    assert _run_main(["--repo-root", str(repo)]) == 1
    out = capsys.readouterr()
    shown = out.out + out.err
    assert f"w.yml:{_line_of(text, 'tools/new_thing.py')}" in shown, shown
    assert f"/tools/new_thing.py {OWNERS}" in shown, shown


# ---------------------------------------------------------------------------------------------------------------------------------------
# C4: planted control on a copy of the real workflows.
# ---------------------------------------------------------------------------------------------------------------------------------------
def _copy_real(tmp_path, name):
    dest = tmp_path / name
    (dest / ".github").mkdir(parents=True)
    shutil.copytree(REAL_WORKFLOWS, dest / ".github" / "workflows")
    shutil.copy(REAL_CODEOWNERS, dest / ".github" / "CODEOWNERS")
    return dest


def test_c4_a_planted_step_is_the_only_new_finding(tmp_path):
    """C4. Mutation: an extractor that misses a step appended to a real workflow, that reports it under the wrong workflow, or whose output
    shifts for other paths when a step is added, turns this red."""
    plain = _copy_real(tmp_path, "plain")
    planted = _copy_real(tmp_path, "planted")
    wf = planted / ".github" / "workflows" / "tests.yml"
    wf.write_text(wf.read_text().rstrip("\n") + "\n\n      - name: planted gate\n        run: python3 tools/new_gate.py\n")
    yaml.safe_load(wf.read_text())  # the planted copy is still a valid workflow

    before = cc.check(plain)
    after = cc.check(planted)
    new = [u for u in after.uncovered if u not in before.uncovered]
    assert len(new) == 1 and new[0][0] == "tools/new_gate.py" and new[0][1] == "tests.yml", new
    assert new[0][3] == f"/tools/new_gate.py {OWNERS}"
    assert [u for u in before.uncovered if u not in after.uncovered] == []  # nothing disappeared
    assert after.stale_exclusions == before.stale_exclusions
    assert len(after.uncovered) == len(before.uncovered) + 1


# ---------------------------------------------------------------------------------------------------------------------------------------
# C5: an empty extraction is an error, never "all covered".
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_c5_run_blocks_that_invoke_nothing_extractable_raise(tmp_path):
    """C5. Mutation: return {} (so every check passes vacuously) -> red."""
    repo = _repo(tmp_path, {"w.yml": _workflow("echo hello", "gh label create x --force", "git diff --stat")})
    with pytest.raises(cc.EmptyExtractionError):
        cc.extract_references(repo / ".github" / "workflows")


def test_c5_main_exits_two_on_an_empty_extraction(tmp_path):
    """C5. Mutation: main reports all-covered (exit 0) when check() found nothing to cover -> red."""
    repo = _repo(tmp_path, {"w.yml": _workflow("echo hello")})
    assert _run_main(["--repo-root", str(repo)]) == 2


# ---------------------------------------------------------------------------------------------------------------------------------------
# C6: unreadable input.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_c6_an_unparseable_workflow_raises_naming_the_file(tmp_path):
    """C6. Mutation: skip the broken file (so the rest looks covered), or raise without its name -> red."""
    repo = _repo(tmp_path, {"good.yml": _workflow("python3 tools/a.py"), "broken_one.yml": "name: x\njobs: [unclosed\n  - : :\n"})
    with pytest.raises(cc.WorkflowParseError, match="broken_one.yml"):
        cc.extract_references(repo / ".github" / "workflows")


def test_c6_a_missing_codeowners_raises_naming_the_path(tmp_path):
    """C6. Mutation: treat a missing file as an empty rule list (everything uncovered but exit 1, not 2), or raise without the path -> red."""
    missing = tmp_path / "nowhere" / "CODEOWNERS"
    with pytest.raises(cc.CodeownersMissingError, match="nowhere"):
        cc.parse_codeowners(missing)


def test_c6_main_exits_two_for_both_unreadable_inputs_and_names_the_file(tmp_path, capsys):
    """C6. Mutation: exit 1 (a 'finding') or 0 for an input the tool could not read -> red."""
    bad_wf = _repo(tmp_path / "a", {"broken_one.yml": "name: x\njobs: [unclosed\n  - : :\n"})
    assert _run_main(["--repo-root", str(bad_wf)]) == 2
    shown = capsys.readouterr()
    assert "broken_one.yml" in shown.out + shown.err

    no_owners = _repo(tmp_path / "b", {"w.yml": _workflow("python3 tools/a.py")}, codeowners=None)
    assert _run_main(["--repo-root", str(no_owners)]) == 2
    shown = capsys.readouterr()
    assert "CODEOWNERS" in shown.out + shown.err


def test_c6_parse_codeowners_reads_rules_in_file_order(tmp_path):
    """C6 control (the missing-file cell must be about the file, not about a parser that cannot read): comments and blanks are skipped, order is
    kept, a rule with no owners keeps an empty list."""
    f = tmp_path / "CODEOWNERS"
    f.write_text("# header\n\n/a/ @x @y\n   # indented comment\n/a/b.py\n*.md @z\n")
    assert cc.parse_codeowners(f) == [("/a/", ["@x", "@y"]), ("/a/b.py", []), ("*.md", ["@z"])]


# ---------------------------------------------------------------------------------------------------------------------------------------
# C7: stale exclusion.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_c7_an_exclusion_nothing_references_is_stale(tmp_path, monkeypatch, capsys):
    """C7. Mutation: never report stale entries, or report them but exit 0 -> red."""
    repo = _repo(tmp_path, {"w.yml": _workflow("python3 tools/real.py")}, codeowners=f"/.github/ {OWNERS}\n/tools/ {OWNERS}\n")
    monkeypatch.setattr(cc, "EXCLUSIONS", {"tools/ghost.py": "no workflow runs this any more"})
    report = cc.check(repo)
    assert report.stale_exclusions == ["tools/ghost.py"] and report.uncovered == []
    assert _run_main(["--repo-root", str(repo)]) == 1
    shown = capsys.readouterr()
    assert "tools/ghost.py" in shown.out + shown.err


# ---------------------------------------------------------------------------------------------------------------------------------------
# C8: invocation forms, one cell each.
# ---------------------------------------------------------------------------------------------------------------------------------------
FORMS = [
    ("python3", ["python3 tools/a.py"], "tools/a.py"),
    ("venv-python-quoted", ['"$VENV/bin/python3" tools/b.py'], "tools/b.py"),
    ("bash", ["bash tools/c.sh"], "tools/c.sh"),
    ("sh", ["sh tools/d.sh"], "tools/d.sh"),
    ("dot-slash", ["./tools/e.sh"], "tools/e.sh"),
    ("direct", ["tools/f.sh"], "tools/f.sh"),
    ("pytest", ["pytest tests/test_g.py"], "tests/test_g.py"),
    ("python-m-pytest", ["python3 -m pytest tests/test_h.py"], "tests/test_h.py"),
    ("later-line-of-a-block", ["set -e", "echo preparing", "cd .", "python3 tools/i.py --flag"], "tools/i.py"),
    ("after-and-and", ["echo ready && python3 tools/j.py"], "tools/j.py"),
]


@pytest.mark.parametrize("run_lines,expected", [pytest.param(lines, path, id=name) for name, lines, path in FORMS])
def test_c8_invocation_form_is_extracted(tmp_path, run_lines, expected):
    """C8. Mutation: an extractor keyed to `python3 <path>` alone misses the quoted venv python, the sh/bash forms, the direct and ./ forms,
    pytest, a later line of the block and a path after `&&`; each form has its own row."""
    text = _workflow(*run_lines)
    repo = _repo(tmp_path, {"w.yml": text})
    (repo / expected).parent.mkdir(parents=True, exist_ok=True)
    (repo / expected).write_text("")
    refs = cc.extract_references(repo / ".github" / "workflows")
    assert refs == {expected: [("w.yml", _line_of(text, expected))]}, refs


# ---------------------------------------------------------------------------------------------------------------------------------------
# S1: directories are reported, not file references.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_s1_a_directory_invocation_is_reported_and_is_not_a_file_reference(tmp_path):
    """S1. Mutation: put `tests/` into the file references, or lose it from the directory report -> red. (Whether directories are IN the coverage
    domain is the design owner's open question; this cell asserts neither answer.)"""
    text = _workflow("python3 tools/a.py", "pytest tests/ src/forum/tests/ -q")
    repo = _repo(tmp_path, {"w.yml": text})
    wf = repo / ".github" / "workflows"
    assert set(cc.extract_references(wf)) == {"tools/a.py"}
    reported = {d.rstrip("/") for d in cc.extract_directory_invocations(wf)}
    assert reported == {"tests", "src/forum/tests"}, reported
