"""Contract-first cells for ``baton ready`` (#5122).

``baton ready PR-N`` is a READ-ONLY readiness check for the owner press: it
reports every surface that can say no before a press (baton turn, approval
binding, CI, tip claim, guard-set scope) and exits non-zero when any of them
says no. It never merges.

The cells below target the single PURE function that turns already-fetched
inputs into five ``(surface, verdict, value)`` rows plus the exit status, where
``verdict`` is ``ok`` / ``declared`` / ``NO``. The gathering step (the only
place that shells out) is exercised separately by the seam cells near the
bottom; every cell here injects its inputs.
"""

import argparse
import os
import sys
from pathlib import Path

import pytest

_TOOLS_DIR = str(Path(__file__).parent.parent / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.append(_TOOLS_DIR)

_SRC_DIR = str(Path(__file__).parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

import baton as _baton  # noqa: E402

# Synthetic 40-character SHAs for fixtures. Written as expressions, not
# literals, so the repo's full-length-hash guard does not read them as commit
# pins -- and so it still catches a REAL literal pin added to this file later.
HEAD = "abcdef01" * 5
OLD = "1" * 40
CLAIMED = "2" * 40
OTHER = "3" * 40

SURFACES = ("baton", "approval", "ci", "tip", "scope")

# Epochs for the fixture times below, computed once so the mtime cells are
# deterministic rather than depending on the wall clock.
_HEAD_EPOCH = 1796788800.0    # 2026-12-09T04:00:00Z
_AFTER_HEAD_EPOCH = 1796796000.0  # 2026-12-09T06:00:00Z

_GUARD_TESTS = ["tests/test_a.py", "tests/test_b.py"]
_TOOL_CHECKS = ["tools/x.py", "tools/y.py"]


_GREEN_SUMMARY = "=== 393 passed, 1 skipped in 8.21s ==="


def _ran_file(tmp_path: Path, content: str = None, mtime: float = _AFTER_HEAD_EPOCH) -> str:
    """Write a declared guard-set run file with a deterministic mtime."""
    ran = tmp_path / "guards.txt"
    if content is None:
        content = "\n".join(_GUARD_TESTS) + "\n" + _GREEN_SUMMARY + "\n"
    ran.write_text(content)
    os.utime(ran, (mtime, mtime))
    return str(ran)


def _check_runs(*runs) -> dict:
    """A check-runs API payload holding *runs* (one page)."""
    return {"total_count": len(runs), "check_runs": list(runs)}


def _ok_kwargs(tmp_path: Path) -> dict:
    """A fully-passing input set; each cell overrides exactly one axis."""
    return dict(
        baton_fields={
            "turn": "borges",
            "phase": "merge",
            "colleague": "ariadne",
            "status": "in-progress",
            "github": "pr/example-org/example-repo/7",
        },
        caller="borges",
        reviews=[
            {
                "state": "APPROVED",
                "commit_id": HEAD,
                "submitted_at": "2026-12-09T05:00:00Z",
                "user": {"login": "ariadne"},
            }
        ],
        check_runs_payload=_check_runs(
            {
                "id": 11,
                "name": "pr-checks",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            }
        ),
        merge_state="CLEAN",
        pr_state="OPEN",
        pr_is_draft=False,
        head_sha=HEAD,
        head_committer_time="2026-12-09T04:00:00Z",
        claimed_tip=CLAIMED,
        base_sha=CLAIMED,
        base_sha_why=None,
        guard_set=(list(_GUARD_TESTS), list(_TOOL_CHECKS)),
        guard_set_why=None,
        guard_set_ran=_ran_file(tmp_path),
    )


def _row(rows, surface):
    matches = [r for r in rows if r[0] == surface]
    assert len(matches) == 1, f"expected exactly one {surface!r} row, got {matches!r}"
    return matches[0]


def _verdict(rows, surface):
    return _row(rows, surface)[1]


# ---------------------------------------------------------------------------
# C1 -- all five ok -> exit 0, five rows in the fixed order
# ---------------------------------------------------------------------------

def test_c1_all_ok_exits_0_with_five_rows_in_fixed_order(tmp_path):
    rows, status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert [r[0] for r in rows] == list(SURFACES)
    assert all(r[1] == "ok" for r in rows), rows
    assert status == 0


# ---------------------------------------------------------------------------
# C2 -- turn is another participant -> baton NO, exit 1
# ---------------------------------------------------------------------------

def test_c2_turn_with_another_participant_is_baton_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["baton_fields"] = dict(kw["baton_fields"], turn="ariadne")
    rows, status = _baton._ready_rows(**kw)
    baton = _row(rows, "baton")
    assert baton[1] == "NO"
    assert "turn=ariadne" in baton[2]
    assert status == 1


def test_c2_turn_with_caller_is_baton_ok(tmp_path):
    # Control: the same baton with the turn back at the caller passes, so the
    # C2 refusal above is not the row failing for some unrelated reason.
    rows, status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert _row(rows, "baton")[1] == "ok"
    assert status == 0


def test_c2b_closed_baton_with_our_turn_is_baton_no(tmp_path):
    # A closed baton keeps whatever `turn` it had, so the turn test alone would
    # call an already-merged PR ready -- the exact state a PR is in the moment
    # after its own press. Both closed statuses must refuse.
    for closed in ("merged", "cancelled"):
        kw = _ok_kwargs(tmp_path)
        kw["baton_fields"] = dict(kw["baton_fields"], status=closed)
        rows, exit_status = _baton._ready_rows(**kw)
        baton = _row(rows, "baton")
        assert baton[1] == "NO", closed
        assert f"status={closed}" in baton[2]
        assert exit_status == 1, closed


# ---------------------------------------------------------------------------
# C3 -- approval binding is the head, not merely "approved"
# ---------------------------------------------------------------------------

def test_c3_no_approved_review_is_approval_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = []
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "NO"
    assert status == 1


def test_c3_approval_on_an_older_commit_is_approval_no(tmp_path):
    # The discriminating case: reviewDecision would say "approved", but the
    # approval is bound to a superseded commit.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "APPROVED",
            "commit_id": OLD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "ariadne"},
        }
    ]
    rows, status = _baton._ready_rows(**kw)
    approval = _row(rows, "approval")
    assert approval[1] == "NO"
    assert "head=" in approval[2]
    assert status == 1


def test_c3_approval_on_the_head_but_before_the_commit_time_is_no(tmp_path):
    # "submitted_at is not earlier than the head commit's committer time"
    kw = _ok_kwargs(tmp_path)
    kw["head_committer_time"] = "2026-12-09T06:00:00Z"
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "NO"
    assert status == 1


# ---------------------------------------------------------------------------
# Approval: the LATEST review per reviewer login decides
# ---------------------------------------------------------------------------

def test_a1_approved_then_later_changes_requested_by_same_login_is_no(tmp_path):
    # A re-review that withdraws the approval must win over the earlier
    # APPROVED row. Reading "any APPROVED row exists" is the bug.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "APPROVED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "ariadne"},
        },
        {
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T07:00:00Z",
            "user": {"login": "ariadne"},
        },
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "NO"
    assert status == 1


def test_a1b_later_approved_over_earlier_changes_requested_is_ok(tmp_path):
    # The same rule, opposite order: an approval submitted after the objection
    # is the reviewer's current opinion.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T04:30:00Z",
            "user": {"login": "ariadne"},
        },
        {
            "state": "APPROVED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "ariadne"},
        },
    ]
    rows, _status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "ok"


def test_a1c_approved_then_later_commented_by_same_login_is_still_ok(tmp_path):
    # GitHub's own rule is narrower than "latest review of any state": ONLY a
    # later CHANGES_REQUESTED (or a dismissal) withdraws an approval. A routine
    # follow-up COMMENTED note is not a revocation, so the approval stands.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "APPROVED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "ariadne"},
        },
        {
            "state": "COMMENTED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T07:00:00Z",
            "user": {"login": "ariadne"},
        },
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "ok"
    assert status == 0


def test_a1d_approved_then_later_dismissed_by_same_login_is_no(tmp_path):
    # DISMISSED is decisive: the approval it replaces no longer stands.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "APPROVED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "ariadne"},
        },
        {
            "state": "DISMISSED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T07:00:00Z",
            "user": {"login": "ariadne"},
        },
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "NO"
    assert status == 1


def test_a3_comment_only_login_contributes_nothing_but_an_approval_does(tmp_path):
    # A login whose reviews are only COMMENTED/PENDING has no decisive opinion
    # and contributes no approval -- and its presence must not suppress a
    # second login's current APPROVED review.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "COMMENTED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "sol"},
        },
        {
            "state": "PENDING",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T06:00:00Z",
            "user": {"login": "sol"},
        },
        {
            "state": "APPROVED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:30:00Z",
            "user": {"login": "ariadne"},
        },
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "ok"
    assert status == 0


def test_a2_one_logins_latest_approval_survives_another_logins_changes_requested(
    tmp_path,
):
    # Grouping is PER LOGIN: a second reviewer's objection does not erase the
    # approving reviewer's current APPROVED opinion.
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = [
        {
            "state": "APPROVED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T05:00:00Z",
            "user": {"login": "ariadne"},
        },
        {
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "submitted_at": "2026-12-09T06:00:00Z",
            "user": {"login": "sol"},
        },
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] == "ok"
    assert status == 0


# ---------------------------------------------------------------------------
# C4 -- CI: the STRICT question over every run of the required check on this
# head, with mergeStateStatus the only fallback
# ---------------------------------------------------------------------------

def test_c4_strict_success_passes_whatever_merge_state_says(tmp_path):
    # The ci row answers only the CI question; a BLOCKED mergeStateStatus
    # belongs to the approval row, not here.
    kw = _ok_kwargs(tmp_path)
    kw["merge_state"] = "BLOCKED"
    rows, _status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] == "ok"


def test_c4_cancelled_same_sha_run_blocks_even_beside_successes(tmp_path):
    # FLIPPED from the pre-#4646 reading: the merge policy says a cancelled
    # same-SHA run can block a merge even when another run of the check
    # passed, so the strict read must NOT dedupe it away.
    kw = _ok_kwargs(tmp_path)
    kw["check_runs_payload"] = _check_runs(
        {
            "id": 11,
            "name": "pr-checks",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
        {
            "id": 12,
            "name": "pr-checks",
            "status": "COMPLETED",
            "conclusion": "CANCELLED",
        },
    )
    kw["merge_state"] = "BLOCKED"
    rows, status = _baton._ready_rows(**kw)
    ci = _row(rows, "ci")
    assert ci[1] == "NO"
    assert "strict=not-all-success" in ci[2]
    assert status == 1


def test_c4_not_all_success_passes_on_clean_and_prints_both_readings(tmp_path):
    # mergeStateStatus=CLEAN is GitHub's own merge gate answer, so a stale
    # cancelled run cannot false-block a PR GitHub says is mergeable. Both raw
    # readings appear in the value so the owner can see the disagreement.
    kw = _ok_kwargs(tmp_path)
    kw["check_runs_payload"] = _check_runs(
        {
            "id": 11,
            "name": "pr-checks",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        },
        {
            "id": 12,
            "name": "pr-checks",
            "status": "COMPLETED",
            "conclusion": "CANCELLED",
        },
    )
    kw["merge_state"] = "CLEAN"
    rows, status = _baton._ready_rows(**kw)
    ci = _row(rows, "ci")
    assert ci[1] == "ok"
    assert "strict=not-all-success" in ci[2]
    assert "mergeStateStatus=CLEAN" in ci[2]
    assert status == 0


def test_c4_unknown_payload_with_clean_is_ok_with_blocked_is_no(tmp_path):
    # Fail closed where GitHub will not answer: an unavailable check-runs
    # payload is never a pass on its own, but a CLEAN mergeStateStatus is.
    clean = _ok_kwargs(tmp_path)
    clean["check_runs_payload"] = None
    clean["merge_state"] = "CLEAN"
    rows, _status = _baton._ready_rows(**clean)
    assert _row(rows, "ci")[1] == "ok"
    assert "strict=unknown" in _row(rows, "ci")[2]

    blocked = _ok_kwargs(tmp_path)
    blocked["check_runs_payload"] = None
    blocked["merge_state"] = "BLOCKED"
    rows, status = _baton._ready_rows(**blocked)
    assert _row(rows, "ci")[1] == "NO"
    assert "mergeStateStatus=BLOCKED" in _row(rows, "ci")[2]
    assert status == 1


def test_c4_pending_required_check_without_clean_is_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["check_runs_payload"] = _check_runs(
        {"id": 11, "name": "pr-checks", "status": "IN_PROGRESS", "conclusion": None}
    )
    kw["merge_state"] = "BLOCKED"
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] == "NO"
    assert "strict=pending" in _row(rows, "ci")[2]
    assert status == 1


def test_c4_missing_required_check_is_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["check_runs_payload"] = _check_runs(
        {"id": 11, "name": "some-other-check", "status": "COMPLETED", "conclusion": "SUCCESS"}
    )
    kw["merge_state"] = "BLOCKED"
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] == "NO"
    assert status == 1


def test_c4c_non_dict_check_run_does_not_crash(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["check_runs_payload"] = {
        "total_count": 2,
        "check_runs": [
            {"id": 11, "name": "pr-checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
            "junk",  # a malformed element must be filtered, not indexed
        ],
    }
    rows, _status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] == "ok"


# ---------------------------------------------------------------------------
# C5 -- the tip claim handshake reads the base from the API, not a local ref
# ---------------------------------------------------------------------------

def test_c5_base_sha_equal_to_claim_is_tip_ok(tmp_path):
    rows, status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    tip = _row(rows, "tip")
    assert tip[1] == "ok"
    assert "claimed=" in tip[2] and "origin=" in tip[2]
    assert status == 0


def test_c5_base_sha_unavailable_is_tip_no_and_prints_the_reason(tmp_path):
    # A failed read must never fall back to a locally-cached value: that is the
    # failure the surface exists to catch.
    kw = _ok_kwargs(tmp_path)
    kw["base_sha"] = None
    kw["base_sha_why"] = "gh not found on PATH"
    rows, status = _baton._ready_rows(**kw)
    tip = _row(rows, "tip")
    assert tip[1] == "NO"
    assert "origin=unavailable" in tip[2]
    assert "gh not found on PATH" in tip[2]
    assert status == 1


def test_c5_claimed_tip_mismatch_is_tip_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["base_sha"] = OTHER
    rows, status = _baton._ready_rows(**kw)
    tip = _row(rows, "tip")
    assert tip[1] == "NO"
    assert "claimed=" in tip[2] and "origin=" in tip[2]
    assert status == 1


def test_c5_claimed_tip_absent_is_tip_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["claimed_tip"] = None
    kw["base_sha"] = None
    rows, status = _baton._ready_rows(**kw)
    tip = _row(rows, "tip")
    assert tip[1] == "NO"
    assert tip[2] == "--claimed-tip not given"
    assert status == 1


# ---------------------------------------------------------------------------
# C6 -- the guard-set declaration: existence, every guard path, and freshness
# ---------------------------------------------------------------------------

def test_c6_guard_set_unavailable_is_scope_no_and_names_why(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set"] = None
    kw["guard_set_why"] = "no repo root (pytest.ini + tests/) found; tried --repo-root"
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "no repo root" in scope[2]
    assert scope[2].strip() != "guard_set unavailable"
    assert status == 1


def test_c6_guard_set_ran_missing_file_is_scope_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = str(tmp_path / "does-not-exist.txt")
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "scope")[1] == "NO"
    assert status == 1


def test_c6_guard_set_ran_empty_file_is_scope_no(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = str(empty)
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "scope")[1] == "NO"
    assert status == 1


def test_c6_guard_set_ran_missing_one_guard_path_is_scope_no_naming_it(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(tmp_path, content="tests/test_a.py\n")
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "tests/test_b.py" in scope[2]
    assert status == 1


def test_c6b_scope_accepts_verbose_pytest_log_lines(tmp_path):
    # The declaration file is a test-RUN log, not a list of bare paths: a
    # verbose pytest run writes `tests/test_x.py::test_name PASSED`. A guard
    # path counts when it appears ANYWHERE in the text, so this is ok -- the
    # whole-line equality check refused every realistic log.
    kw = _ok_kwargs(tmp_path)
    kw["guard_set"] = (
        ["tests/test_baton.py", "tests/test_baton_ready_5122.py"],
        list(_TOOL_CHECKS),
    )
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content=(
            "tests/test_baton.py::test_a PASSED\n"
            "tests/test_baton_ready_5122.py::test_b PASSED\n"
            + _GREEN_SUMMARY + "\n"
        ),
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "ok", scope
    assert status == 0


def test_c6b_scope_missing_one_path_in_a_verbose_log_names_only_the_missing_one(
    tmp_path,
):
    # The path that DOES appear in the log must not be reported as missing;
    # only the genuinely absent one is named.
    kw = _ok_kwargs(tmp_path)
    kw["guard_set"] = (
        ["tests/test_baton.py", "tests/test_baton_ready_5122.py"],
        list(_TOOL_CHECKS),
    )
    kw["guard_set_ran"] = _ran_file(
        tmp_path, content="tests/test_baton.py::test_a PASSED\n"
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "missing declared guard test tests/test_baton_ready_5122.py" in scope[2]
    assert status == 1


def test_c6_guard_set_ran_older_than_head_is_scope_no_naming_mtime(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(tmp_path, mtime=_HEAD_EPOCH - 3600.0)
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "mtime" in scope[2]
    assert status == 1


def test_c6_guard_set_ran_all_three_hold_is_scope_ok(tmp_path):
    kw = _ok_kwargs(tmp_path)
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "ok"
    assert "guard_tests=2" in scope[2]
    assert "tool_checks=2" in scope[2]
    assert "tools/x.py" in scope[2]
    assert status == 0


def test_c6c_failed_guard_set_run_is_scope_no_and_prints_the_summary(tmp_path):
    # A log naming every guard path, fresh, but whose pytest run FAILED must
    # refuse: naming the files proves they RAN, not that they PASSED. Before
    # this cell existed, the same input read ok and `baton ready` printed READY
    # over a red guard set.
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content="\n".join(_GUARD_TESTS) + "\n=== 56 failed in 3.2s ===\n",
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "56 failed in 3.2s" in scope[2]
    assert status == 1


def test_c6c_green_guard_set_run_control_is_scope_ok_and_prints_the_summary(
    tmp_path,
):
    # Control on the SAME paths and mtime: only the summary differs, so the
    # refusal above is the failure report and not another axis of the fixture.
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content="\n".join(_GUARD_TESTS) + "\n" + _GREEN_SUMMARY + "\n",
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "ok"
    assert _GREEN_SUMMARY in scope[2]
    assert status == 0


def test_c6d_one_failure_beside_passes_is_scope_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content=(
            "\n".join(_GUARD_TESTS)
            + "\n=== 1 failed, 55 passed in 3.2s ===\n"
        ),
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "1 failed, 55 passed" in scope[2]
    assert status == 1


def test_c6d_no_summary_line_is_scope_no_naming_the_missing_summary(tmp_path):
    # Paths named, fresh, but no pytest summary at all: the run's outcome is
    # unknown, so the row refuses rather than assuming it passed.
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(tmp_path, content="\n".join(_GUARD_TESTS) + "\n")
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "no pytest summary" in scope[2]
    assert status == 1


@pytest.mark.parametrize(
    "summary",
    [
        "=== no tests ran in 0.01s ===",
        "=== 0 passed in 0.02s ===",
    ],
)
def test_c6d_summary_with_no_passing_test_is_scope_no(tmp_path, summary):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content="\n".join(_GUARD_TESTS) + "\n" + summary + "\n",
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "no passing test" in scope[2]
    assert status == 1


def test_c6d_trailing_non_summary_line_after_the_summary_is_ignored(tmp_path):
    # A caller may append an exit marker after pytest's output; the summary
    # lookup reads the last SUMMARY line, not simply the last line.
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content=(
            "\n".join(_GUARD_TESTS)
            + "\n" + _GREEN_SUMMARY + "\nexit code: 0\n"
        ),
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "ok"
    assert _GREEN_SUMMARY in scope[2]
    assert status == 0


def test_c6_head_time_unavailable_makes_scope_declared_not_refused(tmp_path):
    # Without the head's committer time the freshness check cannot be
    # evaluated; the surface must say so rather than refuse or claim ok.
    kw = _ok_kwargs(tmp_path)
    kw["head_committer_time"] = None
    rows, _status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "declared"


def test_c6c_failed_run_with_head_time_unavailable_is_still_scope_no(tmp_path):
    # The pytest-summary leg proves the guard set PASSED; it must not depend
    # on the mtime leg, which cannot even be evaluated here. Before this cell
    # existed the summary lived inside the mtime `else`, so an unparseable
    # head time skipped it and a red guard set read `declared` -- not a
    # refusal.
    kw = _ok_kwargs(tmp_path)
    kw["head_committer_time"] = None
    kw["guard_set_ran"] = _ran_file(
        tmp_path,
        content="\n".join(_GUARD_TESTS) + "\n=== 56 failed in 3.2s ===\n",
    )
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "56 failed in 3.2s" in scope[2]
    assert status == 1


def test_c6c_green_run_with_head_time_unavailable_control_is_declared(tmp_path):
    # Control on the SAME path: a green summary with the head time unavailable
    # still reads `declared` -- the summary leg passing does not turn the
    # unevaluable freshness check into `ok`.
    kw = _ok_kwargs(tmp_path)
    kw["head_committer_time"] = None
    rows, _status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "declared"


def test_c6_guard_set_ran_absent_is_scope_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = None
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] == "NO"
    assert "--guard-set-ran not given" in scope[2]
    assert status == 1


def test_c6b_scope_row_is_one_line(tmp_path):
    # The documented format is one line per surface.
    rows, _status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert "\n" not in _row(rows, "scope")[2]
    assert "tools=tools/x.py" in _row(rows, "scope")[2]


# ---------------------------------------------------------------------------
# C7 -- a missing baton file is a refusal row, not a traceback
# ---------------------------------------------------------------------------

def test_c7_missing_baton_file_is_baton_no_without_traceback(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["baton_fields"] = None
    rows, status = _baton._ready_rows(**kw)
    baton = _row(rows, "baton")
    assert baton[1] == "NO"
    assert baton[2] == "no baton file"
    assert status == 1


# ---------------------------------------------------------------------------
# Baton row: the live PR state and draft flag
# ---------------------------------------------------------------------------

def test_b1_planning_open_not_draft_passes_but_blocked_refuses(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["baton_fields"] = dict(kw["baton_fields"], status="planning")
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "baton")[1] == "ok"
    assert status == 0

    kw["baton_fields"] = dict(kw["baton_fields"], status="blocked")
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "baton")[1] == "NO"
    assert "status=blocked" in _row(rows, "baton")[2]
    assert status == 1


def test_b2_closed_pr_state_refuses(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["pr_state"] = "CLOSED"
    rows, status = _baton._ready_rows(**kw)
    baton = _row(rows, "baton")
    assert baton[1] == "NO"
    assert "state=CLOSED" in baton[2]
    assert status == 1


def test_b2_draft_pr_refuses(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["pr_is_draft"] = True
    rows, status = _baton._ready_rows(**kw)
    baton = _row(rows, "baton")
    assert baton[1] == "NO"
    assert "draft=True" in baton[2]
    assert status == 1


def test_b2_unavailable_pr_state_or_draft_refuses(tmp_path):
    for axis in ("pr_state", "pr_is_draft"):
        kw = _ok_kwargs(tmp_path)
        kw[axis] = None
        rows, status = _baton._ready_rows(**kw)
        assert _row(rows, "baton")[1] == "NO", axis
        assert status == 1, axis


# ---------------------------------------------------------------------------
# C8 -- the pure function never shells out
# ---------------------------------------------------------------------------

def test_c8_pure_function_returns_rows_with_subprocess_booby_trapped(
    tmp_path, monkeypatch
):
    def _boom(*args, **kwargs):
        raise AssertionError("the pure function must not call subprocess.run")

    monkeypatch.setattr(_baton.subprocess, "run", _boom)
    rows, status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert len(rows) == 5
    assert [r[0] for r in rows] == list(SURFACES)
    assert status == 0


# ---------------------------------------------------------------------------
# The command surface: registered, read-only arguments, exit codes documented
# ---------------------------------------------------------------------------

def test_ready_subcommand_parses_its_arguments():
    parser = _baton.build_parser()
    args = parser.parse_args(
        [
            "ready",
            "PR-5121",
            "--claimed-tip",
            "abc",
            "--guard-set-ran",
            "/tmp/g.txt",
            "--repo-root",
            "/tmp/repo",
        ]
    )
    assert args.subcommand == "ready"
    assert args.project_id == "PR-5121"
    assert args.claimed_tip == "abc"
    assert args.guard_set_ran == "/tmp/g.txt"
    assert args.repo_root == "/tmp/repo"


def test_ready_subcommand_documents_exit_codes():
    parser = _baton.build_parser()
    ready = parser._subparsers._group_actions[0]._name_parser_map["ready"]
    description = " ".join((ready.description or "").split())
    assert "Exit codes" in description
    assert "0" in description and "1" in description


# ---------------------------------------------------------------------------
# The verdict line and the stderr reminder
# ---------------------------------------------------------------------------

def _gather_kwargs(tmp_path: Path, **overrides) -> dict:
    """`_ok_kwargs` as the gather seam would return it (caller is separate)."""
    kwargs = _ok_kwargs(tmp_path)
    kwargs.pop("caller")
    kwargs.update(overrides)
    return kwargs


def test_v1_last_stdout_line_is_the_verdict_and_counts_no_rows(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        _baton,
        "_ready_gather",
        lambda *a, **kw: _gather_kwargs(
            tmp_path,
            baton_fields=dict(_ok_kwargs(tmp_path)["baton_fields"], turn="ariadne"),
        ),
    )
    args = argparse.Namespace(
        project_id="PR-1", claimed_tip=None, guard_set_ran=None, repo_root=None
    )
    with pytest.raises(SystemExit) as exc:
        _baton.cmd_ready(args, {}, "borges", None)
    assert exc.value.code == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "verdict\tNOT READY\t1 of 5 refused"
    assert len(out) == 6


def test_v2_clean_run_reads_ready_zero_refused(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        _baton, "_ready_gather", lambda *a, **kw: _gather_kwargs(tmp_path)
    )
    args = argparse.Namespace(
        project_id="PR-1", claimed_tip=None, guard_set_ran=None, repo_root=None
    )
    with pytest.raises(SystemExit) as exc:
        _baton.cmd_ready(args, {}, "borges", None)
    assert exc.value.code == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "verdict\tREADY\t0 of 5 refused"


def test_v3_declared_rows_are_not_counted_as_refused(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        _baton,
        "_ready_gather",
        lambda *a, **kw: _gather_kwargs(tmp_path, head_committer_time=None),
    )
    args = argparse.Namespace(
        project_id="PR-1", claimed_tip=None, guard_set_ran=None, repo_root=None
    )
    with pytest.raises(SystemExit):
        _baton.cmd_ready(args, {}, "borges", None)
    out = capsys.readouterr().out.splitlines()
    # scope is `declared` (not refused); only the approval row refuses here.
    assert out[-1] == "verdict\tNOT READY\t1 of 5 refused"


def test_v4_one_stderr_reminder_line_on_every_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        _baton, "_ready_gather", lambda *a, **kw: _gather_kwargs(tmp_path)
    )
    args = argparse.Namespace(
        project_id="PR-1", claimed_tip=None, guard_set_ran=None, repo_root=None
    )
    with pytest.raises(SystemExit):
        _baton.cmd_ready(args, {}, "borges", None)
    err = capsys.readouterr().err.splitlines()
    assert len([line for line in err if "presser" in line]) == 1


def test_v5_repo_root_reaches_the_gather(monkeypatch, tmp_path, capsys):
    seen = {}

    def _gather(*args, **kw):
        seen.update(kw)
        return _gather_kwargs(tmp_path)

    monkeypatch.setattr(_baton, "_ready_gather", _gather)
    args = argparse.Namespace(
        project_id="PR-1",
        claimed_tip=None,
        guard_set_ran=None,
        repo_root="/tmp/some-repo",
    )
    with pytest.raises(SystemExit):
        _baton.cmd_ready(args, {}, "borges", None)
    assert seen.get("repo_root") == "/tmp/some-repo"


# ---------------------------------------------------------------------------
# The gather seam -- the fail-closed composition, injected
#
# `_ready_gather` is the only shelling step, so these cells inject every
# helper it calls: no baton file on disk, no gh, no network, no git.
# ---------------------------------------------------------------------------

_RAW_BATON = """---
turn: zephyr
phase: merge
colleague: ariadne
status: in-progress
github: pr/engram-agents/engram/5123
---
body
"""


def _wire(
    monkeypatch,
    *,
    raw=_RAW_BATON,
    gh=None,
    reviews=([], None),
    base=(CLAIMED, None),
    guard=((["tests/test_a.py"], ["tools/scan-leaks.py"]), None),
    check_runs=None,
):
    """Point every gather helper at an injected value; return the gh call log."""
    calls = []

    def _gh(args):
        calls.append(list(args))
        return gh(args) if callable(gh) else None

    monkeypatch.setattr(_baton, "_ready_read_baton", lambda client, pid: raw)
    monkeypatch.setattr(_baton, "_ready_gh_json", _gh)
    monkeypatch.setattr(_baton, "_rest_review_rows", lambda repo, pr: reviews)
    monkeypatch.setattr(_baton, "_ready_base_sha", lambda repo, branch: base)
    monkeypatch.setattr(_baton, "_ready_guard_set", lambda repo_root=None: guard)
    monkeypatch.setattr(
        _baton,
        "_head_check_runs",
        lambda repo, sha: check_runs if check_runs is not None else _check_runs(),
    )
    return calls


def test_g1_no_anchor_means_no_gh_call_and_refusals(monkeypatch):
    raw = _RAW_BATON.replace("github: pr/engram-agents/engram/5123\n", "")
    calls = _wire(monkeypatch, raw=raw)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert calls == []  # no anchor -> never shell out to gh
    rows, status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "approval")[1] == "NO"
    assert _row(rows, "ci")[1] == "NO"
    assert status == 1


def test_g2_gh_view_failure_refuses_ci(monkeypatch):
    _wire(monkeypatch, gh=lambda args: None)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    rows, _status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "ci")[0] == "ci"
    assert _row(rows, "ci")[1] == "NO"
    assert "unavailable" in _row(rows, "ci")[2]


def test_g3_review_read_failure_is_flagged_not_silent(monkeypatch):
    def gh(args):
        return {
            "headRefOid": HEAD,
            "baseRefName": "dev",
            "state": "OPEN",
            "isDraft": False,
            "mergeStateStatus": "CLEAN",
        }

    _wire(monkeypatch, gh=gh, reviews=([], "boom"))
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert kw["reviews"] is None
    rows, _status = _baton._ready_rows(caller="zephyr", **kw)
    assert "reviews unavailable" in _row(rows, "approval")[2]


def test_g5_view_reads_state_draft_and_merge_state(monkeypatch):
    seen_jsons = []

    def gh(args):
        if args[:2] == ["pr", "view"]:
            seen_jsons.append(args[args.index("--json") + 1])
            return {
                "headRefOid": HEAD,
                "baseRefName": "dev",
                "state": "OPEN",
                "isDraft": False,
                "mergeStateStatus": "CLEAN",
            }
        return {"commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}}

    _wire(monkeypatch, gh=gh)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert kw["pr_state"] == "OPEN"
    assert kw["pr_is_draft"] is False
    assert kw["merge_state"] == "CLEAN"
    fields = seen_jsons[0].split(",")
    assert "state" in fields and "isDraft" in fields and "mergeStateStatus" in fields


def _moving_head_gh(heads):
    """A gh stub whose `pr view` walks `heads`; commits read is static."""
    pending = list(heads)

    def gh(args):
        if args[:2] == ["pr", "view"]:
            head = pending.pop(0) if pending else heads[-1]
            return {
                "headRefOid": head,
                "baseRefName": "dev",
                "state": "OPEN",
                "isDraft": False,
                "mergeStateStatus": "CLEAN",
            }
        return {"commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}}

    return gh


_APPROVED_ON_HEAD = (
    [
        {
            "state": "APPROVED",
            "user": {"login": "peer"},
            "commit_id": HEAD,
            "submitted_at": "2026-01-02T00:00:00Z",
        }
    ],
    None,
)


def test_g4_head_move_between_the_two_reads_refuses_approval(monkeypatch):
    _wire(monkeypatch, gh=_moving_head_gh([HEAD, OTHER]), reviews=_APPROVED_ON_HEAD)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert kw["head_stable"] is False
    rows, status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "approval")[1] == "NO"
    assert "head moved during read" in _row(rows, "approval")[2]
    assert status == 1


def test_g4b_stable_head_with_the_same_inputs_passes(monkeypatch):
    # Control: identical inputs with the head unchanged, so the G4 refusal is
    # the head-stability rule and not some other axis of the same fixture.
    _wire(monkeypatch, gh=_moving_head_gh([HEAD, HEAD]), reviews=_APPROVED_ON_HEAD)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert kw["head_stable"] is True
    rows, _status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "approval")[1] == "ok"


# ---------------------------------------------------------------------------
# The guard-set resolver from an installed (flattened) bundle layout
# ---------------------------------------------------------------------------

def _plugin_shaped_tools_dir(tmp_path: Path) -> Path:
    """A ``.../plugins/engram/tools`` directory with no repo markers above it."""
    tools = tmp_path / "plugins" / "engram" / "tools"
    tools.mkdir(parents=True)
    return tools


def test_s1_flattened_layout_without_a_repo_root_returns_a_reason(
    monkeypatch, tmp_path
):
    # In an installed plugin the module sits at .../plugins/engram/tools and
    # there is no pytest.ini/tests above it; the resolver must return a human
    # reason, not raise and not claim a guard set.
    tools = _plugin_shaped_tools_dir(tmp_path)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(_baton, "__file__", str(tools / "baton.py"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    guard, why = _baton._ready_guard_set(None)
    assert guard is None
    assert isinstance(why, str) and why
    assert "guard_set unavailable" != why.strip()


def test_s2_flattened_layout_accepts_an_explicit_repo_root(monkeypatch, tmp_path):
    tools = _plugin_shaped_tools_dir(tmp_path)
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(_baton, "__file__", str(tools / "baton.py"))

    repo_root = Path(__file__).parent.parent
    guard, why = _baton._ready_guard_set(str(repo_root))
    assert why is None
    assert guard is not None
    guard_tests, tool_checks = guard
    assert guard_tests and tool_checks
