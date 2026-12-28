"""Contract cells for the stress campaign's re-baseline on the durable write ledger (#5298, part of #2652).

The design ruling these pin:
  1. m1 is a mutant tree applied on purpose, not today's code: use_reward's ledger lookup AND record are off, and
     O1 must be red on S2. It runs as its own control cell, `S2-m1/use_reward`.
  2. S2 kills after the verdict is written and before the ack (a lost ack): the replay is verified and O6 compares.
  3. The window after COMMIT and before the verdict is stored is its own cell, `S2-unverdicted/use_reward`: exactly one
     application, and the retry is answered committed-but-unverified.

The integration cells drive a REAL owner on a scratch store; nothing here touches a live ENGRAM home.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC_TREE = REPO / "src" / "engram"
TOOL_PATH = REPO / "tools" / "engramd_batch_a_acceptance.py"
A6_PATH = REPO / "tools" / "engramd_a6_latency.py"

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the owner is Linux-only here")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def script():
    return _load(TOOL_PATH, "engramd_batch_a_acceptance_rebaseline")


def test_the_s2_windows_sit_after_the_verdict_and_in_the_pre_verdict_gap(script):
    assert script.STRESS_WINDOWS[("S2", "use_reward")] == ("engramd_owner:EngramdOwner._ledger_settle", 1)
    assert script.STRESS_WINDOWS[("S2-unverdicted", "use_reward")] == (
        "engramd_owner:EngramdOwner._use_reward_read_rows", 2)
    assert ("S2-unverdicted", "advance_moment_cursor") not in script.STRESS_WINDOWS


def test_the_s2_group_holds_the_unverdicted_cell_with_a_floor_and_the_cursor_is_not_applicable(script):
    assert script.expand_scenarios(["S2"]) == ["S2", "S2-unverdicted"]
    assert script.STRESS_FLOORS["S2-unverdicted"] == 0.75 and script.STRESS_FLOOR_BASIS["S2-unverdicted"] == "acked"
    assert script.not_applicable_cells(["S2-unverdicted"], ["use_reward", "advance_moment_cursor"]) == [
        {"id": "S2-unverdicted/advance_moment_cursor", "reason": "not applicable: no verdict is stored"}]


def test_the_control_is_the_m1_cell(script):
    assert script.STRESS_CONTROLS == {("S2-m1", "use_reward")}
    row = {"id": "S2/use_reward", "verdict": "red", "control": True}
    clean = {"id": "S1/use_reward", "verdict": "PASS", "control": False}
    assert script.campaign_verdict([row, clean])[0] == "BLIND", "the lost-ack cell is not the control"
    assert script.campaign_verdict([dict(row, id="S2-m1/use_reward"), clean])[0] == "PASS"


@pytest.mark.parametrize("edit", [0, 1, 2], ids=["lookup", "record", "verdict"])
def test_the_m1_premise_refuses_a_tree_missing_any_text_m1_switches_off(script, tmp_path, edit):
    script.m1_premise_check(SRC_TREE)
    tree = tmp_path / "tree"
    tree.mkdir()
    old = script.M1_EDITS[edit][0]
    text = (SRC_TREE / "engramd_owner.py").read_text()
    assert text.count(old) == 1
    (tree / "engramd_owner.py").write_text(text.replace(old, ""))
    with pytest.raises(script.HarnessError) as exc:
        script.m1_premise_check(tree)
    assert "m1" in str(exc.value)


def test_the_m1_tree_is_a_copy_with_every_edit_applied_and_the_source_untouched(script, tmp_path):
    before = (SRC_TREE / "engramd_owner.py").read_text()
    tree = script.build_m1_tree(SRC_TREE, tmp_path / "m1")
    text = (tree / "engramd_owner.py").read_text()
    for old, new in script.M1_EDITS:
        assert new in text and old not in text
    assert (tree / "engramd_client.py").is_file()
    assert (SRC_TREE / "engramd_owner.py").read_text() == before


# --- integration -------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def seat_home():
    a6 = _load(A6_PATH, "engramd_a6_latency_rebaseline")
    home = a6.make_test_store(nodes=80, people=5)
    yield home
    shutil.rmtree(home, ignore_errors=True)


def _run(script, seat_home, tmp_path, tree=SRC_TREE, extra=()):
    base = Path(tempfile.mkdtemp(prefix="rb-"))
    rep = tmp_path / "report.json"
    rc = script.main(["--stress", "--live-home", str(seat_home), "--tree", str(tree), "--report", str(rep),
                      "--python", sys.executable, "--scratch-base", str(base), "--stress-run-file",
                      str(tmp_path / "run.json"), "--stress-scenarios", "S2", "--stress-ops", "use_reward"]
                     + list(extra))
    shutil.rmtree(base, ignore_errors=True)
    report = json.loads(rep.read_text()) if rep.exists() else None
    return rc, report, {c["id"]: c for c in report["cells"]} if report else {}


@pytest.fixture(scope="module")
def s2_run(seat_home, tmp_path_factory):
    script = _load(TOOL_PATH, "engramd_batch_a_acceptance_rebaseline_full")
    rc, rep, cells = _run(script, seat_home, tmp_path_factory.mktemp("s2"))
    return {"rc": rc, "rep": rep, "cells": cells}


def test_the_s2_run_is_the_three_cells_and_passes(s2_run):
    assert sorted(s2_run["cells"]) == ["S2-m1/use_reward", "S2-unverdicted/use_reward", "S2/use_reward"]
    camp = s2_run["rep"]["campaign"]
    assert camp["verdict"] == "PASS" and camp["control_fired"] is True and s2_run["rc"] == 0, camp


def test_a_lost_ack_is_replayed_verified_and_compared(s2_run):
    c = s2_run["cells"]["S2/use_reward"]
    assert c["verdict"] == "PASS" and c["control"] is False, c["reasons"]
    assert c["marker"]["killed"] is True and c["readings"]["after_kill"]["touches_total"] == 1
    assert c["acks"].get("replayed", 0) >= 1
    assert c["o6"]["comparisons"] >= 1 and c["o6"]["equal"] == c["o6"]["comparisons"]


def test_the_pre_verdict_window_applies_once_and_answers_unverified(s2_run):
    c = s2_run["cells"]["S2-unverdicted/use_reward"]
    assert c["verdict"] == "PASS" and c["control"] is False, c["reasons"]
    assert c["marker"]["killed"] is True and c["readings"]["after_kill"]["touches_total"] == 1
    got = c["unverdicted"]
    assert (got["retry_class"], got["reason"], got["commit"], got["node_touches"]) == (
        "indeterminate", "readback_mismatch", "committed_unverified", 1), got
    assert c["o1"]["ok"] and c["o5"]["ok"]


def test_m1_is_red_by_o1(s2_run):
    c = s2_run["cells"]["S2-m1/use_reward"]
    assert c["control"] is True and c["verdict"] == "red", c["reasons"]
    assert any(r.startswith("O1 ") for r in c["reasons"]), c["reasons"]


def test_a_pending_row_replayed_as_verified_turns_the_unverdicted_cell_red(script, seat_home, tmp_path):
    tree = tmp_path / "tree"
    shutil.copytree(SRC_TREE, tree, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    owner = tree / "engramd_owner.py"
    old = "        if row[2] == lg.PENDING and not pending_create:\n            return"
    new = "        if False:\n            return"
    assert owner.read_text().count(old) == 1
    owner.write_text(owner.read_text().replace(old, new))
    _rc, _rep, cells = _run(script, seat_home, tmp_path, tree=tree)
    assert cells["S2-unverdicted/use_reward"]["verdict"] == "red", cells["S2-unverdicted/use_reward"]["reasons"]
    assert cells["S2/use_reward"]["verdict"] == "PASS", cells["S2/use_reward"]["reasons"]


def test_an_m1_that_switches_nothing_off_is_green_and_the_campaign_blind(script, seat_home, tmp_path):
    old = script.M1_EDITS[0][0]
    script.M1_EDITS = [(old, old + "            # nothing switched off\n")]
    rc, rep, cells = _run(script, seat_home, tmp_path)
    assert cells["S2-m1/use_reward"]["verdict"] == "BLIND", cells["S2-m1/use_reward"]["reasons"]
    assert rep["campaign"]["verdict"] == "BLIND" and rc == script.EXIT_STRESS_BLIND


def test_with_the_retry_suppressed_the_unverdicted_cell_is_blind(script, seat_home, tmp_path):
    _rc, _rep, cells = _run(script, seat_home, tmp_path, extra=["--stress-suppress-retry"])
    assert cells["S2-unverdicted/use_reward"]["verdict"] == "BLIND", cells["S2-unverdicted/use_reward"]["reasons"]
