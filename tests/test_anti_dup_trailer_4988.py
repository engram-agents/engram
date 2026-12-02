"""#4988: the anti-dup step of pr-checks reads the issues a PR names with `Addresses at release: #N`, not a closing keyword.

The step's `run:` block is taken out of the workflow YAML and run under `bash -e` with a stub `gh` on PATH, as tests/test_release_issues_4988.py
does for the closing-keyword step. The stub refuses any call whose arguments are not the ones the step must make, and logs every call it accepts.
It runs the step's own `--jq` filter through the real `jq`, so a broken filter turns a cell red. (Real `gh` runs the filter with gojq; the filters
use only syntax both accept: no look-behind, no multi-line flag.)

Cells (each docstring names the mutation that must turn it red):
 T1  wiring: one step, guarded, the PR's text only in `env:`, calls `release_issues.py trailer`, holds no closing-keyword grep.
 T2  Python 3.12 is set up once, before the anti-dup step (the first user of release_issues.py) and so before closing-keyword.
 T3  a target issue CLOSED -> ::error:: and exit 1; the other targets are still checked.
 T4  a target issue OPEN and labelled fixed-in-dev -> ::warning:: only, exit 0.
 T5  another OPEN PR names the same issue in its trailer -> ::warning::, exit 0; a closing keyword in another PR's body is not read.
 T6  no trailer (also a trailer only in a fenced block or inside a sentence's code span): one line, exit 0, no API call.
 T7  an API failure on the issue is a warning, never a finding.
 T8  release_issues.py failing (exit 2) is a broken check: the step fails with that status.
 T9  a reference to another repository is noticed, not looked up; the same repository written in full, in any letter case, is looked up.
 T10 text in the body reaches the shell only as data.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pr-checks.yml"
GUARD = "github.event_name == 'pull_request' && (success() || failure())"

_py = subprocess.run(["python3", "-c", "import sys; print(sys.version_info >= (3, 12))"], capture_output=True, text=True)
needs_env = pytest.mark.skipif(
    _py.stdout.strip() != "True" or shutil.which("jq") is None,
    reason="the step runs release_issues.py with the `python3` on PATH (3.12 or newer) and the stub runs the step's filter through jq",
)

# The stub gh. Issue state comes from STUB_ISSUES, a JSON object {"7": {"state": "OPEN", "labels": [{"name": "x"}]}, "9": "fail"}; open PRs from STUB_PRS.
STUB = r"""#!/bin/bash
echo "$*" >> "$STUB_LOG"
if [ "$1" = "issue" ] && [ "$2" = "view" ] && [ "$4" = "--repo" ] && [ "$5" = "o/r" ] && [ "$6" = "--json" ] && [ "$7" = "state,labels" ] && [ "$8" = "--jq" ] && [ $# -eq 9 ]; then
  item=$(jq -c --arg n "$3" '.[$n] // "missing"' <<<"$STUB_ISSUES")
  if [ "$item" = '"fail"' ] || [ "$item" = '"missing"' ]; then echo "stub: api down" >&2; exit 1; fi
  jq -r "$9" <<<"$item"
elif [ "$1" = "pr" ] && [ "$2" = "list" ] && [ "$3" = "--repo" ] && [ "$4" = "o/r" ] && [ "$5" = "--state" ] && [ "$6" = "open" ] && [ "$7" = "--limit" ] && [ "$8" = "200" ] && [ "$9" = "--json" ] && [ "${10}" = "number,body" ] && [ "${11}" = "--jq" ] && [ $# -eq 12 ]; then
  [ -n "$STUB_PRS_FAIL" ] && { echo "stub: api down" >&2; exit 1; }
  jq -r "${12}" <<<"$STUB_PRS"
else
  echo "stub: unexpected gh call: $*" >&2; exit 1
fi
"""


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["pr-checks"]["steps"]


def _step():
    found = [s for s in _steps() if str(s.get("name", "")).startswith("anti-dup")]
    assert len(found) == 1, [s.get("name") for s in found]
    return found[0]


def _run(tmp_path, *, body="", issues=None, prs=None, prs_fail=False, python_shim=None, repo="o/r"):
    (tmp_path / "bin").mkdir(exist_ok=True)
    gh = tmp_path / "bin" / "gh"
    gh.write_text(STUB)
    gh.chmod(0o755)
    if python_shim:
        py = tmp_path / "bin" / "python3"
        py.write_text(python_shim)
        py.chmod(0o755)
    script = tmp_path / "block.sh"
    script.write_text(_step()["run"])
    log = tmp_path / "calls.log"
    log.write_text("")
    env = {**os.environ, "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"], "RUNNER_TEMP": str(tmp_path), "PR_BODY": body, "PR_NUMBER": "1",
           "REPO": repo, "GH_TOKEN": "x", "STUB_LOG": str(log), "STUB_ISSUES": json.dumps(issues or {}), "STUB_PRS": json.dumps(prs or []),
           "STUB_PRS_FAIL": "1" if prs_fail else ""}
    p = subprocess.run(["bash", "-e", str(script)], capture_output=True, text=True, cwd=ROOT, env=env)
    return p, log.read_text().splitlines()


def _issue(state="OPEN", *labels):
    return {"state": state, "labels": [{"name": n} for n in labels]}


# ── T1, T2: wiring ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_anti_dup_step_is_wired_for_the_trailer():
    """T1. Mutation: drop the pull_request guard, put the body into the run block through `${{ }}`, call something other than `release_issues.py
    trailer`, or bring back the closing-keyword grep -> red."""
    s = _step()
    assert s["if"] == GUARD
    for key in ("PR_NUMBER", "PR_BODY", "REPO", "GH_TOKEN"):
        assert key in s["env"], key
    assert "${{" not in s["run"], "the PR's text may reach the shell only through env: entries and files"
    assert "tools/release_issues.py trailer" in s["run"]
    assert "close[sd]?" not in s["run"] and "fix(es|ed)?" not in s["run"], "the old closing-keyword grep must be gone"


def test_python_3_12_is_set_up_once_before_the_anti_dup_step():
    """T2. release_issues.py refuses anything older than 3.12 and the anti-dup step is the first to call it. Mutation: move the setup after the
    anti-dup step, lower its version, or add a second setup-python step between anti-dup and closing-keyword -> red."""
    steps = _steps()
    names = [str(s.get("name", "")) for s in steps]
    anti = next(i for i, n in enumerate(names) if n.startswith("anti-dup"))
    closing = next(i for i, n in enumerate(names) if n.startswith("closing-keyword"))
    setups = [i for i in range(anti) if str(steps[i].get("uses", "")).startswith("actions/setup-python@")]
    assert setups, "no setup-python before the anti-dup step"
    assert steps[setups[-1]]["if"] == GUARD
    major, minor = (int(x) for x in str(steps[setups[-1]]["with"]["python-version"]).split(".")[:2])
    assert (major, minor) >= (3, 12)
    assert not [i for i in range(anti, closing) if str(steps[i].get("uses", "")).startswith("actions/setup-python@")], "one setup serves both steps"


# ── behaviour ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@needs_env
def test_a_closed_target_fails_and_the_other_targets_are_still_checked(tmp_path):
    """T3 (case 1a). Mutation: drop the CLOSED check -> this cell red alone; stop the loop at the first closed issue -> the second assertion red."""
    p, _ = _run(tmp_path, body="Addresses at release: #7 #8", issues={"7": _issue("CLOSED"), "8": _issue("OPEN")})
    assert p.returncode == 1, (p.stdout, p.stderr)
    assert "::error::Issue #7 is already CLOSED" in p.stdout
    assert "Issue #8 is open" in p.stdout
    assert "::warning::" not in p.stdout


@needs_env
def test_an_open_target_with_fixed_in_dev_warns_and_passes(tmp_path):
    """T4 (case 1b). Mutation: turn the warning into an exit 1 -> this cell red alone; stop reading the label -> the warning assertion red."""
    p, _ = _run(tmp_path, body="Addresses at release: #7", issues={"7": _issue("OPEN", "bug", "fixed-in-dev")})
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "::warning::" in p.stdout and "#7" in p.stdout and "next release" in p.stdout and "in its body" in p.stdout
    assert "::error::" not in p.stdout


@needs_env
def test_an_open_target_without_the_label_passes_quietly(tmp_path):
    """T4b. Mutation: warn on every open issue -> red."""
    p, _ = _run(tmp_path, body="Addresses at release: #7", issues={"7": _issue("OPEN", "bug")})
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "::warning::" not in p.stdout and "::error::" not in p.stdout


@needs_env
def test_another_open_pr_with_the_same_trailer_warns_and_passes(tmp_path):
    """T5 (case 2). Mutation: key the competing search on a closing keyword again -> the count assertion red; do not exclude this PR's own number
    -> the self-match assertion red; match #7 inside #70 -> the other-issue assertion red."""
    prs = [
        {"number": 1, "body": "Addresses at release: #7"},            # this PR itself
        {"number": 2, "body": "text\naddresses at release: #7, #9"},  # competes (letter case and a list are read)
        {"number": 3, "body": "Closes #7"},                            # a closing keyword is not a trailer
        {"number": 4, "body": "Addresses at release: #70"},           # another issue
        {"number": 5, "body": None},
        {"number": 6, "body": "Addresses at release: other/repo#7"},  # the same number in another repository
    ]
    p, _ = _run(tmp_path, body="Addresses at release: #7", issues={"7": _issue("OPEN")}, prs=prs)
    assert p.returncode == 0, (p.stdout, p.stderr)
    warnings = [line for line in p.stdout.splitlines() if line.startswith("::warning::")]
    assert len(warnings) == 1, warnings
    named = warnings[0].split("open PR(s)")[-1].split("Check for")[0]
    assert "#2" in named
    for other in ("#1", "#3", "#4", "#5", "#6"):
        assert other not in named, (other, warnings)


@needs_env
def test_the_open_pr_search_asks_for_200_not_the_default_30(tmp_path):
    """T5c. `gh pr list` returns 30 by default, so the search would miss a competitor past the 30th. Mutation: drop `--limit 200` (the stub refuses
    the call, the search finds nothing) -> red."""
    prs = [{"number": 2, "body": "Addresses at release: #7"}]
    p, calls = _run(tmp_path, body="Addresses at release: #7", issues={"7": _issue("OPEN")}, prs=prs)
    assert [c for c in calls if c.startswith("pr list ") and "--limit 200" in c], calls
    assert "::warning::" in p.stdout and "#2" in p.stdout
    assert "200 newest" in _step()["run"], "the comment must say the search reads at most the 200 newest open PRs"


def test_a_failing_open_pr_listing_does_not_fail_the_step(tmp_path):
    """T5b. The competing-PR search has always been best effort. Mutation: let its failure end the step -> red."""
    p, _ = _run(tmp_path, body="Addresses at release: #7", issues={"7": _issue("OPEN")}, prs_fail=True)
    assert p.returncode == 0, (p.stdout, p.stderr)


@needs_env
@pytest.mark.parametrize("body", [
    "",
    "Closes #7",                                                    # the old keyword names nothing now
    "No trailer here.\nAddresses at release: none",
    "```\nAddresses at release: #7\n```\n",                          # a fenced block is an example (the tool's rule)
    "~~~\nAddresses at release: #7\n~~~\n",
    "an example: `Addresses at release: #7`",                       # the trailer must start its line: a span inside a sentence names nothing
    "`Addresses at release: #7`",                                   # a span that opens the line is not a trailer either: the line starts with a backtick
])
def test_no_trailer_passes_with_one_line_and_no_api_call(tmp_path, body):
    """T6. Mutation: look issues up when no trailer is found, or read a trailer in a fence -> the matching case red."""
    p, calls = _run(tmp_path, body=body, issues={"7": _issue("CLOSED")})
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert calls == [], calls
    assert len(p.stdout.strip().splitlines()) == 1, p.stdout


@needs_env
def test_an_api_failure_on_an_issue_is_a_warning_not_a_finding(tmp_path):
    """T7. Mutation: fail the step when the issue cannot be read, or let the failed call end the step silently (errexit) -> red."""
    p, _ = _run(tmp_path, body="Addresses at release: #9 #7", issues={"9": "fail", "7": _issue("OPEN")})
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "::warning::Could not fetch state for issue #9" in p.stdout
    assert "Issue #7 is open" in p.stdout, "the call that failed must not stop the loop"
    assert "::error::" not in p.stdout


@needs_env
def test_a_trailer_tool_that_cannot_run_is_a_broken_check_and_fails(tmp_path):
    """T8. Mutation: ignore the tool's exit status (an empty target list reads as 'no trailer') -> red."""
    p, calls = _run(tmp_path, body="Addresses at release: #7", python_shim="#!/bin/bash\necho 'boom' >&2\nexit 2\n")
    assert p.returncode == 2, (p.stdout, p.stderr)
    assert "::error::" in p.stdout and calls == []


@needs_env
def test_another_repository_is_noticed_and_the_same_one_written_in_full_is_looked_up(tmp_path):
    """T9. Mutation: look up another repository's issue number in this repository, or skip the full form of this one -> red."""
    p, calls = _run(tmp_path, body="Addresses at release: x/y#5 O/R#7", issues={"5": _issue("CLOSED"), "7": _issue("OPEN")})
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "::notice::x/y#5 is in another repository" in p.stdout
    assert "Issue #7 is open" in p.stdout
    assert not [c for c in calls if c.startswith("issue view 5 ")], calls


@needs_env
def test_body_text_is_data_not_shell(tmp_path):
    """T10. Mutation: write the body into the script text (`${{ }}` in run:) or `eval` it -> red."""
    evil = "Addresses at release: #7\n$(echo PWNED_SUB) `echo PWNED_TICK` \"; echo PWNED_QUOTE; '"
    p, _ = _run(tmp_path, body=evil, issues={"7": _issue("OPEN")})
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "PWNED" not in p.stdout + p.stderr
