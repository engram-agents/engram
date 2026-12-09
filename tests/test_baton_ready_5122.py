"""Contract-first cells for ``baton ready`` (#5122).

``baton ready PR-N`` is a READ-ONLY readiness check for the owner press: it
reports every surface that can say no before a press (baton turn, approval
binding, CI, tip claim, guard-set scope) and exits non-zero when any of them
says no. It never merges.

The cells below target the single PURE function that turns already-fetched
inputs into five ``(surface, ok, value)`` rows plus the exit status. The
gathering step (the only place that shells out) is exercised separately by the
command's own smoke test at the bottom; every cell here injects its inputs.
"""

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


def _ok_kwargs(tmp_path: Path) -> dict:
    """A fully-passing input set; each cell overrides exactly one axis."""
    ran = tmp_path / "guards.txt"
    ran.write_text("tests/test_a.py\ntests/test_b.py\n")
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
        checks=[
            {
                "name": "pr-checks",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-09T04:10:00Z",
            }
        ],
        head_sha=HEAD,
        head_committer_time="2026-12-09T04:00:00Z",
        claimed_tip=CLAIMED,
        fetched_base_sha=CLAIMED,
        guard_set=(["tests/test_a.py", "tests/test_b.py"], ["tools/x.py", "tools/y.py"]),
        guard_set_ran=str(ran),
    )


def _row(rows, surface):
    matches = [r for r in rows if r[0] == surface]
    assert len(matches) == 1, f"expected exactly one {surface!r} row, got {matches!r}"
    return matches[0]


# ---------------------------------------------------------------------------
# C1 — all five ok -> exit 0, five rows in the fixed order
# ---------------------------------------------------------------------------

def test_c1_all_ok_exits_0_with_five_rows_in_fixed_order(tmp_path):
    rows, status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert [r[0] for r in rows] == list(SURFACES)
    assert all(ok for _s, ok, _v in rows), rows
    assert status == 0


# ---------------------------------------------------------------------------
# C2 — turn is another participant -> baton NO, exit 1
# ---------------------------------------------------------------------------

def test_c2_turn_with_another_participant_is_baton_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["baton_fields"] = dict(kw["baton_fields"], turn="ariadne")
    rows, status = _baton._ready_rows(**kw)
    baton = _row(rows, "baton")
    assert baton[1] is False
    assert "turn=ariadne" in baton[2]
    assert status == 1


def test_c2_turn_with_caller_is_baton_ok(tmp_path):
    # Control: the same baton with the turn back at the caller passes, so the
    # C2 refusal above is not the row failing for some unrelated reason.
    rows, status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert _row(rows, "baton")[1] is True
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
        assert baton[1] is False, closed
        assert f"status={closed}" in baton[2]
        assert exit_status == 1, closed


# ---------------------------------------------------------------------------
# C3 — approval binding is the head, not merely "approved"
# ---------------------------------------------------------------------------

def test_c3_no_approved_review_is_approval_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["reviews"] = []
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] is False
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
    assert approval[1] is False
    assert "head=" in approval[2]
    assert status == 1


def test_c3_approval_on_the_head_but_before_the_commit_time_is_no(tmp_path):
    # "submitted_at is not earlier than the head commit's committer time"
    kw = _ok_kwargs(tmp_path)
    kw["head_committer_time"] = "2026-12-09T06:00:00Z"
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "approval")[1] is False
    assert status == 1


# ---------------------------------------------------------------------------
# C4 — CI uses the deduped latest run per check name
# ---------------------------------------------------------------------------

def test_c4_cancelled_same_sha_run_does_not_block_a_later_success(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["checks"] = [
        {
            "name": "pr-checks",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "completedAt": "2026-12-09T04:10:00Z",
        },
        {
            "name": "pr-checks",
            "status": "COMPLETED",
            "conclusion": "CANCELLED",
            "completedAt": "2026-12-09T04:05:00Z",
        },
    ]
    rows, status = _baton._ready_rows(**kw)
    ci = _row(rows, "ci")
    assert ci[1] is True
    assert status == 0


def test_c4_pending_required_check_is_ci_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["checks"] = [
        {"name": "pr-checks", "status": "IN_PROGRESS", "conclusion": None}
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] is False
    assert status == 1


def test_c4_unknown_ci_payload_is_no(tmp_path):
    # Fail closed: an unreadable/absent checks payload is not a pass.
    kw = _ok_kwargs(tmp_path)
    kw["checks"] = None
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] is False
    assert status == 1


def test_c4_missing_required_check_is_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["checks"] = [
        {"name": "some-other-check", "status": "COMPLETED", "conclusion": "SUCCESS"}
    ]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] is False
    assert status == 1


# ---------------------------------------------------------------------------
# C5 — the tip claim handshake
# ---------------------------------------------------------------------------

def test_c5_claimed_tip_mismatch_is_tip_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["fetched_base_sha"] = OTHER
    rows, status = _baton._ready_rows(**kw)
    tip = _row(rows, "tip")
    assert tip[1] is False
    assert "claimed=" in tip[2] and "origin=" in tip[2]
    assert status == 1


def test_c5_claimed_tip_absent_is_tip_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["claimed_tip"] = None
    kw["fetched_base_sha"] = None
    rows, status = _baton._ready_rows(**kw)
    tip = _row(rows, "tip")
    assert tip[1] is False
    assert tip[2] == "--claimed-tip not given"
    assert status == 1


# ---------------------------------------------------------------------------
# C6 — the guard-set declaration
# ---------------------------------------------------------------------------

def test_c6_guard_set_ran_missing_file_is_scope_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = str(tmp_path / "does-not-exist.txt")
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "scope")[1] is False
    assert status == 1


def test_c6_guard_set_ran_empty_file_is_scope_no(tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = str(empty)
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "scope")[1] is False
    assert status == 1


def test_c6_guard_set_ran_real_non_empty_file_is_scope_ok(tmp_path):
    kw = _ok_kwargs(tmp_path)
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] is True
    assert "guard_tests=2" in scope[2]
    assert "tool_checks=2" in scope[2]
    assert "tools/x.py" in scope[2]
    assert status == 0


def test_c6_guard_set_ran_absent_is_scope_no(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["guard_set_ran"] = None
    rows, status = _baton._ready_rows(**kw)
    scope = _row(rows, "scope")
    assert scope[1] is False
    assert "--guard-set-ran not given" in scope[2]
    assert status == 1


# ---------------------------------------------------------------------------
# C7 — a missing baton file is a refusal row, not a traceback
# ---------------------------------------------------------------------------

def test_c7_missing_baton_file_is_baton_no_without_traceback(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["baton_fields"] = None
    rows, status = _baton._ready_rows(**kw)
    baton = _row(rows, "baton")
    assert baton[1] is False
    assert baton[2] == "no baton file"
    assert status == 1


# ---------------------------------------------------------------------------
# C8 — the pure function never shells out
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
        ["ready", "PR-5121", "--claimed-tip", "abc", "--guard-set-ran", "/tmp/g.txt"]
    )
    assert args.subcommand == "ready"
    assert args.project_id == "PR-5121"
    assert args.claimed_tip == "abc"
    assert args.guard_set_ran == "/tmp/g.txt"


def test_ready_subcommand_documents_exit_codes():
    parser = _baton.build_parser()
    ready = parser._subparsers._group_actions[0]._name_parser_map["ready"]
    description = " ".join((ready.description or "").split())
    assert "Exit codes" in description
    assert "0" in description and "1" in description


# ---------------------------------------------------------------------------
# The gather seam -- the fail-closed composition, injected (#5123 review)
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


def _wire(monkeypatch, *, raw=_RAW_BATON, gh=None, reviews=([], None), base=CLAIMED):
    """Point every gather helper at an injected value; return the gh call log."""
    calls = []

    def _gh(args):
        calls.append(list(args))
        return gh(args) if callable(gh) else None

    monkeypatch.setattr(_baton, "_ready_read_baton", lambda client, pid: raw)
    monkeypatch.setattr(_baton, "_ready_gh_json", _gh)
    monkeypatch.setattr(_baton, "_rest_review_rows", lambda repo, pr: reviews)
    monkeypatch.setattr(_baton, "_ready_fetch_base", lambda branch: base)
    monkeypatch.setattr(
        _baton, "_ready_guard_set", lambda: (["tests/test_a.py"], ["tools/scan-leaks.py"])
    )
    return calls


def test_g1_no_anchor_means_no_gh_call_and_refusals(monkeypatch):
    raw = _RAW_BATON.replace("github: pr/engram-agents/engram/5123\n", "")
    calls = _wire(monkeypatch, raw=raw)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert calls == []  # no anchor -> never shell out to gh
    rows, status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "approval")[1] is False
    assert _row(rows, "ci")[1] is False
    assert status == 1


def test_g2_gh_view_failure_refuses_ci(monkeypatch):
    _wire(monkeypatch, gh=lambda args: None)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    rows, _status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "ci")[0] == "ci"
    assert _row(rows, "ci")[1] is False
    assert "unavailable" in _row(rows, "ci")[2]


def test_g3_review_read_failure_is_flagged_not_silent(monkeypatch):
    def gh(args):
        return {
            "headRefOid": HEAD,
            "baseRefName": "dev",
            "statusCheckRollup": [],
        }

    _wire(monkeypatch, gh=gh, reviews=([], "boom"))
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert kw["reviews"] is None
    rows, _status = _baton._ready_rows(caller="zephyr", **kw)
    assert "reviews unavailable" in _row(rows, "approval")[2]


def _moving_head_gh(heads):
    """A gh stub whose `pr view` walks `heads`; commits read is static."""
    pending = list(heads)

    def gh(args):
        if args[:2] == ["pr", "view"]:
            head = pending.pop(0) if pending else heads[-1]
            return {
                "headRefOid": head,
                "baseRefName": "dev",
                "statusCheckRollup": [],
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
    assert _row(rows, "approval")[1] is False
    assert "head moved during read" in _row(rows, "approval")[2]
    assert status == 1


def test_g4b_stable_head_with_the_same_inputs_passes(monkeypatch):
    # Control: identical inputs with the head unchanged, so the G4 refusal is
    # the head-stability rule and not some other axis of the same fixture.
    _wire(monkeypatch, gh=_moving_head_gh([HEAD, HEAD]), reviews=_APPROVED_ON_HEAD)
    kw = _baton._ready_gather(None, "PR-5123", None, None)
    assert kw["head_stable"] is True
    rows, _status = _baton._ready_rows(caller="zephyr", **kw)
    assert _row(rows, "approval")[1] is True


# ---------------------------------------------------------------------------
# Rows for the review-round folds
# ---------------------------------------------------------------------------

def test_c4b_status_context_entry_is_judged_green(tmp_path):
    # A status-context rollup entry carries `context` + `state`, not
    # `name` + `conclusion`; without the normalisation a green status read as
    # "not-all-success" -- a false NO on an instrument meant to be trusted.
    kw = _ok_kwargs(tmp_path)
    kw["checks"] = [{"context": "pr-checks", "state": "SUCCESS"}]
    rows, status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] is True
    assert status == 0


def test_c4c_non_dict_rollup_element_does_not_crash(tmp_path):
    kw = _ok_kwargs(tmp_path)
    kw["checks"] = [
        {"name": "pr-checks", "status": "COMPLETED", "conclusion": "SUCCESS"},
        "junk",  # a malformed element must be filtered, not indexed by dedupe
    ]
    rows, _status = _baton._ready_rows(**kw)
    assert _row(rows, "ci")[1] is True


def test_c6b_scope_row_is_one_line(tmp_path):
    # The documented format is one line per surface.
    rows, _status = _baton._ready_rows(**_ok_kwargs(tmp_path))
    assert "\n" not in _row(rows, "scope")[2]
    assert "tools=tools/x.py" in _row(rows, "scope")[2]
