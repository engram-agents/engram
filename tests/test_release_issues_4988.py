"""#4988: issues close at the release. tools/release_issues.py is one file that every repository of the organisation copies unchanged; this
repository's part is the pr-checks step that runs its `check`, the fixed-in-dev workflow, and these cells.

C1  The file's own self-test (its RI-* cells) passes in this tree. It reads the workflows of this repository, so a workflow edit that breaks
    its rules (a `${{ }}` in the shell lines of the check, a trigger other than pull_request on fixed-in-dev) turns this red.
C2  The pr-checks step `closing-keyword` is wired as the comment above it says: one step, guarded like every PR-payload step, the PR's
    text only in `env:`, MODE `warn` or `fail`.
C3  The step's `run:` block, executed with a stub `gh`: a clean PR passes; a closing keyword passes with a ::warning:: in `warn` and fails in
    `fail`; an unreadable input (the API call fails) fails in BOTH modes.

Each cell's docstring names the mutation it must turn red under.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "release_issues.py"
WORKFLOW = ROOT / ".github" / "workflows" / "pr-checks.yml"
GUARD = "github.event_name == 'pull_request' && (success() || failure())"

needs_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="release_issues.py needs Python 3.12 (it says so itself)")


def _step():
    wf = yaml.safe_load(WORKFLOW.read_text())
    steps = [s for s in wf["jobs"]["pr-checks"]["steps"] if str(s.get("name", "")).startswith("closing-keyword")]
    assert len(steps) == 1, [s.get("name") for s in steps]
    return steps[0]


@needs_312
def test_the_tools_own_self_test_passes_in_this_tree():
    """C1. Mutation: break any RI-* rule in the tool, or put a `${{ }}` into the check's shell lines, or give fixed-in-dev.yml a push trigger -> red."""
    p = subprocess.run([sys.executable, "-I", str(TOOL), "--selftest"], capture_output=True, text=True, cwd=ROOT)
    assert p.returncode == 0, p.stdout[-1500:] + p.stderr[-500:]
    assert "FAIL" not in p.stdout and "all cases passed" in p.stdout


def test_the_closing_keyword_step_is_wired_as_documented():
    """C2. Mutation: drop the pull_request guard (the merge queue has no PR payload), put the title or body into the run block, or set MODE to
    anything but `fail` (back to `warn`, say) -> red."""
    s = _step()
    assert s["if"].startswith("github.event_name == 'pull_request' && (") and "(success() || failure())" in s["if"], s["if"]
    assert s["env"]["MODE"] == "fail"
    for key in ("PR_TITLE", "PR_BODY", "PR_NUMBER", "REPO", "GH_TOKEN"):
        assert key in s["env"], key
    assert "${{" not in s["run"], "the PR's text may reach the script only through env: entries and files"
    assert "tools/release_issues.py check" in s["run"]


def test_the_step_skips_a_pull_request_whose_base_is_the_default_branch():
    """C4. The release PR (release/X.Y.Z -> the default branch) carries `Closes #N.` lines on purpose, so the blocking step must not run on it. The
    workflow has no base filter, so the step's own `if:` holds the test: base.ref != the repository's default branch, never a branch name.
    Mutation: delete the term -> red; write 'main' (or any branch name) instead of default_branch -> red; turn `!=` into `==` -> red."""
    cond = _step()["if"]
    assert re.search(r"github\.event\.pull_request\.base\.ref\s*!=\s*github\.event\.repository\.default_branch\b", cond), cond
    assert not re.search(r"""['"](main|master|dev)['"]""", cond), cond
    assert "(success() || failure())" in cond and "github.event_name == 'pull_request'" in cond


def test_a_release_shaped_body_is_what_check_refuses_so_the_exemption_has_a_reason(tmp_path):
    """C5. The body `release_issues.py collect` writes for the release PR holds closing lines, and `check` exits 1 on it. If this ever passes, the
    exemption in C4 is no longer needed. Mutation: none in the workflow; this pins the reason."""
    body = tmp_path / "body.txt"
    body.write_text("## Issues closed by this release\n\nCloses #12. (fixed by #34)\n")
    commits = tmp_path / "commits.txt"
    commits.write_text("a message\n----\n")
    p = subprocess.run([sys.executable, "-I", str(TOOL), "check", "--title=release 1.2.3", "--body-file", str(body), "--commits-file", str(commits)],
                       capture_output=True, text=True, cwd=ROOT)
    assert p.returncode == 1, (p.returncode, p.stdout, p.stderr)


def test_the_reviewer_agent_states_the_trailer_rule_not_the_old_pairing():
    """C6. engram-pr-reviewer.md tells the reviewer the new rule: the trailer, no closing keyword, the release PR exempt. Mutation: restore the
    `[closes #N]` title pairing or the closingIssuesReferences query -> red."""
    text = (ROOT / "src" / "engram" / "agents" / "claude" / "engram-pr-reviewer.md").read_text()
    a = text.index("GitHub PR-closure rule")
    block = text[a:text.index("\n- **", a + 10) if "\n- **" in text[a + 10:] else len(text)]
    assert "Addresses at release" in block and "default branch" in block
    assert "closingIssuesReferences" not in block and "Title missing" not in block and "[closes #N]" not in block


def test_python_3_12_is_set_up_before_the_closing_keyword_step():
    """C2b. release_issues.py refuses anything older than 3.12 (exit 2, fatal in both modes), and the runner image's python3 is not pinned. The one
    setup step sits before the anti-dup step, which is the first to call the tool (tests/test_anti_dup_trailer_4988.py pins that side).
    Mutation: set the step's python-version below 3.12, or remove the step, or move it after the closing-keyword step -> red."""
    wf = yaml.safe_load(WORKFLOW.read_text())
    steps = wf["jobs"]["pr-checks"]["steps"]
    names = [str(s.get("name", "")) for s in steps]
    at = next(i for i, n in enumerate(names) if n.startswith("closing-keyword"))
    setups = [s for s in steps[:at] if str(s.get("uses", "")).startswith("actions/setup-python@") and str(s.get("with", {}).get("python-version", "")).startswith("3.1")]
    assert setups, "no setup-python 3.1x step before the closing-keyword step"
    major, minor = (int(x) for x in str(setups[0]["with"]["python-version"]).split(".")[:2])
    assert (major, minor) >= (3, 12), setups[0]["with"]


def _run_block(tmp_path, *, mode, body="", title="A title", commits="a message", api_fails=False, bad_bytes=False):
    s = _step()
    (tmp_path / "bin").mkdir(exist_ok=True)
    stub = tmp_path / "bin" / "gh"
    # the stub REFUSES a call that is not the one the step must make: the commits of THIS pull request, every page, one message per record with a ---- line after it
    stub.write_text('#!/bin/bash\n[ "$1" = "api" ] && [ "$2" = "repos/o/r/pulls/1/commits" ] && [ "$3" = "--paginate" ] && [ "$4" = "--jq" ] && [ "$5" = \'.[].commit.message + "\\n----"\' ] || { echo "stub: unexpected gh call: $*" >&2; exit 1; }\n[ -n "$STUB_FAIL" ] && { echo "stub: api down" >&2; exit 1; }\n[ -n "$STUB_BYTES" ] && printf "\\xff\\xfe\\n----\\n" || printf "%s\\n----\\n" "$STUB_COMMITS"\n')
    stub.chmod(0o755)
    script = tmp_path / "block.sh"
    script.write_text(s["run"])
    env = {**os.environ, "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "MODE": mode, "PR_BODY": body, "PR_TITLE": title,
           "PR_NUMBER": "1", "REPO": "o/r", "GH_TOKEN": "x", "STUB_COMMITS": commits, "STUB_FAIL": "1" if api_fails else "", "STUB_BYTES": "1" if bad_bytes else ""}
    return subprocess.run(["bash", "-e", str(script)], capture_output=True, text=True, cwd=ROOT, env=env)


@needs_312
@pytest.mark.parametrize("mode,body,title,commits,api_fails,bad_bytes,rc,needle", [
    ("warn", "Addresses at release: #5", "T", "msg", False, False, 0, ""),                                   # clean passes
    ("fail", "Addresses at release: #5", "T", "msg", False, False, 0, ""),                                   # clean passes in fail mode too
    ("warn", "Closes #5", "T", "msg", False, False, 0, "::warning::"),                                       # a keyword warns, passes
    ("fail", "Closes #5", "T", "msg", False, False, 1, "::error::release_issues.py check: this PR names its issues"),  # a keyword fails in fail mode, under a summary that does not name only keywords
    ("fail", "Part of #5. Addresses at release: #5", "T", "msg", False, False, 1, "not at the start of a line"),     # a mid-line trailer fails in fail mode (#5250)
    ("warn", "Part of #5. Addresses at release: #5", "T", "msg", False, False, 0, "::warning::release_issues.py check: this PR names its issues"),  # ... and only warns in warn mode
    ("fail", "x", "-x", "msg", False, False, 0, ""),                                                  # a dash-leading one-word title is a value, not an option (the --title= form)
    ("fail", "x", "-fixes #3", "msg", False, False, 1, "title"),                                      # a title that starts with a dash is read, not taken for an option
    ("fail", "x", "T", "fix: it\n\nFixes #7", False, False, 1, "commit 1"),                                  # a commit message is read
    ("fail", "an example `Closes #5`", "T", "msg", False, False, 0, ""),                                    # a body example in backticks is legal
    ("warn", "x", "T", "msg", True, False, 2, "could not read the commits"),                                 # a broken input fails in warn mode too
    ("fail", "x", "T", "msg", True, False, 2, "could not read the commits"),
    ("warn", "x", "T", "msg", False, True, 2, "could not run (exit 2)"),                              # the script itself cannot read its input: a broken check
    ("fail", "x", "T", "msg", False, True, 2, "could not run (exit 2)"),
])
def test_the_step_warns_or_fails_by_mode_and_a_broken_check_always_fails(tmp_path, mode, body, title, commits, api_fails, bad_bytes, rc, needle):
    """C3. Mutation: let `warn` swallow rc 2 (the broken-check path), invert the MODE test, drop the commits file, or read the body with its code
    spans -> the matching case red."""
    p = _run_block(tmp_path, mode=mode, body=body, title=title, commits=commits, api_fails=api_fails, bad_bytes=bad_bytes)
    assert p.returncode == rc, (p.returncode, p.stdout, p.stderr)
    assert needle in p.stdout + p.stderr, (needle, p.stdout, p.stderr)
