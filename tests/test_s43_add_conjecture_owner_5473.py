"""S-4.3 cells for `engram_add_conjecture`, part 1 (#5473): the registries and the owner itself, on the wire.

Written BEFORE the implementation. The names asserted here are listed in `_s43_harness`; the shared ones are those of
the `engram_ask` and `engram_goal_tension` cells. The points numbered "pin-now N" are the security seat's points on
#5473 (comment 8133049545). Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import builtins
import io
import json
import math
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FIELD_CLASS_NAMES, SRC, cache_bytes, execute, integrity_ok, leaf_paths,
                          ledger_rows, path_matches, query, store_rows, tool_writes, wire)
from _s43_harness import (BLOCK_EPOCH, BLOCK_FAILURE, BLOCK_SHA, BLOCK_VECTOR, BOUNDARY_VECTOR, CJ_ID, CJ_OVERRUN,
                          CJ_PAYLOADS, CJ_REFUSALS, CONJECTURE, FLAG_KEY, NO_DISTANCE_VECTORS, PARAM_BLOCK, PLANT,
                          REASON_BLOCK, REASON_DIMENSION, REASON_EPOCH, REASON_NON_FINITE, REASON_NORM, REASON_TEXT,
                          REGISTRY, block_reward, block_vector_store, cj_block, cj_edges, cj_full, cj_keywords,
                          cj_other, cj_plain, cj_refused, cj_send, cj_summary, cj_text, cj_utility, conjectures,
                          edges_from, env, failure_block, fake_vector, flag_row, leftover_flag, params, reply_of, sha,
                          skip_settle_once, utility, vec_rows)
from test_s41_owner_5437 import _CHILD, with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import (BAD_PARAMS, RESENT_BLOCKS, _bad_vector, _class_of, _failure_with,
                                              _statements)

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [p[0] for p in CJ_PAYLOADS]
REFUSAL_IDS = [r[0] for r in CJ_REFUSALS]


def _nothing_written(env, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, CONJECTURE) == []


def _row(env, node_id) -> tuple:
    [row] = query(env.home, "SELECT type, claim, logical_chain, status, confidence, recall_summary, recall_keywords, "
                            "needs_tightening, summary_missing FROM nodes WHERE id = ?", (node_id,))
    return row


def _expected_row(payload, confidence) -> tuple:
    summary, keywords = cj_summary(payload), cj_keywords(payload)
    return ("conjecture", payload["claim"], payload["basis"], "active", confidence, summary or None,
            json.dumps(keywords) if keywords else None, int(len(summary) > 140), int(not summary))


def _confidence(payload) -> float:
    return max(0.10, min(0.60, float(payload.get("initial_confidence", 0.40))))


# --- the fixture and today's behaviour (controls) -----------------------------------------------------------


@pytest.mark.parametrize("name,payload", CJ_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_conjecture_as_today(env, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the context edges, one reward per cited node that
    exists, no cache write. The hand-written text rule of the harness is checked against the product's own."""
    env.arm()
    env.set_flag(ABSENT)
    before, caches = cj_utility(env), cache_bytes(env.home)
    p = payload(env.ids)
    text = env.call(CONJECTURE, json.dumps(p))
    [(node_id, claim, _emb)] = conjectures(env.home)
    given = p.get("context_ids", "")
    context = [s.strip() for s in (given if isinstance(given, str) else ",".join(given)).split(",") if s.strip()]
    expected = {"status": "created", CJ_ID: node_id, "claim": p["claim"], "confidence": _confidence(p),
                "context_nodes": context}
    if len(cj_summary(p)) > 140:
        expected[CJ_OVERRUN] = (f"recall_summary {len(cj_summary(p))} chars > 140 target (soft-accepted, flagged "
                                "needs_tightening)")
    assert text == json.dumps(expected)
    assert node_id.startswith("cj_") and claim == p["claim"]
    assert _row(env, node_id) == _expected_row(p, _confidence(p))
    cited = sorted({env.ids[k] for k in ("o0", "o1") if env.ids[k] in context})
    assert edges_from(env.home, node_id) == [(c, "about") for c in cited]
    after = cj_utility(env)
    assert {k for k in after if after[k] > before[k]} == {k for k in ("o0", "o1") if env.ids[k] in context}
    assert cache_bytes(env.home) == caches
    conn = env.core._get_db()
    try:
        assert env.core._embedding_text_for_node(conn, node_id) == cj_text(p)
    finally:
        conn.close()


@pytest.mark.parametrize("name,payload,error", CJ_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, name, payload, error):
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    assert env.call(CONJECTURE, env.text(payload)) == json.dumps({"error": error(env.ids)})
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


def test_control_the_template_has_no_conjecture_and_no_ledger_row(env):
    env.arm()
    assert conjectures(env.home) == [] and ledger_rows(env.home, CONJECTURE) == []


def test_control_a_failed_reward_leaves_nothing_on_the_direct_path(env):
    """CONTROL for the reward-rollback cell: today's body commits nothing when the reward's UPDATE fails."""
    env.arm()
    env.set_flag(ABSENT)
    block_reward(env.home, env.ids["o0"])
    before = store_rows(env.home)
    try:
        said = env.call(CONJECTURE, env.text(cj_full))
    except Exception as exc:  # the wrapper may let it out
        said = str(exc)
    assert '"created"' not in said and f"{PLANT}-reward" in said, said
    assert store_rows(env.home) == before


# --- registries (pin 1, pin-now 7 and 8) ----------------------------------------------------------------------


def test_the_create_registry_holds_add_conjecture(env):
    """Wrong build: the server branch added, the registry left alone."""
    assert CONJECTURE in set(getattr(tool_writes(), REGISTRY))


@requires_linux_owner
def test_pin1_add_conjecture_is_a_recording_write_method_with_a_minimal_form(env):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert CONJECTURE in env.eo.WRITE_METHODS, f"{CONJECTURE} is not in the owner's WRITE_METHODS"
    assert CONJECTURE in env.lg.RECORDING_OPS, f"{CONJECTURE} is not a recording op"
    assert CONJECTURE in env.lg.MINIMAL_FORMS, f"{CONJECTURE} has no minimal reply form"
    env.arm()
    with env.owner() as o:
        assert CONJECTURE in o._methods and o._method_kinds.get(CONJECTURE) == "write"


def test_b_add_conjecture_has_a_retry_class_and_a_read_tool(env):
    """A second run creates a second conjecture. Wrong build: declared `converges`."""
    tw = tool_writes()
    assert CONJECTURE in tw.RETRY_CLASSES, CONJECTURE
    assert tw.retry_class(CONJECTURE, cj_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[CONJECTURE] == "engram_inspect"


def test_pin7_each_reply_field_has_its_class(env):
    """Wrong builds: `claim` or `context_nodes` stored; the overrun sentence stored as a scalar, or read back from
    the node (a replay would then tell what is true now); `confidence` read back from the node."""
    declared = tool_writes().REPLY_FIELDS[CONJECTURE]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in (("status", "scalar"), (CJ_ID, "scalar"), ("confidence", "scalar"), ("claim", "echo"),
                      ("context_nodes", "echo"), (CJ_OVERRUN, "echo")):
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared


def test_pin7_every_leaf_of_every_reply_is_declared(env, monkeypatch):
    """Wrong build: a field of the reply (the overrun note is the easy one to miss) with no declared class."""
    declared = tool_writes().REPLY_FIELDS[CONJECTURE]
    seen = []
    for kind in ("good", "embedder_down", "store_failed"):
        for _name, payload in CJ_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
            if kind == "store_failed":
                block_vector_store(env.home)
            reply = json.loads(env.call(CONJECTURE, env.text(payload)))
            assert ("embedding_failure" in reply) == (kind != "good"), (kind, reply)
            seen.extend(path for path, _ in leaf_paths(reply))
    assert CJ_OVERRUN in seen, "the walk never saw an overrun note"
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


def test_c6_add_conjecture_has_no_post_commit_part(env, monkeypatch):
    """Measured: the flag-OFF body writes no cache, and the tool is not declared to have a post-commit part. Wrong
    build: `goal_tension`'s declaration copied."""
    env.arm()
    env.set_flag(ABSENT)
    wrote = []
    real = env.core._write_json_cache_atomic
    monkeypatch.setattr(env.core, "_write_json_cache_atomic", lambda *a, **k: wrote.append(a[0]) or real(*a, **k))
    env.call(CONJECTURE, env.text(cj_full))
    assert wrote == [], wrote
    tw = tool_writes()
    assert CONJECTURE in set(getattr(tw, REGISTRY)) and CONJECTURE not in tw.POST_COMMIT_TOOLS


# --- parameters (pin 2, pin 7, pin-now 4 and 9) -------------------------------------------------------------

CJ_BAD_PARAMS = {**BAD_PARAMS, "preallocated_id": lambda p: p.update(conjecture_id="cell-preallocated"),
                 "payload_not_str": lambda p: p.update(payload_json={"claim": "x", "basis": "y"})}


@requires_linux_owner
@pytest.mark.parametrize("bad", sorted(CJ_BAD_PARAMS))
def test_pin2_bad_params_are_refused_and_leave_no_row(env, bad):
    """Params are exactly {payload_json, request_id, embedding}, the block closed. Wrong builds: unknown keys
    ignored; a `failure` block of any shape accepted."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        p = params(env.text(cj_full), cj_block(env, cj_full(env.ids)), "cell-bad")
        CJ_BAD_PARAMS[bad](p)
        refused = wire(o, CONJECTURE, p, "cell-bad")
        assert refused["status"] == "rejected" and refused["reason"] != "unknown_operation", refused
        if bad == "no_block" or bad.startswith(("block_", "failure_", "vector_")):
            assert refused["reason"] == REASON_BLOCK, refused
        _nothing_written(env, before)
        assert cj_send(env, o, cj_full(env.ids), "cell-bad")["status"] == "ok"


@requires_linux_owner
@pytest.mark.parametrize("key", ["home", "db_path", "node_id", "id", CJ_ID, "confidence", "status", "session_id",
                                 FLAG_KEY])
def test_pin9_a_direct_owner_call_with_an_unknown_payload_field_is_refused(env, key):
    """The body re-checks the closed field set. Wrong build: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(cj_send(env, o, {**cj_plain(env.ids), key: "/tmp/elsewhere"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload,error", CJ_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, name, payload, error):
    """Today's error in today's check order; no node, edge, reward, ledger row, id used or flag change. The SAME
    request id with a good payload then succeeds. Wrong builds: the checks reordered or restated outside the body;
    the request id recorded before the body answers."""
    env.arm()
    leftover_flag(env.home)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        answer = cj_send(env, o, payload(env.ids), "cell-refused")
        assert reply_of(answer) == {"error": error(env.ids)}, answer
        _nothing_written(env, before)
        assert cache_bytes(env.home) == caches
        assert reply_of(cj_send(env, o, cj_full(env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
def test_c11_a_refused_call_with_a_failed_embedder_writes_no_flag(env):
    """Wrong build: the flag written from the block before the body has answered."""
    for prepare in (lambda home: None, lambda home: leftover_flag(home, "per-node-failures (cell)")):
        env.arm()
        prepare(env.home)
        before, flag = store_rows(env.home), flag_row(env.home)
        with env.owner() as o:
            reply = reply_of(cj_send(env, o, cj_refused(env.ids), "cell-c11", block=failure_block()))
        assert "error" in reply, reply
        assert flag_row(env.home) == flag
        _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("key", ["revive_result", "revive_attempted_at", "next_revive_not_before"])
def test_pin5_free_text_in_a_stored_failure_field_is_refused(env, key):
    """These failure fields are stored in the write ledger. Wrong builds: that field's check left out."""
    env.arm()
    text = f"{PLANT}-free text from the caller"
    before = store_rows(env.home)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-free-text", block=_failure_with(**{key: text}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_BLOCK, answer
    assert text not in json.dumps(answer), answer
    assert text not in repr(ledger_rows(env.home, CONJECTURE))
    _nothing_written(env, before)


# --- the vector (C2, C7, C8) ---------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind,reason", [("short", REASON_DIMENSION), ("long", REASON_DIMENSION),
                                         ("empty", REASON_DIMENSION), ("nan", REASON_NON_FINITE),
                                         ("inf", REASON_NON_FINITE), ("bool", "invalid_params"),
                                         ("string", "invalid_params")])
def test_c2_a_bad_vector_is_refused_before_any_write(env, kind, reason):
    """Wrong build: the vector stored as sent. The cited nodes are not rewarded either."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = cj_full(env.ids)
        answer = cj_send(env, o, payload, "cell-vector",
                         block=cj_block(env, payload, **{BLOCK_VECTOR: _bad_vector(kind)}))
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(NO_DISTANCE_VECTORS))
def test_b1_a_vector_with_no_knn_distance_is_refused_before_any_write(env, kind):
    """Wrong build: a check of the dimension and of each element only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        payload = cj_full(env.ids)
        answer = cj_send(env, o, payload, "cell-norm",
                         block=cj_block(env, payload, **{BLOCK_VECTOR: NO_DISTANCE_VECTORS[kind]}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_NORM, answer
    _nothing_written(env, before)


@requires_linux_owner
def test_b1_a_vector_at_the_norm_boundary_is_accepted(env):
    """Wrong build: a norm check that also refuses a usable vector just inside the limit."""
    env.arm()
    with env.owner() as o:
        payload = cj_full(env.ids)
        reply = reply_of(cj_send(env, o, payload, "cell-boundary",
                                 block=cj_block(env, payload, **{BLOCK_VECTOR: BOUNDARY_VECTOR})))
    assert reply["status"] == "created", reply
    assert json.loads(conjectures(env.home)[0][2]) == BOUNDARY_VECTOR


def _raw_keywords(p) -> str:
    return " ".join(str(k) for k in p["recall_keywords"] if k)


#: (name, the text a server with one wrong rule would have embedded for `cj_full`).
WRONG_TEXTS = {
    "claim_only": lambda p: p["claim"],
    "summary_left_out": lambda p: p["claim"] + " " + " ".join(cj_keywords(p)),
    "keywords_left_out": lambda p: p["claim"] + "\n" + cj_summary(p),
    "summary_not_stripped": lambda p: p["claim"] + "\n" + p["recall_summary"] + " " + " ".join(cj_keywords(p)),
    "keywords_as_typed": lambda p: p["claim"] + "\n" + cj_summary(p) + " " + _raw_keywords(p),
    "keywords_not_capped": lambda p: cj_text(p) + " kw7-past-the-cap",
    "keywords_as_json": lambda p: p["claim"] + "\n" + cj_summary(p) + " " + json.dumps(cj_keywords(p)),
    "keywords_on_a_line": lambda p: p["claim"] + "\n" + cj_summary(p) + "\n" + " ".join(cj_keywords(p)),
    "claim_stripped": lambda p: cj_text({**p, "claim": p["claim"].strip()}),
    "basis_joined": lambda p: cj_text({**p, "claim": p["claim"] + "\n\n" + p["basis"]}),
    "empty": lambda p: "",
}


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(WRONG_TEXTS))
def test_c7_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, kind):
    """C7. Wrong builds: the owner trusts the hash it was sent, hashes the claim alone, or refuses after committing
    the node and the reward."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = cj_full(env.ids)
        text = WRONG_TEXTS[kind](payload)
        assert text != cj_text(payload)
        answer = cj_send(env, o, payload, "cell-text",
                         block=cj_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        assert answer.get("remedy"), answer
        _nothing_written(env, before)
        assert cj_send(env, o, payload, "cell-text")["status"] == "ok"


@requires_linux_owner
def test_c7_the_owner_builds_the_text_from_the_inserted_row(env, monkeypatch):
    """The row-side text function answers something else in the owner's thread only. Wrong build: the owner hashes
    a text made from the request's parameters."""
    real = env.core._embedding_text_for_node
    test_thread = threading.get_ident()
    called = []

    def changed(conn, node_id):
        if threading.get_ident() == test_thread:
            return real(conn, node_id)
        called.append(node_id)
        return real(conn, node_id) + " changed in the row"

    env.arm()
    before = store_rows(env.home)
    monkeypatch.setattr(env.core, "_embedding_text_for_node", changed)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-row")
    assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, (answer, called)
    assert called, "the owner never built the text from the row"
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("field,value", [("model", f"{PLANT}-other-model"), ("dimension", 768),
                                         ("normalisation", "unit-length")])
def test_c8_a_vector_of_another_epoch_is_refused_by_name(env, field, value):
    """Wrong build: only the vector's length checked."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = cj_full(env.ids)
        answer = cj_send(env, o, payload, "cell-epoch",
                         block=cj_block(env, payload, **{BLOCK_EPOCH: {**env.epoch(), field: value}}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    assert answer.get("remedy") and PLANT not in json.dumps(answer), answer
    _nothing_written(env, before)


def _change_model(env, model: str) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text())
    cfg["embedding"] = {"model": model}
    path.write_text(json.dumps(cfg), encoding="utf-8")


@requires_linux_owner
def test_c8_the_epoch_is_checked_against_the_config_of_the_served_store(env):
    """Wrong build: the owner compares with the default model."""
    env.arm()
    old = cj_block(env, cj_full(env.ids))
    _change_model(env, "cell-new-model")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-config", block=old)
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("payload", [cj_plain, cj_full], ids=["plain", "full"])
def test_c2_a_good_vector_is_stored_as_sent_with_its_row_edges_and_mirror(env, payload):
    """Wrong builds: a NULL embedding on the owner path; the row's recall fields or confidence different."""
    env.arm()
    with env.owner() as o:
        p = payload(env.ids)
        reply = reply_of(cj_send(env, o, p, "cell-good"))
    [(node_id, claim, stored)] = conjectures(env.home)
    assert node_id == reply[CJ_ID] and claim == p["claim"]
    assert json.loads(stored) == fake_vector(cj_text(p))
    assert _row(env, node_id) == _expected_row(p, _confidence(p))
    assert edges_from(env.home, node_id) == (cj_edges(env.ids) if "context_ids" in p else [])
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


# --- one transaction (design cells 1 and 2, C4) ---------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "leftover_flag", "embedder_down"])
def test_c4_every_write_is_between_begin_immediate_and_the_one_commit(env, kind):
    """The id allocation, the node, the edges, the reward, the vector, the flag and the ledger row all before the
    one COMMIT. Wrong builds: an id allocated outside; the reward in a second transaction; no reward."""
    env.arm()
    if kind == "leftover_flag":
        leftover_flag(env.home)
    seen: list = []
    with env.owner() as o:
        o._owner_conn.set_trace_callback(seen.append)
        answer = cj_send(env, o, cj_full(env.ids), "cell-trace",
                         block=failure_block() if kind == "embedder_down" else None)
        o._owner_conn.set_trace_callback(None)
    assert answer["status"] == "ok", answer
    sql = _statements(seen)
    begin = next((n for n, s in enumerate(sql) if s.upper().startswith("BEGIN IMMEDIATE")), None)
    assert begin is not None, sql
    assert not [s for s in sql[:begin] if " nodes" in s or " sequences" in s], sql[:begin]
    commit = next(n for n in range(begin, len(sql)) if sql[n].upper().startswith("COMMIT"))

    def at(fragment):
        return [n for n, s in enumerate(sql) if fragment in s]

    needed = ["INSERT INTO sequences", "INSERT INTO nodes", "INSERT INTO edges", "INSERT INTO edit_history",
              "SET utility_score", "INSERT INTO owner_write_ledger"]
    if kind != "embedder_down":
        needed.append("SET embedding")
    if kind != "good":
        needed.append("INSERT INTO embedding_restore_state")
    for fragment in needed:
        found = at(fragment)
        assert found and all(begin < n < commit for n in found), (fragment, found, begin, commit)
    assert len(at("SET utility_score")) == 2, sql  # two cited nodes that exist, the repeat rewarded once


#: a fault here may be absorbed: it costs the vector or its flag, never part of the write. The restamp is NOT one: a
#: failure inside its savepoint fails the whole write under the owner (the three restamp cells below), and `FaultConn`
#: does not count the statements inside that savepoint.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_2_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Each statement of the transaction fails in turn: either nothing changed (store, ledger) or, for the absorbed
    steps only, the whole conjecture was written WITH its reward. Wrong builds: a body whose first half commits on
    its own; the reward's failure swallowed."""
    payload = cj_full(env.ids)
    for n in range(1, 300):
        env.arm()
        before, cited = store_rows(env.home), cj_utility(env)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = cj_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 5, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, CONJECTURE) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = conjectures(env.home)
        assert edges_from(env.home, node_id) == cj_edges(env.ids), (n, proxy.fired)
        assert len(ledger_rows(env.home, CONJECTURE)) == 1, (n, proxy.fired)
        now = cj_utility(env)
        assert now["o0"] > cited["o0"] and now["o1"] > cited["o1"], (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_2_a_failed_reward_rolls_the_whole_write_back_and_the_same_id_then_succeeds(env):
    """The reward's UPDATE fails: no node, no id used, no ledger row. Wrong builds: the reward run after the commit;
    its error swallowed; the node committed before the reward."""
    env.arm()
    block_reward(env.home, env.ids["o1"])
    before = store_rows(env.home)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-reward")
        assert answer["status"] != "ok", answer
        _nothing_written(env, before)
        execute(env.home, "DROP TRIGGER cell_block_reward")
        assert reply_of(cj_send(env, o, cj_full(env.ids), "cell-reward"))["status"] == "created"


# --- the restamp of the cited nodes (security read, comment 8162463247) ---------------------------------------

RESTAMP_TURN = 500


def _set_turn(env) -> None:
    """A current turn far from the template's, so a restamp of a cited node can be seen."""
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = RESTAMP_TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _turns(env) -> list:
    """`recall_turn` of the two cited nodes."""
    return [query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (env.ids[k],))[0][0] for k in ("o0", "o1")]


def _block_restamp(env) -> None:
    """The restamp's own UPDATE of the SECOND cited node fails; the first one's restamp has run by then."""
    execute(env.home, f"CREATE TRIGGER cell_block_restamp BEFORE UPDATE OF recall_turn ON nodes "
                      f"WHEN OLD.id = '{env.ids['o1']}' BEGIN SELECT RAISE(ABORT, '{PLANT}-restamp'); END")


def test_control_a_failed_restamp_on_the_direct_path_keeps_the_write_and_the_bump(env):
    """CONTROL for the two cells around it, flag OFF: an unblocked call restamps both cited nodes; with the restamp
    failing, the conjecture, its edges and the bump are there and neither node is restamped."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    assert json.loads(env.call(CONJECTURE, env.text(cj_full)))["status"] == "created"
    assert _turns(env) == [RESTAMP_TURN, RESTAMP_TURN], "the restamp cannot be seen"

    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    _block_restamp(env)
    turns, cited = _turns(env), cj_utility(env)
    assert json.loads(env.call(CONJECTURE, env.text(cj_full)))["status"] == "created"
    [(node_id, _claim, _emb)] = conjectures(env.home)
    assert edges_from(env.home, node_id) == cj_edges(env.ids)
    now = cj_utility(env)
    assert now["o0"] > cited["o0"] and now["o1"] > cited["o1"], (cited, now)
    assert _turns(env) == turns


@requires_linux_owner
def test_2_a_failed_restamp_under_the_owner_writes_nothing(env):
    """A restamp failure inside its savepoint: not created, no node, edge, bump, id or ledger row; the same request id
    then succeeds. Wrong builds: the failure only warned under the owner; the owner-write marker not set around the
    body; the node or the bump committed before the restamp."""
    env.arm()
    _set_turn(env)
    _block_restamp(env)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-restamp")
        assert answer["status"] != "ok", answer
        assert answer.get("reason") != "unknown_operation", answer
        _nothing_written(env, before)
        execute(env.home, "DROP TRIGGER cell_block_restamp")
        assert reply_of(cj_send(env, o, cj_full(env.ids), "cell-restamp"))["status"] == "created"
    assert _turns(env) == [RESTAMP_TURN, RESTAMP_TURN]


@requires_linux_owner
def test_2_a_restamp_config_that_cannot_be_read_still_creates_under_the_owner(env, monkeypatch):
    """The restamp's config read fails, before its savepoint (`restamp_error` starts `config: `): created, with the
    bump and without the restamp, as on the direct path. Wrong build: every `restamp_error` fails the owner write."""
    env.arm()
    _set_turn(env)
    restamps = env.core._restamp
    real, results = restamps.use_reward, []

    def unreadable():
        raise ValueError(f"{PLANT}-config cannot be read")

    def use_reward(conn, node_ids, action, **kwargs):
        results.append(real(conn, node_ids, action, **{**kwargs, "memory_config": unreadable}))
        return results[-1]

    monkeypatch.setattr(restamps, "use_reward", use_reward)
    turns, cited = _turns(env), cj_utility(env)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-config-read")
    assert reply_of(answer)["status"] == "created" and answer["verdict"] == "durable", answer
    assert [str(r.restamp_error).split(":")[0] for r in results] == ["config"], results
    [(node_id, _claim, _emb)] = conjectures(env.home)
    assert edges_from(env.home, node_id) == cj_edges(env.ids)
    now = cj_utility(env)
    assert now["o0"] > cited["o0"] and now["o1"] > cited["o1"], (cited, now)
    assert _turns(env) == turns and len(ledger_rows(env.home, CONJECTURE)) == 1


@requires_linux_owner
def test_2_a_failed_commit_leaves_the_store_as_it_was(env):
    """Wrong build: anything committed before the one COMMIT."""
    env.arm()
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = cj_send(env, o, cj_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)
    assert cache_bytes(env.home) == caches


@requires_linux_owner
def test_c4_creators_at_once_get_different_ids(env):
    """Eight at once, all citing the same node. Wrong build: the id read before the write lock."""
    env.arm()
    count, answers = 8, {}
    with env.owner() as o:
        payloads = {n: {**cj_plain(env.ids), "claim": f"claim number {n}", "context_ids": env.ids["o0"]}
                    for n in range(count)}
        blocks = {n: cj_block(env, p) for n, p in payloads.items()}

        def run(n):
            for _ in range(20):
                answers[n] = cj_send(env, o, payloads[n], f"cell-many-{n}", block=blocks[n])
                if answers[n].get("reason") != "busy":
                    return

        threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    ids = [reply_of(answers[n])[CJ_ID] for n in range(count)]
    assert len(set(ids)) == count and sorted(c[0] for c in conjectures(env.home)) == sorted(ids), ids


# --- replay (C1, C9, design cell 0, pin 2, pin-now 2) ------------------------------------------------------------


@requires_linux_owner
def test_c1_a_replay_on_the_wire_creates_nothing_and_rewards_once(env):
    """Same id, same payload: same node id, one node, one set of edges, ONE reward per cited node (the repeated id
    once, the unknown id none, an uncited node untouched). Wrong builds: a replay that re-inserts; a replay that
    rewards again; a reward per occurrence; no reward."""
    env.arm()
    before = cj_utility(env)
    with env.owner() as o:
        fresh = cj_send(env, o, cj_full(env.ids), "cell-replay")
        after, rewarded = store_rows(env.home), cj_utility(env)
        replay = cj_send(env, o, cj_full(env.ids), "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    [(node_id, _claim, _emb)] = conjectures(env.home)
    assert node_id == reply_of(fresh)[CJ_ID]
    assert edges_from(env.home, node_id) == cj_edges(env.ids)
    assert rewarded["o0"] > before["o0"] and rewarded["o1"] > before["o1"] and rewarded["o2"] == before["o2"]
    # o0 is named twice and o1 once; from the same start they end equal
    assert before["o0"] == before["o1"] and rewarded["o0"] == rewarded["o1"], (before, rewarded)
    assert cj_utility(env) == rewarded and store_rows(env.home) == after
    assert len(ledger_rows(env.home, CONJECTURE)) == 1


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(RESENT_BLOCKS))
def test_c9_replay_is_decided_before_any_vector_check(env, kind):
    """Wrong builds: the block in the digest (`request_id_reused`); the vector checked before the ledger lookup."""
    env.arm()
    payload = cj_full(env.ids)
    with env.owner() as o:
        block = cj_block(env, payload)
        fresh = cj_send(env, o, payload, "cell-bit", block=block)
        stored = store_rows(env.home)
        replay = cj_send(env, o, payload, "cell-bit", block=RESENT_BLOCKS[kind](block))
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert store_rows(env.home) == stored and len(ledger_rows(env.home, CONJECTURE)) == 1


@requires_linux_owner
def test_c9_a_replay_after_the_stores_model_changed_is_replayed(env):
    """Wrong build: the epoch checked against the config before the ledger lookup."""
    env.arm()
    payload = cj_full(env.ids)
    with env.owner() as o:
        block = cj_block(env, payload)
        assert cj_send(env, o, payload, "cell-model-change", block=block)["status"] == "ok"
        _change_model(env, "cell-new-model")
        replay = cj_send(env, o, payload, "cell-model-change", block=block)
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert len(conjectures(env.home)) == 1


@requires_linux_owner
def test_d_the_same_id_on_add_conjecture_and_another_op_both_succeed(env):
    """The key is (op, request_id). Wrong build: a lookup by the request id alone."""
    env.arm()
    edge = {"source_id": env.ids["o6"], "target_id": env.ids["lesson"], "relation": "exemplifies"}
    with env.owner() as o:
        first = cj_send(env, o, cj_full(env.ids), "cell-two")
        second = wire(o, "engram_add_edge", {"payload_json": json.dumps(edge), "request_id": "cell-two"}, "cell-two")
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    assert len(ledger_rows(env.home, CONJECTURE)) == 1 and len(ledger_rows(env.home, "engram_add_edge")) == 1


@requires_linux_owner
def test_c_a_resend_with_a_good_vector_still_reports_the_failed_embedder(env):
    """Wrong build: the outcome taken from the resent block."""
    env.arm()
    payload = cj_full(env.ids)
    with env.owner() as o:
        fresh = reply_of(cj_send(env, o, payload, "cell-then-good", block=failure_block()))
        stored = store_rows(env.home)
        answer = cj_send(env, o, payload, "cell-then-good")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    replay = reply_of(answer)
    was, now = fresh.pop("embedding_failure"), replay.pop("embedding_failure", None)
    assert now is not None, "the replay dropped the embedding failure"
    for key in ("status", "revive_attempted_at", "revive_result", "next_revive_not_before", "message"):
        assert now.get(key) == was[key], (key, now)
    assert replay == fresh
    assert store_rows(env.home) == stored
    [(_node, _claim, vector)] = conjectures(env.home)
    assert vector is None


CHANGES = {
    "claim": lambda p: {**p, "claim": p["claim"] + " "},
    "basis": lambda p: {**p, "basis": p["basis"] + " "},
    "initial_confidence": lambda p: {**p, "initial_confidence": 0.5},
    "confidence_same_after_clamp": lambda p: {**p, "initial_confidence": "0.55"},
    "context_ids": lambda p: {**p, "context_ids": p["context_ids"].replace(" ", "")},
    "recall_summary": lambda p: {**p, "recall_summary": p["recall_summary"].strip()},
    "recall_keywords": lambda p: {**p, "recall_keywords": cj_keywords(p)},
    "field_dropped": lambda p: {k: v for k, v in p.items() if k != "recall_keywords"},
}


@requires_linux_owner
@pytest.mark.parametrize("field", sorted(CHANGES))
def test_d_the_same_id_with_any_changed_param_is_request_id_reused(env, field):
    """Sent with the FIRST call's block, so only the payload differs. Wrong builds: a digest over normalised values;
    a digest over some of the fields."""
    env.arm()
    payload = cj_full(env.ids)
    with env.owner() as o:
        block = cj_block(env, payload)
        cj_send(env, o, payload, "cell-reuse", block=block)
        stored, rows = store_rows(env.home), ledger_rows(env.home, CONJECTURE)
        reused = cj_send(env, o, CHANGES[field](payload), "cell-reuse", block=block)
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert PLANT not in json.dumps(reused), reused
    assert store_rows(env.home) == stored and ledger_rows(env.home, CONJECTURE) == rows


@requires_linux_owner
def test_pin2_the_digest_is_over_the_params_without_the_id_or_the_block(env):
    """Wrong builds: the request id or the vector block inside the digest; a digest over a re-serialised payload."""
    env.arm()
    payload = cj_full(env.ids)
    with env.owner() as o:
        cj_send(env, o, payload, "cell-digest")
    assert [r["params_digest"] for r in ledger_rows(env.home, CONJECTURE)] == [
        env.lg.params_digest({"payload_json": json.dumps(payload)})]


# --- what the row holds (pin 8, pin-now 7) ------------------------------------------------------------------------


@requires_linux_owner
def test_pin8_no_free_text_of_the_call_is_in_the_row_and_replay_carries_it(env):
    """A sentinel in `claim`, `basis`, `context_ids`, the summary and a keyword: in no ledger column; claim and
    context ids in the fresh reply and the replay; the basis, summary and keywords in neither reply (today's reply
    does not show them). Wrong builds: the whole reply stored; the params stored; a field added to the reply."""
    env.arm()
    payload = {"claim": "SENTINEL-claim", "basis": "SENTINEL-basis",
               "context_ids": f"{env.ids['o0']},SENTINEL-context", "recall_summary": "SENTINEL-summary" + "s" * 140,
               "recall_keywords": ["SENTINEL-keyword"]}
    with env.owner() as o:
        fresh = reply_of(cj_send(env, o, payload, "cell-text-row"))
        replay = reply_of(cj_send(env, o, payload, "cell-text-row"))
    rows = ledger_rows(env.home, CONJECTURE)
    assert len(rows) == 1 and "SENTINEL" not in repr(rows), rows
    for reply in (fresh, replay):
        assert reply["claim"] == "SENTINEL-claim", reply
        assert reply["context_nodes"] == [env.ids["o0"], "SENTINEL-context"], reply
        said = json.dumps(reply)
        assert not [w for w in ("SENTINEL-basis", "SENTINEL-summary", "SENTINEL-keyword") if w in said], said
    assert replay == fresh


@requires_linux_owner
def test_pin7_a_replay_tells_what_happened_then_not_what_is_true_now(env):
    """After the commit the claim, the confidence and the summary are edited and a cited node is deleted: the replay
    equals the first reply, the overrun note included. Wrong builds: `confidence` or the overrun read back from the
    node; `context_nodes` rebuilt from the edges."""
    env.arm()
    payload = {**cj_full(env.ids), "recall_summary": "s" * 200}
    with env.owner() as o:
        fresh = reply_of(cj_send(env, o, payload, "cell-edited"))
        execute(env.home, "UPDATE nodes SET claim = 'edited afterwards', confidence = 0.11, recall_summary = 'short', "
                          "needs_tightening = 0 WHERE id = ?", (fresh[CJ_ID],))
        execute(env.home, "DELETE FROM edges WHERE source_id = ? AND target_id = ?", (fresh[CJ_ID], env.ids["o1"]))
        execute(env.home, "DELETE FROM nodes WHERE id = ?", (env.ids["o1"],))
        answer = cj_send(env, o, payload, "cell-edited")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    assert reply_of(answer) == fresh and CJ_OVERRUN in fresh and fresh["confidence"] == 0.55


@requires_linux_owner
def test_c3_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    """Wrong builds: the flag dropped on the owner path; the block stored with the row; the block dropped on
    replay."""
    env.arm()
    payload, block = cj_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(cj_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(cj_send(env, o, payload, "cell-down", block=block))
    assert fresh["embedding_failure"]["detail"] == block[BLOCK_FAILURE]["detail"], fresh
    assert "embedder down" in fresh["embedding_failure"]["message"]
    assert replay == fresh
    assert PLANT not in repr(ledger_rows(env.home, CONJECTURE))
    [(_node, _claim, stored)] = conjectures(env.home)
    assert stored is None and flag_row(env.home)[0][2].startswith("write-embed-failed")


@requires_linux_owner
def test_k_a_very_large_call_still_has_a_stored_reply(env):
    """Wrong build: an echo field stored."""
    env.arm()
    payload = {"claim": "long " * 6000, "basis": "deep " * 6000,
               "context_ids": ",".join(f"{PLANT}-{n}" for n in range(2000))}
    with env.owner() as o:
        fresh = reply_of(cj_send(env, o, payload, "cell-large"))
        replay = reply_of(cj_send(env, o, payload, "cell-large"))
    [row] = ledger_rows(env.home, CONJECTURE)
    assert row["reply"] is not None and len(row["reply"]) <= env.lg.LEDGER_REPLY_CAP_BYTES
    assert replay == fresh


@requires_linux_owner
def test_f_a_reply_over_the_cap_replays_as_a_refusal(env, monkeypatch):
    """Wrong builds: an oversize reply stored anyway; the replay running the body again."""
    env.arm()
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.owner() as o:
        assert reply_of(cj_send(env, o, cj_full(env.ids), "cell-cap"))["status"] == "created"
        stored = store_rows(env.home)
        replay = cj_send(env, o, cj_full(env.ids), "cell-cap")
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert ledger_rows(env.home, CONJECTURE)[0]["reply"] is None and store_rows(env.home) == stored


# --- committed, not verified (design cell 0 (a); the pending replay of a create) ----------------------------------


@requires_linux_owner
def test_a_owner_killed_after_commit_then_retried_applies_once(env):
    """C1 in a real owner process, killed after COMMIT. The retry reports committed-but-unverified, creates nothing
    and rewards nothing. Wrong builds: a retry that re-inserts or re-rewards."""
    env.arm()
    before = store_rows(env.home)
    payload = cj_full(env.ids)
    block = cj_block(env, payload)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(env.home), "after_commit"],
                            env=dict(os.environ, ENGRAM_HOME=str(env.home)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(env.home)})
        try:
            answer = cj_send(env, target, payload, "cell-kill", block=block)
        except (ConnectionError, OSError):
            pass
        else:
            raise AssertionError(f"the child owner answered instead of dying: {answer}")
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)
    applied, rewarded = store_rows(env.home), cj_utility(env)
    assert applied != before, "the write did not commit before the kill"
    with env.owner() as o:
        answer = cj_send(env, o, payload, "cell-kill", block=block)
    assert answer.get("commit") == "committed_unverified", answer
    assert answer["status"] == "ok" and answer.get("verdict") == "indeterminate", answer
    assert reply_of(answer)[CJ_ID] == conjectures(env.home)[0][0], answer
    assert [r["verdict"] for r in ledger_rows(env.home, CONJECTURE)] == ["pending"], "the replay settled the row"
    assert store_rows(env.home) == applied and len(conjectures(env.home)) == 1
    assert cj_utility(env) == rewarded


@requires_linux_owner
def test_w1_the_id_of_a_pending_replay_is_the_one_in_its_own_row(env, monkeypatch):
    """Wrong builds: an id looked up in the store at replay time; the pending replay answered as a refusal."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        first = reply_of(cj_send(env, o, cj_full(env.ids), "cell-own-id"))
        later = reply_of(cj_send(env, o, cj_other(env.ids), "cell-later"))
        answer = cj_send(env, o, cj_full(env.ids), "cell-own-id")
    assert answer["status"] == "ok" and answer["verdict"] == "indeterminate", answer
    assert reply_of(answer)[CJ_ID] == first[CJ_ID] != later[CJ_ID], answer


@requires_linux_owner
def test_w1_w2_a_pending_row_refuses_another_payload_and_a_replay_commits_nothing(env, monkeypatch):
    """Wrong builds: the pending branch taken before the digest comparison; the replay settling the row; a reward on
    replay."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        cj_send(env, o, cj_full(env.ids), "cell-pending")
        stored, rows = store_rows(env.home), ledger_rows(env.home, CONJECTURE)
        assert [r["verdict"] for r in rows] == ["pending"]
        reused = cj_send(env, o, cj_other(env.ids), "cell-pending")
        watch = sqlite3.connect(str(env.home / "knowledge.db"))
        try:
            version = watch.execute("PRAGMA data_version").fetchone()[0]
            answer = cj_send(env, o, cj_full(env.ids), "cell-pending")
            after = watch.execute("PRAGMA data_version").fetchone()[0]
        finally:
            watch.close()
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert "cj_" not in json.dumps(reused), reused
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    assert after == version and store_rows(env.home) == stored and ledger_rows(env.home, CONJECTURE) == rows


UNDONE = {
    "node_gone": "DELETE FROM nodes WHERE type = 'conjecture'",
    "claim_blank": "UPDATE nodes SET claim = '' WHERE type = 'conjecture'",
    "claim_cut": "UPDATE nodes SET claim = 'x' WHERE type = 'conjecture'",
    "all_edges_gone": "DELETE FROM edges WHERE source_id IN (SELECT id FROM nodes WHERE type = 'conjecture')",
    "one_edge_gone": "DELETE FROM edges WHERE source_id IN (SELECT id FROM nodes WHERE type = 'conjecture') AND "
                     "target_id = (SELECT MAX(target_id) FROM edges WHERE source_id IN "
                     "(SELECT id FROM nodes WHERE type = 'conjecture'))",
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(UNDONE))
def test_1_a_write_that_does_not_read_back_is_not_durable(env, monkeypatch, name):
    """Wrong builds: no fresh-connection read, or one that looks at less than the node, its claim and its edges.

    The read-back asks whether that commit is there, not whether each column is: the node, basis, recall fields,
    reward and ledger row are in one transaction, which the fault cell pins."""
    env.arm()
    real = env.eo.EngramdOwner._ledger_fresh_connection
    undone = []
    home = env.home

    def tampered(self):
        if not undone:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            try:
                if conn.execute("SELECT 1 FROM nodes WHERE type = 'conjecture'").fetchone():
                    conn.execute(UNDONE[name])
                    conn.commit()
                    undone.append(name)
            finally:
                conn.close()
        return real(self)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", tampered)
    with env.owner() as o:
        answer = cj_send(env, o, cj_full(env.ids), "cell-readback")
    assert undone and answer["status"] == "ok" and answer["verdict"] != "durable", (undone, answer)


# --- the body inside the owner's lock (pin-now 6 and 8) -----------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "embedder_down", "leftover_flag"])
def test_pin8_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch, kind):
    """While the body runs under the owner's lock: no store connection of its own, no socket, no second lock, no
    embedder call, no cache write, no file opened under the home except config.json. Wrong build: today's
    `verify_write_durability` left in the body (it connects to the store)."""
    env.arm()
    if kind == "leftover_flag":
        leftover_flag(env.home)
    home, tw = env.home, tool_writes()
    inside, violations, ran = threading.local(), [], []

    def active():
        return getattr(inside, "on", False)

    def guard(label, real):
        def call(*a, **k):
            if active():
                violations.append((label, repr(a[:1])))
            return real(*a, **k)
        return call

    def open_guard(real):
        def call(file, *a, **k):
            if active() and str(file).startswith(str(home)) and not str(file).endswith("config.json"):
                violations.append(("open", os.path.basename(str(file))))
            return real(file, *a, **k)
        return call

    real_run = tw.run_body

    def run_body(*a, **k):
        ran.append(a[0])
        inside.on = True
        try:
            return real_run(*a, **k)
        finally:
            inside.on = False

    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(fake, "embed", guard("embed", fake.embed))
    monkeypatch.setattr(fake, "revive", guard("revive", fake.revive))
    monkeypatch.setattr(tw, "run_body", run_body)
    with env.owner() as o:
        monkeypatch.setattr(sqlite3, "connect", guard("sqlite3.connect", sqlite3.connect))
        monkeypatch.setattr(socket.socket, "connect", guard("socket.connect", socket.socket.connect))
        monkeypatch.setattr(o, "_owner_write", guard("_owner_write", o._owner_write))
        monkeypatch.setattr(env.core, "_write_json_cache_atomic",
                            guard("cache_write", env.core._write_json_cache_atomic))
        lock = o._owner_lock

        class Lock:
            def acquire(self, *a, **k):
                if active():
                    violations.append(("_owner_lock", ""))
                return lock.acquire(*a, **k)

            def __getattr__(self, name):
                return getattr(lock, name)

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *exc):
                lock.release()

        o._owner_lock = Lock()
        monkeypatch.setattr(builtins, "open", open_guard(builtins.open))
        monkeypatch.setattr(io, "open", open_guard(io.open))
        try:
            answer = cj_send(env, o, cj_full(env.ids), "cell-sweep",
                             block=failure_block() if kind == "embedder_down" else None)
        finally:
            monkeypatch.undo()
            o._owner_lock = lock
    assert answer["status"] == "ok", answer
    assert ran == [CONJECTURE], ran
    assert violations == [], violations


# --- the authorizer (pin 7, pin-now 10) -----------------------------------------------------------------------

#: `_add_conjecture_impl` writes the tables and columns `ask` writes (the node and its edges, the id sequence, the
#: audit row, the vector, the flag and the citation reward with its restamp). The control below measures it.


def test_control_the_hand_list_is_what_the_direct_path_writes(env, monkeypatch):
    """CONTROL for the allowlist cell: the authorizer records the direct path's own statements."""
    seen: set = set()

    def record(action, arg1, arg2, db, trigger):
        if trigger is None:
            if action in VERBS and not _indexed(arg1):
                seen.add((VERBS[action], arg1, arg2 if action == sqlite3.SQLITE_UPDATE else None))
            elif action == sqlite3.SQLITE_SAVEPOINT and arg2 == "engram_use_restamp":
                seen.add(("savepoint", "BEGIN", None))
        return sqlite3.SQLITE_OK

    real = env.core._get_db

    def recording():
        conn = real()
        conn.set_authorizer(record)
        return conn

    for fail, all_embedded in ((0, True), (0, False), (-1, True)):
        env.arm()
        env.set_flag(ABSENT)
        leftover_flag(env.home, all_embedded=all_embedded)
        env.embedder(monkeypatch, fail=fail)
        with monkeypatch.context() as m:
            m.setattr(env.core, "_get_db", recording)
            assert json.loads(env.call(CONJECTURE, env.text(cj_full)))["status"] == "created"
    assert seen == BODY_WRITES, (sorted(seen - BODY_WRITES, key=repr), sorted(BODY_WRITES - seen, key=repr))


def test_pin10_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    builds: `goal_tension`'s list reused (the reward denied); a wider list (a claim or confidence update, a
    delete)."""
    allows = env.eo._tool_write_allows(CONJECTURE)
    env.arm()
    conn = env.core._get_db()
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))]
                   for t in tables if not _indexed(t)}
    finally:
        conn.close()
    admitted = set()
    for table, cols in columns.items():
        for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
            if allows(code, table, None, "main", None):
                admitted.add((VERBS[code], table, None))
        admitted |= {("update", table, c) for c in cols if allows(sqlite3.SQLITE_UPDATE, table, c, "main", None)}
    if allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", env.eo.USE_REWARD_SAVEPOINT, None, None):
        admitted.add(("savepoint", "BEGIN", None))
    assert admitted == BODY_WRITES, (sorted(admitted - BODY_WRITES, key=repr),
                                     sorted(BODY_WRITES - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code
    assert not allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", "another", None, None)


def test_pin10_the_index_tables_are_admitted_exactly_as_measured(env):
    """The authorizer asked about every write on every table of the two indexes, with each trigger and column.
    Wrong builds: a table family admitted by name for this op; no index write admitted."""
    allows = env.eo._tool_write_allows(CONJECTURE)
    env.arm()
    if env.core._VEC_BACKEND_AVAILABLE:
        env.core._db_setup_done_paths.add(str((env.home / "knowledge.db").resolve()))
    conn = env.core._get_db()
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if _indexed(r[0])}
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))] for t in tables}
    finally:
        conn.close()
    assert {"nodes_fts", "nodes_fts_data", "nodes_fts_config"} <= tables
    for extra in ("nodes_fts_vocab", "nodes_fts_content", "vec_nodes_info", "vec_nodes_auxiliary",
                  "vec_nodes_vector_chunks01", "vec_nodes_metadatachunks00"):
        columns.setdefault(extra, ["id"])
    admitted = set()
    for table, cols in columns.items():
        for trigger in (None, "nodes_fts_insert", "another_trigger"):
            for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
                if allows(code, table, None, "main", trigger):
                    admitted.add((VERBS[code], table, None, trigger))
            admitted |= {("update", table, c, trigger) for c in cols
                         if allows(sqlite3.SQLITE_UPDATE, table, c, "main", trigger)}
    expected = {w for w in INDEX_WRITES if w[1] in columns}
    assert admitted == expected, (sorted(admitted - expected, key=repr), sorted(expected - admitted, key=repr))
    for write in INDEX_WRITES:  # never in another database
        code = {v: k for k, v in VERBS.items()}[write[0]]
        assert not allows(code, write[1], write[2], "temp", write[3]), write


@requires_linux_owner
@pytest.mark.parametrize("statement", [
    "UPDATE nodes SET claim = 'changed'",
    "UPDATE nodes SET confidence = 1.0",
    "UPDATE nodes SET trust_tier = 'our_side'",
    "DELETE FROM nodes",
    "DELETE FROM edges",
    "DELETE FROM owner_write_ledger",
    "DELETE FROM nodes_fts",
])
def test_pin10_a_planted_body_is_refused_at_the_statement(env, monkeypatch, statement):
    """Wrong build: the op run with no authorizer, or with a wide one."""
    ran, raised = [], []

    def planted(payload_json, finish):
        conn = env.core._get_db()
        ran.append(True)
        try:
            conn.execute(statement)
        except sqlite3.Error as exc:
            raised.append(str(exc))
            raise
        conn.commit()
        return finish(json.dumps({"status": "created"}))

    env.arm()
    before, indexes = store_rows(env.home), index_rows(env)
    monkeypatch.setattr(tool_writes(), CONJECTURE, planted, raising=False)
    with env.owner() as o:
        answer = cj_send(env, o, cj_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


@requires_linux_owner
def test_pin10_a_value_shaped_like_sql_is_stored_as_data(env):
    """Wrong build: a caller's text formatted into a statement."""
    env.arm()
    text = "x'); DELETE FROM edges; DROP TABLE nodes; --"
    payload = {"claim": text, "basis": text, "context_ids": "o'; DELETE FROM nodes; --",
               "recall_summary": text, "recall_keywords": [text]}
    with env.owner() as o:
        reply = reply_of(cj_send(env, o, payload, "cell-sql"))
    assert reply["claim"] == text
    assert _row(env, reply[CJ_ID])[1:3] == (text, text)
    assert query(env.home, "SELECT COUNT(*) FROM edges")[0][0] > 0
