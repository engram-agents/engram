"""#5510 -- the batch-summary payload tells the fairy a node's outcome.

`engram_resolve` flags a node's recall summary for a refresh when its status changes, and `prepare` then
sends the node to a summary fairy. The payload entry used to carry neither the status nor what resolved
the node, so a refuted conjecture got a fresh summary that read as a live claim.

Contract:

  O1  a node whose stored `status` is one of the eight outcomes gets `status` (as stored) and
      `resolved_by` = {"id", "type", "text"} in its payload entry; `text` is the resolver's
      `recall_summary` if it has one, else its claim-equivalent text (`_resolve_claim`).
  O2  any other node (active, open, done, planned, NULL, ...) gets an entry byte-identical to before:
      no new key.
  O3  outcome status but `resolved_by` NULL, or naming a node that does not exist: `status` stays,
      `resolved_by` is absent, `prepare` prints ONE stderr line naming the node ids concerned; never an
      exception, never an invented text.
  O4  the eight outcome words live in ONE constant, pinned against the engine's own lists.
  O5  a retry payload carries the same two keys.
  O6  the resolvers come from a SECOND `_fetch_nodes` call (none when there is nothing to resolve); the
      owner flag is read ONCE per run (#3871) and both calls go through the owner when it applies. The
      second call covers every chunk of the run, and when it fails `prepare` exits 1 and writes nothing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from _fake_owner import FakeOwner

# Reuse the #3862 / #3871 seat helpers (autouse import restore, temp home, flag writer, tool loader).
from test_cohort_owner_read_3862 import (  # noqa: F401
    Opens,
    _restore_imports,
    home,
    load_tool,
    set_flag,
)
from test_cohort_flag_read_once_3871 import FlagSpy, _reads

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engram_core  # noqa: E402
from engram_revision import VALID_CONJECTURE_OUTCOMES, VALID_PREDICTION_OUTCOMES  # noqa: E402

OUTCOMES = (
    "resolved", "partially_resolved", "confirmed", "partially_confirmed",
    "refuted", "partially_refuted", "supported", "inconclusive",
)


def _node(nid, type_="conjecture", claim=None, status=None, resolved_by=None, summary=None,
          predicted_event=None, timeframe=None):
    return dict(id=nid, type=type_, claim=claim, status=status, resolved_by=resolved_by,
                recall_summary=summary, predicted_event=predicted_event, resolution_timeframe=timeframe)


def make_store(home: Path, nodes) -> Path:
    """A real-schema store holding exactly `nodes` (dicts from `_node`)."""
    old = os.environ.get("ENGRAM_HOME")
    os.environ["ENGRAM_HOME"] = str(home)
    try:
        db = home / "knowledge.db"
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        engram_core._run_db_one_time_setup(conn)
        conn.row_factory = None
        for n in nodes:
            conn.execute(
                "INSERT INTO nodes (id, type, claim, status, resolved_by, recall_summary, predicted_event, "
                "resolution_timeframe, created_at) VALUES (?,?,?,?,?,?,?,?, '2026-01-01T00:00:00')",
                (n["id"], n["type"], n["claim"], n["status"], n["resolved_by"], n["recall_summary"],
                 n["predicted_event"], n["resolution_timeframe"]),
            )
        conn.commit()
        conn.close()
    finally:
        if old is None:
            os.environ.pop("ENGRAM_HOME", None)
        else:
            os.environ["ENGRAM_HOME"] = old
    return db


RESOLVER_WITH_SUMMARY = _node("ob_9001", "observation", claim="The long claim of the resolver, in full.",
                              summary="Resolver short summary.")
RESOLVER_CLAIM_ONLY = _node("ob_9002", "observation", claim="Claim-only resolver text.")


def _run_prepare(mod, home, ids, capsys=None):
    out = home / "cohort"
    if capsys:
        capsys.readouterr()
    rc = mod.main(["prepare", "--ids", ",".join(ids), "--out", str(out)])
    err = capsys.readouterr().err if capsys else ""
    return rc, out, err


def _payload(out: Path, chunk=0):
    return json.loads((out / f"chunk-{chunk}" / "payload.json").read_text())


def _by_id(entries):
    return {e["id"]: e for e in entries}


# ---- O4: the constant --------------------------------------------------------------------------

def test_o4_outcome_constant_equals_the_engines_lists(home, monkeypatch):
    mod = load_tool(home, monkeypatch)
    expected = set(VALID_PREDICTION_OUTCOMES) | set(VALID_CONJECTURE_OUTCOMES) | {"resolved", "partially_resolved"}
    assert set(mod._OUTCOME_STATUSES) == expected
    assert set(mod._OUTCOME_STATUSES) == set(OUTCOMES)  # the eight, by name


# ---- O1: the entry through the real prepare command -------------------------------------------

def test_o1_refuted_conjecture_carries_status_and_resolver_summary(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="Old claim.", status="refuted", resolved_by="ob_9001", summary="Old summary."),
        RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    entry = _payload(out)[0]
    assert entry["status"] == "refuted"
    assert entry["resolved_by"] == {"id": "ob_9001", "type": "observation", "text": "Resolver short summary."}
    assert err == ""


def test_o1_resolver_without_summary_falls_back_to_its_claim(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="Old claim.", status="supported", resolved_by="ob_9002"),
        RESOLVER_CLAIM_ONLY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    assert _payload(out)[0]["resolved_by"] == {"id": "ob_9002", "type": "observation",
                                               "text": "Claim-only resolver text."}


@pytest.mark.parametrize("status", OUTCOMES)
def test_o1_each_outcome_status_is_carried_through_prepare(seat_factory, monkeypatch, capsys, status):
    home = seat_factory([
        _node("cj_9001", claim="C.", status=status, resolved_by="ob_9001"),
        RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    entry = _payload(out)[0]
    assert entry["status"] == status
    assert entry["resolved_by"]["id"] == "ob_9001"


def test_o1_prediction_target_keeps_its_predicted_event_claim_and_gets_the_outcome(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("pr_9001", "prediction", claim=None, status="partially_confirmed", resolved_by="ob_9002",
              predicted_event="it rains", timeframe="by friday"),
        RESOLVER_CLAIM_ONLY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["pr_9001"], capsys)
    assert rc == 0, err
    entry = _payload(out)[0]
    assert entry["claim"] == "it rains (resolves by by friday)"
    assert entry["status"] == "partially_confirmed"
    assert entry["resolved_by"]["text"] == "Claim-only resolver text."


def test_o1_resolver_text_for_a_prediction_resolver_uses_claim_equivalent(seat_factory, monkeypatch, capsys):
    # a resolver whose claim is NULL (a prediction row) reads through `_resolve_claim`, never ""
    home = seat_factory([
        _node("cj_9001", claim="C.", status="inconclusive", resolved_by="pr_9002"),
        _node("pr_9002", "prediction", claim=None, predicted_event="it snows"),
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    assert _payload(out)[0]["resolved_by"] == {"id": "pr_9002", "type": "prediction", "text": "it snows"}


# ---- O2: every other node is untouched ---------------------------------------------------------

@pytest.mark.parametrize("status", [None, "active", "open", "done", "planned", "retracted"])
def test_o2_a_non_outcome_node_entry_is_exactly_the_old_entry(seat_factory, monkeypatch, capsys, status):
    home = seat_factory([_node("ob_9100", "observation", claim="Plain claim.", status=status,
                               resolved_by="ob_9001", summary="Existing summary."),
                         RESOLVER_WITH_SUMMARY])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["ob_9100"], capsys)
    assert rc == 0, err
    assert _payload(out) == [{"id": "ob_9100", "type": "observation", "claim": "Plain claim.",
                              "recall_summary": "Existing summary."}]
    assert err == ""


def test_o2_build_payload_entry_without_status_is_unchanged_and_pure():
    import importlib.util
    spec = importlib.util.spec_from_file_location("cd5510_pure", str(REPO_ROOT / "tools" / "cohort_dispatch.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    node = {"id": "ob_1", "type": "observation", "claim": "c", "quoted_text": None, "interpretation": None,
            "recall_summary": None, "predicted_event": None, "resolution_timeframe": None,
            "status": "active", "resolved_by": "ob_2"}
    snapshot = dict(node)
    assert mod._build_payload_entry(node) == {"id": "ob_1", "type": "observation", "claim": "c"}
    assert node == snapshot
    resolver = {"id": "ob_2", "type": "observation", "claim": "rc", "recall_summary": None}
    assert mod._build_payload_entry(node, resolver) == {"id": "ob_1", "type": "observation", "claim": "c"}
    node["status"] = "refuted"
    assert mod._build_payload_entry(node, resolver)["resolved_by"] == {"id": "ob_2", "type": "observation",
                                                                       "text": "rc"}
    assert mod._build_payload_entry(node)["status"] == "refuted"
    assert "resolved_by" not in mod._build_payload_entry(node)


# ---- O3: the broken links ----------------------------------------------------------------------

def test_o3_missing_resolver_keeps_status_drops_resolved_by_and_names_the_id(seat_factory, monkeypatch, capsys):
    home = seat_factory([_node("cj_9001", claim="C.", status="refuted", resolved_by="ob_8888")])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    entry = _payload(out)[0]
    assert entry["status"] == "refuted" and "resolved_by" not in entry
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1 and "cj_9001" in lines[0], lines


def test_o3_null_resolved_by_keeps_status_drops_resolved_by_and_names_the_id(seat_factory, monkeypatch, capsys):
    home = seat_factory([_node("cj_9001", claim="C.", status="supported", resolved_by=None)])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    entry = _payload(out)[0]
    assert entry["status"] == "supported" and "resolved_by" not in entry
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1 and "cj_9001" in lines[0], lines


def test_o3_several_broken_nodes_share_one_line_and_good_ones_are_not_named(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_8888"),
        _node("cj_9002", claim="C.", status="refuted", resolved_by=None),
        _node("cj_9003", claim="C.", status="refuted", resolved_by="ob_9001"),
        RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001", "cj_9002", "cj_9003"], capsys)
    assert rc == 0, err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1, lines
    assert "cj_9001" in lines[0] and "cj_9002" in lines[0] and "cj_9003" not in lines[0]
    by = _by_id(_payload(out))
    assert "resolved_by" in by["cj_9003"] and "resolved_by" not in by["cj_9001"]


# ---- O5: the retry payload ---------------------------------------------------------------------

def _overcap(nid):
    return {"node_id": nid, "recall_summary": "Z" * 201, "recall_keywords": ["kw1", "kw2", "kw3"]}


def test_o5_validate_retry_payload_carries_status_and_resolved_by(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"),
        RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    (out / "chunk-0" / "agent_output.json").write_text(json.dumps({"items": [_overcap("cj_9001")]}))
    assert mod.main(["validate", "--out", str(out)]) == 1
    retry = json.loads((out / "retry_payload.json").read_text())
    assert len(retry) == 1
    assert retry[0]["status"] == "refuted"
    assert retry[0]["resolved_by"] == {"id": "ob_9001", "type": "observation", "text": "Resolver short summary."}
    assert "previous_error" in retry[0]


def test_o5_incorporate_next_round_retry_payload_still_carries_both_keys(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"),
        RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    (out / "chunk-0" / "agent_output.json").write_text(json.dumps({"items": [_overcap("cj_9001")]}))
    assert mod.main(["validate", "--out", str(out)]) == 1
    retry_out = out / "retry_agent_output.json"
    retry_out.write_text(json.dumps({"items": [_overcap("cj_9001")]}))
    capsys.readouterr()
    assert mod.main(["incorporate", "--retry-output", str(retry_out), "--out", str(out)]) == 0
    retry = json.loads((out / "retry_payload.json").read_text())
    assert retry[0]["status"] == "refuted" and retry[0]["resolved_by"]["id"] == "ob_9001"


# ---- O6: one flag read, two fetches, both through the owner ------------------------------------

def test_o6_no_resolver_ids_means_no_second_fetch(seat_factory, monkeypatch, capsys):
    home = seat_factory([_node("ob_9100", "observation", claim="Plain.", status="active")])
    mod = load_tool(home, monkeypatch)
    calls = []
    real = mod._fetch_nodes
    monkeypatch.setattr(mod, "_fetch_nodes", lambda *a, **k: calls.append((a, k)) or real(*a, **k))
    rc, out, err = _run_prepare(mod, home, ["ob_9100"], capsys)
    assert rc == 0, err
    assert len(calls) == 1


def test_o6_resolvers_come_from_one_second_fetch_with_the_decision_passed(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"),
        _node("cj_9002", claim="C.", status="supported", resolved_by="ob_9001"),
        _node("cj_9003", claim="C.", status="inconclusive", resolved_by="ob_9002"),
        RESOLVER_WITH_SUMMARY, RESOLVER_CLAIM_ONLY,
    ])
    mod = load_tool(home, monkeypatch)
    calls = []
    real = mod._fetch_nodes
    monkeypatch.setattr(mod, "_fetch_nodes", lambda *a, **k: calls.append((a, k)) or real(*a, **k))
    rc, out, err = _run_prepare(mod, home, ["cj_9001", "cj_9002", "cj_9003"], capsys)
    assert rc == 0, err
    assert len(calls) == 2
    assert calls[1][0][1] == ["ob_9001", "ob_9002"]  # distinct, in first-seen order
    assert all(k.get("use_owner") is False for _, k in calls)  # decided once, passed to both


def test_o6_an_outcome_node_in_a_later_chunk_gets_its_resolver_too(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"),
        _node("cj_9002", claim="C.", status="supported", resolved_by="ob_9002"),
        RESOLVER_WITH_SUMMARY, RESOLVER_CLAIM_ONLY,
    ])
    mod = load_tool(home, monkeypatch)
    out = home / "cohort"
    capsys.readouterr()
    rc = mod.main(["prepare", "--ids", "cj_9001,cj_9002", "--out", str(out), "--chunk-size", "1"])
    assert (rc, capsys.readouterr().err) == (0, "")
    got = {e["id"]: e["resolved_by"]["id"] for c in (0, 1) for e in _payload(out, c)}
    assert got == {"cj_9001": "ob_9001", "cj_9002": "ob_9002"}


def test_o6_a_failing_second_fetch_exits_1_and_writes_nothing(seat_factory, monkeypatch, capsys):
    # never a payload that says "no resolver" because the read of the resolvers failed
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"), RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    real, calls = mod._fetch_nodes, []

    def second_fails(*a, **k):
        calls.append(a)
        if len(calls) == 2:
            raise mod.owner_read.StoreUnusable("planted: second read failed")
        return real(*a, **k)

    monkeypatch.setattr(mod, "_fetch_nodes", second_fails)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert len(calls) == 2
    assert rc == 1 and "planted: second read failed" in err
    assert not out.exists()


def test_o6_flag_off_reads_the_flag_once(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"), RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    spy = FlagSpy(mod, monkeypatch)
    rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    assert spy.calls == 1
    assert _payload(out)[0]["resolved_by"]["id"] == "ob_9001"


def test_o6_flag_on_both_fetches_go_through_the_owner_and_the_flag_is_read_once(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"), RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    set_flag(home)
    spy = FlagSpy(mod, monkeypatch)
    opens = Opens().install(monkeypatch, raising=False)
    with FakeOwner(home) as owner:
        rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    assert spy.calls == 1
    assert len(_reads(owner)) == 2, owner.requests
    assert opens.record == [], opens.record  # nothing opened the store directly
    entry = _payload(out)[0]
    assert entry["status"] == "refuted" and entry["resolved_by"]["text"] == "Resolver short summary."


def test_o6_flag_decision_is_the_first_one_even_if_the_flag_would_flip(seat_factory, monkeypatch, capsys):
    home = seat_factory([
        _node("cj_9001", claim="C.", status="refuted", resolved_by="ob_9001"), RESOLVER_WITH_SUMMARY,
    ])
    mod = load_tool(home, monkeypatch)
    set_flag(home)
    FlagSpy(mod, monkeypatch, script=[True, False])
    opens = Opens().install(monkeypatch, raising=False)
    with FakeOwner(home) as owner:
        rc, out, err = _run_prepare(mod, home, ["cj_9001"], capsys)
    assert rc == 0, err
    assert len(_reads(owner)) == 2 and opens.record == []


@pytest.fixture
def seat_factory(home):
    def make(nodes):
        make_store(home, nodes)
        return home
    return make
