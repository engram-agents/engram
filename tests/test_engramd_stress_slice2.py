"""Contract tests for slice 2 of the #2652 owner write-path stress test (job B): scenarios S3 (reply lost, owner
alive), S4 (same request raced), S5 (restart under traffic) and S6 (slow disk) of `--stress` in
tools/engramd_batch_a_acceptance.py, on `use_reward` and `advance_moment_cursor`.

Written BEFORE the implementation (contract-first, docs/internal/CONTRACT-FIRST-TESTS.md). The contracts:

  C2-a  each new scenario has a window marker or an explicit "no window needed" flag; one that needs a window and
        never saw one is BLIND, never PASS (the S1/S2 rule).
  C2-b  S3, S4 and S6-over each produce at least one O6 comparison; zero comparisons with a forced replay is BLIND.
  C2-c  S4's same-id-different-params step: the owner's reply is classed `rejected` with the exact refusal code the
        owner emits for use_reward (`use_reward_request_id_reused`); a reply that applies a second effect is red
        (O1), not rejected. Tested with the real owner and with a mutant.
  C2-d  S5: "none hangs past the client deadline" is measured from the client ack log (call start to outcome line)
        per call; a call with no outcome line is `lost`, not a hang pass. The second-owner start is verified by its
        exit code AND by the store's file digests unchanged by that process.
  C2-e  S6: the two delay levels are in the run file before the run and read back from it; a run whose delay never
        applied (no marker, or latency not above the baseline by the stated margin) is BLIND.
  C2-f  each new scenario has a liveness floor in the run file; S5 and S6-over state theirs as the fraction of calls
        that END in a classed outcome, and say so.
  C2-g  the effect-rule table is unchanged: slice 2 adds scenarios, not ops; the other write methods still fail the
        run before it starts, naming them.

Every test docstring names the plausible-wrong implementation it must turn red under. The mutations that were run
are listed in the PR body. The integration cells drive a REAL owner on a scratch store; nothing here touches a live
ENGRAM home.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = Path(os.environ.get("BATCH_A_ACCEPTANCE_PATH") or REPO_ROOT / "tools" / "engramd_batch_a_acceptance.py")
A6_PATH = REPO_ROOT / "tools" / "engramd_a6_latency.py"
SRC_TREE = REPO_ROOT / "src" / "engram"

NEW_CELLS = ["S3/advance_moment_cursor", "S3/use_reward", "S4/use_reward", "S5/advance_moment_cursor", "S5/use_reward",
             "S6-over/advance_moment_cursor", "S6-over/use_reward", "S6-under/advance_moment_cursor",
             "S6-under/use_reward"]
SLICE1_CELLS = ["S1/advance_moment_cursor", "S1/use_reward", "S2/advance_moment_cursor", "S2/use_reward"]
S2_ADDED_CELLS = ["S2-m1/use_reward", "S2-unverdicted/use_reward"]   # #5298: the m1 control and the pre-verdict window


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def script():
    return _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2")


def _short_dir(prefix="s2-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


# --------------------------------------------------------------------------------------------------
# the scenario set, the floors, the levels (C2-a, C2-e, C2-f)
# --------------------------------------------------------------------------------------------------

def test_slice_two_adds_s3_to_s6_and_s6_is_two_levels(script):
    """The scenario names a run accepts are S1..S6; S6 expands to its two levels (each its own cell, so each has its
    own floor and verdict). Red under a set that stubs S0/S7/S8 or that keeps S6 as one cell."""
    assert script.STRESS_SCENARIOS == ("S1", "S2", "S3", "S4", "S5", "S6")
    assert script.expand_scenarios(["S6"]) == ["S6-under", "S6-over"]
    assert script.expand_scenarios(["S1", "S6", "S3"]) == ["S1", "S6-under", "S6-over", "S3"]
    for bad in ("S0", "S7", "S8", "S9"):
        with pytest.raises(script.Refused) as exc:
            script.expand_scenarios(["S3", bad])
        assert bad in str(exc.value) and "not stubbed" in str(exc.value)


def test_every_cell_scenario_has_a_floor_and_a_named_basis(script):
    """C2-f. S3/S4 are 0.75 on the acked fraction like S1/S2; S5 and S6-over are on the fraction of calls that END in
    a classed outcome, and the basis is written next to the floor. Red under a floor table with no S5 entry, or one
    that does not say which fraction it bounds."""
    for cid in ("S1", "S2", "S2-unverdicted", "S3", "S4", "S5", "S6-under", "S6-over"):
        assert cid in script.STRESS_FLOORS, cid
    assert script.STRESS_FLOORS["S3"] == 0.75 and script.STRESS_FLOORS["S4"] == 0.75
    assert {k: script.STRESS_FLOOR_BASIS[k] for k in script.STRESS_FLOORS} == {
        "S1": "acked", "S2": "acked", "S2-unverdicted": "acked", "S3": "acked", "S4": "acked", "S5": "classed", "S6-under": "acked",
        "S6-over": "classed"}


def test_the_run_file_carries_floors_basis_levels_and_the_slice(script, tmp_path):
    """C2-e/C2-f. The run file written before the run holds each scenario's floor AND its basis, and the two S6
    levels, and they read back from the file. Red under levels taken from module constants at run time."""
    cells = ["S3", "S5", "S6-under", "S6-over"]
    rf = script.write_run_file(tmp_path / "run.json", seed=7, n=4, calls_per_client=2, scenarios=cells,
                               floors=script.STRESS_FLOORS, delay_s=0.5, ops=["use_reward"], store_source="fixture",
                               extra={"slice": 2, "s6_levels": {"under": 0.11, "over": 3.3},
                                      "floor_basis": {c: script.STRESS_FLOOR_BASIS[c] for c in cells}})
    body = json.loads(rf.read_text())
    assert body["slice"] == 2 and body["floor_basis"]["S5"] == "classed" and body["floor_basis"]["S3"] == "acked"
    assert script.s6_levels(body) == {"under": 0.11, "over": 3.3}, "read back from the run file, not the constant"
    assert script.read_floor(rf, "S6-over") == script.STRESS_FLOORS["S6-over"]


def test_the_s6_levels_straddle_the_client_deadline(script):
    """C2-e. The under level is below the 2.0 s client write deadline and the over level above it, and the under
    level is small enough that four writers queued on the owner lock (each holding it for the delay) stay inside the
    owner's 1.0 s lock-wait budget: 3 x under < 1.0. Red under an under level equal to the slice-1 0.5 s, which
    makes the third queued client's wait 1.0 s and turns the 'no errors' level into `busy` refusals."""
    levels = script.STRESS_S6_LEVELS
    assert levels["under"] < script.STRESS_CLIENT_DEADLINE_S < levels["over"]
    assert 3 * levels["under"] < 1.0


def test_the_delay_applied_check_is_blind_without_marker_or_latency(script):
    """C2-e. The delay applied only if the owner's marker shows the injected function ran AND the slowest call is
    above the baseline by the stated margin. Four cases, one assertion each. Red under a check that needs only one of
    the two (the marker alone cannot see a delay that did not reach the client; latency alone cannot see an owner
    that never ran the target)."""
    ok, why = script.delay_applied(markers=[{"n": 1}], latencies=[0.01, 0.31], baseline_s=0.01, delay_s=0.2,
                                   margin_frac=0.5, deadline_s=2.0)
    assert ok is True, why
    ok, why = script.delay_applied(markers=[], latencies=[0.01, 0.31], baseline_s=0.01, delay_s=0.2,
                                   margin_frac=0.5, deadline_s=2.0)
    assert ok is False and "marker" in why
    ok, why = script.delay_applied(markers=[{"n": 1}], latencies=[0.01, 0.05], baseline_s=0.01, delay_s=0.2,
                                   margin_frac=0.5, deadline_s=2.0)
    assert ok is False and "latency" in why
    # the over level: the margin is taken against the deadline, not the (longer) delay
    ok, why = script.delay_applied(markers=[{"n": 1}], latencies=[0.01, 1.2], baseline_s=0.01, delay_s=2.5,
                                   margin_frac=0.5, deadline_s=2.0)
    assert ok is True, why
    ok, why = script.delay_applied(markers=[{"n": 1}], latencies=[0.01, 0.9], baseline_s=0.01, delay_s=2.5,
                                   margin_frac=0.5, deadline_s=2.0)
    assert ok is False, why


# --------------------------------------------------------------------------------------------------
# the verdict lattice (C2-a, C2-b): each case on its own, then mixed into campaigns
# --------------------------------------------------------------------------------------------------

def _decide(script, **over):
    base = dict(marker_seen=True, kill_scenario=True, forced_replay=True, o6_comparisons=1, acked_fraction=1.0,
                floor=0.75, control=False, reds=[])
    base.update(over)
    return script.decide_verdict(**base)


def test_a_window_that_never_opened_names_what_it_was_waiting_for(script):
    """C2-a. The BLIND reason names the scenario's own window (`window_label`), not the kill marker of S1: an S6
    delay that never applied must not read 'the kill did not land'. Red under a decider that always says kill."""
    v, why = _decide(script, marker_seen=False, window_label="injected delay (marker and latency above baseline)")
    assert v == "BLIND" and "injected delay" in why and "kill" not in why
    v, why = _decide(script, marker_seen=False)
    assert v == "BLIND" and "window-open marker" in why, "the default label is slice 1's, unchanged"


@pytest.mark.parametrize("name,over,expect", [
    ("S3 window absent", dict(marker_seen=False), "BLIND"),
    ("S3 zero O6 comparisons", dict(o6_comparisons=0), "BLIND"),
    ("S3 below floor", dict(acked_fraction=0.5), "NOT A PASS"),
    ("S3 red", dict(reds=["O1 x"]), "red"),
    ("S3 clean", dict(), "PASS"),
    ("S4 no window needed and no replay", dict(kill_scenario=False, forced_replay=False), "PASS"),
    ("S5 no forced replay, window seen, clean", dict(forced_replay=False, o6_comparisons=0), "PASS"),
    ("S5 window absent outranks red", dict(forced_replay=False, marker_seen=False, reds=["O1 x"]), "BLIND"),
    ("S6-over zero O6 comparisons outranks red", dict(o6_comparisons=0, reds=["O1 x"]), "BLIND"),
    ("S6-under no replay forced", dict(forced_replay=False, o6_comparisons=0), "PASS"),
    ("below floor outranks red", dict(acked_fraction=0.1, reds=["O1 x"]), "NOT A PASS"),
])
def test_the_cell_verdict_lattice_for_the_new_scenarios(script, name, over, expect):
    """C2-a / C2-b. One case per row, precedence unchanged from slice 1 (marker BLIND, zero-O6 BLIND, NOT A PASS,
    control, red, PASS). Red under a decider that lets a red outrank the window or the floor."""
    assert _decide(script, **over)[0] == expect, name


def _row(cid, verdict, control=False):
    return {"id": cid, "verdict": verdict, "control": control}


CONTROL = _row("S2-m1/use_reward", "red", True)


@pytest.mark.parametrize("cell", NEW_CELLS)
def test_a_blind_new_cell_makes_the_campaign_blind(script, cell):
    """C2-a, mixed. The control fired, a clean slice-1 cell, and ONE new cell BLIND: the campaign is BLIND (exit 7)
    naming that cell. Red under a campaign verdict that only knows the slice-1 cell ids."""
    v, why, code = script.campaign_verdict([CONTROL, _row("S1/use_reward", "PASS"), _row(cell, "BLIND")])
    assert (v, code) == ("BLIND", script.EXIT_STRESS_BLIND) and cell in why


@pytest.mark.parametrize("cell", NEW_CELLS)
def test_a_not_a_pass_new_cell_makes_the_campaign_not_a_pass(script, cell):
    """Mixed: a NOT A PASS new cell is NOT A PASS (exit 6) naming it, even beside a red non-control cell is NOT the
    case (BLIND/NOT A PASS outrank red). Red under a campaign that lets red win."""
    v, why, code = script.campaign_verdict([CONTROL, _row("S1/use_reward", "red"), _row(cell, "NOT A PASS")])
    assert (v, code) == ("NOT A PASS", script.EXIT_STRESS_NOT_A_PASS) and cell in why


@pytest.mark.parametrize("cell", NEW_CELLS)
def test_a_red_new_cell_makes_the_campaign_red(script, cell):
    """Mixed: control fired + all PASS + one new cell red = red (exit 1) naming it. Red under a campaign that
    passes on the cells it recognises."""
    v, why, code = script.campaign_verdict([CONTROL, _row("S1/use_reward", "PASS"), _row(cell, "red")])
    assert (v, code) == ("red", 1) and cell in why


def test_the_new_cells_alone_without_the_control_are_blind(script):
    """Mixed: every new cell clean, no S2-m1/use_reward control: BLIND naming the missing control (a campaign of S3..S6
    shows nothing about the oracle's ability to fail). Red under a campaign that passes on the new cells."""
    v, why, code = script.campaign_verdict([_row(c, "PASS") for c in NEW_CELLS])
    assert v == "BLIND" and "S2-m1/use_reward" in why and code == script.EXIT_STRESS_BLIND


def test_the_control_plus_every_new_cell_clean_passes(script):
    """Mixed: the whole slice-1 + slice-2 set, the control red and every other cell PASS: PASS, exit 0. Red under a
    campaign that counts a new cell as 'not a non-control cell'."""
    cells = [CONTROL] + [_row(c, "PASS") for c in NEW_CELLS + SLICE1_CELLS]
    assert script.campaign_verdict(cells)[::2] == ("PASS", 0)


def test_the_control_with_only_new_cells_is_not_only_the_control(script):
    """Mixed: control + one clean NEW cell is enough for PASS (the 'only the control' rule counts any non-control
    cell). Red under an only-the-control check that counts slice-1 cell ids."""
    assert script.campaign_verdict([CONTROL, _row("S6-over/use_reward", "PASS")])[::2] == ("PASS", 0)


# --------------------------------------------------------------------------------------------------
# C2-g: the effect table is unchanged
# --------------------------------------------------------------------------------------------------

def test_the_effect_rules_are_the_same_two_methods(script):
    """C2-g. Slice 2 adds scenarios, not ops: the table has exactly use_reward and advance_moment_cursor, with
    slice 1's wording. Red under a table that grew a rule (an op slice 2 never exercised)."""
    assert set(script.effect_rules()) == {"use_reward", "advance_moment_cursor"}
    assert "alpha 0.10" in script.effect_rules()["use_reward"]


def test_the_other_write_methods_still_refuse_the_run_before_it_starts_under_slice_two_scenarios(script, tmp_path,
                                                                                                capsys):
    """C2-g, end to end. `--stress-scenarios S3,S4,S5,S6` with an op that has no rule is refused (exit 2) naming it,
    nothing created. Red under a run path that skips `require_effect_rules` for the new scenarios."""
    live = tmp_path / "seat-home"
    live.mkdir()
    db = sqlite3.connect(str(live / "knowledge.db"))
    db.execute("create table nodes (id text primary key, type text, is_current integer, claim text, metadata text)")
    db.commit()
    db.close()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "engramd_owner.py").write_text("WRITE_METHODS = frozenset(['use_reward','advance_moment_cursor',"
                                           "'fill_embeddings','cascade_unblock_end','ensure_setup'])\n")
    base = tmp_path / "scratch"
    base.mkdir()
    rc = script.main(["--stress", "--live-home", str(live), "--tree", str(tree), "--python", sys.executable,
                      "--scratch-base", str(base), "--stress-scenarios", "S3,S4,S5,S6",
                      "--stress-ops", "use_reward,fill_embeddings,cascade_unblock_end"])
    err = capsys.readouterr().err
    assert rc == 2 and "fill_embeddings" in err and "cascade_unblock_end" in err and "ensure_setup" not in err
    assert list(base.iterdir()) == []


# --------------------------------------------------------------------------------------------------
# S4: the refusal code, the race report, the not-applicable cell
# --------------------------------------------------------------------------------------------------

class _Rej:
    def __init__(self, reason, commit=None, request_id=None):
        self.reason, self.commit, self.request_id = reason, commit, request_id


_Rej.__name__ = "Rejected"


def test_the_s4_refusal_code_is_the_one_the_owner_emits_for_use_reward(script):
    """C2-c. The name in the test is the string in engramd_owner.py's use_reward dedupe check, not the generic
    `request_id_reused` of the other write ops. Red under a harness constant that is the generic code (the owner
    would answer something it never expects), and under a code that is not in the owner's source at all."""
    assert script.S4_REFUSAL_CODE == "use_reward_request_id_reused"
    text = (SRC_TREE / "engramd_owner.py").read_text()
    use_reward_check = text.split("def _handle_use_reward", 1)[1].split("def _owner_write", 1)[0]
    assert f'"{script.S4_REFUSAL_CODE}"' in use_reward_check
    assert '"request_id_reused"' not in use_reward_check


def test_the_different_params_step_is_judged_on_class_and_code(script):
    """C2-c. The step's expected reply is class `rejected` AND reason `use_reward_request_id_reused`. Each wrong
    answer is its own red: a replay of the first reply (the dedupe keyed on the id alone), an `ok` that applied a
    second effect (named O1), another refusal code, and a missing reply. Red under a judge that accepts any
    `rejected`, or that reads `ok` as merely 'not rejected'."""
    good = {"class": "rejected", "fields": {"reason": "use_reward_request_id_reused", "commit": None}}
    assert script.s4_params_step_reds(good, "n_spare", {"n_spare": 0}) == []
    replayed = {"class": "replayed", "fields": {"result": {"duplicate": True}}}
    reds = script.s4_params_step_reds(replayed, "n_spare", {"n_spare": 0})
    assert len(reds) == 1 and "replayed" in reds[0] and "use_reward_request_id_reused" in reds[0]
    applied = {"class": "ok", "fields": {"result": {"duplicate": False}}}
    reds = script.s4_params_step_reds(applied, "n_spare", {"n_spare": 1})
    assert any(r.startswith("O1 ") and "second effect" in r for r in reds)
    other = {"class": "rejected", "fields": {"reason": "request_id_reused", "commit": None}}
    assert "request_id_reused" in script.s4_params_step_reds(other, "n_spare", {"n_spare": 0})[0]
    assert script.s4_params_step_reds(None, "n_spare", {"n_spare": 0})[0].startswith("S4 step 2")
    # the right code but a node moved anyway: the effect check is independent of the reply
    reds = script.s4_params_step_reds(good, "n_spare", {"n_spare": 1})
    assert any(r.startswith("O1 ") for r in reds)


def _ok(rid, t0, t1, result=None, cls="ok"):
    return {"class": cls, "request_id": rid, "t_send": t0, "t_reply": t1, "fields": {"result": result or {"r": 1}},
            "call_id": f"{rid}-{t0}"}


def test_the_race_report_counts_applied_replayed_and_overlap(script):
    """C2-b / S4. Per request id: exactly one `ok` and one `replayed` is the clean pair; the pair OVERLAPPED when the
    loser was sent before the winner's reply arrived. Red under a report that calls any pair a race, that ignores a
    second `ok` (two effects), or that cannot see that neither applied."""
    rep = script.s4_race_report([_ok("r1", 10.0, 10.6), _ok("r1", 10.01, 10.61, cls="replayed")])
    assert rep == {**rep, "pairs": 1, "applied_once": 1, "double_applied": [], "neither_applied": [], "overlapped": 1}
    assert len(rep["o6_pairs"]) == 1
    late = script.s4_race_report([_ok("r1", 10.0, 10.1), _ok("r1", 11.0, 11.1, cls="replayed")])
    assert late["overlapped"] == 0 and late["applied_once"] == 1
    two = script.s4_race_report([_ok("r1", 10.0, 10.1), _ok("r1", 10.0, 10.1)])
    assert two["double_applied"] == ["r1"] and two["applied_once"] == 0
    # a double apply must neither hide the overlap nor leave zero O6 comparisons (either would turn the red into
    # BLIND, which outranks it)
    assert two["overlapped"] == 1 and len(two["o6_pairs"]) == 1
    none = script.s4_race_report([_ok("r1", 10.0, 10.1, cls="replayed"), _ok("r1", 10.0, 10.1, cls="unavailable")])
    assert none["neither_applied"] == ["r1"]


def test_s4_on_the_cursor_is_not_applicable_and_says_why(script):
    """The spec. advance_moment_cursor has no request id, so S4 on it is `not applicable: no request id`, stated in
    the report, never a cell and never a pass. Red under a harness that runs it as a PASS or silently omits it."""
    na = script.not_applicable_cells(["S3", "S4"], ["use_reward", "advance_moment_cursor"])
    assert na == [{"id": "S4/advance_moment_cursor", "reason": "not applicable: no request id"}]
    assert script.not_applicable_cells(["S3"], ["advance_moment_cursor"]) == []
    assert script.not_applicable_cells(["S4"], ["use_reward"]) == []


def test_the_printed_report_lists_the_not_applicable_cells_and_the_slice_label(script):
    """The not-applicable cell is in the printed summary (the JSON alone is not what a reader of the summary sees),
    and the 'not covered' line is labelled with the report's slice. Red under a printer that drops the row, and
    under a hard-coded 'slice 1' label."""
    rep = {"seat": "s", "builds": {"harness": "1", "client": "1", "owner": "1"}, "deployed_tag": "t", "tree": "x",
           "run_file": {"store_source": "src", "n": 4, "seed": 1, "mix": {}, "floors": {}}, "run_file_path": "r",
           "pre_run_o4": None, "cells": [], "campaign": {"verdict": "BLIND", "control_fired": False, "exit": 7},
           "slice": 2, "not_applicable": [{"id": "S4/advance_moment_cursor", "reason": "not applicable: no request id"}],
           "not_in_slice_1": ["S0", "S7", "S8"], "uncovered_write_methods": ["fill_embeddings"]}
    text = script.format_stress_report(rep)
    assert "S4/advance_moment_cursor" in text and "no request id" in text
    assert any(ln.startswith("not covered in slice 2:") for ln in text.splitlines())


# --------------------------------------------------------------------------------------------------
# S5: the per-call report (C2-d), the second-owner reds, the oracle calls
# --------------------------------------------------------------------------------------------------

def _launch(cid, **extra):
    return {"kind": "launch", "call_id": cid, "client": "c0", "t": 1.0, **extra}


def _outcome(cid, cls, t0, t1, **fields):
    return {"call_id": cid, "client": "c0", "class": cls, "t_send": t0, "t_reply": t1, "fields": fields}


def test_the_call_report_measures_each_call_from_its_launch_and_outcome_lines(script):
    """C2-d. A call with a launch stamp and an outcome line is classed; its duration is reply minus send; one over
    the client deadline plus the slack is a HANG named by id; a launch stamp with NO outcome line is `lost`, never a
    pass. The classed fraction is outcomes over launches. Red under a report that counts only the outcome lines
    (the lost call would vanish), that has no duration check, or that treats a late outcome as fine."""
    rows = [_launch("a"), _outcome("a", "ok", 1.0, 1.2),
            _launch("b"), _outcome("b", "timeout", 1.0, 2.1, reason="timeout"),
            _launch("c"), _outcome("c", "unavailable", 1.0, 1.01, reason="down"),
            _launch("d"), _outcome("d", "ok", 1.0, 9.0),     # an outcome, but 8 s on a 2 s deadline: a hang
            _launch("e")]                                     # launched, never an outcome line: lost
    rep = script.call_report(rows, deadline_s=2.0, slack_s=1.0)
    assert rep["launched"] == 5 and rep["with_outcome"] == 4
    assert rep["lost"] == ["e"]
    assert [h["call_id"] for h in rep["hangs"]] == ["d"]
    assert rep["by_class"] == {"ok": 2, "timeout": 1, "unavailable": 1}
    assert rep["classed_fraction"] == pytest.approx(0.8)


def test_a_call_at_exactly_the_deadline_plus_slack_is_not_a_hang(script):
    """C2-d boundary: duration == deadline + slack is inside it. Red under a strict-less-than check."""
    rows = [_launch("a"), _outcome("a", "timeout", 1.0, 4.0)]
    assert script.call_report(rows, deadline_s=2.0, slack_s=1.0)["hangs"] == []
    rows = [_launch("a"), _outcome("a", "timeout", 1.0, 4.001)]
    assert len(script.call_report(rows, deadline_s=2.0, slack_s=1.0)["hangs"]) == 1


def test_an_outcome_line_without_a_launch_stamp_still_counts_as_classed(script):
    """The stamp is the plan; the outcome is the evidence: a stray outcome is not dropped. Red under a report that
    only walks the launch stamps."""
    rep = script.call_report([_outcome("z", "ok", 1.0, 1.1)], deadline_s=2.0)
    assert rep["with_outcome"] == 1 and rep["lost"] == []


def test_the_second_owner_is_judged_on_exit_code_and_on_digests(script):
    """C2-d. Two independent checks: the exit code is the expected one, AND the store files' digests are unchanged.
    Each failure is its own red; a second owner that never exited is a red too. Red under a judge that checks the
    exit code only (an owner that opens the store and then refuses still passes), or the digests only."""
    d = {"knowledge.db": "aa", "knowledge.db-wal": "bb"}
    assert script.second_owner_reds("x", exit_code=6, expected_exit=6, before=d, after=dict(d)) == []
    r = script.second_owner_reds("x", exit_code=1, expected_exit=6, before=d, after=dict(d))
    assert len(r) == 1 and "exit 1" in r[0] and "6" in r[0]
    r = script.second_owner_reds("x", exit_code=6, expected_exit=6, before=d, after={**d, "knowledge.db-wal": "cc"})
    assert len(r) == 1 and "digest" in r[0] and "knowledge.db-wal" in r[0]
    r = script.second_owner_reds("x", exit_code=None, expected_exit=6, before=d, after=dict(d))
    assert len(r) == 1 and "did not exit" in r[0]
    r = script.second_owner_reds("x", exit_code=0, expected_exit=6, before=d, after={**d, "knowledge.db": "zz"})
    assert len(r) == 2


# --------------------------------------------------------------------------------------------------
# fold 1 (PR 5199): S5's second-owner attempts inside the restart gap (F1, F2, F5), the pure judges
# --------------------------------------------------------------------------------------------------

def _att(**over):
    base = dict(point="after_sigterm", reached=True, why_not_reached=None, defect=False, outcome="lost", exit=1,
                named_pid=111, named_pid_alive=True, self_pid=222, serves=["restarted"], opened_store=False,
                digests_changed=[])
    base.update(over)
    return base


def test_s5_names_exactly_three_attempt_points_in_the_order_of_the_restart_gap(script):
    """F1. The three points are the S5 row's "inside the window": right after the SIGTERM is sent, after the old
    owner exited and before the restart, after the restarted owner took the lock and before it answers. Red under a
    table with fewer or other points, or in another order."""
    assert script.S5_POINTS == ("after_sigterm", "after_exit", "after_lock_taken")
    assert set(script.S5_POINT_TEXT) == set(script.S5_POINTS)


@pytest.mark.parametrize("name,over,reds,findings,case", [
    ("a refusal naming the live holder is the clean loser", {}, [], [], None),
    ("exit 1 naming a dead pid is a finding, never a red (case a)", dict(named_pid_alive=False), [],
     ["dead pid"], "a"),
    ("exit 6 on a restart is a finding, never a red (case b)", dict(exit=6), [], ["exit 6"], "b"),
    ("the second start winning the lock is a finding, never a red (case c)",
     dict(outcome="won", exit=None, named_pid=None, named_pid_alive=None, serves=["second:after_exit"]), [],
     ["won the lock"], "c"),
    ("a loser that exits another code is red", dict(outcome="exited_other", exit=3), ["exit 3"], [], None),
    ("a second start that never exits and does not serve is red", dict(outcome="never_exited", exit=None),
     ["did not exit"], [], None),
    ("two serving processes are red", dict(serves=["old", "restarted"]), ["two processes serve"], [], None),
    ("a loser that opened the store is red", dict(opened_store=True), ["opened the store"], [], None),
    ("a loser that changed a store file is red", dict(digests_changed=["knowledge.db-wal"]),
     ["knowledge.db-wal"], [], None),
    ("a refusal that names the loser's OWN pid is a finding (the holder file was written before the flock)",
     dict(named_pid=222, named_pid_alive=False), [], ["own pid"], None),
    ("a winner legitimately opens the store: neither opening nor digests are held against it",
     dict(outcome="won", exit=None, named_pid=None, named_pid_alive=None, serves=["second:after_exit"],
          opened_store=True, digests_changed=["knowledge.db"]), [], ["won the lock"], "c"),
    ("a winner beside a live owner is two serving", dict(outcome="won", exit=None, named_pid=None,
                                                         named_pid_alive=None, serves=["restarted", "second:x"]),
     ["two processes serve"], ["won the lock"], "c"),
])
def test_the_attempt_oracle_is_role_symmetric(script, name, over, reds, findings, case):
    """F2. After an attempt exactly one process serves; the loser exited 1 or 6 and opened nothing. Red only if two
    serve, the loser touched the store, the loser exited another code, or it never exited. An exit of 1 naming a dead
    pid, an exit of 6 on a live-owner restart and the second start winning are FINDINGS (listed, with a case letter),
    never reds. Red under a judge that wants one fixed code (the pre-fold exit-6-or-red), one that ignores how many
    processes serve, or one that turns a finding into a red."""
    j = script.judge_second_owner_attempt(_att(**over))
    assert len(j["reds"]) == len(reds), (name, j)
    for frag, text in zip(reds, j["reds"]):
        assert frag in text, (name, j)
    assert len(j["findings"]) == len(findings), (name, j)
    for frag, text in zip(findings, j["findings"]):
        assert frag in text, (name, j)
    assert j["case"] == case, (name, j)


# fold 2 (PR 5199): a refusal must be a REFUSAL (G1-G4). A second start that dies at startup for an unrelated reason
# exits 1 as well; with no named holder pid it shows the lock refused nothing.

def test_a_lost_exit_1_that_names_no_holder_is_red(script):
    """G1. An attempt that ended `lost` with exit 1 and no named holder pid is a RED for that S5 attempt, whose text
    names the point and says the lock did not visibly refuse. Red under a judge that treats any exit 1 as a refusal
    (the pre-fold-2 judge returned no red and no finding here)."""
    j = script.judge_second_owner_attempt(_att(named_pid=None, named_pid_alive=None))
    assert len(j["reds"]) == 1, j
    assert "after_sigterm" in j["reds"][0] and "exit 1 without a named holder" in j["reds"][0], j
    assert "the lock did not visibly refuse" in j["reds"][0], j
    assert j["findings"] == [] and j["case"] is None, j


def test_a_lost_exit_1_naming_a_live_pid_is_still_a_clean_loser(script):
    """G1 / G4. Unchanged: exit 1 naming a live holder pid is no red, no finding, no case. Red under a judge that
    fires G1 on every exit 1, named or not."""
    j = script.judge_second_owner_attempt(_att(named_pid=111, named_pid_alive=True))
    assert j == {"reds": [], "findings": [], "case": None}, j


def test_a_lost_exit_1_naming_a_dead_pid_is_still_finding_case_a_not_red(script):
    """G1 / G4. Unchanged: exit 1 naming a dead pid is the finding of case a, never a red. Red under a judge that
    fires G1 on every exit 1, or that turns the dead-pid finding into a red."""
    j = script.judge_second_owner_attempt(_att(named_pid=111, named_pid_alive=False))
    assert j["reds"] == [] and j["case"] == "a" and len(j["findings"]) == 1 and "dead pid" in j["findings"][0], j


def test_exit_6_naming_no_holder_keeps_todays_finding_because_its_refusal_may_print_no_pid(script):
    """G2. The store-maintenance refusal (exit 6) legitimately prints no pid (`held by another process (its holder
    file is absent or unreadable)`, or `pid unknown`), so G1 does not apply to it: no red, finding case b. Red under
    a G1 that reads exit 6 without a pid as an unrelated death."""
    j = script.judge_second_owner_attempt(_att(exit=6, named_pid=None, named_pid_alive=None))
    assert j["reds"] == [] and j["case"] == "b" and len(j["findings"]) == 1, j


def test_a_named_pid_is_read_only_from_the_owners_two_refusal_forms(script):
    """G3. The same parser fills the table and decides G1, so it must not take a `pid N` out of any text: an unrelated
    crash line that mentions a pid is not a named holder. Red under the loose `pid N` anywhere pattern."""
    assert script.named_pid_in("boom: unrelated startup failure") is None
    assert script.named_pid_in("boom: worker pid 4242 crashed during startup") is None
    assert script.named_pid_in("Traceback ...\nRuntimeError: pid 99 is not a number") is None
    assert script.named_pid_in("refusing to start: another owner holds the store (pid unknown, /x/y.lockdir)") is None
    assert script.named_pid_in("[engramd] refusing to start: another owner holds the store (pid 4242, /x/y); unaffected") == 4242
    assert script.named_pid_in("lock /h/y is held by pid 77 (owner)") == 77


def test_s5_with_a_second_start_that_dies_unrelated_at_startup_is_red_end_to_end(seat_home, tmp_path):
    """G4 / Sol's mutant U1. The warm second owner writes `boom: unrelated startup failure` and exits 1 right after the
    GO marker (the lock is never tried). Today that passed. The S5 cell is red naming the attempt point, the campaign
    is red (exit 1; S2 runs too, for its control). Red under a judge that reads any exit 1 as a refusal."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_u1")
    _set(script, "_WARM_OWNER_PY", (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import engramd_owner as eo\n"
        "print('WARM', flush=True)\n"
        "sys.stdin.readline()\n"
        "sys.stderr.write('boom: unrelated startup failure\\n')\n"
        "sys.exit(1)\n"))
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "u1", "S2,S5")    # S2 carries the m1 control
    c = _one(rep, "S5/use_reward")
    text = _reasons(c)
    assert c["verdict"] == "red", (c["verdict"], c["reasons"])
    for p in script.S5_POINTS:
        assert f"S5 attempt {p}: exit 1 without a named holder" in text, (p, text)
    assert rc == 1


# fold 2, G6: the client stamps t_send / t_reply are compared ACROSS processes (S4's two racers, S6's hang rule, the
# S5 harness's marks against the clients' rows), and only as differences or orderings, so they come from the
# system-wide monotonic clock; a wall-clock step (an NTP slew, a manual change) must not change a decision.

def test_the_call_stamps_come_from_the_monotonic_clock_not_the_wall_clock(script, tmp_path, monkeypatch):
    """G6. With `time.time` jumping BACKWARDS between the send and the reply and `time.monotonic` giving known values,
    the logged stamps are the monotonic ones. Red under a client that stamps with `time.time()`."""
    wall, mono = iter([5000.0, 10.0, 4000.0, 20.0]), iter([100.0, 100.5])
    monkeypatch.setattr(script.time, "time", lambda: next(wall))
    monkeypatch.setattr(script.time, "monotonic", lambda: next(mono))
    log = script.AckLog(tmp_path / "g6.jsonl")
    _reply, entry = script.call_with_ack(log, client="c0", seq=0, call_id="c0-j0", attempt=1, method="use_reward",
                                         params={}, request_id="r0", send=lambda: _G6Ok())
    assert (entry["t_send"], entry["t_reply"]) == (100.0, 100.5), entry


class _G6Ok:
    result, request_id = {"duplicate": False}, None


_G6Ok.__name__ = "Ok"


def test_the_s4_overlap_and_the_s6_hang_decisions_do_not_move_when_the_wall_clock_steps_back(script, tmp_path,
                                                                                         monkeypatch):
    """G6. Two racers' calls are stamped by the monotonic clock, so they read as OVERLAPPED (the second was sent before
    the first's reply) and a 3.0 s call against a 2.0 s deadline is a hang, even though the wall clock steps back by
    an hour between every reading. Red under stamps from `time.time()` (the overlap reads as none, and the 'hang' as a
    negative duration)."""
    wall = iter([10 ** 6 - 3600 * i for i in range(8)])
    mono = iter([1.0, 4.0, 2.0, 5.0])         # A sent 1.0 / replied 4.0; B sent 2.0 / replied 5.0 (met at the owner)
    monkeypatch.setattr(script.time, "time", lambda: next(wall))
    monkeypatch.setattr(script.time, "monotonic", lambda: next(mono))
    log = script.AckLog(tmp_path / "g6b.jsonl")
    rows = []
    for seq in range(2):
        _r, entry = script.call_with_ack(log, client=f"c{seq}", seq=0, call_id=f"c{seq}-j0", attempt=1,
                                         method="use_reward", params={}, request_id="same", send=lambda: _G6Ok())
        rows.append(entry)
    assert script.s4_race_report(rows)["overlapped"] == 1
    launches = [{"kind": "launch", "call_id": r["call_id"], "client": r["client"], "t": 0.0} for r in rows]
    rep = script.call_report(launches + rows, deadline_s=2.0, slack_s=0.5)
    assert sorted(h["call_id"] for h in rep["hangs"]) == ["c0-j0", "c1-j0"], rep["hangs"]


def test_the_cases_observed_in_a_run_are_counted_from_the_attempts(script):
    """F5. `observed_cases` counts a (exit 1 naming a dead pid), b (exit 6 on a restart) and c (the second start won),
    from the attempt records; a clean loser is none of them. Red under a count that lumps the cases together or counts
    a clean loser."""
    atts = [_att(point="after_sigterm"), _att(point="after_exit", outcome="won", exit=None, named_pid=None,
                                               named_pid_alive=None, serves=["second:after_exit"]),
            _att(point="after_lock_taken", exit=6)]
    assert script.observed_cases(atts) == {"a": 0, "b": 1, "c": 1}
    assert script.observed_cases([_att(named_pid_alive=False)]) == {"a": 1, "b": 0, "c": 0}
    assert script.observed_cases([_att()]) == {"a": 0, "b": 0, "c": 0}


def test_the_attempt_table_has_one_row_per_attempt_and_the_cases_line(script):
    """F5. The table has a header (point, exit, named pid, alive, who serves) and a row per attempt; a point that was
    not reached says so with its reason; the closing line states a/b/c as counts. Red under a table that omits the
    pid, the 'alive' column or the serving process, or that hides a not-reached point."""
    atts = [_att(point="after_sigterm"),
            _att(point="after_exit", reached=False, why_not_reached="the lock was free", outcome="won", exit=None,
                 named_pid=None, named_pid_alive=None, serves=["second:after_exit"]),
            _att(point="after_lock_taken", exit=6, named_pid=333, named_pid_alive=False, serves=[])]
    lines = script.format_attempt_table(atts)
    text = "\n".join(lines)
    assert "who serves" in text and "named pid" in text and "alive" in text
    for p in script.S5_POINTS:
        assert p in text
    assert "111" in text and "333" in text and "second:after_exit" in text
    assert "NOT REACHED" in text and "the lock was free" in text
    assert "cases observed in this run" in lines[-1] and "a=0" in lines[-1] and "b=1" in lines[-1] and "c=1" in lines[-1]


def test_a_point_that_was_not_reached_is_named_and_makes_s5_blind_never_pass(script):
    """F1. A campaign where a required point was not reached is BLIND for S5, not PASS, and the reason names the
    point and why. A point that was never attempted is missing too. A point that is unreachable BECAUSE the owner
    misbehaved (a defect, e.g. it serves without ever taking the lock) is not a blind spot: it is red. Red under an
    S5 that reads the two reached points as enough."""
    ok = [_att(point=p) for p in script.S5_POINTS]
    assert script.s5_missing_points(ok) == []
    gone = [ok[0], _att(point="after_exit", reached=False, why_not_reached="the lock was free"), ok[2]]
    (m,) = script.s5_missing_points(gone)
    assert "after_exit" in m and "the lock was free" in m
    (m,) = script.s5_missing_points(ok[:2])
    assert "after_lock_taken" in m and "never attempted" in m
    defect = [ok[0], ok[1], _att(point="after_lock_taken", reached=False, why_not_reached="serves without the lock",
                                 defect=True)]
    assert script.s5_missing_points(defect) == []
    base = dict(pre_fail=[], reds=[], acked_fraction=1.0, floor=0.75)
    assert script.s5_decide(attempts=ok, **base)[0] == "PASS"
    v, why = script.s5_decide(attempts=gone, **base)
    assert v == "BLIND" and "after_exit" in why
    assert script.s5_decide(attempts=gone, **dict(base, reds=["O1 x"]))[0] == "BLIND", "BLIND outranks red"
    assert script.s5_decide(attempts=ok, **dict(base, reds=["O1 x"]))[0] == "red"
    assert script.s5_decide(attempts=ok, **dict(base, acked_fraction=0.1))[0] == "NOT A PASS"
    assert script.s5_decide(attempts=ok, **dict(base, pre_fail=["traffic was never established"]))[0] == "BLIND"
    assert script.s5_decide(attempts=defect, **dict(base, reds=["S5 the restarted owner serves without the lock"]))[0] == "red"


def test_s5_mixed_into_a_campaign_with_and_without_the_new_attempts(script):
    """The campaign lattice with S5 mixed in, both ways: the control fired, a clean cell, and an S5 cell built from
    attempts that were all reached is PASS (exit 0); the same S5 with one point not reached is BLIND (exit 7) naming
    S5/use_reward; the same S5 with all points reached and a red is red (exit 1). Red under a campaign verdict that
    reads an S5 cell without looking at how it was built, or an S5 verdict that ignores the attempts."""
    def s5_cell(attempts, reds=()):
        v, _why = script.s5_decide(pre_fail=[], attempts=attempts, reds=list(reds), acked_fraction=1.0, floor=0.75)
        return _row("S5/use_reward", v)
    full = [_att(point=p) for p in script.S5_POINTS]
    short = [full[0], _att(point="after_exit", reached=False, why_not_reached="x"), full[2]]
    v, why, code = script.campaign_verdict([CONTROL, _row("S1/use_reward", "PASS"), s5_cell(full)])
    assert (v, code) == ("PASS", script.EXIT_PASS)
    v, why, code = script.campaign_verdict([CONTROL, _row("S1/use_reward", "PASS"), s5_cell(short)])
    assert (v, code) == ("BLIND", script.EXIT_STRESS_BLIND) and "S5/use_reward" in why
    v, why, code = script.campaign_verdict([CONTROL, _row("S1/use_reward", "PASS"), s5_cell(full, ["O1 x"])])
    assert (v, code) == ("red", script.EXIT_FAIL) and "S5/use_reward" in why


def test_a_live_owner_is_judged_on_what_it_cannot_change_while_idle(script):
    """R6. Against a LIVE owner the wal-index (-shm) is shared memory its readers may rewrite on any read, so a change
    there is no witness against a second process; the main file and the -wal change only by a commit. With
    `skip_files` naming the -shm, an -shm change is not a red and a -wal or db change still is; with no skip list the
    comparison is the three files as before. Red under a comparison that still counts the -shm against a live owner
    (the flake the review named), or one that drops the -wal."""
    d = {"knowledge.db": "aa", "knowledge.db-wal": "bb", "knowledge.db-shm": "cc"}
    skip = ("knowledge.db-shm",)
    assert script.second_owner_reds("x", exit_code=1, expected_exit=1, before=d, after={**d, "knowledge.db-shm": "zz"},
                                    skip_files=skip) == []
    r = script.second_owner_reds("x", exit_code=1, expected_exit=1, before=d, after={**d, "knowledge.db-wal": "zz"},
                                 skip_files=skip)
    assert len(r) == 1 and "knowledge.db-wal" in r[0]
    r = script.second_owner_reds("x", exit_code=1, expected_exit=1, before=d, after={**d, "knowledge.db": "zz"},
                                 skip_files=skip)
    assert len(r) == 1 and "knowledge.db" in r[0]
    r = script.second_owner_reds("x", exit_code=1, expected_exit=1, before=d, after={**d, "knowledge.db-shm": "zz"})
    assert len(r) == 1 and "knowledge.db-shm" in r[0]


def test_quiesced_digests_are_read_until_two_consecutive_reads_agree(script, tmp_path):
    """R6. The 'before' snapshot of a live owner's files is taken at a quiesced moment: read until two consecutive
    readings agree, bounded. A file that keeps changing is reported as not quiesced (never as a stable value). Red
    under a single read, or under a reader that returns whatever the last read saw as 'stable'."""
    db = tmp_path / "knowledge.db"
    db.write_bytes(b"x")
    d, stable = script.quiesced_digests(db, tries=5, interval_s=0.0)
    assert stable is True and d == script.file_digests(db)
    seq = iter([{"a": str(i)} for i in range(100)])
    d, stable = script.quiesced_digests(db, tries=4, interval_s=0.0, reader=lambda _db: next(seq))
    assert stable is False
    reads = [{"a": "1"}, {"a": "2"}, {"a": "2"}]
    it = iter(reads)
    d, stable = script.quiesced_digests(db, tries=5, interval_s=0.0, reader=lambda _db: next(it))
    assert stable is True and d == {"a": "2"}


def test_the_holder_file_is_read_as_pid_and_role_and_the_refusal_text_as_a_named_pid(script, tmp_path):
    """F2. The pid a refusal names is parsed from the owner's own refusal line (exit 1: `another owner holds the
    store (pid N, ...)`; exit 6: `held by pid N (role)`), and the holder file is read as (pid, role), each None when
    absent or malformed. Red under a parser that takes the first number it sees (a path component) or that raises on
    an empty holder file."""
    assert script.named_pid_in("[engramd] refusing to start: another owner holds the store (pid 4242, /x/knowledge.db.maint.lockdir); it is unaffected") == 4242
    assert script.named_pid_in("refusing to start: the store is held for maintenance: lock /h/12/knowledge.db.maint.lockdir is held by pid 77 (owner)") == 77
    assert script.named_pid_in("held by another process (its holder file is absent or unreadable)") is None
    lock = tmp_path / "knowledge.db.maint.lockdir"
    lock.mkdir()
    db = tmp_path / "knowledge.db"
    assert script.read_holder(db) == (None, None)
    (lock / "holder").write_text("")
    assert script.read_holder(db) == (None, None)
    (lock / "holder").write_text("901 owner\n")
    assert script.read_holder(db) == (901, "owner")
    (lock / "holder").write_text("garbage\n")
    assert script.read_holder(db) == (None, None)


# --------------------------------------------------------------------------------------------------
# fold 1: the help text, the not-covered list and its key (F6, R4, R5)
# --------------------------------------------------------------------------------------------------

def test_the_stress_help_names_every_scenario_of_the_default_campaign(script, capsys):
    """F6. The `--stress` help describes the CURRENT default campaign: every scenario id the run accepts is named in
    it, and it does not call itself slice 1. Red under the slice-1 text (S1 and S2 only) while the default campaign has
    S1..S6."""
    with pytest.raises(SystemExit) as ex:
        script.main(["--help"])
    assert ex.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    m = re.search(r"--stress (the #2652 .*?) --stress-run-file", out)
    assert m, out[:400]
    text = m.group(1)
    for sid in script.STRESS_SCENARIOS:
        assert sid in text, (sid, text)
    assert "slice 1" not in text and "S1 and S2" not in text
    assert "restart" in text and "slow disk" in text and "reply" in text


def test_s6_says_every_delay_sits_after_the_commit_and_the_gap_is_printed(script):
    """R4. S6's delays all sit AFTER the COMMIT, so a client timeout that fires before a slow commit finishes is not
    exercised: `commit_slow` is a named entry of S6_NOT_COVERED, and the printed not-covered list carries it. Red under
    an S6 report that is silent about it."""
    assert "commit_slow" in script.S6_NOT_COVERED
    text = script.S6_NOT_COVERED["commit_slow"]
    assert "AFTER the COMMIT" in text and "timeout" in text and "before" in text
    nc = script.stress_not_covered()
    assert any("commit_slow" in item or text in item for item in nc)
    assert any(item.startswith("S0") or "S7" in item for item in nc)


def test_the_report_key_is_not_named_for_slice_one_but_an_old_report_still_prints(script):
    """R5. The not-covered list lives under the report key `not_covered`; the stale `not_in_slice_1` is gone from new
    reports, and `format_stress_report` still reads an old-shaped report (backwards-explicit). Red under a printer that
    reads only the old key, or one that stops printing an old report."""
    rep = {"seat": "s", "builds": {"harness": "1", "client": "1", "owner": "1"}, "deployed_tag": "t", "tree": "x",
           "run_file": {"store_source": "src", "n": 4, "seed": 1, "mix": {}, "floors": {}}, "run_file_path": "r",
           "pre_run_o4": None, "cells": [], "campaign": {"verdict": "BLIND", "control_fired": False, "exit": 7},
           "slice": 2, "uncovered_write_methods": []}
    new = script.format_stress_report(dict(rep, not_covered=["S0 thing", "S7 thing"]))
    assert "S0 thing" in new and "S7 thing" in new
    old = script.format_stress_report(dict(rep, not_in_slice_1=["S0 old", "S7 old"]))
    assert "S0 old" in old and "S7 old" in old


def test_file_digests_cover_the_three_store_files_and_absence(script, tmp_path):
    """The digests are over the db, -wal and -shm; an absent file is a named absence (so a file CREATED by the second
    owner is a change). Red under a digest of the main file only, or one that skips absent files."""
    db = tmp_path / "knowledge.db"
    db.write_bytes(b"x")
    before = script.file_digests(db)
    assert set(before) == {"knowledge.db", "knowledge.db-wal", "knowledge.db-shm"}
    assert before["knowledge.db-wal"] == "absent"
    (tmp_path / "knowledge.db-wal").write_bytes(b"")
    assert script.file_digests(db) != before


def test_the_s5_oracle_calls_count_applied_acks_and_leave_out_determinate_no_ops(script):
    """S5 on the cursor. Each launch becomes an oracle call: an applied ack is resolved; an unavailable, a timeout and
    a launch with no outcome are unresolved (they may have applied once); a `stale` answer is a determinate no-op and
    is left OUT (counting it as resolved would demand an advance that never happened). For use_reward every launch is
    a call, acked when its class is ok or replayed. Red under a builder that counts a stale answer as resolved."""
    rows = [_launch("a", person_id="p", from_cursor=0),
            _outcome("a", "ok", 1, 2, result={"applied": True, "cursor": 1, "reason": None}),
            _launch("b", person_id="p", from_cursor=1),
            _outcome("b", "ok", 1, 2, result={"applied": False, "cursor": 2, "reason": "stale"}),
            _launch("c", person_id="p", from_cursor=1), _outcome("c", "unavailable", 1, 1.1, reason="down"),
            _launch("d", person_id="p", from_cursor=1)]
    calls = script.s5_oracle_calls("advance_moment_cursor", rows)
    assert [(c["call_id"], c["resolved"]) for c in calls] == [("a", True), ("c", False), ("d", False)]
    assert all(c["person_id"] == "p" for c in calls)
    rows = [_launch("a", node_ids=["n1"]), _outcome("a", "ok", 1, 2, result={"duplicate": False}),
            _launch("b", node_ids=["n1"]), _outcome("b", "timeout", 1, 3, reason="timeout"),
            _launch("c", node_ids=["n2"])]
    calls = script.s5_oracle_calls("use_reward", rows)
    assert [(c["call_id"], c["acked"]) for c in calls] == [("a", True), ("b", False), ("c", False)]


def test_the_workload_plan_has_the_s5_nodes_and_the_s6_spares(script, tmp_path):
    """The plan carries what S5 and the S6 baseline need, drawn from the snapshot and the seed: n x R distinct S5
    nodes per client, spare nodes outside every other set, and the spare person for the cursor baseline (None-safe).
    Red under a plan whose S5 nodes overlap the spare ones."""
    a6 = _load(A6_PATH, "engramd_a6_latency_stress2_plan")
    home = a6.make_test_store(nodes=120, people=6)
    try:
        plan = script.pick_workload(home / "knowledge.db", ["use_reward", "advance_moment_cursor"], 4, 2, 5)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    assert len(plan["s5_nodes"]) == 4 and all(len(v) == script.STRESS_S5_NODES_PER_CLIENT for v in plan["s5_nodes"])
    flat = [n for v in plan["s5_nodes"] for n in v]
    assert len(set(flat)) == len(flat)
    assert plan["spare_nodes"] and not set(plan["spare_nodes"]) & (set(flat) | set(plan["nodes"]))
    assert len(plan["people"]) == 4 and len(plan["spare_people"]) == 1
    assert plan["spare_people"][0][0] not in {p[0] for p in plan["people"]}


# --------------------------------------------------------------------------------------------------
# integration: a real owner, the whole slice-2 campaign
# --------------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def seat_home():
    a6 = _load(A6_PATH, "engramd_a6_latency_stress2")
    home = a6.make_test_store(nodes=120, people=6)
    yield home
    shutil.rmtree(home, ignore_errors=True)


def _real_run(script, seat_home, tmp_path, extra=(), tree=SRC_TREE, tag="run"):
    base = _short_dir()
    rep = tmp_path / f"report-{tag}.json"
    t0 = time.monotonic()
    rc = script.main(["--stress", "--live-home", str(seat_home), "--tree", str(tree), "--report", str(rep),
                      "--python", sys.executable, "--scratch-base", str(base),
                      "--stress-run-file", str(tmp_path / f"run-{tag}.json")] + list(extra))
    wall = time.monotonic() - t0
    leftover = list(base.iterdir())
    shutil.rmtree(base, ignore_errors=True)
    return rc, (json.loads(rep.read_text()) if rep.exists() else None), leftover, wall


@pytest.fixture(scope="module")
def full_run(seat_home, tmp_path_factory):
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_full")
    tmp = tmp_path_factory.mktemp("full2")
    rc, rep, leftover, wall = _real_run(script, seat_home, tmp)
    return {"rc": rc, "rep": rep, "leftover": leftover, "tmp": tmp, "wall": wall, "script": script}


def _cell(run, cid):
    (c,) = [c for c in run["rep"]["cells"] if c["id"] == cid]
    return c


# Removed-test: tests/test_engramd_stress_slice2.py::test_the_default_campaign_runs_all_thirteen_cells_and_passes -- renamed to ..._all_fifteen_cells_and_passes: #5298 adds the m1 control cell and the pre-verdict cell
def test_the_default_campaign_runs_all_fifteen_cells_and_passes(full_run):
    """The shipped campaign is slice 1's four cells, the nine slice-2 cells and the two S2 cells of #5298; every non-control cell is PASS, the
    m1 control fired, the campaign is PASS (exit 0), the run file (written before the run) names slice 2, every
    cell's floor and basis, and the S4 cursor cell is reported as not applicable, not as a cell. Red under a campaign
    that drops a cell, that has a cell with no floor, or that runs S4 on the cursor."""
    rep = full_run["rep"]
    assert rep is not None
    assert sorted(c["id"] for c in rep["cells"]) == sorted(SLICE1_CELLS + S2_ADDED_CELLS + NEW_CELLS)
    bad = [(c["id"], c["verdict"], c["reasons"][:2]) for c in rep["cells"] if c["verdict"] != "PASS" and not c["control"]]
    assert bad == [], bad
    rf = json.loads((full_run["tmp"] / "run-run.json").read_text())
    assert rf["slice"] == 2 and rf["n"] == 4 and set(rf["floors"]) == {"S1", "S2", "S2-unverdicted", "S3", "S4",
                                                                       "S5", "S6-under", "S6-over"}
    assert rf["floor_basis"]["S5"] == "classed" and rf["s6_levels"] == full_run["script"].STRESS_S6_LEVELS
    assert rep["not_applicable"] == [
        {"id": "S2-unverdicted/advance_moment_cursor", "reason": "not applicable: no verdict is stored"},
        {"id": "S4/advance_moment_cursor", "reason": "not applicable: no request id"}]
    assert rep["campaign"]["verdict"] == "PASS" and full_run["rc"] == 0
    assert full_run["leftover"] == []
    assert rep["wall_seconds"] > 0


@pytest.mark.parametrize("method", ["use_reward", "advance_moment_cursor"])
def test_s3_the_victim_is_killed_after_its_send_and_the_retry_replays_with_no_restart(full_run, method):
    """S3. The window opened (marker seen), the victim process was killed with no ack line written, a second
    process retried with the SAME request id, the owner was never restarted, the original call took effect exactly
    once, and the retry's ack is a `replayed` one compared (O6) with the original reconstructed from the committed
    row. For the cursor the retry is the compare-and-set's stale answer, classed `replayed`. Red under a harness
    that kills on a timer (the marker would not precede the kill), that restarts the owner, or that never retries."""
    c = _cell(full_run, f"S3/{method}")
    assert c["verdict"] == "PASS", c["reasons"]
    assert c["marker"]["seen"] is True and c["marker"]["killed"] is False, "the OWNER is not killed in S3"
    s3 = c["s3"]
    assert s3["victim_killed_after_send"] is True and s3["victim_ack_lines"] == 0
    assert s3["owner_restarts"] == 0 and s3["retry_process"] is True
    assert c["acks"].get("replayed", 0) >= 1
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == c["o6"]["comparisons"]
    assert c["o1"]["ok"] and c["o5"]["ok"] and c["o4"]["reading2"]["ok"]
    if method == "advance_moment_cursor":
        assert s3["retry_classification"] == "replayed (the compare-and-set's stale answer to a retry of the same from_cursor)"
        assert c["o6"]["kind"] == "cursor"


def test_s4_the_race_applies_once_replays_once_and_refuses_different_params(full_run):
    """S4 on use_reward. Two processes released together with the same (method, request id, params): per id one `ok`
    and one `replayed`, the requests overlapped (the loser was sent before the winner's reply), the effect is once,
    O6 compared the two replies; then the same id with different params is answered `rejected` with
    `use_reward_request_id_reused` and moves no node. Red under a race that never overlapped, or a step 2 judged by
    class alone."""
    c = _cell(full_run, "S4/use_reward")
    assert c["verdict"] == "PASS", c["reasons"]
    race = c["s4"]["race"]
    assert race["pairs"] == 2 and race["applied_once"] == 2 and race["double_applied"] == [] and race["overlapped"] >= 1
    assert c["s4"]["params_step"] == {"class": "rejected", "reason": "use_reward_request_id_reused",
                                      "spare_node_touches": 0}
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == c["o6"]["comparisons"]
    assert c["marker"]["required"] is True


# Removed-test: tests/test_engramd_stress_slice2.py::test_s5_the_owner_is_restarted_three_ways_under_traffic_and_every_ack_survives -- renamed to test_s5_restarts_under_traffic_keep_every_ack_and_label_the_two_sibling_second_owner_cells: fold 1 (F3) of PR 5199 relabels the two second-owner cells it asserted ("offline repair holds the lock", "settled live owner") as siblings of S5's own second-owner attempts inside the restart gap, pinned by the tests below; the assertions are the same except the variant key `second_owner_in_outage` is now `offline_repair_holds_the_lock`
@pytest.mark.parametrize("method", ["use_reward", "advance_moment_cursor"])
def test_s5_restarts_under_traffic_keep_every_ack_and_label_the_two_sibling_second_owner_cells(full_run, method):
    """S5. N loop clients run while the owner is SIGTERMed and restarted and SIGKILLed and restarted. Two SIBLING
    cells keep their own labels (F3): while an offline repair (a stand-in holding the lock under a non-owner role)
    holds the lock a second owner exits 6, and against a settled live owner it exits exactly 1 (the holder's role is
    `owner`); both leave the store's files unchanged. No call hangs past the client deadline, none is lost, every
    client reconnected after each restart, and O1/O4/O5 are clean on the copy taken straight after each stop and on
    the final reading. The two kinds of stop are told apart by what the copy shows (the -wal left behind). Red under
    a harness that never restarts, that kills on a timer, or that reads only the end state."""
    c = _cell(full_run, f"S5/{method}")
    assert c["verdict"] == "PASS", c["reasons"]
    s5 = c["s5"]
    assert s5["variants"]["sigterm"]["owner_exit"] == 0
    assert s5["variants"]["sigkill"]["owner_exit"] in (-9, 137)
    repair = s5["variants"]["offline_repair_holds_the_lock"]
    assert repair["exit"] == 6 and repair["expected_exit"] == 6 and repair["digests_unchanged"] is True
    assert "offline repair" in repair["holder"]
    assert "second_owner_in_outage" not in s5["variants"], "the old key is gone: it was a sibling, not S5's own step"
    live = s5["variants"]["second_owner_live"]
    assert live["exit"] == 1 and live["digests_unchanged"] is True
    assert s5["hangs"] == [] and c["lost"] == 0
    assert all(s5["reconnected"][k] for k in ("after_sigterm", "after_sigkill"))
    assert set(c["readings"]) >= {"after_sigterm", "after_sigkill", "after_restart"}
    assert "wal_bytes" in c["readings"]["after_sigterm"] and "wal_bytes" in c["readings"]["after_sigkill"]
    assert c["liveness"]["basis"] == "classed" and c["liveness"]["acked_fraction"] >= c["liveness"]["floor"]
    assert c["o1"]["ok"] and c["o5"]["ok"]


@pytest.mark.parametrize("method", ["use_reward", "advance_moment_cursor"])
def test_s5_has_three_second_owner_attempts_inside_the_restart_gap_and_one_process_serves_after_each(full_run, method):
    """F1 / F2. S5 records THREE attempts, in order: right after the SIGTERM is sent (the second start LOST, so the
    old owner still held the lock when it tried), after the old owner exited and before the harness restarted it, and
    after the restarted owner took the lock and before it answers a ping. Each is reached by an observed state and
    carries its point, exit code, the pid the refusal names, whether that pid was alive, and who serves afterwards;
    after each, at most one owner process is alive; a loser exited 1 or 6 and opened nothing. Red under an S5 that
    only starts a second owner against a settled owner, one that records fewer than three points, or one whose points
    are not all reached."""
    c = _cell(full_run, f"S5/{method}")
    s5 = c["s5"]
    atts = s5["attempts"]
    assert [a["point"] for a in atts] == ["after_sigterm", "after_exit", "after_lock_taken"]
    for a in atts:
        assert a["reached"] is True, a
        for key in ("exit", "outcome", "named_pid", "named_pid_alive", "serves", "opened_store", "self_pid"):
            assert key in a, (a["point"], key)
        assert len(a["serves"]) <= 1, a
        if a["outcome"] == "lost":
            assert a["exit"] in (1, 6) and a["opened_store"] is False, a
        else:
            assert a["outcome"] == "won" and a["exit"] is None and a["serves"] == [f"second:{a['point']}"], a
    first, _second, third = atts
    assert first["outcome"] == "lost", "the old owner still held the lock when the second start tried"
    assert third["outcome"] == "lost" and third["exit"] == 1 and third["named_pid_alive"] is True
    assert set(s5["cases_observed"]) == {"a", "b", "c"} and isinstance(s5["findings"], list)
    assert c["marker"]["seen"] is True


def test_the_printed_report_carries_the_attempt_table_and_the_cases_observed(full_run):
    """F5. The printed report has one row per second-owner attempt (point, exit code, named pid, alive?, who serves)
    and says which of the cases a/b/c were observed in this run. Red under a printer that only prints verdicts."""
    text = full_run["script"].format_stress_report(full_run["rep"])
    for point in ("after_sigterm", "after_exit", "after_lock_taken"):
        assert point in text
    assert "second-owner attempts" in text and "who serves" in text
    assert "cases observed in this run" in text


@pytest.mark.parametrize("method", ["use_reward", "advance_moment_cursor"])
def test_s6_under_every_call_is_acked_with_latency_up_and_no_errors(full_run, method):
    """S6-under. The delay sits under the client deadline: every first attempt is `ok`, the slowest call is above the
    baseline by the margin, the two levels in the report are the run file's. Red under an under level that makes
    queued clients `busy`, and under a baseline taken from the delayed owner."""
    c = _cell(full_run, f"S6-under/{method}")
    assert c["verdict"] == "PASS", c["reasons"]
    s6 = c["s6"]
    assert s6["delay_s"] == full_run["script"].STRESS_S6_LEVELS["under"] and s6["delay_applied"] is True
    assert s6["max_latency_s"] > s6["baseline_s"] + 0.5 * s6["delay_s"]
    assert c["acks"].get("ok", 0) >= 4 and set(c["acks"]) == {"ok"}
    assert s6["fsync_gap"].startswith("the delay slows the Python call, not the device")


@pytest.mark.parametrize("method", ["use_reward", "advance_moment_cursor"])
def test_s6_over_the_deadline_times_out_and_a_same_id_retry_replays_without_a_duplicate(full_run, method):
    """S6-over. The delay is over the client deadline: at least one first attempt is a `timeout` (classed under O3),
    the same-id retry of a call whose write had committed is `replayed` and compared (O6) with the original, and no
    write is duplicated (O1). The wal-checkpoint half of the spec is reported as having no Python-level point.
    Red under an over level that never times out (BLIND), a retry that applies again, or an O6 that never ran."""
    c = _cell(full_run, f"S6-over/{method}")
    assert c["verdict"] == "PASS", c["reasons"]
    assert c["acks"].get("timeout", 0) >= 1 and c["acks"].get("replayed", 0) >= 1
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == c["o6"]["comparisons"]
    assert c["o3"]["unacked_by_class"] is not None and c["o1"]["ok"]
    assert c["liveness"]["basis"] == "classed"
    assert "wal_checkpoint" in c["s6"]["not_covered"] and "no Python-level" in c["s6"]["not_covered"]["wal_checkpoint"]


def test_every_new_cell_states_its_window_or_that_none_is_needed(full_run):
    """C2-a. Every slice-2 cell's record says whether a window is required and whether it was seen: S3/S6 need their
    marker, S4 needs the marker and an overlap, S5 needs its observed preconditions. Red under a cell with no
    `marker.required` (a scenario that needs none must SAY so)."""
    for cid in NEW_CELLS:
        c = _cell(full_run, cid)
        assert "required" in c["marker"] and "seen" in c["marker"], cid
        assert c["marker"]["required"] is True and c["marker"]["seen"] is True, cid
        assert c["marker"].get("what"), cid


def test_the_wall_time_of_the_whole_campaign_is_reported(full_run):
    """Spec gap 5. The campaign's wall time is in the report and printed. Red under a report without it."""
    assert full_run["rep"]["wall_seconds"] > 0
    assert full_run["wall"] < 1500


# --------------------------------------------------------------------------------------------------
# integration: BLIND and refusal cells
# --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cell,override", [
    ("S3/use_reward", "engramd_owner:emc.advance_moment_cursor"),
    ("S4/use_reward", "engramd_owner:emc.advance_moment_cursor"),
    ("S6-under/use_reward", "engramd_owner:emc.advance_moment_cursor"),
    ("S6-over/use_reward", "engramd_owner:emc.advance_moment_cursor"),
])
def test_a_window_aimed_at_a_function_the_workload_never_reaches_is_blind(seat_home, tmp_path, cell, override):
    """C2-a / C2-e. The injected delay is aimed at a function use_reward never calls: no marker, every call is fast
    and acked, and the cell is BLIND (exit 7), never PASS. Red under a harness that reads the clean acks as PASS (the
    S6 delay never applied and nothing said so). S4 is in the list since fold 1 (R1): its `window_ok` was the one
    runner verdict no test reached (a `window_ok = True` mutant survived)."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_blind")
    scenario = cell.split("/")[0]
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tag=scenario, extra=[
        "--stress-scenarios", scenario.split("-")[0], "--stress-ops", "use_reward",
        "--stress-inject-override", json.dumps({cell: override}), "--stress-marker-wait", "2"])
    (c,) = [c for c in rep["cells"] if c["id"] == cell]
    assert c["verdict"] == "BLIND" and c["marker"]["seen"] is False, (c["verdict"], c["reasons"])
    assert rc == script.EXIT_STRESS_BLIND


@pytest.mark.parametrize("cell,scenario", [("S3/use_reward", "S3"), ("S6-over/use_reward", "S6")])
def test_a_forced_replay_with_the_retry_suppressed_has_no_o6_comparison_and_is_blind(seat_home, tmp_path, cell,
                                                                                    scenario):
    """C2-b. S3 and S6-over force a replay; with the retry suppressed there is no comparison and the cell is BLIND.
    Red under a harness that counts a retry-less S3/S6-over as PASS."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_c2b")
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tag="c2b" + scenario, extra=[
        "--stress-scenarios", scenario, "--stress-ops", "use_reward", "--stress-suppress-retry"])
    (c,) = [c for c in rep["cells"] if c["id"] == cell]
    assert c["o6"]["comparisons"] == 0 and c["verdict"] == "BLIND", (c["verdict"], c["reasons"])


def test_a_scenario_group_that_is_not_in_slice_two_is_refused_before_anything_starts(seat_home, tmp_path, capsys):
    """S7 is a later slice and is not stubbed: refused (exit 2) with the name, nothing created. Red under a run that
    ignores an unknown scenario."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_refuse")
    base = _short_dir()
    rc = script.main(["--stress", "--live-home", str(seat_home), "--tree", str(SRC_TREE), "--python", sys.executable,
                      "--scratch-base", str(base), "--stress-scenarios", "S3,S7"])
    err = capsys.readouterr().err
    leftover = list(base.iterdir())
    shutil.rmtree(base, ignore_errors=True)
    assert rc == 2 and "S7" in err and "not stubbed" in err and leftover == []


# --------------------------------------------------------------------------------------------------
# integration: the slice-2 mutants (plausible-wrong owners) must turn the right cell red
# --------------------------------------------------------------------------------------------------

def _mutant_tree(tmp_path, name, edits):
    tree = tmp_path / name
    shutil.copytree(SRC_TREE, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    owner = tree / "engramd_owner.py"
    text = owner.read_text()
    for old, new in edits:
        assert text.count(old) == 1, old
        assert old != new
        text = text.replace(old, new)
    owner.write_text(text)
    for _old, new in edits:
        assert new in owner.read_text()
    return tree


# mutant a: no dedupe. The lookup never finds a prior answer AND the record replaces the old row instead of refusing a
# second one (with the lookup alone off, the ledger's primary key still refuses the second write).
M_A = {"engramd_owner.py": [("        return None if row is None else self._ledger_replay(entry, row, reused)\n",
                             "        return None  # mutant a\n")],
       "engramd_ledger.py": [('(f"INSERT INTO {LEDGER_TABLE}', '(f"INSERT OR REPLACE INTO {LEDGER_TABLE}')]}
M_B = [("        if digest != entry.digest:\n            return reused()\n",
        "        if False:  # mutant b: the dedupe is keyed by the request id alone\n            return reused()\n")]
M_C = [("        if self._maint_lock_fd is not None:\n            return\n",
        "        if True:  # mutant c\n            return\n")]


def test_mutant_a_without_the_dedupe_s3_and_s4_go_red_by_o1(seat_home, tmp_path):
    """Mutant (a): the owner has no use_reward dedupe. S3's retry applies a second time and S4's second
    process does too: both cells are red, by O1 (touched twice), and the pre-existing S1 cell is untouched (green:
    the mutant changes nothing before a retry). Red under an S3/S4 that checks the reply class alone."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_ma")
    tree = _mutant_tree_files(tmp_path, "tree-a", M_A)
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tree=tree, tag="ma", extra=[
        "--stress-scenarios", "S1,S2,S3,S4", "--stress-ops", "use_reward"])
    by = {c["id"]: c for c in rep["cells"]}
    assert by["S3/use_reward"]["verdict"] == "red" and any(r.startswith("O1 ") for r in by["S3/use_reward"]["reasons"])
    assert by["S4/use_reward"]["verdict"] == "red" and any(r.startswith("O1 ") for r in by["S4/use_reward"]["reasons"])
    assert by["S1/use_reward"]["verdict"] == "PASS"
    assert rep["campaign"]["verdict"] == "red" and rc == 1


def test_mutant_b_a_dedupe_keyed_on_the_id_alone_fails_only_the_different_params_step(seat_home, tmp_path):
    """Mutant (b): the dedupe ignores the params (a same id with other params is answered with the first reply).
    S4's race is still clean (the same params replay correctly) and S3 is still PASS; only S4's different-params step
    goes red, and it says so by the code it expected. Red under an S4 that fails the whole cell on any difference, or
    one that never runs step 2."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_mb")
    tree = _mutant_tree(tmp_path, "tree-b", M_B)
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tree=tree, tag="mb", extra=[
        "--stress-scenarios", "S2,S3,S4", "--stress-ops", "use_reward"])
    by = {c["id"]: c for c in rep["cells"]}
    s4 = by["S4/use_reward"]
    assert s4["verdict"] == "red" and any("use_reward_request_id_reused" in r for r in s4["reasons"]), s4["reasons"]
    assert s4["s4"]["race"]["applied_once"] == 2 and s4["o1"]["ok"], "the race itself is still clean"
    assert s4["s4"]["params_step"]["class"] == "replayed"
    assert by["S3/use_reward"]["verdict"] == "PASS"
    assert rc == 1


def test_mutant_c_a_second_owner_that_ignores_the_maintenance_lock_turns_s5_red(seat_home, tmp_path):
    """Mutant (c): the owner never takes (or honours) the store-maintenance lock. The second owner started while an
    offline repair holds the lock does not exit 6: it serves. S5 is red, by the exit-code check; the digest check is
    reported independently. Red under an S5 that only restarts."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_mc")
    tree = _mutant_tree(tmp_path, "tree-c", M_C)
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tree=tree, tag="mc", extra=[
        "--stress-scenarios", "S2,S5", "--stress-ops", "use_reward"])
    by = {c["id"]: c for c in rep["cells"]}
    s5 = by["S5/use_reward"]
    assert s5["verdict"] == "red", s5["reasons"]
    assert any("second owner" in r and "exit" in r for r in s5["reasons"]), s5["reasons"]
    assert s5["s5"]["variants"]["offline_repair_holds_the_lock"]["exit"] != 6
    assert rc == 1


def _mutant_tree_files(tmp_path, name, edits_by_file):
    """Like `_mutant_tree`, for edits in more than one file of the tree: {file name: [(old, new), ...]}."""
    tree = tmp_path / name
    shutil.copytree(SRC_TREE, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for fname, edits in edits_by_file.items():
        f = tree / fname
        text = f.read_text()
        for old, new in edits:
            assert text.count(old) == 1, (fname, old)
            assert old != new
            text = text.replace(old, new)
        f.write_text(text)
        for _old, new in edits:
            assert new in f.read_text()
    return tree


# mutant (c) of the fold's F4 is slice 2's M_C above. Mutant (d) is the new plausible-wrong owner: the holder file is
# written BEFORE the flock is tried, so a loser overwrites the winner's holder line with its own pid.
M_D = [("    fd = _open_db_setup_lock_dir(lock_path, policy.unusable, policy.acl_check)\n    deadline = time.monotonic() + policy.wait_s\n",
        "    fd = _open_db_setup_lock_dir(lock_path, policy.unusable, policy.acl_check)\n"
        "    try:  # mutant d: the holder line is written before the flock is tried\n"
        "        _regular_io.write_pidfile(os.path.join(lock_path, SETUP_LOCK_HOLDER_NAME), policy.holder_payload)\n"
        "    except Exception:\n        pass\n"
        "    deadline = time.monotonic() + policy.wait_s\n")]
# mutant (g): a replay is answered without the `duplicate` flag (the stored reply, unmarked): the effect still happens
# once, so no O1 can see it; only the reply CLASS and the pair classification can.
M_G = [('            reply["result"]["duplicate"] = True\n',
        '            reply["result"]["duplicate"] = False  # mutant g\n')]


def test_mutant_c_is_red_in_the_new_attempts_too(seat_home, tmp_path):
    """F4. With the maintenance lock ignored the new attempts go red BY THEMSELVES, not only the sibling repair cell:
    the second start released while the old owner is still up takes the store as well (two owners up: red, by what is
    alive when the attempt ends, never by its exit code), and the restarted owner is past its lock step with a holder
    file that never names it (it started without the lock): red rather than a blind spot. Red under an S5 whose
    attempts are judged on the exit code alone."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_mc2")
    tree = _mutant_tree(tmp_path, "tree-c2", M_C)
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tree=tree, tag="mc2", extra=[
        "--stress-scenarios", "S5", "--stress-ops", "use_reward"])
    (c,) = [c for c in rep["cells"] if c["id"] == "S5/use_reward"]
    attempt_reds = [r for r in c["reasons"] if "attempt" in r]
    assert c["verdict"] == "red", c["reasons"]
    assert any("after_sigterm" in r and "two processes serve" in r for r in attempt_reds), c["reasons"]
    assert any("after_lock_taken" in r and "without" in r and "lock" in r for r in attempt_reds), c["reasons"]


def test_mutant_d_a_holder_written_before_the_flock_is_recorded_by_s5(seat_home, tmp_path):
    """F4. A plausible-wrong owner writes its holder line BEFORE it tries the flock, so a loser overwrites the
    winner's line with its own pid. S5's attempts do not turn red on this (the loser still exits 1 and opens nothing),
    and they must not stay silent either: the loser's refusal names its OWN pid, which S5 records as a finding, and the
    later refusal against the settled owner names a dead pid. Red under an S5 that records no findings."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_md")
    tree = _mutant_tree_files(tmp_path, "tree-d", {"engram_core.py": M_D})
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tree=tree, tag="md", extra=[
        "--stress-scenarios", "S5", "--stress-ops", "use_reward"])
    (c,) = [c for c in rep["cells"] if c["id"] == "S5/use_reward"]
    findings = c["s5"]["findings"]
    assert any("own pid" in f for f in findings), (findings, c["s5"]["attempts"])
    assert c["verdict"] in ("PASS", "red"), c["reasons"]


# --------------------------------------------------------------------------------------------------
# fold 1: the runner wiring (R1, R2, R3 and the five survivors). Each case forces ONE input of a runner's verdict
# wiring through the real runner against a real owner: the verdict wiring is what is under test, so the helper's
# output is the only thing replaced and everything after it is the shipped code.
# --------------------------------------------------------------------------------------------------

def _run_cells(script, seat_home, tmp_path, tag, scenarios, tree=SRC_TREE):
    return _real_run(script, seat_home, tmp_path, tree=tree, tag=tag,
                     extra=["--stress-scenarios", scenarios, "--stress-ops", "use_reward"])


def _set(script, name, value):
    """Set a tool constant a test changes, refusing a name the tool does not have (a typo, or a hook that is not there,
    must fail the test, not run it against the default)."""
    assert hasattr(script, name), f"the tool has no {name}"
    setattr(script, name, value)


def _one(rep, cid):
    (c,) = [c for c in rep["cells"] if c["id"] == cid]
    return c


def _reasons(c):
    return "\n".join(c["reasons"])


def test_s4_markers_present_but_the_two_requests_never_overlapped_is_blind(seat_home, tmp_path):
    """R1 (second case). The owner's window marker is there, but the two racers never met at the owner (the later one
    was sent after the earlier one's reply): S4 is BLIND with the marker NOT seen, never PASS. The overlap is forced
    to zero by replacing `s4_race_report`'s answer. Red under a `window_ok` that is only `bool(marker_rows)` and under
    one that is always True."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w2")
    real = script.s4_race_report
    script.s4_race_report = lambda rows: dict(real(rows), overlapped=0)
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w2", "S4")
    c = _one(rep, "S4/use_reward")
    assert c["marker"]["row"] is not None, "the marker file did show the injected function ran"
    assert c["verdict"] == "BLIND" and c["marker"]["seen"] is False, (c["verdict"], c["reasons"])
    assert "never met at the owner" in _reasons(c)
    assert rc == script.EXIT_STRESS_BLIND


def test_s5_is_blind_when_the_clients_never_establish_traffic_and_names_each_missing_precondition(seat_home, tmp_path):
    """R2. S5's BLIND path: with ONE planned call per client no client ever acks twice before the SIGTERM, none sees a
    failed call in either outage, so the observed preconditions are not met: the cell is BLIND (exit 7), the marker is
    not seen, and each missing precondition is named. Red under `marker_seen=True` in S5's verdict call, and under a
    runner that drops any one of the three precondition notes."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w3")
    _set(script, "STRESS_S5_CALLS", 1)
    _set(script, "STRESS_S5_PHASE_WAIT_S", 2.0)
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w3", "S5")
    c = _one(rep, "S5/use_reward")
    assert c["verdict"] == "BLIND" and c["marker"]["seen"] is False, (c["verdict"], c["reasons"])
    what = c["marker"]["what"]
    assert "traffic was never established" in what
    assert "after the SIGTERM no client saw a failed call" in what
    assert "after the SIGKILL no client saw a failed call" in what
    assert rc == script.EXIT_STRESS_BLIND


def test_s5_is_red_when_the_clients_do_not_reconnect_after_a_restart(seat_home, tmp_path):
    """R3 (S5 reconnect). From the moment the harness starts the restarted owner on, no ack counts as an ack in the
    reconnect checks (`_acked_class` reads False), so no client is ever seen to ack after either restart; the calls and
    their outcome lines are untouched, so the liveness floor and the oracles read what happened. The preconditions were
    all observed (so not BLIND) and the cell is red naming BOTH restarts. Red under a runner with the reconnect red
    switched off."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w4")
    real_launch, real_acked, since = script._launch_injected_owner, script._acked_class, []

    def launch(*a, **k):
        if len(since) == 1:                  # the second launch is the restart after the SIGTERM
            since.append(time.monotonic())    # compared with the rows' t_send (monotonic, G6)
        elif not since:
            since.append(None)
        return real_launch(*a, **k)

    script._launch_injected_owner = launch
    script._acked_class = lambda row: real_acked(row) and not (len(since) == 2 and row.get("t_send", 0) > since[1])
    _set(script, "STRESS_S5_PHASE_WAIT_S", 3.0)    # the loop clients must still be calling when the harness gives up
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w4", "S5")
    c = _one(rep, "S5/use_reward")
    assert c["marker"]["seen"] is True, c["marker"]
    assert c["verdict"] == "red", (c["verdict"], c["reasons"])
    text = _reasons(c)
    assert "the clients did not reconnect after the SIGTERM restart" in text
    assert "the clients did not reconnect after the SIGKILL restart" in text
    assert c["s5"]["reconnected"] == {"after_sigterm": False, "after_sigkill": False}


def test_s5_every_verdict_red_of_the_runner_fires_when_its_input_is_forced(seat_home, tmp_path):
    """R3 / the class. One S5 run in which each red's INPUT is forced and everything after it is the shipped code:
    the old owner's cleanup outlasts the wait for its exit (a 6 s cleanup delay against a 2 s wait), a hang and a lost
    call are added to the call report, every client reads as not ending after STOP, and O1, O5 and O4 each report a
    problem at all three readings. Every one is a named red; the cell is red, not BLIND. Red under a runner with any
    one of those reds switched off."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w5")
    _set(script, "STRESS_S5_CLEANUP_DELAY_S", 6.0)
    _set(script, "STRESS_S5_TERM_WAIT_S", 2.0)
    real_report, real_oracle, real_wait = script.call_report, script.oracle_use_reward, script._wait_all

    def report(rows, **kw):
        out = real_report(rows, **kw)
        out["hangs"] = [{"call_id": "forced-hang", "duration_s": 9.9}] + out["hangs"]
        out["lost"] = ["forced-lost"] + out["lost"]
        return out

    def oracle(before, after, calls):
        out = real_oracle(before, after, calls)
        return dict(out, o1=list(out["o1"]) + ["forced o1"], o5=list(out["o5"]) + ["forced o5"])

    def wait_all(clients, tag, timeout):
        if tag == "DONE" and abs(timeout - (script.STRESS_CLIENT_DEADLINE_S + script.STRESS_HANG_SLACK_S + 10)) < 1e-9:
            return False
        return real_wait(clients, tag, timeout)

    script.call_report, script.oracle_use_reward, script._wait_all = report, oracle, wait_all
    script._o4_red = lambda label, rd: f"O4 {label}: forced"
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w5", "S5")
    c = _one(rep, "S5/use_reward")
    assert c["verdict"] == "red", (c["verdict"], c["reasons"])
    text = _reasons(c)
    assert "S5 the SIGTERMed owner did not exit within" in text
    assert "S5 hang: call forced-hang took 9.9s" in text
    assert "S5 lost" in text and "forced-lost" in text
    assert "S5 hang: client c0 did not end within the deadline plus slack after STOP" in text
    for label in ("after_sigterm", "after_sigkill", "after_restart"):
        for kind in ("O1", "O5", "O4"):
            assert f"{kind} {label}: forced" in text, (kind, label)


def test_s6_under_is_red_when_a_first_attempt_call_is_not_ok(seat_home, tmp_path):
    """R3 (S6-under). An under level of 1.2 s is under the 2.0 s client deadline but over the owner's 1.0 s lock wait,
    so the writers queued behind the delayed one are refused `busy`: the delay applied, so the cell is not BLIND, and
    the under level's 'no errors' rule makes it red naming the classes. Red under a runner with the under-errors red
    switched off."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w6")
    script.STRESS_S6_LEVELS["under"] = 1.2
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w6", "S6")
    c = _one(rep, "S6-under/use_reward")
    assert c["marker"]["seen"] is True and c["s6"]["delay_applied"] is True
    assert c["verdict"] == "red", (c["verdict"], c["reasons"])
    assert "S6-under: first-attempt call(s) were not ok" in _reasons(c)


def test_s6_over_that_never_exceeds_the_client_deadline_is_blind_for_that_reason(seat_home, tmp_path):
    """R3 / survivor 5. An over level of 1.5 s is under the 2.0 s client deadline: the delay ran (marker) and the
    slowest call is above the baseline by the margin, so the latency check alone PASSES the delay as applied; only the
    'a first attempt timed out' rule says the over level never went over the deadline. The cell is BLIND for that
    reason. The rule is not dead: without it the verdict is still BLIND (zero O6 comparisons) but names the wrong
    cause, and the window the cell claims to have seen is read as seen. Red under a runner without the rule."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w7")
    script.STRESS_S6_LEVELS["over"] = 1.5
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w7", "S6")
    c = _one(rep, "S6-over/use_reward")
    assert c["verdict"] == "BLIND" and c["marker"]["seen"] is False, (c["verdict"], c["reasons"])
    assert "no first-attempt call timed out" in _reasons(c)
    assert c["s6"]["delay_applied"] is False and "never exceeded the client deadline" in c["s6"]["why_not_applied"]


def _lie_once_about_the_owner(script):
    """The first `poll()` of the injected owner after it started reads as dead (the harness reads it for `owner_alive`
    right before it stops the owner); every later call is the real one, so the owner is still stopped normally."""
    real = script._start_injected_owner

    def wrapped(*a, **k):
        proc = real(*a, **k)
        real_poll, armed = proc.poll, [True]

        def poll():
            if armed[0]:
                armed[0] = False
                return -9
            return real_poll()

        proc.poll = poll
        return proc

    script._start_injected_owner = wrapped


def test_s3_s4_s6_every_verdict_red_of_the_runners_fires_when_its_input_is_forced(seat_home, tmp_path):
    """R3 / the class. One S3, S4, S6 run, each red's input forced: the owner reads as dead at the end of every cell,
    the S3 victim is killed only after it was answered, every O6 comparison reads as a mismatch, S4 reports a request id
    nobody applied, and O1, O5 and O4 each report a problem. Each is a named red in each runner that has it; no cell is
    BLIND. Red under a runner with any one of those reds switched off."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w8")
    _lie_once_about_the_owner(script)
    real_wm, real_oracle, real_race = script._wait_marker, script.oracle_use_reward, script.s4_race_report

    def wait_marker(marker, target, kill_n, marker_wait, early_stop):
        end = time.monotonic() + 30
        while not early_stop() and time.monotonic() < end:
            time.sleep(0.02)
        return real_wm(marker, target, kill_n, marker_wait, lambda: False)

    def oracle(before, after, calls):
        out = real_oracle(before, after, calls)
        return dict(out, o1=list(out["o1"]) + ["forced o1"], o5=list(out["o5"]) + ["forced o5"])

    script._wait_marker, script.oracle_use_reward = wait_marker, oracle
    script.s4_race_report = lambda rows: dict(real_race(rows), neither_applied=["forced-rid"])
    script.o6_compare = lambda *a, **k: {"equal": False, "kind": "bytes", "detail": "forced"}
    script._o4_red = lambda label, rd: f"O4 {label}: forced"
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w8", "S3,S4,S6")
    cells = {c["id"]: c for c in rep["cells"]}
    assert set(cells) == {"S3/use_reward", "S4/use_reward", "S6-under/use_reward", "S6-over/use_reward"}
    for cid, c in cells.items():
        assert c["verdict"] == "red", (cid, c["verdict"], c["reasons"])
        text = _reasons(c)
        assert "the owner died during the cell" in text, cid
        for kind in ("O1", "O5"):
            assert f"{kind} after_restart: forced" in text, (cid, kind)
        assert "O4 final: forced" in text, cid
    assert "S3 the victim had already been answered when it was killed" in _reasons(cells["S3/use_reward"])
    for cid in ("S3/use_reward", "S4/use_reward", "S6-over/use_reward"):
        assert "replayed ack(s) differ from the original" in _reasons(cells[cid]), cid
    assert "S4: no process was acked `ok` for request id(s) forced-rid" in _reasons(cells["S4/use_reward"])


def test_mutant_g_a_replay_without_the_duplicate_flag_is_red_in_s3_s4_and_s6_over_by_class_alone(seat_home, tmp_path):
    """R3 / the class. Mutant (g): the owner answers a replay with the stored reply but without `duplicate: True`. The
    effect still happens once, so O1 cannot see it. S3 and S6-over are red because the retry was answered `ok`, not
    `replayed`; S4 is red because BOTH racers were acked `ok`. These are the class reds that mutant (a) never reaches
    (its second effect turns O1 red first, and S6's own retry check is skipped on a doubled touch count). Red under a
    runner with any of those three reds switched off."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_mg")
    tree = _mutant_tree(tmp_path, "tree-g", M_G)
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "mg", "S3,S4,S6", tree=tree)
    by = {c["id"]: c for c in rep["cells"]}
    assert by["S3/use_reward"]["verdict"] == "red" and "expected replayed" in _reasons(by["S3/use_reward"])
    assert by["S6-over/use_reward"]["verdict"] == "red" and "expected replayed" in _reasons(by["S6-over/use_reward"])
    assert by["S4/use_reward"]["verdict"] == "red" and "BOTH processes" in _reasons(by["S4/use_reward"])
    for cid in ("S3/use_reward", "S4/use_reward", "S6-over/use_reward"):
        assert not any(r.startswith("O1 after_restart") for r in by[cid]["reasons"]), cid


def test_a_second_start_that_wins_the_lock_at_the_first_point_is_blind_and_the_run_goes_on(seat_home, tmp_path):
    """F1 / F2. The second start is held back until the old owner is gone, so at the first point it WINS the lock
    (finding c) and the old owner's cleanup window was missed: the point is not reached, S5 is BLIND naming it (never
    PASS), the winner is recorded as the process that serves, and the other two points are still attempted and
    reached (the runner stopped the winner and restarted, it did not abort). Red under an S5 that reads a win as a
    pass of the point, or that aborts the cell."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w10")
    real_go, real_start, first = script.SecondOwner.go, script._start_injected_owner, []

    def start(*a, **k):
        proc = real_start(*a, **k)
        first.append(proc)           # the first owner of the cell: the one the SIGTERM goes to
        return proc

    def go(self):
        if self.point == "after_sigterm":      # hold the second start back until the old owner process is gone
            end = time.monotonic() + 60
            while first[0].poll() is None and time.monotonic() < end:
                time.sleep(0.02)
        real_go(self)

    script._start_injected_owner, script.SecondOwner.go = start, go
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w10", "S5")
    c = _one(rep, "S5/use_reward")
    atts = {a["point"]: a for a in c["s5"]["attempts"]}
    assert atts["after_sigterm"]["outcome"] == "won" and atts["after_sigterm"]["reached"] is False
    assert atts["after_sigterm"]["serves"] == ["second:after_sigterm"]
    assert atts["after_exit"]["reached"] is True and atts["after_lock_taken"]["reached"] is True
    assert c["verdict"] == "BLIND" and c["marker"]["seen"] is False and "after_sigterm" in _reasons(c)
    assert c["s5"]["cases_observed"]["c"] >= 1
    assert rc == script.EXIT_STRESS_BLIND


def test_s5_the_two_sibling_second_owner_cells_and_the_refused_restart_are_each_judged_by_the_runner(seat_home,
                                                                                                     tmp_path):
    """F3 / the class. The runner's three uses of a cold second start (the offline-repair sibling, the harness restart
    that must be refused after a second start won the lock, the settled-live-owner sibling) are each judged: here each
    returns a wrong exit code after the real process ran (3, 7 and 0), and the store files read as changed between the
    'before' and 'after' reads of the sibling cells. Each is its own named red, labelled with its own scenario; the
    digest red names the label. Red under a runner that drops any one of the three judgements, or that passes the same
    digests as both the 'before' and the 'after'."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_w11")
    real_second, forced, ticks = script._run_second_owner, iter([3, 7, 0]), iter(range(10 ** 6))

    def second(*a, **k):
        real_second(*a, **k)
        return next(forced)

    script._run_second_owner = second
    script.file_digests = lambda db: {"knowledge.db": str(next(ticks))}
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "w11", "S5")
    c = _one(rep, "S5/use_reward")
    text = _reasons(c)
    assert c["verdict"] == "red", (c["verdict"], c["reasons"])
    assert "second owner (offline repair holds the lock) exit 3, expected exit 6" in text
    assert "the harness's restart, after the second start won the lock, exit 7, expected exit 1 or 6" in text
    assert "second owner (settled live owner) exit 0, expected exit 1" in text
    assert "second owner (offline repair holds the lock) changed the store's file digest(s)" in text
    assert "second owner (settled live owner) changed the store's file digest(s)" in text
    assert c["s5"]["variants"]["offline_repair_holds_the_lock"]["digests_unchanged"] is False
    assert c["s5"]["variants"]["second_owner_live"]["digests_unchanged"] is False


def test_the_report_of_a_real_run_has_the_renamed_key_and_the_commit_slow_gap(full_run):
    """R4 / R5. The real run's report carries `not_covered` (the stale `not_in_slice_1` is gone), the S6 cell names the
    `commit_slow` gap and the printed report says so. Red under a report with the old key, or one silent about it."""
    rep = full_run["rep"]
    assert "not_covered" in rep and "not_in_slice_1" not in rep
    assert any("commit_slow" in item for item in rep["not_covered"])
    assert "commit_slow" in _cell(full_run, "S6-over/use_reward")["s6"]["not_covered"]
    assert "commit_slow" in full_run["script"].format_stress_report(rep)


# --------------------------------------------------------------------------------------------------
# #5511: the first round of S6 is judged on its own markers, and a BLIND or NOT A PASS cell says why
# --------------------------------------------------------------------------------------------------

# The `detail` of the owner's two determinate `busy` refusals, taken by reading src/engram/engramd_owner.py:
# `_use_reward_busy` appends "; nothing was committed" to the text its caller passes. The owner-lock text is what the
# write path passes when `_owner_lock` was not free; the SQLite text is what `_write_sqlite_error` passes for a
# locked store.
OWNER_LOCK_DETAIL = "the owner's write lock was not free within the lock-wait budget; nothing was committed"
SQLITE_LOCK_DETAIL = "the store stayed locked by another writer for the whole lock-wait budget; nothing was committed"


def _hold_store_lock(script, only_cell):
    """An outside writer for ONE cell: it takes the store's SQLite write lock (BEGIN IMMEDIATE) once the cell's own
    clients are READY (after S6's baseline, whose client is number 99, and before GO) and keeps it until the first
    RETRY is sent, that is until the first round has ended and the harness has read it. -> what it did."""
    state = {"cell": None, "db": None, "conn": None, "held": 0, "released_on_retry": 0}
    real_fresh, real_wait, real_send = script.fresh_run, script._wait_all, script._StressClient.send
    real_prelude, real_cell = script._cell_prelude, script.run_cell

    def release():
        conn, state["conn"] = state["conn"], None
        if conn is not None:
            conn.execute("ROLLBACK")
            conn.close()

    def fresh_run(sc, *a, **k):
        state["db"] = sc.home / "knowledge.db"
        return real_fresh(sc, *a, **k)

    def prelude(sc, scenario, method, *a, **k):          # S3..S6 name their cell here
        state["cell"] = f"{scenario}/{method}"
        return real_prelude(sc, scenario, method, *a, **k)

    def run_cell(sc, tree, python, eb, rf, rf_path, scenario, method, plan, **kw):     # S1 and S2 name theirs here
        state["cell"] = f"{kw.get('label') or scenario}/{method}"
        try:
            return real_cell(sc, tree, python, eb, rf, rf_path, scenario, method, plan, **kw)
        finally:
            release()

    def wait_all(clients, tag, timeout):
        ok = real_wait(clients, tag, timeout)
        if ok and tag == "READY" and state["cell"] == only_cell and all(cl.idx != 99 for cl in clients):
            conn = sqlite3.connect(str(state["db"]), isolation_level=None, timeout=10)
            conn.execute("BEGIN IMMEDIATE")
            state["conn"] = conn
            state["held"] += 1
        return ok

    def send(client, text):
        if text == "RETRY" and state["conn"] is not None:
            release()
            state["released_on_retry"] += 1
        real_send(client, text)

    script.fresh_run, script._wait_all, script._cell_prelude, script.run_cell = fresh_run, wait_all, prelude, run_cell
    script._StressClient.send = send
    return state


def test_s6_over_with_the_first_round_refused_by_an_outside_writer_names_the_first_round(seat_home, tmp_path,
                                                                                         capsys):
    """#5511 A. Every first-round call of S6-over is refused because another writer holds the store's write lock; the
    retries then advance the cursor and write the window marker. The cell is BLIND (as before), and it says that the
    injected function had not run by the end of the first round and why each call was not acked. On
    advance_moment_cursor: its injected function runs only on an applied advance. Red under markers read after the
    retries and under a reason that leaves the refusals out."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_5511a")
    lock = _hold_store_lock(script, "S6-over/advance_moment_cursor")
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tag="a5511", extra=[
        "--stress-scenarios", "S6", "--stress-ops", "advance_moment_cursor"])
    assert lock["held"] == 1 and lock["released_on_retry"] == 1, lock
    c = _one(rep, "S6-over/advance_moment_cursor")
    text = _reasons(c)
    assert c["verdict"] == "BLIND" and rc == script.EXIT_STRESS_BLIND, (c["verdict"], c["reasons"])
    assert "the injected function had not run by the end of the first round" in text, text
    for needle in ("attempt 1:", "rejected", "busy", SQLITE_LOCK_DETAIL):
        assert needle in text, (needle, text)
    s6 = c["s6"]
    assert s6["first_round_markers"] == 0 and s6["all_markers"] >= 1 and c["marker"]["seen"] is False, s6
    refused = s6["first_attempt_not_acked"]
    assert len(refused) == 4 and {r["class"] for r in refused} == {"rejected"}, refused
    assert all(r["reason"] == "busy" and r["detail"] and r["duration_s"] > 0 and r["call_id"] for r in refused)
    assert any(SQLITE_LOCK_DETAIL in r["detail"] for r in refused), refused
    assert SQLITE_LOCK_DETAIL in capsys.readouterr().out, "the printed summary carries the refusal"
    pub = s6["owner_publish"]
    assert set(pub) >= {"own_db_left_by_earlier_owner", "own_db_at_go", "own_db_at_phase1_done",
                        "own_db_written_by_this_owner_at_go", "own_db_mtime_minus_go_s", "warnings"}, pub
    # the under level measures the baseline on the same home, so ITS injected owner finds the baseline owner's file
    under = _one(rep, "S6-under/advance_moment_cursor")["s6"]["owner_publish"]
    assert under["own_db_left_by_earlier_owner"] is True and pub["own_db_left_by_earlier_owner"] is False


def test_a_marker_that_only_a_retry_wrote_does_not_show_the_delay_applied(script):
    """#5511 B. No marker at the end of the first round and one later: not applied, and the reason says the marker
    came after the first round. No marker at all keeps the old reason. Red under a check that reads the later
    markers."""
    kw = dict(latencies=[0.01, 2.0], baseline_s=0.01, delay_s=2.5, margin_frac=0.5, deadline_s=2.0)
    ok, why = script.delay_applied(markers=[], all_markers=[{"n": 1}, {"n": 2}], **kw)
    assert not ok and "had not run by the end of the first round" in why and "2 marker(s)" in why, why
    ok, why = script.delay_applied(markers=[], all_markers=[], **kw)
    assert not ok and "never ran in the owner" in why, why
    assert script.delay_applied(markers=[{"n": 1}], all_markers=[{"n": 1}], **kw) == (True, "")


@pytest.mark.parametrize("verdict", ["BLIND", "NOT A PASS"])
def test_the_reason_and_the_summary_carry_both_busy_refusals(script, verdict):
    """#5511 D. The two locks behind `busy` are told apart by the refusal's detail only, so both texts must reach the
    reason and the printed summary; so must a call that left no ack line. Red under a reason that keeps the class and
    drops the detail, and under a list that leaves out a call once a later retry is acked."""
    ec = _load(SRC_TREE / "engramd_client.py", "engramd_client_5511")
    rows = []
    for i, (attempt, detail) in enumerate([(1, OWNER_LOCK_DETAIL), (2, SQLITE_LOCK_DETAIL)]):
        cls, fields = script.classify_reply("use_reward", ec.Rejected("busy", detail, "retry"))
        assert cls == "rejected" and fields["detail"] == detail
        rows.append({"call_id": f"c{i}", "attempt": attempt, "class": cls, "fields": fields, "t_send": 1.0,
                     "t_reply": 2.0})
    rows.append({"call_id": "c2", "attempt": 1, "class": "ok", "fields": {}, "t_send": 1.0, "t_reply": 2.0})
    # c0's retry was acked: its refused first attempt is still listed
    rows.append({"call_id": "c0", "attempt": 2, "class": "ok", "fields": {}, "t_send": 3.0, "t_reply": 4.0})
    items = script.not_acked_attempts(rows, ["c0", "c1", "c2", "c3"])
    assert [(x["call_id"], x["class"]) for x in items] == [("c0", "rejected"), ("c1", "rejected"), ("c3", "lost")]
    why = script.explain_not_acked(verdict, "the base reason", items)
    assert why.startswith("the base reason")
    needles = (f"attempt 1: 1 x rejected (busy: {OWNER_LOCK_DETAIL})",
               f"attempt 2: 1 x rejected (busy: {SQLITE_LOCK_DETAIL})", "1 x lost")
    for needle in needles:
        assert needle in why, (needle, why)
    cell = {"id": "S6-over/use_reward", "verdict": verdict, "control": False, "reasons": [why], "lost": 1,
            "liveness": {"acked_fraction": 0.25, "floor": 0.75}, "o6": {"equal": 0, "comparisons": 0},
            "recovery_findings": []}
    rep = {"seat": "s", "builds": {"harness": "1", "client": "1", "owner": "1"}, "deployed_tag": "t", "tree": "x",
           "run_file": {"store_source": "src", "n": 4, "seed": 1, "mix": {}, "floors": {}}, "run_file_path": "r",
           "cells": [cell], "campaign": {"verdict": verdict, "control_fired": False, "exit": 7}}
    printed = script.format_stress_report(rep)
    for needle in needles:
        assert needle in printed, (needle, printed)


@pytest.mark.parametrize("verdict", ["PASS", "red"])
def test_a_pass_or_red_reason_is_left_as_it_was(script, verdict):
    """#5511. Only BLIND and NOT A PASS gain the refusals. Red under a helper that appends them to every cell."""
    items = [{"call_id": "c0", "attempt": 1, "class": "timeout", "reason": "timeout", "detail": None,
              "duration_s": 2.0}]
    assert script.explain_not_acked(verdict, "w", items) == "w"
    assert script.explain_not_acked("BLIND", "w", []) == "w"


def test_s2_m1_with_every_call_refused_busy_is_blind_and_names_busy(seat_home, tmp_path, capsys):
    """#5511 E. An outside writer holds the store's write lock for the whole S2-m1 control, so no call of it is ever
    acked. The cell is BLIND (as before) and names the refusal in its reason and in the printed summary. Red under a
    slice-1 cell that says only that the window never opened."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_5511e")
    lock = _hold_store_lock(script, "S2-m1/use_reward")
    rc, rep, _, _ = _run_cells(script, seat_home, tmp_path, "e5511", "S2")
    assert lock["held"] == 1, lock
    c = _one(rep, "S2-m1/use_reward")
    text = _reasons(c)
    assert c["verdict"] == "BLIND" and rc == script.EXIT_STRESS_BLIND, (c["verdict"], c["reasons"])
    assert c["liveness"]["acked_fraction"] == 0.0, c["liveness"]
    for needle in ("attempt 1:", "rejected (busy: ", "nothing was committed"):
        assert needle in text, (needle, text)
    assert "rejected (busy: " in capsys.readouterr().out


def test_the_publish_record_tells_a_file_left_by_the_baseline_from_one_this_owner_wrote(script):
    """#5511. own.db present is not enough: the baseline owner of the same cell leaves one. Red under a record that
    reads presence as "this owner's publish is over"."""
    old, new = (7, 1_000_000_000), (8, 3_000_000_000)
    left = script.publish_record(old, old, new, 2_000_000_000, ["snapshot publish: outcome busy"])
    assert left["own_db_at_go"] and not left["own_db_written_by_this_owner_at_go"]
    assert left["own_db_written_by_this_owner_at_phase1_done"] and left["own_db_mtime_minus_go_s"] == 1.0
    assert left["warnings"] == ["snapshot publish: outcome busy"]
    fresh = script.publish_record(None, new, new, 4_000_000_000, [])
    assert fresh["own_db_written_by_this_owner_at_go"] and not fresh["own_db_left_by_earlier_owner"]
    replaced = script.publish_record(old, new, new, 4_000_000_000, [])      # the under level: a file was there before
    assert replaced["own_db_left_by_earlier_owner"] and replaced["own_db_written_by_this_owner_at_go"]
    none = script.publish_record(None, None, None, 1, [])
    assert not none["own_db_at_go"] and none["own_db_mtime_minus_go_s"] is None
