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
    for cid in ("S1", "S2", "S3", "S4", "S5", "S6-under", "S6-over"):
        assert cid in script.STRESS_FLOORS, cid
    assert script.STRESS_FLOORS["S3"] == 0.75 and script.STRESS_FLOORS["S4"] == 0.75
    assert {k: script.STRESS_FLOOR_BASIS[k] for k in script.STRESS_FLOORS} == {
        "S1": "acked", "S2": "acked", "S3": "acked", "S4": "acked", "S5": "classed", "S6-under": "acked",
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


CONTROL = _row("S2/use_reward", "red", True)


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
    """Mixed: every new cell clean, no S2/use_reward control: BLIND naming the missing control (a campaign of S3..S6
    shows nothing about the oracle's ability to fail). Red under a campaign that passes on the new cells."""
    v, why, code = script.campaign_verdict([_row(c, "PASS") for c in NEW_CELLS])
    assert v == "BLIND" and "S2/use_reward" in why and code == script.EXIT_STRESS_BLIND


def test_the_control_plus_every_new_cell_clean_passes(script):
    """Mixed: the whole slice-1 + slice-2 set, the control red and every other cell PASS: PASS, exit 0. Red under a
    campaign that counts a new cell as 'not a non-control cell'."""
    cells = [CONTROL] + [_row(c, "PASS") for c in NEW_CELLS + SLICE1_CELLS if c != "S2/use_reward"]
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


def test_the_default_campaign_runs_all_thirteen_cells_and_passes(full_run):
    """The shipped campaign is slice 1's four cells plus the nine slice-2 cells; every non-control cell is PASS, the
    m1 control fired, the campaign is PASS (exit 0), the run file (written before the run) names slice 2, every
    cell's floor and basis, and the S4 cursor cell is reported as not applicable, not as a cell. Red under a campaign
    that drops a cell, that has a cell with no floor, or that runs S4 on the cursor."""
    rep = full_run["rep"]
    assert rep is not None
    assert sorted(c["id"] for c in rep["cells"]) == sorted(SLICE1_CELLS + NEW_CELLS)
    bad = [(c["id"], c["verdict"], c["reasons"][:2]) for c in rep["cells"] if c["verdict"] != "PASS" and not c["control"]]
    assert bad == [], bad
    rf = json.loads((full_run["tmp"] / "run-run.json").read_text())
    assert rf["slice"] == 2 and rf["n"] == 4 and set(rf["floors"]) == {"S1", "S2", "S3", "S4", "S5", "S6-under",
                                                                       "S6-over"}
    assert rf["floor_basis"]["S5"] == "classed" and rf["s6_levels"] == full_run["script"].STRESS_S6_LEVELS
    assert rep["not_applicable"] == [{"id": "S4/advance_moment_cursor", "reason": "not applicable: no request id"}]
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


@pytest.mark.parametrize("method", ["use_reward", "advance_moment_cursor"])
def test_s5_the_owner_is_restarted_three_ways_under_traffic_and_every_ack_survives(full_run, method):
    """S5. N loop clients run while the owner is SIGTERMed and restarted, SIGKILLed and restarted, and a second owner
    is started in the outage (a non-owner holder of the maintenance lock: exit 6, digests unchanged) and again
    against the live owner (exit 1: another OWNER holds the store, the code's own mapping for that holder, digests
    unchanged). No call hangs past the client deadline, none is lost, every client reconnected after each restart,
    and O1/O4/O5 are clean on the copy taken straight after each stop and on the final reading. The two kinds of stop
    are told apart by what the copy shows (the -wal left behind). Red under a harness that never restarts, that
    kills on a timer, or that reads only the end state."""
    c = _cell(full_run, f"S5/{method}")
    assert c["verdict"] == "PASS", c["reasons"]
    s5 = c["s5"]
    assert s5["variants"]["sigterm"]["owner_exit"] == 0
    assert s5["variants"]["sigkill"]["owner_exit"] in (-9, 137)
    assert s5["variants"]["second_owner_in_outage"]["exit"] == 6
    assert s5["variants"]["second_owner_in_outage"]["digests_unchanged"] is True
    assert s5["variants"]["second_owner_live"]["exit"] == 1
    assert s5["variants"]["second_owner_live"]["digests_unchanged"] is True
    assert s5["hangs"] == [] and c["lost"] == 0
    assert all(s5["reconnected"][k] for k in ("after_sigterm", "after_sigkill"))
    assert set(c["readings"]) >= {"after_sigterm", "after_sigkill", "after_restart"}
    assert "wal_bytes" in c["readings"]["after_sigterm"] and "wal_bytes" in c["readings"]["after_sigkill"]
    assert c["liveness"]["basis"] == "classed" and c["liveness"]["acked_fraction"] >= c["liveness"]["floor"]
    assert c["o1"]["ok"] and c["o5"]["ok"]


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
    ("S6-under/use_reward", "engramd_owner:emc.advance_moment_cursor"),
    ("S6-over/use_reward", "engramd_owner:emc.advance_moment_cursor"),
])
def test_a_window_aimed_at_a_function_the_workload_never_reaches_is_blind(seat_home, tmp_path, cell, override):
    """C2-a / C2-e. The injected delay is aimed at a function use_reward never calls: no marker, every call is fast
    and acked, and the cell is BLIND (exit 7), never PASS. Red under a harness that reads the clean acks as PASS (the
    S6 delay never applied and nothing said so)."""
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


M_A = [("            prior = self._use_reward_seen.get(request_id)\n", "            prior = None  # mutant a\n")]
M_B = [('            if prior["fp"] != fingerprint:\n                return _df_rejection(\n                    "use_reward_request_id_reused",',
        '            if False:  # mutant b: the dedupe is keyed by the request id alone\n                return _df_rejection(\n                    "use_reward_request_id_reused",')]
M_C = [("        if self._maint_lock_fd is not None:\n            return\n",
        "        if True:  # mutant c\n            return\n")]


def test_mutant_a_without_the_dedupe_s3_and_s4_go_red_by_o1(seat_home, tmp_path):
    """Mutant (a): the use_reward dedupe never finds a prior answer. S3's retry applies a second time and S4's second
    process does too: both cells are red, by O1 (touched twice), and the pre-existing S1 cell is untouched (green:
    the mutant changes nothing before a retry). Red under an S3/S4 that checks the reply class alone."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_ma")
    tree = _mutant_tree(tmp_path, "tree-a", M_A)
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
    """Mutant (c): the owner never takes (or honours) the store-maintenance lock. The second owner started in the
    outage does not exit 6: it serves. S5 is red, by the exit-code check; the digest check is reported
    independently. Red under an S5 that only restarts."""
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_stress2_mc")
    tree = _mutant_tree(tmp_path, "tree-c", M_C)
    rc, rep, _, _ = _real_run(script, seat_home, tmp_path, tree=tree, tag="mc", extra=[
        "--stress-scenarios", "S2,S5", "--stress-ops", "use_reward"])
    by = {c["id"]: c for c in rep["cells"]}
    s5 = by["S5/use_reward"]
    assert s5["verdict"] == "red", s5["reasons"]
    assert any("second owner" in r and "exit" in r for r in s5["reasons"]), s5["reasons"]
    assert s5["s5"]["variants"]["second_owner_in_outage"]["exit"] != 6
    assert rc == 1
