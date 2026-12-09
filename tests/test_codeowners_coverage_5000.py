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
C9  (design owner's directory ruling) A directory invocation is reported apart (workflow and line) and is absent from the coverage domain.
C10 A planted `run: pytest newdir/` in a copy of the real workflows turns the check red on that directory only; the real directory
    invocations, declared in DIRECTORY_INVOCATIONS, stay green. C10b: a declared directory no workflow invokes any more is stale (exit 1).
C11 A file invoked by name under an invoked directory stays in the coverage domain.
C12 (design owner's final ruling) A path-shaped argument under a watched root that is neither an existing file nor a directory argument is
    reported under its own heading (Report.unresolved), with workflow and line, and fails the check (exit 1). Controls: the same workflow
    with the file present is not unresolved; a trailing-slash directory that does not exist is a directory argument; paths out of the domain by
    ruling (a second repo's checkout, scratch paths) are not unresolved.
S1  (supplementary) A directory invocation is reported by extract_directory_invocations and is not a file reference.
S3  (supplementary) The real repository, with the real declarations, exits 0 (the run pr-checks makes). An autouse fixture blanks
    DIRECTORY_INVOCATIONS for every other cell, so an exit-code cell cannot be satisfied by the declared list reading as stale.

C2-C8 and S1/S2 use synthetic directories under tmp_path, in which every path a workflow names exists as an empty file (the tool classifies a
path by looking at the tree: a named file that does not exist is unresolved, C12). C1 and C4 read the real `.github/workflows/`. The command-line shape (`--repo-root`) and
the line number meaning (the line of the workflow file on which the path appears) are this file's reading of the contract; the handoff lists them.
"""

from __future__ import annotations

import importlib.util
import re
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
_REAL_DECLARED_DIRECTORIES = dict(cc.DIRECTORY_INVOCATIONS)
_REAL_GATE_INPUTS = dict(cc.GATE_INPUTS)
_REAL_GATE_INPUT_EXEMPTIONS = dict(cc.GATE_INPUT_EXEMPTIONS)


@pytest.fixture(autouse=True)
def _no_declared_directories(monkeypatch):
    """The synthetic repositories invoke no directory, so the real DIRECTORY_INVOCATIONS would read as stale there and turn every exit-code
    cell red for that reason alone, masking the reason the cell is about. Blank the list; the cells that are about it set their own, and S3
    puts the real one back."""
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {})
    # #5007: the same for the declared gate inputs, which the synthetic repositories do not contain (they would read as stale). The real-tree
    # cell (S3) puts the real ones back; tests/test_codeowners_gate_inputs_5007.py pins the real values (G1, G1b).
    monkeypatch.setattr(cc, "GATE_INPUTS", {})
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", {})


_NAMED_PATH = re.compile(r"(?<![\w./$-])((?:tools|src|tests|deploy|\.github)/[\w./-]*\w)(?![\w/])")


def _repo(tmp_path, workflows: dict[str, str], codeowners: str | None = f"/.github/ {OWNERS}\n", create_files: bool = True) -> Path:
    """A synthetic repository: .github/workflows/<name> per entry, .github/CODEOWNERS when given, and (create_files) every file path the
    workflows name as an empty file. A path written with a trailing slash is a directory argument and is not created."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name, text in workflows.items():
        (wf / name).write_text(text)
        if create_files:
            for m in _NAMED_PATH.finditer(text):
                f = tmp_path / m.group(1)
                f.parent.mkdir(parents=True, exist_ok=True)
                f.touch()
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
    "tools/host_fact_advise.py": _PRC,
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
    "tools/codeowners_coverage.py": _PRC,
    "tests/test_codeowners_coverage_5000.py": _PRC,
    "tests/test_codeowners_gate_inputs_5007.py": _PRC,
    "tests/test_codeowners_followups_5010.py": _PRC,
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


_C1_FIX = (
    "Edit REFERENCES in tests/test_codeowners_coverage_5000.py (path -> the workflows that run it), and add the CODEOWNERS line "
    "`python3 tools/codeowners_coverage.py --repo-root .` prints for any file nobody owns yet."
)


def _check_c1(refs, references, workflows_dir):
    """The C1 assertions, over `refs` (the extraction) and `references` (the hand literal). Factored out so a cell can drive the failure
    messages (C1m) without editing the real workflows. Every assertion an ordinary workflow edit can trip says what to do."""
    for path in references:  # the literal itself: repo-relative FILE paths that exist in this tree, so it cannot drift into naming something absent
        assert not path.startswith(("/", "./")) and not path.endswith("/"), (
            f"REFERENCES entry {path!r} must be a repo-relative file path (no leading `/` or `./`, no trailing `/`)"
        )
        assert (ROOT / path).exists(), (
            f"REFERENCES names {path!r}, which is not in this tree: the file was moved or deleted. Update that REFERENCES entry (and its CODEOWNERS line)."
        )
    extra = sorted(set(refs) - set(references))
    missing = sorted(set(references) - set(refs))
    assert not extra, f"a workflow now runs a file not in REFERENCES: {extra}. {_C1_FIX}"
    assert not missing, (
        f"REFERENCES names a file no workflow runs any more (or the extractor stopped seeing it): {missing}. If the workflow edit was deliberate, "
        "remove the entry from REFERENCES in tests/test_codeowners_coverage_5000.py and drop its CODEOWNERS line if nothing else needs it."
    )
    for path, expected_workflows in references.items():
        places = refs[path]
        actual = {wf for wf, _ in places}
        assert actual == expected_workflows, (
            f"{path} is run by {sorted(actual)} but REFERENCES says {sorted(expected_workflows)} (places: {places}). {_C1_FIX}"
        )
        for wf, line in places:
            assert isinstance(line, int) and line >= 1, (
                f"{path} in {wf}: the reported line {line!r} is not a 1-based line number (an extractor bug, not a REFERENCES edit)"
            )
            text = (workflows_dir / wf).read_text().splitlines()
            assert line <= len(text) and path in text[line - 1], (
                f"{path} is reported at {wf}:{line}, but that line does not hold it (an extractor line-number bug, not a REFERENCES edit)"
            )


def test_c1_real_workflows_yield_exactly_the_hand_listed_paths():
    """C1. Mutation: an extractor that drops one invocation form (the heredoc string, the `git show` source, the python -c argument list, a
    `::node` suffix), or that also takes comment / `paths:` / env / echo mentions, turns this red."""
    _check_c1(cc.extract_references(REAL_WORKFLOWS), REFERENCES, REAL_WORKFLOWS)


def test_c1m_a_failing_c1_tells_the_author_what_to_do():
    """C1m (round 2, review item 5). Each way an ordinary workflow edit turns C1 red must say what to do: edit REFERENCES in this file, and
    add the CODEOWNERS line the tool prints. Mutation: a bare assertion (no message, or only the data) turns this red."""
    real = cc.extract_references(REAL_WORKFLOWS)

    def failure(refs):
        with pytest.raises(AssertionError) as exc:
            _check_c1(refs, REFERENCES, REAL_WORKFLOWS)
        return str(exc.value)

    extra = dict(real)
    extra["tools/not_in_references.py"] = [("pr-checks.yml", 1)]
    msg = failure(extra)
    assert "tools/not_in_references.py" in msg and "REFERENCES" in msg and "tests/test_codeowners_coverage_5000.py" in msg, msg
    assert "CODEOWNERS" in msg and "tools/codeowners_coverage.py --repo-root ." in msg, msg

    missing = {p: v for p, v in real.items() if p != "tools/home_path_gate.py"}
    msg = failure(missing)
    assert "tools/home_path_gate.py" in msg and "REFERENCES" in msg and "tests/test_codeowners_coverage_5000.py" in msg, msg

    moved = dict(real)
    moved["tools/home_path_gate.py"] = real["tools/home_path_gate.py"] + [("tests.yml", 1)]
    msg = failure(moved)
    assert "tools/home_path_gate.py" in msg and "REFERENCES" in msg and "tests/test_codeowners_coverage_5000.py" in msg, msg
    assert "tests.yml" in msg, msg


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
        # round 2, review item 1: GitHub's documented `docs/*` owns docs/x.md and NOT docs/build-app/x.md; the "and below" suffix belongs to a
        # trailing `/` and to a last segment with no wildcard (which may name a directory)
        ("/tools/*", "tools/a.py", True),
        ("/tools/*", "tools/sub/a.py", False),
        ("docs/*", "docs/getting-started.md", True),
        ("docs/*", "docs/build-app/troubleshooting.md", False),
        ("/tools/", "tools/sub/a.py", True),
        ("/tools", "tools/sub/a.py", True),  # no slash, no wildcard: may name a directory
        ("/tools", "tools/a.py", True),
        ("/tools/a?.py", "tools/ab.py", True),  # ? is exactly one non-/ character
        ("/tools/a?.py", "tools/abc.py", False),
        ("/tools/a?.py", "tools/a/b.py", False),
        ("/tools/a?.py", "tools/a.py", False),
        # round 4 pins (they survived a mutant of the pattern compiler): a trailing `/` matches a DIRECTORY only (CODEOWNERS follows gitignore:
        # "If there is a separator at the end of the pattern then the pattern will only match directories"), and `**` as the last segment
        # crosses `/`
        ("/tools/x/", "tools/x", False),
        ("/tools/x/", "tools/x/a.py", True),
        ("/docs/**", "docs/a/b/c.md", True),
        ("/docs/**", "docs/a.md", True),
        ("/docs/**", "other/docs/a.md", False),
    ],
)
def test_s2_pattern_forms(pattern, path, matches):
    """S2. Mutation: an unanchored `/tools/`, a `*` that crosses `/`, a `**` that does not (in the middle or as the last segment), or a
    trailing-`/` rule that also matches a FILE of that name, turns the matching row red."""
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
    for path in REFERENCES:  # the tool looks at the tree: every file the real workflows name, and every directory they invoke, must exist
        (dest / path).parent.mkdir(parents=True, exist_ok=True)
        (dest / path).touch()
    for d in REAL_DIRECTORY_INVOCATIONS:
        (dest / d).mkdir(parents=True, exist_ok=True)
    return dest


def test_c4_a_planted_step_is_the_only_new_finding(tmp_path):
    """C4. Mutation: an extractor that misses a step appended to a real workflow, that reports it under the wrong workflow, or whose output
    shifts for other paths when a step is added, turns this red."""
    plain = _copy_real(tmp_path, "plain")
    planted = _copy_real(tmp_path, "planted")
    (planted / "tools" / "new_gate.py").touch()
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


# ---------------------------------------------------------------------------------------------------------------------------------------
# C9-C11 (design owner's directory ruling): the coverage domain is NAMED FILES. A directory invocation is its own category: extracted,
# printed with workflow and line, not in the domain, and default-deny through the declared DIRECTORY_INVOCATIONS list (unlisted -> fail,
# listed but unused -> stale -> fail).
# ---------------------------------------------------------------------------------------------------------------------------------------
def _norm(keys):
    """Directory keys without a trailing slash: the ruling does not say whether a key keeps the `/` (listed in the handoff as open)."""
    return {k.rstrip("/") for k in keys}


# Today's real directory invocations, read from the `run:` blocks of the eight workflows (directory -> the workflows that invoke it). The
# line numbers below are where they sat when this was written; the literal holds workflow names only, so an unrelated workflow edit
# that shifts lines does not turn this file red (C1 checks its lines by content for the same reason).
#   tests.yml:71       run: pytest tests/ src/forum/tests/ --collect-only ...                        (the reference-collect step)
#   nightly.yml:319    pytest tests/ src/forum/tests/ -v --tb=short -rs ... -m timing               (inside the timing step's `run: |`)
#   pr-checks.yml:1080 python3 -m pytest \ tests/cascade_scenarios \ tests/test_cascade_playbox.py   (the directory is on the line after `pytest \`)
# The other `pytest` lines in these workflows name files (or a `$(cat ...)` list) and are not directory invocations. The suite step of
# tests.yml and nightly.yml reaches pytest through .github/ci/nightly_run_shards.sh, a script, not a directory argument in a workflow.
REAL_DIRECTORY_INVOCATIONS: dict[str, set[str]] = {
    "tests": {"tests.yml", "nightly.yml"},
    "src/forum/tests": {"tests.yml", "nightly.yml"},
    "tests/cascade_scenarios": {"pr-checks.yml"},
}
REAL_DIRECTORY_REASONS = {d: f"stand-in reason for {d}" for d in REAL_DIRECTORY_INVOCATIONS}


def _own_everything_codeowners() -> str:
    """CODEOWNERS for the C10 copies: every top-level directory the real workflows reference is owned, so a file finding cannot mask the
    directory finding under test."""
    return "".join(f"/{d}/ {OWNERS}\n" for d in (".github", "tools", "tests", "src"))


def test_c9_a_directory_invocation_is_reported_apart_and_is_not_in_the_coverage_domain(tmp_path):
    """C9. Mutation: put `tests/` into extract_references or into the uncovered list (the over-reading the ruling rejects), or drop the workflow
    and line from the directory report, or lose a directory from it -> red."""
    text = _workflow("python3 tools/a.py", "pytest tests/ src/forum/tests/ -q")
    repo = _repo(tmp_path, {"w.yml": text})  # CODEOWNERS owns only /.github/, so every file in the domain is uncovered
    wf = repo / ".github" / "workflows"
    line = _line_of(text, "pytest tests/")
    dirs = cc.extract_directory_invocations(wf)
    assert _norm(dirs) == {"tests", "src/forum/tests"}, dirs
    for places in dirs.values():
        assert places == [("w.yml", line)], dirs
    assert set(cc.extract_references(wf)) == {"tools/a.py"}
    report = cc.check(repo)
    assert [u[0] for u in report.uncovered] == ["tools/a.py"], report.uncovered  # the file is in the domain; the directories are not
    assert _norm(report.directories) == {"tests", "src/forum/tests"}, report.directories


def test_c10_a_planted_directory_invocation_is_the_only_red(tmp_path, monkeypatch, capsys):
    """C10. Mutation: ignore the declared list (so `newdir` passes), treat every directory as unlisted (so the real ones turn red), report
    the wrong workflow or line, or fail without naming the directory -> red."""
    real_dirs = cc.extract_directory_invocations(REAL_WORKFLOWS)  # the literal itself must match the real workflows
    assert _norm(real_dirs) == set(REAL_DIRECTORY_INVOCATIONS), real_dirs
    for d, places in real_dirs.items():
        assert {wf for wf, _ in places} == REAL_DIRECTORY_INVOCATIONS[d.rstrip("/")], (d, places)
        for wf_name, line in places:  # each reported line really holds the directory
            assert d.rstrip("/") in (REAL_WORKFLOWS / wf_name).read_text().splitlines()[line - 1], (d, wf_name, line)
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", dict(REAL_DIRECTORY_REASONS))
    plain = _copy_real(tmp_path, "plain")
    planted = _copy_real(tmp_path, "planted")
    for repo in (plain, planted):
        (repo / ".github" / "CODEOWNERS").write_text(_own_everything_codeowners())
    wf = planted / ".github" / "workflows" / "tests.yml"
    wf.write_text(wf.read_text().rstrip("\n") + "\n\n      - name: planted directory\n        run: pytest newdir/\n")
    planted_line = _line_of(wf.read_text(), "run: pytest newdir/")
    yaml.safe_load(wf.read_text())  # the planted copy is still a valid workflow

    assert _run_main(["--repo-root", str(plain)]) == 0, "the real directory invocations, declared, must stay green"
    capsys.readouterr()
    green = cc.check(plain)
    assert green.unlisted_directories == {} and green.stale_directories == [] and green.unresolved == {} and green.uncovered == []
    assert _run_main(["--repo-root", str(planted)]) == 1
    out = capsys.readouterr()
    shown = out.out + out.err
    assert "newdir" in shown and f"tests.yml:{planted_line}" in shown, shown
    red = cc.check(planted)
    assert red.unlisted_directories == {"newdir": [("tests.yml", planted_line)]}, red.unlisted_directories
    assert red.stale_directories == [] and red.unresolved == {} and red.uncovered == []  # the directory is the only red


def test_c10b_a_declared_directory_nothing_invokes_is_stale(tmp_path, monkeypatch, capsys):
    """C10b. Mutation: never report a stale directory entry, or report it but exit 0 -> red. The control half: a declared directory that IS
    invoked exits 0, so the red below is about the stale entry and not about directories in general."""
    repo = _repo(tmp_path, {"w.yml": _workflow("python3 tools/real.py", "pytest tests/ -q")}, codeowners=f"/.github/ {OWNERS}\n/tools/ {OWNERS}\n")
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {"tests": "the suite root"})
    assert _run_main(["--repo-root", str(repo)]) == 0
    capsys.readouterr()
    clean = cc.check(repo)
    assert clean.stale_directories == [] and clean.unlisted_directories == {} and clean.unresolved == {}
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {"tests": "the suite root", "ghostdir": "no workflow runs this any more"})
    assert _run_main(["--repo-root", str(repo)]) == 1
    out = capsys.readouterr()
    assert "ghostdir" in out.out + out.err
    stale = cc.check(repo)
    assert stale.stale_directories == ["ghostdir"] and stale.unlisted_directories == {} and stale.unresolved == {} and stale.uncovered == []


def test_c11_a_file_invoked_by_name_under_an_invoked_directory_stays_in_the_domain(tmp_path):
    """C11. Mutation: drop a file because its directory is also invoked (the whole-directory over-reading), or take the directory as a
    file -> red."""
    text = _workflow("pytest tests/ && python3 tests/helper_x.py")
    repo = _repo(tmp_path, {"w.yml": text})
    (repo / "tests").mkdir(exist_ok=True)  # _repo already created tests/helper_x.py, which names the directory
    (repo / "tests" / "helper_x.py").write_text("")
    wf = repo / ".github" / "workflows"
    line = _line_of(text, "helper_x.py")
    assert cc.extract_references(wf) == {"tests/helper_x.py": [("w.yml", line)]}
    assert _norm(cc.extract_directory_invocations(wf)) == {"tests"}


# ---------------------------------------------------------------------------------------------------------------------------------------
# C12 (design owner's final ruling): a path-shaped argument under a watched root that is neither an existing file nor a directory argument is
# reported under its own heading and fails the check. The check never drops a path it could not classify.
# ---------------------------------------------------------------------------------------------------------------------------------------
_OWN_TOOLS = f"/.github/ {OWNERS}\n/tools/ {OWNERS}\n"


def test_c12_a_named_path_that_exists_nowhere_is_unresolved_and_fails_under_its_own_heading(tmp_path, capsys):
    """C12. Mutation: drop a nonexistent path silently, report it as an ordinary uncovered file, fold it into the directory report, or exit 0
    on it -> red."""
    text = _workflow("python3 tools/real.py", "python3 tools/missing_tool.py")
    repo = _repo(tmp_path, {"w.yml": text}, codeowners=_OWN_TOOLS, create_files=False)
    (repo / "tools").mkdir()
    (repo / "tools" / "real.py").touch()
    line = _line_of(text, "tools/missing_tool.py")
    report = cc.check(repo)
    assert report.unresolved == {"tools/missing_tool.py": [("w.yml", line)]}, report.unresolved
    assert report.uncovered == [] and report.unlisted_directories == {} and "tools/missing_tool.py" not in report.directories
    assert set(cc.extract_references(repo / ".github" / "workflows")) == {"tools/real.py"}
    assert _run_main(["--repo-root", str(repo)]) == 1
    out = capsys.readouterr()
    shown = out.out + out.err
    heading = next((ln for ln in shown.splitlines() if "UNRESOLVED" in ln), None)
    assert heading is not None, shown
    after = shown[shown.index(heading) :]
    assert "tools/missing_tool.py" in after and f"w.yml:{line}" in after, shown  # under the heading, with workflow and line


def test_c12_control_the_same_workflow_with_the_file_present_is_not_unresolved(tmp_path):
    """C12 control: the red above is about the missing file, not about the workflow shape. Present -> not unresolved, and the run is green."""
    repo = _repo(tmp_path, {"w.yml": _workflow("python3 tools/missing_tool.py")}, codeowners=_OWN_TOOLS)  # create_files: the file exists
    assert (repo / "tools" / "missing_tool.py").is_file()
    assert cc.check(repo).unresolved == {}
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_c12_a_trailing_slash_directory_that_does_not_exist_is_a_directory_argument_not_unresolved(tmp_path, monkeypatch):
    """C12. Mutation: demand that a trailing-slash argument exist (so `newdir/` is unresolved), or treat it as a file -> red."""
    repo = _repo(tmp_path, {"w.yml": _workflow("python3 tools/real.py", "pytest newdir/ -q")}, codeowners=_OWN_TOOLS)
    assert not (repo / "newdir").exists()
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", {"newdir": "a stand-in reason"})
    report = cc.check(repo)
    assert report.unresolved == {} and _norm(report.directories) == {"newdir"}
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_c12_paths_out_of_the_domain_by_ruling_are_not_unresolved(tmp_path):
    """C12 control (the rule must not widen): a second repo's checkout, a scratch path and a variable path are out of the domain by ruling and
    must not land in `unresolved`; a path under a watched root that does not exist still does."""
    text = _workflow(
        "python3 tools/real.py",
        "python3 team-practice/tools/sync_team_practice.py --check CLAUDE.md",
        'python3 "$RUNNER_TEMP/copy_of_tool.py"',
        "python3 /tmp/scratch.py",
        'python3 "${RUN_DIR}/name_leak_warn_base.py"',
        'git show "${BASE_SHA}:tools/real.py" > "${RUN_DIR}/real_base.py"',
        "python3 tools/ghost.py",
    )
    repo = _repo(tmp_path, {"w.yml": text}, codeowners=_OWN_TOOLS)
    (repo / "tools" / "ghost.py").unlink()
    assert set(cc.check(repo).unresolved) == {"tools/ghost.py"}


# ---------------------------------------------------------------------------------------------------------------------------------------
# Round 2 (review of the first round): forms the extractor must follow or must report, never drop.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_r2_python_dash_m_a_module_under_a_watched_root_is_a_file_reference(tmp_path):
    """R2-2. `python3 -m tools.np_a` runs tools/np_a.py. Mutation: ignore every `-m` but pytest's -> red."""
    text = _workflow("python3 -m tools.np_a")
    repo = _repo(tmp_path, {"w.yml": text})
    (repo / "tools").mkdir()
    (repo / "tools" / "np_a.py").touch()
    wf = repo / ".github" / "workflows"
    assert cc.extract_references(wf) == {"tools/np_a.py": [("w.yml", _line_of(text, "np_a"))]}
    assert [u[0] for u in cc.check(repo).uncovered] == ["tools/np_a.py"]  # in the domain: it needs an owner


def test_r2_python_dash_m_a_package_runs_its_dunder_main(tmp_path):
    """R2-2. `python3 -m tools.np_pkg` runs tools/np_pkg/__main__.py (not __init__.py). Mutation: look for the module file only -> red."""
    text = _workflow("python3 -m tools.np_pkg")
    repo = _repo(tmp_path, {"w.yml": text})
    (repo / "tools" / "np_pkg").mkdir(parents=True)
    (repo / "tools" / "np_pkg" / "__main__.py").touch()
    assert set(cc.extract_references(repo / ".github" / "workflows")) == {"tools/np_pkg/__main__.py"}


def test_r2_python_dash_m_a_module_that_resolves_to_nothing_is_unresolved(tmp_path):
    """R2-2. A watched-root module with no candidate file is UNRESOLVED (fails), never dropped. Control: the file present is not."""
    text = _workflow("python3 -m tools.np_a", "python3 tools/real.py")
    repo = _repo(tmp_path, {"w.yml": text}, codeowners=_OWN_TOOLS)
    assert cc.check(repo).unresolved == {"tools/np_a.py": [("w.yml", _line_of(text, "np_a"))]}
    assert _run_main(["--repo-root", str(repo)]) == 1
    (repo / "tools" / "np_a.py").touch()
    assert cc.check(repo).unresolved == {}
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_r2_python_dash_m_a_module_outside_the_watched_roots_is_ignored_and_pytest_args_still_read(tmp_path):
    """R2-2. `-m coverage`, `-m pip` name no repo file; `-m pytest <path>` still reads its arguments. Mutation: treat every module as a repo
    module (so `pytest` or `coverage` is unresolved) -> red."""
    text = _workflow("python3 -m pip install -q x", "python3 -m coverage report", "python3 -m pytest tests/test_x.py")
    repo = _repo(tmp_path, {"w.yml": text})
    assert set(cc.extract_references(repo / ".github" / "workflows")) == {"tests/test_x.py"}
    assert cc.check(repo).unresolved == {}


def test_r2_a_variable_interpreter_followed_by_a_watched_path_is_a_file_reference(tmp_path):
    """R2-3. `$PYTHON tools/np_i.py`, `${PY} ...` and `"$PY" ...` run the file. Mutation: skip a command whose first word is a variable -> red.
    Control: a variable command followed by something that is not a watched-root path names nothing."""
    text = _workflow("$PYTHON tools/np_i.py", "${PY} -u tools/np_k.py", '"$PY" tools/np_l.py', "$TOOL --version", "$RUNNER foo.py")
    repo = _repo(tmp_path, {"w.yml": text})
    (repo / "foo.py").touch()
    refs = cc.extract_references(repo / ".github" / "workflows")
    assert set(refs) == {"tools/np_i.py", "tools/np_k.py", "tools/np_l.py"}, refs
    assert refs["tools/np_i.py"] == [("w.yml", _line_of(text, "np_i"))]


def test_r3_a_variable_interpreter_reads_dash_m_and_flag_values_as_python_does(tmp_path):
    """R3. A `$VAR` interpreter gets the python argument walk: `$PY -m tools.np_m` names `tools/np_m.py` (UNRESOLVED when absent), and
    `$PY -W ignore tools/np_w.py` skips the flag's value to reach the path. Mutation: keep the round-2 first-non-flag-word rule -> red
    (`-m` yields nothing, and `ignore` is taken as the path)."""
    text = _workflow("$PY -m tools.np_m", "${PY} -W ignore tools/np_w.py", '"$PY" -X dev tools/np_x.py', "$PY -m tools.np_gone")
    repo = _repo(tmp_path, {"w.yml": text})
    for name in ("np_m", "np_w", "np_x"):
        (repo / "tools" / f"{name}.py").touch()
    report = cc.check(repo)
    refs = cc.extract_references(repo / ".github" / "workflows")
    assert set(refs) == {"tools/np_m.py", "tools/np_w.py", "tools/np_x.py"}, refs
    assert refs["tools/np_m.py"] == [("w.yml", _line_of(text, "np_m"))]
    assert set(report.unresolved) == {"tools/np_gone.py"}, report.unresolved


def test_r2_a_quoted_run_key_is_a_run_block(tmp_path):
    """R2-6. `"run": |` and `'run': cmd` are run blocks, as `run:` is. Mutation: compare the raw key token -> red."""
    text = (
        "name: w\non: pull_request\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
        '      - name: a\n        "run": |\n          python3 tools/q_a.py\n'
        "      - name: b\n        'run': python3 tools/q_b.py\n"
    )
    repo = _repo(tmp_path, {"w.yml": text})
    refs = cc.extract_references(repo / ".github" / "workflows")
    assert refs == {"tools/q_a.py": [("w.yml", _line_of(text, "q_a"))], "tools/q_b.py": [("w.yml", _line_of(text, "q_b"))]}, refs


# ---------------------------------------------------------------------------------------------------------------------------------------
# R4 (colleague review of round 3): a referenced file reached through a symlink. CODEOWNERS matches the path that changes in a diff; an edit to
# a link's real target does not touch the link's path. So the link AND the real target are both in the domain; a link that leaves the repo or
# points at nothing is UNRESOLVED.
# ---------------------------------------------------------------------------------------------------------------------------------------
_LINK_TARGET = "src/engram/tools/real.py"


def _link_repo(tmp_path, run_lines, codeowners):
    """A synthetic repository with a real file at src/engram/tools/real.py and a symlink tools/link.py -> ../src/engram/tools/real.py."""
    repo = _repo(tmp_path / "repo", {"w.yml": _workflow(*run_lines)}, codeowners=codeowners, create_files=False)
    (repo / "src" / "engram" / "tools").mkdir(parents=True)
    (repo / "src" / "engram" / "tools" / "real.py").touch()
    (repo / "tools").mkdir()
    (repo / "tools" / "link.py").symlink_to("../src/engram/tools/real.py")
    return repo


def test_r4a_a_step_running_a_symlink_needs_the_real_target_owned_too(tmp_path, capsys):
    """R4(a). Mutation: do not resolve the link, or resolve it and then report only the link, so owning the link alone goes green -> red."""
    text = _workflow("python3 tools/link.py")
    only_link = f"/.github/ {OWNERS}\n/tools/link.py {OWNERS}\n"
    repo = _link_repo(tmp_path, ["python3 tools/link.py"], only_link)
    line = _line_of(text, "tools/link.py")
    report = cc.check(repo)
    assert report.uncovered == [(_LINK_TARGET, "w.yml", line, f"/{_LINK_TARGET} {OWNERS}")], report.uncovered
    assert report.symlinks == {"tools/link.py": _LINK_TARGET}, report.symlinks
    assert _run_main(["--repo-root", str(repo)]) == 1
    out = capsys.readouterr()
    shown = out.out + out.err
    assert f"{_LINK_TARGET} (via tools/link.py)" in shown and f"/{_LINK_TARGET} {OWNERS}" in shown, shown
    # owning the target as well turns it green
    (repo / ".github" / "CODEOWNERS").write_text(only_link + f"/{_LINK_TARGET} {OWNERS}\n")
    assert cc.check(repo).uncovered == []
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_r4b_owning_only_the_target_leaves_the_link_path_uncovered(tmp_path):
    """R4(b). Retargeting the link changes what runs, so the link path must be owned too. Mutation: add the target and drop the link -> red."""
    text = _workflow("python3 tools/link.py")
    repo = _link_repo(tmp_path, ["python3 tools/link.py"], f"/.github/ {OWNERS}\n/{_LINK_TARGET} {OWNERS}\n")
    report = cc.check(repo)
    assert report.uncovered == [("tools/link.py", "w.yml", _line_of(text, "tools/link.py"), f"/tools/link.py {OWNERS}")], report.uncovered
    assert _run_main(["--repo-root", str(repo)]) == 1


@pytest.mark.parametrize(
    "run_line",
    [
        pytest.param("python3 tools/link.py", id="python"),
        pytest.param("pytest tools/link.py -q", id="pytest-arg"),
        pytest.param("python3 -m tools.link", id="dash-m-module"),
    ],
)
def test_r4_every_extraction_form_goes_through_the_one_resolver(tmp_path, run_line):
    """R4. The resolution is in one place, not per invocation form. Mutation: resolve in one form only -> the others go red."""
    repo = _link_repo(tmp_path, [run_line], f"/.github/ {OWNERS}\n/tools/link.py {OWNERS}\n")
    refs = cc.extract_references(repo / ".github" / "workflows")
    assert set(refs) == {"tools/link.py", _LINK_TARGET}, refs
    assert [u[0] for u in cc.check(repo).uncovered] == [_LINK_TARGET]


def test_r4c_a_link_leaving_the_repo_is_unresolved(tmp_path, capsys):
    """R4(c). Mutation: treat an out-of-repo target as an ordinary owned file, or drop it -> red."""
    text = _workflow("python3 tools/link.py")
    repo = _repo(tmp_path / "repo", {"w.yml": text}, codeowners=_OWN_TOOLS, create_files=False)
    (tmp_path / "outside.py").touch()
    (repo / "tools").mkdir()
    (repo / "tools" / "link.py").symlink_to("../../outside.py")
    report = cc.check(repo)
    assert report.unresolved == {"tools/link.py": [("w.yml", _line_of(text, "tools/link.py"))]}, report.unresolved
    assert report.uncovered == []
    assert _run_main(["--repo-root", str(repo)]) == 1
    assert "UNRESOLVED" in capsys.readouterr().out


def test_r4c_a_dangling_link_is_unresolved(tmp_path):
    """R4(c). Mutation: drop a link whose target does not exist -> red."""
    text = _workflow("python3 tools/link.py")
    repo = _repo(tmp_path / "repo", {"w.yml": text}, codeowners=_OWN_TOOLS, create_files=False)
    (repo / "tools").mkdir()
    (repo / "tools" / "link.py").symlink_to("../src/nowhere.py")
    report = cc.check(repo)
    assert report.unresolved == {"tools/link.py": [("w.yml", _line_of(text, "tools/link.py"))]}, report.unresolved
    assert _run_main(["--repo-root", str(repo)]) == 1


def test_r4d_a_symlinked_parent_directory_requires_the_real_file_owned(tmp_path):
    """R4(d). Mutation: resolve only the last path component -> red."""
    text = _workflow("python3 tools/sub/x.py")
    repo = _repo(tmp_path / "repo", {"w.yml": text}, codeowners=f"/.github/ {OWNERS}\n/tools/ {OWNERS}\n", create_files=False)
    (repo / "src" / "sub").mkdir(parents=True)
    (repo / "src" / "sub" / "x.py").touch()
    (repo / "tools").mkdir()
    (repo / "tools" / "sub").symlink_to("../src/sub", target_is_directory=True)
    report = cc.check(repo)
    assert [u[0] for u in report.uncovered] == ["src/sub/x.py"], report.uncovered
    assert report.symlinks == {"tools/sub/x.py": "src/sub/x.py"}, report.symlinks
    (repo / ".github" / "CODEOWNERS").write_text(f"/.github/ {OWNERS}\n/tools/ {OWNERS}\n/src/sub/ {OWNERS}\n")
    assert _run_main(["--repo-root", str(repo)]) == 0


def test_r4e_control_a_regular_file_is_unaffected_and_symlinks_is_empty(tmp_path):
    """R4(e) control: no link anywhere, so nothing changes. Mutation: put every file in `symlinks`, or add a phantom target -> red."""
    repo = _repo(tmp_path / "repo", {"w.yml": _workflow("python3 tools/plain.py")}, codeowners=_OWN_TOOLS)
    assert set(cc.extract_references(repo / ".github" / "workflows")) == {"tools/plain.py"}
    report = cc.check(repo)
    assert report.symlinks == {} and report.uncovered == [] and report.unresolved == {}
    assert _run_main(["--repo-root", str(repo)]) == 0


# ---------------------------------------------------------------------------------------------------------------------------------------
# S3: the real tree, with the real declarations. What pr-checks runs.
# ---------------------------------------------------------------------------------------------------------------------------------------
def test_s3_the_real_repository_passes_its_own_check(monkeypatch, capsys):
    """S3. The check run on this repository, with the real EXCLUSIONS and DIRECTORY_INVOCATIONS, exits 0: every file the workflows run is
    owned, the directory invocations equal the declared list and nothing is unresolved. Mutation: any of those findings turns this red."""
    monkeypatch.setattr(cc, "DIRECTORY_INVOCATIONS", _REAL_DECLARED_DIRECTORIES)
    monkeypatch.setattr(cc, "GATE_INPUTS", _REAL_GATE_INPUTS)
    monkeypatch.setattr(cc, "GATE_INPUT_EXEMPTIONS", _REAL_GATE_INPUT_EXEMPTIONS)
    assert set(_REAL_DECLARED_DIRECTORIES) == set(REAL_DIRECTORY_INVOCATIONS)
    report = cc.check(ROOT)
    assert report.uncovered == [] and report.stale_exclusions == [] and report.unlisted_directories == {}, report
    assert report.stale_directories == [] and report.unresolved == {}, report
    assert _run_main(["--repo-root", str(ROOT)]) == 0
    assert "OK" in capsys.readouterr().out
