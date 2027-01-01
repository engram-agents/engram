"""S-4.3 cells for `engram_ask`, part 1 (#5473): the registries and the owner itself, on the wire.

Written BEFORE the implementation. The names asserted here are listed in `_s43_harness`. The points numbered
"pin-now N" are the security seat's points on #5473 (comment 8133049545).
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
from _s41_harness import (ABSENT, FIELD_CLASS_NAMES, SRC, integrity_ok, leaf_paths, ledger_rows,
                          path_matches, query, store_rows, tool_writes, wire)
from _s43_harness import (BLOCK_EPOCH, BLOCK_FAILURE, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, FLAG_KEY,
                          PARAM_BLOCK, PAYLOADS, PLANT, REASON_BLOCK, REASON_DIMENSION, REASON_EPOCH, REASON_NON_FINITE,
                          REASON_TEXT, REFUSALS, REGISTRY, TOOL, block_vector_store, edges_from,
                          BOUNDARY_VECTOR, DIMENSION, NO_DISTANCE_VECTORS, REASON_NORM,
                          env, failure_block, fake_vector, flag_row, full, leftover_flag, other, params, plain,
                          questions, refused_missing, reply_of, send, sha, skip_settle_once, utility, vec_rows)
from test_s41_owner_5437 import _CHILD, with_fault

__all__ = ["env"]  # the module fixture, from the harness


def _nothing_written(env, before):
    assert store_rows(env.home) == before and ledger_rows(env.home, TOOL) == []


def _trigger_free_statements(sql_list):
    return [" ".join(s.split()) for s in sql_list if not s.startswith("--")]


# --- the flag and the fixture (controls) --------------------------------------------------------------------


def test_control_the_creates_flag_is_off_by_default(tmp_path):
    """CONTROL. Mutant: adding the key to DEFAULT_ON."""
    import engramd_owner_flags as flags

    assert FLAG_KEY not in flags.DEFAULT_ON
    config = tmp_path / "config.json"
    assert flags.flag_on(FLAG_KEY, config) is False
    config.write_text("{not json")
    assert flags.flag_on(FLAG_KEY, config) is False


@pytest.mark.parametrize("name,payload", PAYLOADS, ids=[p[0] for p in PAYLOADS])
def test_control_every_payload_creates_one_question(env, name, payload):
    env.arm()
    env.set_flag(ABSENT)
    reply = json.loads(env.call(TOOL, env.text(payload)))
    assert reply["status"] == "created", reply
    assert [q[0] for q in questions(env.home)] == [reply["question_id"]]


@pytest.mark.parametrize("name,payload", REFUSALS, ids=[r[0] for r in REFUSALS])
def test_control_every_refusal_refuses_and_writes_nothing(env, name, payload):
    env.arm()
    env.set_flag(ABSENT)
    before = store_rows(env.home)
    assert "error" in json.loads(env.call(TOOL, env.text(payload)))
    assert store_rows(env.home) == before


# --- registries (pin 1, pin-now 7) --------------------------------------------------------------------------


def test_the_create_registry_holds_ask(env):
    assert TOOL in set(getattr(tool_writes(), REGISTRY))


@requires_linux_owner
def test_pin1_ask_is_a_recording_write_method_with_a_minimal_form(env):
    assert TOOL in env.eo.WRITE_METHODS, f"{TOOL} is not in the owner's WRITE_METHODS"
    assert TOOL in env.lg.RECORDING_OPS, f"{TOOL} is not a recording op"
    assert TOOL in env.lg.MINIMAL_FORMS, f"{TOOL} has no minimal reply form"
    env.arm()
    with env.owner() as o:
        assert TOOL in o._methods and o._method_kinds.get(TOOL) == "write"


def test_b_ask_has_a_retry_class_and_a_read_tool(env):
    """Failure-shape cell b: a second run creates a second question. Mutant: declared `converges`."""
    tw = tool_writes()
    assert TOOL in tw.RETRY_CLASSES, TOOL
    assert tw.retry_class(TOOL, full(env.ids)) == "appends"
    assert tw.READ_TOOLS[TOOL] == "engram_inspect"


#: pin-now 7: the class of each reply key of `ask`.
ASK_CLASSES = {"status": "scalar", "question_id": "scalar", "question": "echo", "message": "echo",
               "category": "echo", "lacks": "echo", "bears_on": "echo", "context_nodes": "echo"}


def test_pin7_each_reply_field_has_the_class_the_security_read_gives(env):
    """`context_nodes` must be an echo: it repeats whatever the caller typed, a text that names no node included.
    `embedding_failure.detail` is never a stored scalar. Mutant: `context_nodes` declared scalar ("they are
    ids")."""
    declared = tool_writes().REPLY_FIELDS[TOOL]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for key, cls in ASK_CLASSES.items():
        assert declared.get(key) == cls, (key, declared.get(key), cls)
    covering = [p for p in declared if path_matches(p, "embedding_failure.detail")]
    assert covering and declared[max(covering, key=len)] != "scalar", declared


def test_pin7_every_leaf_of_every_reply_is_declared(env, monkeypatch):
    """The field walk, over the success replies and the two failure blocks. Mutant: an undeclared field."""
    declared = tool_writes().REPLY_FIELDS[TOOL]
    seen = []
    for kind in ("good", "embedder_down", "store_failed"):
        for _name, payload in PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
            if kind == "store_failed":
                block_vector_store(env.home)
            reply = json.loads(env.call(TOOL, env.text(payload)))
            assert ("embedding_failure" in reply) == (kind != "good"), (kind, reply)
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


def test_c6_ask_has_no_post_commit_part(env):
    """`ask` rebuilds no cache and resets no counter after its commit. Mutant: a copied post-commit entry."""
    tw = tool_writes()
    assert TOOL in set(getattr(tw, REGISTRY)) and TOOL not in tw.POST_COMMIT_TOOLS


# --- parameters (pin 2, pin 7, pin-now 4 and 9) -------------------------------------------------------------


def _failure_with(**changes) -> dict:
    return {BLOCK_FAILURE: {**failure_block()[BLOCK_FAILURE], **changes}}


FAILURE_KEYS = ("detail", "revive_attempted_at", "revive_result", "next_revive_not_before")


def _failure_without(key) -> dict:
    return {BLOCK_FAILURE: {k: v for k, v in failure_block()[BLOCK_FAILURE].items() if k != key}}


BAD_PARAMS = {
    "extra_key": lambda p: p.update(caller="someone"),
    "session_field": lambda p: p.update(session_id="cell-session"),
    "preallocated_id": lambda p: p.update(node_id="cell-preallocated"),
    "no_request_id": lambda p: p.pop("request_id"),
    "long_request_id": lambda p: p.update(request_id="r" * 129),
    "payload_not_str": lambda p: p.update(payload_json={"question": "x"}),
    "no_block": lambda p: p.pop(PARAM_BLOCK),
    "block_not_a_dict": lambda p: p.update({PARAM_BLOCK: "a vector"}),
    "block_empty": lambda p: p.update({PARAM_BLOCK: {}}),
    "block_two_kinds": lambda p: p.update({PARAM_BLOCK: {**p[PARAM_BLOCK], BLOCK_SKIPPED: True}}),
    "block_session_field": lambda p: p.update({PARAM_BLOCK: {**p[PARAM_BLOCK], "session_id": "cell-session"}}),
    "failure_not_a_dict": lambda p: p.update({PARAM_BLOCK: {BLOCK_FAILURE: f"{PLANT}-down"}}),
    "failure_unknown_key": lambda p: p.update({PARAM_BLOCK: _failure_with(session_id="cell-session")}),
    "failure_detail_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(detail={"text": f"{PLANT}-down"})}),
    "failure_revive_result_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(revive_result=7)}),
    "failure_attempted_at_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(revive_attempted_at=[PLANT])}),
    "failure_not_before_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(next_revive_not_before={})}),
    "block_computed_and_failure": lambda p: p.update({PARAM_BLOCK: {**p[PARAM_BLOCK], **failure_block()}}),
    "block_failure_and_skipped": lambda p: p.update({PARAM_BLOCK: {**failure_block(), BLOCK_SKIPPED: True}}),
    "failure_empty": lambda p: p.update({PARAM_BLOCK: {BLOCK_FAILURE: {}}}),
    "vector_not_a_list": lambda p: p[PARAM_BLOCK].update({BLOCK_VECTOR: ",".join(["0.5"] * 384)}),
    **{f"failure_without_{key}": (lambda p, key=key: p.update({PARAM_BLOCK: _failure_without(key)}))
       for key in FAILURE_KEYS},
    **{f"failure_null_{key}": (lambda p, key=key: p.update({PARAM_BLOCK: _failure_with(**{key: None})}))
       for key in FAILURE_KEYS},
}


@requires_linux_owner
@pytest.mark.parametrize("bad", sorted(BAD_PARAMS))
def test_pin2_bad_params_are_refused_and_leave_no_row(env, bad):
    """The params are exactly {payload_json, request_id, embedding}. Anything else is `rejected` before the store
    is touched, and the same id with good params then runs. Mutant: unknown keys ignored."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        p = params(env.text(full), env.block(full(env.ids)), "cell-bad")
        BAD_PARAMS[bad](p)
        refused = wire(o, TOOL, p, "cell-bad")
        assert refused["status"] == "rejected" and refused["reason"] != "unknown_operation", refused
        if bad == "no_block" or bad.startswith(("block_", "failure_", "vector_")):
            assert refused["reason"] == REASON_BLOCK, refused
        _nothing_written(env, before)
        assert send(env, o, full(env.ids), "cell-bad")["status"] == "ok"


@requires_linux_owner
@pytest.mark.parametrize("key", ["home", "db_path", "node_id", "id", "session_id", "session_key", FLAG_KEY])
def test_pin9_a_direct_owner_call_with_an_unknown_payload_field_is_refused(env, key):
    """The body re-checks the closed field set. Mutant: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        payload = {**plain(env.ids), key: "/tmp/elsewhere"}
        reply = reply_of(send(env, o, payload, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload", REFUSALS, ids=[r[0] for r in REFUSALS])
def test_pin6_a_refusal_leaves_no_row_no_id_and_no_flag_change(env, name, payload):
    """A refusal of the body, sent with a vector: nothing changes, the id sequence included. The SAME id with a
    corrected payload then succeeds. Named mutant 'insert the id, then write': the corrected retry is refused."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        bad = payload(env.ids)
        reply = reply_of(send(env, o, bad, "cell-refused"))
        assert "error" in reply, reply
        _nothing_written(env, before)
        assert reply_of(send(env, o, full(env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
def test_c11_a_refused_call_with_a_failed_embedder_writes_no_flag(env):
    """C11. The failure travels with a call the body refuses: the flag row is byte-identical. Mutant: the flag
    written from the block before the body runs."""
    for prepare in (lambda home: None, lambda home: leftover_flag(home, "per-node-failures (cell)")):
        env.arm()
        prepare(env.home)
        before, flag = store_rows(env.home), flag_row(env.home)
        with env.owner() as o:
            reply = reply_of(send(env, o, refused_missing(env.ids), "cell-c11", block=failure_block()))
        assert "error" in reply, reply
        assert flag_row(env.home) == flag
        _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("key", ["revive_result", "revive_attempted_at", "next_revive_not_before"])
def test_pin5_free_text_in_a_stored_failure_field_is_refused(env, key):
    """These three failure fields are stored in the write ledger and repeated in the reply: a result outside the
    closed set, or a time that is no timestamp, is refused before any write. Mutants: that field's check left out."""
    env.arm()
    text = f"{PLANT}-free text from the caller"
    before = store_rows(env.home)
    with env.owner() as o:
        answer = send(env, o, full(env.ids), "cell-free-text", block=_failure_with(**{key: text}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_BLOCK, answer
    assert text not in json.dumps(answer), answer
    assert text not in repr(ledger_rows(env.home, TOOL))
    _nothing_written(env, before)


# --- the vector (C2, C7, C8) ---------------------------------------------------------------------------------


def _bad_vector(kind):
    good = fake_vector("x")
    return {"short": good[:-1], "long": good + [0.5], "empty": [], "nan": [math.nan] + good[1:],
            "inf": good[:-1] + [math.inf], "bool": [True] + good[1:], "string": ["0.5"] + good[1:]}[kind]


@requires_linux_owner
@pytest.mark.parametrize("kind,reason", [("short", REASON_DIMENSION), ("long", REASON_DIMENSION),
                                         ("empty", REASON_DIMENSION), ("nan", REASON_NON_FINITE),
                                         ("inf", REASON_NON_FINITE), ("bool", None), ("string", None)])
def test_c2_a_bad_vector_is_refused_before_any_write(env, kind, reason):
    """No node, no edge, no ledger row, no flag change, no id used. Mutant: the vector stored as sent."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = full(env.ids)
        answer = send(env, o, payload, "cell-vector",
                      block=env.block(payload, **{BLOCK_VECTOR: _bad_vector(kind)}))
    assert answer["status"] == "rejected", answer
    assert answer["reason"] == (reason or "invalid_params"), answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(NO_DISTANCE_VECTORS))
def test_b1_a_vector_with_no_knn_distance_is_refused_before_any_write(env, kind):
    """One such row turns off semantic recall for the whole store. No node, no edge, no ledger row. Mutant: a
    check of the dimension and of each element only."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = full(env.ids)
        answer = send(env, o, payload, "cell-norm",
                      block=env.block(payload, **{BLOCK_VECTOR: NO_DISTANCE_VECTORS[kind]}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_NORM, answer
    assert answer.get("remedy"), answer
    _nothing_written(env, before)


@requires_linux_owner
def test_b1_a_vector_at_the_norm_boundary_is_accepted(env):
    """CONTROL for the refusal above: a squared norm just inside the float32 maximum is a usable vector."""
    squared = math.fsum(x * x for x in BOUNDARY_VECTOR)
    assert 0.99 * 3.4028234663852886e38 < squared <= 3.4028234663852886e38
    env.arm()
    with env.owner() as o:
        payload = full(env.ids)
        reply = reply_of(send(env, o, payload, "cell-boundary",
                              block=env.block(payload, **{BLOCK_VECTOR: BOUNDARY_VECTOR})))
    assert reply["status"] == "created", reply
    assert json.loads(questions(env.home)[0][2]) == BOUNDARY_VECTOR


WRONG_TEXTS = {
    "stripped": lambda p: p["question"].strip(),
    "with_context": lambda p: f"{p['question']} {p['context_ids']}",
    "empty": lambda p: "",
}


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(WRONG_TEXTS))
def test_c7_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, kind):
    """C7. The vector and its hash are of a text that is not the row's. Mutant: the owner trusts the hash it was
    sent (accepts), or refuses after committing the node."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = full(env.ids)
        text = WRONG_TEXTS[kind](payload)
        answer = send(env, o, payload, "cell-text",
                      block=env.block(payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        assert answer.get("remedy"), answer
        _nothing_written(env, before)
        assert send(env, o, payload, "cell-text")["status"] == "ok"


@requires_linux_owner
def test_c7_the_owner_builds_the_text_from_the_inserted_row(env, monkeypatch):
    """The row-side text function answers something else in the owner's thread only. The owner must see that and
    refuse. Mutant: the owner hashes the request's own `question` and never reads the row."""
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
        answer = send(env, o, full(env.ids), "cell-row")
    assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, (answer, called)
    assert called, "the owner never built the text from the row"
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("field,value", [("model", f"{PLANT}-other-model"), ("dimension", 768),
                                         ("normalisation", "unit-length")])
def test_c8_a_vector_of_another_epoch_is_refused_by_name(env, field, value):
    """C8. The reply names the refusal and says what to do next, without echoing what was sent. Mutant: only the
    vector's length is checked."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = full(env.ids)
        epoch = {**env.epoch(), field: value}
        answer = send(env, o, payload, "cell-epoch", block=env.block(payload, **{BLOCK_EPOCH: epoch}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    assert answer.get("remedy") and PLANT not in json.dumps(answer), answer
    _nothing_written(env, before)


@requires_linux_owner
def test_c8_the_epoch_is_checked_against_the_config_of_the_served_store(env):
    """The store's configured model changes; a vector of the OLD model is refused. Mutant: the owner compares
    with the default model."""
    env.arm()
    old = env.block(full(env.ids))
    path = env.home / "config.json"
    cfg = json.loads(path.read_text())
    cfg["embedding"] = {"model": "cell-new-model"}
    path.write_text(json.dumps(cfg), encoding="utf-8")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = send(env, o, full(env.ids), "cell-config", block=old)
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    _nothing_written(env, before)


@requires_linux_owner
def test_c2_a_good_vector_is_stored_as_sent_with_its_mirror(env):
    """Mutant: the node written with a NULL embedding on the owner path."""
    env.arm()
    with env.owner() as o:
        payload = full(env.ids)
        reply = reply_of(send(env, o, payload, "cell-good"))
    [(node_id, claim, stored)] = questions(env.home)
    assert node_id == reply["question_id"] and claim == payload["question"]
    assert json.loads(stored) == fake_vector(payload["question"])
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


# --- one transaction (design cells 1 and 2, C4) ---------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "leftover_flag", "embedder_down"])
def test_c4_every_write_is_between_begin_immediate_and_the_one_commit(env, kind):
    """C4, C3, C10: `BEGIN IMMEDIATE` before the first read; the id allocation, the node, the edges, the vector,
    the restore flag and the ledger row all before the one COMMIT. Mutants: an id allocated outside the
    transaction; the flag written in a second one."""
    env.arm()
    if kind == "leftover_flag":
        leftover_flag(env.home)
    seen: list = []
    with env.owner() as o:
        o._owner_conn.set_trace_callback(seen.append)
        answer = send(env, o, full(env.ids), "cell-trace",
                      block=failure_block() if kind == "embedder_down" else None)
        o._owner_conn.set_trace_callback(None)
    assert answer["status"] == "ok", answer
    sql = _trigger_free_statements(seen)
    begin = next((n for n, s in enumerate(sql) if s.upper().startswith("BEGIN IMMEDIATE")), None)
    assert begin is not None, sql
    assert not [s for s in sql[:begin] if " nodes" in s or " sequences" in s], sql[:begin]
    commit = next(n for n in range(begin, len(sql)) if sql[n].upper().startswith("COMMIT"))

    def at(fragment):
        return [n for n, s in enumerate(sql) if fragment in s]

    needed = ["INSERT INTO sequences", "INSERT INTO nodes", "INSERT INTO edges", "INSERT INTO edit_history",
              "INSERT INTO owner_write_ledger"]
    if kind != "embedder_down":
        needed.append("SET embedding")
    if kind != "good":
        needed.append("INSERT INTO embedding_restore_state")
    for fragment in needed:
        found = at(fragment)
        assert found and all(begin < n < commit for n in found), (fragment, found, begin, commit)


#: a fault here may be absorbed: it costs the vector, its flag or the restamp, never part of the write.
VECTOR_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh",
                "engram_use_restamp")


@requires_linux_owner
def test_2_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Design cell 2. Each statement of the transaction fails in turn, on a fresh copy: either nothing changed and
    there is no ledger row, or (vector steps only) the whole question was written. Mutant: a body whose first half
    commits on its own."""
    payload = full(env.ids)
    for n in range(1, 300):
        env.arm()
        before = store_rows(env.home)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 5, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, TOOL) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in VECTOR_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = questions(env.home)
        assert len(edges_from(env.home, node_id)) == 4 and len(ledger_rows(env.home, TOOL)) == 1, (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_2_a_failed_commit_leaves_the_store_as_it_was(env):
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = send(env, o, full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)


@requires_linux_owner
def test_c4_creators_at_once_get_different_ids(env):
    """Eight requests at once, each with its own request id: eight nodes, eight ids."""
    env.arm()
    count, answers = 8, {}
    with env.owner() as o:
        payloads = {n: {"question": f"question number {n}?"} for n in range(count)}
        blocks = {n: env.block(p) for n, p in payloads.items()}

        def run(n):
            for _ in range(20):
                answers[n] = send(env, o, payloads[n], f"cell-many-{n}", block=blocks[n])
                if answers[n].get("reason") != "busy":
                    return

        threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    ids = [reply_of(answers[n])["question_id"] for n in range(count)]
    assert len(set(ids)) == count and sorted(q[0] for q in questions(env.home)) == sorted(ids), ids


# --- replay (C1, C9, design cell 0, pin 2, pin-now 2) ------------------------------------------------------------


@requires_linux_owner
def test_c1_a_replay_on_the_wire_creates_nothing_and_answers_the_same_id(env):
    """C1. Same id, same payload: same node id, one node more than before, one set of edges, one reward.
    Mutant: a replay that re-inserts."""
    env.arm()
    cited = env.ids["o0"]
    q0 = utility(env.home, cited)
    with env.owner() as o:
        fresh = send(env, o, full(env.ids), "cell-replay")
        after, rewarded = store_rows(env.home), utility(env.home, cited)
        replay = send(env, o, full(env.ids), "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    [(node_id, _claim, _emb)] = questions(env.home)
    assert node_id == reply_of(fresh)["question_id"]
    assert edges_from(env.home, node_id) == sorted(
        [(env.ids["o0"], "about"), (env.ids["o1"], "about"), (env.ids["o2"], "bears_on"),
         (env.ids["o3"], "bears_on")])
    assert rewarded > q0 and utility(env.home, cited) == rewarded
    assert store_rows(env.home) == after and len(ledger_rows(env.home, TOOL)) == 1


def _nudged(vector):
    return [math.nextafter(vector[0], 2.0)] + vector[1:]


RESENT_BLOCKS = {
    "one_bit": lambda env, b: {**b, BLOCK_VECTOR: _nudged(b[BLOCK_VECTOR])},
    "another_text_hash": lambda env, b: {**b, BLOCK_SHA: sha("something else")},
    "another_model": lambda env, b: {**b, BLOCK_EPOCH: {**b[BLOCK_EPOCH], "model": "cell-model"}},
    "wrong_dimension": lambda env, b: {**b, BLOCK_VECTOR: b[BLOCK_VECTOR][:-1]},
    "embedder_now_down": lambda env, b: failure_block(),
    "embedder_now_absent": lambda env, b: {BLOCK_SKIPPED: True},
}


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(RESENT_BLOCKS))
def test_c9_replay_is_decided_before_any_vector_check(env, kind):
    """C9 and pin-now 2. The server-computed block is not in the digest and is not compared on a replay. Mutants:
    the block in the digest (`request_id_reused`); the vector checked before the ledger lookup (refused)."""
    env.arm()
    payload = full(env.ids)
    with env.owner() as o:
        block = env.block(payload)
        fresh = send(env, o, payload, "cell-bit", block=block)
        stored = store_rows(env.home)
        replay = send(env, o, payload, "cell-bit", block=RESENT_BLOCKS[kind](env, block))
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert store_rows(env.home) == stored and len(ledger_rows(env.home, TOOL)) == 1


@requires_linux_owner
def test_c9_a_replay_after_the_stores_model_changed_is_replayed(env):
    env.arm()
    payload = full(env.ids)
    with env.owner() as o:
        block = env.block(payload)
        send(env, o, payload, "cell-model-change", block=block)
        path = env.home / "config.json"
        cfg = json.loads(path.read_text())
        cfg["embedding"] = {"model": "cell-new-model"}
        path.write_text(json.dumps(cfg), encoding="utf-8")
        replay = send(env, o, payload, "cell-model-change", block=block)
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert len(questions(env.home)) == 1


@requires_linux_owner
def test_c_a_resend_with_a_good_vector_still_reports_the_failed_embedder(env):
    """The first call came with a failed embedder, the resend carries a good vector (a direct caller can). Nothing
    is written and the reply still says the embedding failed; the exception's text, not stored, may be left out.
    Mutant: the outcome taken from the resent block."""
    env.arm()
    payload = full(env.ids)
    with env.owner() as o:
        fresh = reply_of(send(env, o, payload, "cell-then-good", block=failure_block()))
        stored = store_rows(env.home)
        answer = send(env, o, payload, "cell-then-good")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    replay = reply_of(answer)
    was, now = fresh.pop("embedding_failure"), replay.pop("embedding_failure", None)
    assert now is not None, "the replay dropped the embedding failure"
    for key in ("status", "revive_attempted_at", "revive_result", "next_revive_not_before", "message"):
        assert now.get(key) == was[key], (key, now)
    assert replay == fresh
    assert store_rows(env.home) == stored and len(ledger_rows(env.home, TOOL)) == 1
    [(_node, _claim, vector)] = questions(env.home)
    assert vector is None


CHANGES = {
    "question": lambda p: {**p, "question": p["question"] + " "},
    "context_ids": lambda p: {**p, "context_ids": p["context_ids"].replace(" ", "")},
    "category": lambda p: {**p, "category": "design"},
    "lacks": lambda p: {**p, "lacks": "implementation"},
    "bears_on": lambda p: {**p, "bears_on": p["bears_on"].replace(" ", "")},
    "field_dropped": lambda p: {k: v for k, v in p.items() if k != "lacks"},
}


@requires_linux_owner
@pytest.mark.parametrize("field", sorted(CHANGES))
def test_d_the_same_id_with_any_changed_param_is_request_id_reused(env, field):
    """Design cell 0 (d). Sent with the FIRST call's block, so only the payload differs. Mutants: a digest over
    normalised values; a digest over some of the fields."""
    env.arm()
    payload = full(env.ids)
    with env.owner() as o:
        block = env.block(payload)
        send(env, o, payload, "cell-reuse", block=block)
        stored, rows = store_rows(env.home), ledger_rows(env.home, TOOL)
        reused = send(env, o, CHANGES[field](payload), "cell-reuse", block=block)
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert PLANT not in json.dumps(reused), reused
    assert store_rows(env.home) == stored and ledger_rows(env.home, TOOL) == rows


@requires_linux_owner
def test_d_the_same_id_on_ask_and_another_op_both_succeed(env):
    env.arm()
    edge = {"source_id": env.ids["o6"], "target_id": env.ids["lesson"], "relation": "exemplifies"}
    with env.owner() as o:
        first = send(env, o, full(env.ids), "cell-two")
        second = wire(o, "engram_add_edge", {"payload_json": json.dumps(edge), "request_id": "cell-two"}, "cell-two")
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    assert len(ledger_rows(env.home, TOOL)) == 1 and len(ledger_rows(env.home, "engram_add_edge")) == 1


@requires_linux_owner
def test_pin2_the_digest_is_over_the_params_without_the_id_or_the_block(env):
    env.arm()
    payload = full(env.ids)
    with env.owner() as o:
        send(env, o, payload, "cell-digest")
    assert [r["params_digest"] for r in ledger_rows(env.home, TOOL)] == [
        env.lg.params_digest({"payload_json": json.dumps(payload)})]


@requires_linux_owner
def test_pin8_the_row_holds_no_free_text_and_replay_carries_it(env):
    """A planted text in the question and in `context_ids` is in no ledger column, and in the fresh reply and the
    replay. Mutant: the whole reply stored."""
    env.arm()
    payload = full(env.ids)
    with env.owner() as o:
        fresh = reply_of(send(env, o, payload, "cell-text-row"))
        replay = reply_of(send(env, o, payload, "cell-text-row"))
    rows = ledger_rows(env.home, TOOL)
    assert len(rows) == 1 and PLANT not in repr(rows), rows
    for reply in (fresh, replay):
        assert reply["question"] == payload["question"]
        assert f"{PLANT}-no-such-node" in reply["context_nodes"], reply


@requires_linux_owner
def test_c3_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    """`embedding_failure.detail` is an exception's text: in the reply and the replay, in no ledger column.
    Mutants: the block stored with the row; the block dropped on replay."""
    env.arm()
    payload, block = full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(send(env, o, payload, "cell-down", block=block))
        replay = reply_of(send(env, o, payload, "cell-down", block=block))
    assert fresh["embedding_failure"]["detail"] == block[BLOCK_FAILURE]["detail"], fresh
    assert "embedder down" in fresh["embedding_failure"]["message"]
    assert replay == fresh
    assert PLANT not in repr(ledger_rows(env.home, TOOL))
    [(_node, _claim, stored)] = questions(env.home)
    assert stored is None and flag_row(env.home)[0][2].startswith("write-embed-failed")


@requires_linux_owner
def test_k_a_very_large_call_still_has_a_stored_reply(env):
    """Design cell 0 (k): no free text in the row, so the minimal form fits whatever the caller typed. Mutant: an
    echo field stored."""
    env.arm()
    payload = {"question": "long " * 6000, "context_ids": ",".join(f"{PLANT}-{n}" for n in range(2000))}
    with env.owner() as o:
        fresh = reply_of(send(env, o, payload, "cell-large"))
        replay = reply_of(send(env, o, payload, "cell-large"))
    [row] = ledger_rows(env.home, TOOL)
    assert row["reply"] is not None and len(row["reply"]) <= env.lg.LEDGER_REPLY_CAP_BYTES
    assert replay == fresh


@requires_linux_owner
def test_f_a_reply_over_the_cap_replays_as_a_refusal(env, monkeypatch):
    env.arm()
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.owner() as o:
        assert reply_of(send(env, o, full(env.ids), "cell-cap"))["status"] == "created"
        stored = store_rows(env.home)
        replay = send(env, o, full(env.ids), "cell-cap")
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert ledger_rows(env.home, TOOL)[0]["reply"] is None and store_rows(env.home) == stored


@requires_linux_owner
def test_a_owner_killed_after_commit_then_retried_applies_once(env):
    """C1 and design cell 0 (a), in a real owner process: killed after COMMIT, before any verdict; the retry with
    the same id reports committed-but-unverified and creates nothing."""
    env.arm()
    cited = env.ids["o0"]
    before, q0 = store_rows(env.home), utility(env.home, cited)
    payload = full(env.ids)
    block = env.block(payload)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(env.home), "after_commit"],
                            env=dict(os.environ, ENGRAM_HOME=str(env.home)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(env.home)})
        try:
            answer = send(env, target, payload, "cell-kill", block=block)
        except (ConnectionError, OSError):
            pass
        else:
            raise AssertionError(f"the child owner answered instead of dying: {answer}")
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)
    applied, rewarded = store_rows(env.home), utility(env.home, cited)
    assert applied != before, "the write did not commit before the kill"
    with env.owner() as o:
        answer = send(env, o, payload, "cell-kill", block=block)
    assert answer.get("commit") == "committed_unverified", answer
    assert answer["status"] == "ok" and answer.get("verdict") == "indeterminate", answer
    assert reply_of(answer)["question_id"] == questions(env.home)[0][0], answer
    assert [r["verdict"] for r in ledger_rows(env.home, TOOL)] == ["pending"], "the replay settled the row"
    assert store_rows(env.home) == applied and len(questions(env.home)) == 1
    assert rewarded > q0 and utility(env.home, cited) == rewarded
    assert len(ledger_rows(env.home, TOOL)) == 1


def _edge_params(env):
    edge = {"source_id": env.ids["o6"], "target_id": env.ids["lesson"], "relation": "exemplifies"}
    return {"payload_json": json.dumps(edge)}


OTHER_WRITES = {
    "engram_add_edge": _edge_params,
    "use_reward": lambda env: {"node_ids": [env.ids["o0"]], "action": "mention"},
}


@requires_linux_owner
@pytest.mark.parametrize("method", sorted(OTHER_WRITES))
def test_control_a_pending_replay_of_another_write_stays_a_refusal(env, monkeypatch, method):
    """CONTROL (green today). Only the create tools answer `ok` on a pending replay: a reader of another write's
    `ok` need not look at `verdict`. Mutant: the pending branch dropped for every op."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        p = {**OTHER_WRITES[method](env), "request_id": "cell-other"}
        first = wire(o, method, p, "cell-other")
        assert first["status"] == "ok", first
        replay = wire(o, method, p, "cell-other")
    assert replay["status"] == "rejected" and replay["reason"] == "readback_mismatch", replay
    assert replay["commit"] == "committed_unverified", replay
    assert [r["verdict"] for r in ledger_rows(env.home, method)] == ["pending"]


# --- the pending replay of a create (security read, comment 8134005979) ---------------------------------------


@requires_linux_owner
def test_w1_the_id_of_a_pending_replay_is_the_one_in_its_own_row(env, monkeypatch):
    """Condition 1. Another question is created between the call and its resend: the replay names the FIRST one.
    Mutant: an id looked up in the store at replay time (the newest question)."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        first = reply_of(send(env, o, full(env.ids), "cell-own-id"))
        later = reply_of(send(env, o, other(env.ids), "cell-later"))
        answer = send(env, o, full(env.ids), "cell-own-id")
    assert answer["status"] == "ok" and answer["verdict"] == "indeterminate", answer
    assert reply_of(answer)["question_id"] == first["question_id"] != later["question_id"], answer


@requires_linux_owner
def test_w1_a_pending_row_still_refuses_another_payload(env, monkeypatch):
    """Condition 1. The digest is checked first: a pending row hands no id to a different call. Mutant: the pending
    branch taken before the digest comparison."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        send(env, o, full(env.ids), "cell-pending-reuse")
        stored, rows = store_rows(env.home), ledger_rows(env.home, TOOL)
        assert [r["verdict"] for r in rows] == ["pending"]
        reused = send(env, o, other(env.ids), "cell-pending-reuse")
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert "qu_" not in json.dumps(reused), reused
    assert store_rows(env.home) == stored and ledger_rows(env.home, TOOL) == rows


@requires_linux_owner
def test_w2_a_pending_replay_commits_nothing(env, monkeypatch):
    """Condition 2. A connection held open across the resend sees no commit at all; the store and the one row are
    as they were and the verdict is still `pending`. Mutants: the replay settling the row; any write on replay."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        send(env, o, full(env.ids), "cell-read-only")
        stored, rows = store_rows(env.home), ledger_rows(env.home, TOOL)
        watch = sqlite3.connect(str(env.home / "knowledge.db"))
        try:
            version = watch.execute("PRAGMA data_version").fetchone()[0]
            answer = send(env, o, full(env.ids), "cell-read-only")
            after = watch.execute("PRAGMA data_version").fetchone()[0]
        finally:
            watch.close()
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    assert after == version, "the replay committed something"
    assert store_rows(env.home) == stored and ledger_rows(env.home, TOOL) == rows
    assert [r["verdict"] for r in rows] == ["pending"]


# --- read-back before ack (design cell 1) ------------------------------------------------------------------------

UNDONE = {
    "node_gone": "DELETE FROM nodes WHERE type = 'question'",
    "claim_blank": "UPDATE nodes SET claim = '' WHERE type = 'question'",
    "bears_on_gone": "DELETE FROM edges WHERE relation = 'bears_on' AND source_id IN "
                     "(SELECT id FROM nodes WHERE type = 'question')",
    "context_gone": "DELETE FROM edges WHERE relation = 'about' AND source_id IN "
                    "(SELECT id FROM nodes WHERE type = 'question')",
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(UNDONE))
def test_1_a_write_that_does_not_read_back_is_not_durable(env, monkeypatch, name):
    """The fresh connection sees one piece of the write gone. Mutant: no fresh-connection read, or one that looks
    at nothing the call created, or only for the row (`claim_blank`: today's check catches an empty claim)."""
    env.arm()
    real = env.eo.EngramdOwner._ledger_fresh_connection
    undone = []
    home = env.home

    def tampered(self):
        if not undone:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            try:
                if conn.execute("SELECT 1 FROM nodes WHERE type = 'question'").fetchone():
                    conn.execute(UNDONE[name])
                    conn.commit()
                    undone.append(name)
            finally:
                conn.close()
        return real(self)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", tampered)
    with env.owner() as o:
        answer = send(env, o, full(env.ids), "cell-readback")
    assert undone and answer["status"] == "ok" and answer["verdict"] != "durable", (undone, answer)


# --- the body inside the owner's lock (pin-now 6 and 8) -----------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "embedder_down", "leftover_flag"])
def test_pin8_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch, kind):
    """While the body runs under the owner's lock: no store connection of its own, no socket connect, no second
    `_owner_write` or lock acquire, no embedder call, and no file opened under the home except config.json.
    Mutant: today's `verify_write_durability` run inside the body (it connects to the store)."""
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
            answer = send(env, o, full(env.ids), "cell-sweep",
                          block=failure_block() if kind == "embedder_down" else None)
        finally:
            monkeypatch.undo()
            o._owner_lock = lock
    assert answer["status"] == "ok", answer
    assert ran == [TOOL], ran
    assert violations == [], violations


# --- the authorizer (pin 7, pin-now 10) -----------------------------------------------------------------------

#: What `_ask_impl` writes, by hand: the statements of the body, `_stamp_new_node`, the reward and the flag.
#: Triggers, the text index and the vector tables are left out. The control below measures the same set.
FLAG_COLUMNS = ("not_fully_restored", "null_count", "cause", "updated_at")
BODY_WRITES = (
    {("insert", t, None) for t in ("nodes", "edges", "edit_history", "sequences", "embedding_restore_state")}
    | {("update", "sequences", "last_num")}
    | {("update", "nodes", c) for c in ("importance_base", "importance_score", "recall_turn", "embedding",
                                         "utility_score")}
    | {("update", "embedding_restore_state", c) for c in FLAG_COLUMNS}
    | {("savepoint", "BEGIN", None)})
VERBS = {sqlite3.SQLITE_INSERT: "insert", sqlite3.SQLITE_DELETE: "delete", sqlite3.SQLITE_UPDATE: "update"}


def _indexed(table):
    return table.startswith(("vec_", "nodes_fts", "sqlite_"))


def test_control_the_hand_list_is_what_the_direct_path_writes(env, monkeypatch):
    """CONTROL for the allowlist cell: the authorizer records the direct path's own statements, over the calls
    that reach every branch (a good write that clears a flag, one that rewrites it, one with the embedder
    down)."""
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
            assert json.loads(env.call(TOOL, env.text(full)))["status"] == "created"
    assert seen == BODY_WRITES, (sorted(seen - BODY_WRITES, key=repr), sorted(BODY_WRITES - seen, key=repr))


def test_pin10_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """The owner's authorizer for `ask`, asked about every insert, delete and column update the store's schema
    allows. Mutant: the list widened (a node's claim or trust tier, a delete) or narrowed."""
    allows = env.eo._tool_write_allows(TOOL)
    env.arm()
    conn = env.core._get_db()
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))]
                   for t in tables if not _indexed(t)}
    finally:
        conn.close()
    assert {"nodes", "edges", "sequences", "embedding_restore_state"} <= set(columns)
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


@requires_linux_owner
@pytest.mark.parametrize("statement", [
    "UPDATE nodes SET claim = 'changed'",
    "UPDATE nodes SET trust_tier = 'our_side'",
    "DELETE FROM nodes",
    "DELETE FROM edges",
    "DELETE FROM owner_write_ledger",
    "DROP TABLE sequences",
    "DELETE FROM nodes_fts",
    "DELETE FROM nodes_fts_data",
    "DELETE FROM nodes_fts_idx",
    "DELETE FROM nodes_fts_docsize",
    "UPDATE nodes_fts_config SET v = v",
    "INSERT INTO nodes_fts_data VALUES (999999999, x'00')",
    "INSERT INTO nodes_fts(nodes_fts) VALUES ('delete-all')",
    "DELETE FROM vec_nodes_rowids",
    "DELETE FROM vec_nodes_chunks",
    "DELETE FROM vec_nodes_vector_chunks00",
    "UPDATE vec_nodes_rowids SET id = id",
    # admitted by name for vec0's own insert, so only defensive mode stops these
    "UPDATE vec_nodes_rowids SET chunk_id = 0",
    "INSERT INTO vec_nodes_rowids (id) VALUES ('cell-planted')",
    "INSERT INTO vec_nodes_chunks (size, validity, rowids) VALUES (1024, x'00', x'00')",
])
def test_pin10_a_planted_body_is_refused_at_the_statement(env, monkeypatch, statement):
    """The authorizer shape, driven through the op. The statement ITSELF must raise: a planted body is refused
    for other reasons too (its reply names no id), so the op's answer alone would not say."""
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
    if " vec_" in statement and not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")
    before, indexes = store_rows(env.home), index_rows(env)
    monkeypatch.setattr(tool_writes(), TOOL, planted, raising=False)
    with env.owner() as o:
        answer = send(env, o, plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


def index_rows(env) -> dict:
    """Every row of the text index's and the vector mirror's shadow tables."""
    if env.core._VEC_BACKEND_AVAILABLE:
        env.core._db_setup_done_paths.add(str((env.home / "knowledge.db").resolve()))
    conn = env.core._get_db()
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND (name LIKE 'nodes\\_fts\\_%' ESCAPE '\\' "
            "OR name LIKE 'vec\\_nodes\\_%' ESCAPE '\\') ORDER BY name")]
        return {n: sorted((repr(tuple(r)) for r in conn.execute(f"SELECT * FROM {n}"))) for n in names}
    finally:
        conn.close()


#: What the create's own statements write in the text index and the vector mirror, by hand, as
#: (verb, table, column, trigger). The measuring cell below records the same set on the owner.
TEXT_INDEX_WRITES = (
    {("insert", "nodes_fts", None, "nodes_fts_insert")}
    | {("insert", t, None, None) for t in ("nodes_fts_data", "nodes_fts_idx", "nodes_fts_docsize")}
    # a segment merge: the sixteenth small segment of a level makes FTS5 rewrite them as one
    | {("delete", t, None, None) for t in ("nodes_fts_data", "nodes_fts_idx")})
VECTOR_WRITES = (
    {("insert", t, None, None) for t in ("vec_nodes", "vec_nodes_rowids")}
    # a new chunk: the first vector of a store, and every 1024th after it
    | {("insert", t, None, None) for t in ("vec_nodes_chunks", "vec_nodes_vector_chunks00")}
    | {("update", "vec_nodes_rowids", c, None) for c in ("chunk_id", "chunk_offset")})
INDEX_WRITES = TEXT_INDEX_WRITES | VECTOR_WRITES
VEC_CHUNK = 1024


def test_pin10_the_index_tables_are_admitted_exactly_as_measured(env):
    """The authorizer asked about every write on every table of the two indexes, with each trigger. Mutant: a
    table family admitted by name."""
    allows = env.eo._tool_write_allows(TOOL)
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
    # names a larger store or another index option could add: never admitted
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


def _record_index_writes(env, monkeypatch) -> set:
    seen: set = set()
    real = env.eo._tool_write_allows

    def recording(tool):
        inner = real(tool)

        def allows(action, arg1, arg2, db, trigger):
            if action in VERBS and _indexed(arg1):
                seen.add((VERBS[action], arg1, arg2 if action == sqlite3.SQLITE_UPDATE else None, trigger))
            return inner(action, arg1, arg2, db, trigger)

        return allows

    monkeypatch.setattr(env.eo, "_tool_write_allows", recording)
    return seen


def _seed_vectors(env, count: int, ids=None) -> None:
    import struct

    env.core._db_setup_done_paths.add(str((env.home / "knowledge.db").resolve()))
    conn = env.core._get_db()
    try:
        have = conn.execute("SELECT COUNT(*) FROM vec_nodes").fetchone()[0]
        blob = struct.pack(f"{DIMENSION}f", *fake_vector("seed"))
        for node_id in ids or [f"cell-seed-{n}" for n in range(have, count)]:
            conn.execute("INSERT INTO vec_nodes(node_id, embedding) VALUES (?, ?)", (node_id, blob))
        conn.commit()
    finally:
        conn.close()


def _chunks(env) -> int:
    return query(env.home, "SELECT COUNT(*) FROM vec_nodes_chunks")[0][0]


@requires_linux_owner
def test_pin10_the_hand_list_is_what_the_owner_path_writes_in_the_indexes(env, monkeypatch):
    """Positive control for the cell above: a good vector, the embedder down, a failed store, enough creates to
    force a text-index merge, and a create that opens a second vector chunk. Every one succeeds with the guard on,
    and together they write exactly the hand list."""
    env.arm()
    if not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")
    seen = _record_index_writes(env, monkeypatch)
    with env.owner() as o:
        for n in range(20):
            payload = {"question": f"cell question {n} with its own words w{n}a w{n}b?"}
            assert reply_of(send(env, o, payload, f"cell-merge-{n}"))["status"] == "created"
        down = reply_of(send(env, o, plain(env.ids), "cell-down", block=failure_block()))
        assert down["status"] == "created" and "embedding_failure" in down, down
    assert {("delete", "nodes_fts_data", None, None), ("delete", "nodes_fts_idx", None, None)} <= seen, seen

    env.arm()
    _seed_vectors(env, VEC_CHUNK)
    assert _chunks(env) == 1
    with env.owner() as o:
        assert reply_of(send(env, o, full(env.ids), "cell-chunk"))["status"] == "created"
    assert _chunks(env) == 2

    env.arm()
    block_vector_store(env.home)
    with env.owner() as o:
        failed = reply_of(send(env, o, full(env.ids), "cell-store"))
    assert failed["status"] == "created" and "embedding_failure" in failed, failed
    assert seen == INDEX_WRITES, (sorted(seen - INDEX_WRITES, key=repr), sorted(INDEX_WRITES - seen, key=repr))


def _plant(env, monkeypatch, statement) -> tuple:
    """One create whose body is `statement`, on the armed home: (what the statement raised, the op's answer)."""
    raised = []

    def planted(payload_json, finish):
        conn = env.core._get_db()
        try:
            conn.execute(statement)
        except sqlite3.Error as exc:
            raised.append(str(exc))
            raise
        conn.commit()
        return finish(json.dumps({"status": "created"}))

    monkeypatch.setattr(tool_writes(), TOOL, planted, raising=False)
    with env.owner() as o:
        answer = send(env, o, plain(env.ids), "cell-plant")
    return raised, answer


@requires_linux_owner
@pytest.mark.parametrize("statement", ["DELETE FROM vec_nodes", "DELETE FROM vec_nodes WHERE node_id = 'cell-kept'"])
def test_pin10_a_planted_body_cannot_delete_a_stored_vector(env, monkeypatch, statement):
    """A delete on `vec_nodes` is not admitted, whether it matches a row or not."""
    env.arm()
    if not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")
    _seed_vectors(env, 0, ids=["cell-kept"])
    indexes = index_rows(env)
    raised, answer = _plant(env, monkeypatch, statement)
    assert raised and answer["status"] != "ok", (raised, answer)
    assert index_rows(env) == indexes and vec_rows(env, "cell-kept")


@requires_linux_owner
def test_pin10_a_planted_body_cannot_update_another_nodes_vector(env, monkeypatch):
    """An UPDATE of a stored vector, planted in a create's body, is refused at the statement: the create never
    prepares one, so none is admitted. The vector is unchanged."""
    import struct

    env.arm()
    if not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")
    _seed_vectors(env, 0, ids=["cell-kept"])
    indexes, kept = index_rows(env), vec_rows(env, "cell-kept")
    other = struct.pack(f"{DIMENSION}f", *fake_vector("other"))
    raised, answer = _plant(env, monkeypatch, "UPDATE vec_nodes SET embedding = x'%s' WHERE node_id = 'cell-kept'" % other.hex())
    assert raised and "not authorized" in raised[0] and answer["status"] != "ok", (raised, answer)
    assert kept and kept != [other] and vec_rows(env, "cell-kept") == kept and index_rows(env) == indexes


@requires_linux_owner
def test_pin10_a_mirror_row_already_under_the_new_id_refuses_the_create(env):
    """A known limit of the exact list, pinned: replacing that row would need an UPDATE of `vec_nodes`, which a create
    never prepares and does not admit (it would let a create overwrite any node's vector). A new node has no mirror
    row unless the store was edited from outside. The mirror step looks first, so it meets the stray row and
    prepares the UPDATE; the create is refused and the stray row is untouched."""
    env.arm()
    if not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")
    with env.owner() as o:
        first = reply_of(send(env, o, full(env.ids), "cell-peek"))["question_id"]
    env.arm()
    _seed_vectors(env, 0, ids=[first])
    before, indexes = store_rows(env.home), index_rows(env)
    with env.owner() as o:
        answer = send(env, o, full(env.ids), "cell-stale")
    assert answer["status"] == "rejected" and answer["reason"] == "write_denied", answer
    # the denied tuple is the UPDATE of `vec_nodes.embedding`, at the authorizer
    assert f"(action code {sqlite3.SQLITE_UPDATE}, 'vec_nodes', 'embedding')" in answer["detail"], answer
    _nothing_written(env, before)
    assert index_rows(env) == indexes


@requires_linux_owner
def test_pin10_a_create_holds_the_write_lock_when_the_mirror_step_looks(env, monkeypatch):
    """The mirror step looks at `vec_nodes` and then writes; nothing may come between. The create has written `nodes`
    by then, so a second connection cannot begin a write when the step runs."""
    env.arm()
    if not env.core._VEC_BACKEND_AVAILABLE:
        pytest.skip("no vector extension on this seat")
    seen = []
    real = env.core._put_vec_row

    def watch(conn, node_id, serialized):
        other = sqlite3.connect(str(env.home / "knowledge.db"), timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            seen.append("free")
            other.rollback()
        except sqlite3.OperationalError as exc:
            seen.append(str(exc))
        finally:
            other.close()
        return real(conn, node_id, serialized)

    monkeypatch.setattr(env.core, "_put_vec_row", watch)
    with env.owner() as o:
        assert reply_of(send(env, o, full(env.ids), "cell-lock"))["status"] == "created"
    assert seen and set(seen) == {"database is locked"}, seen


@requires_linux_owner
def test_pin10_without_the_shadow_table_guard_a_create_is_refused(env, monkeypatch):
    """The text-index merge deletes are admitted by name, so a body's own delete is stopped only by SQLite's
    defensive mode. Where the connection cannot set it, nothing is created."""
    monkeypatch.setattr(env.eo, "_set_shadow_table_guard", lambda conn, on: None)
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        answer = send(env, o, full(env.ids), "cell-nodefence")
    assert answer["status"] == "rejected" and answer["reason"] == "create_guard_unavailable", answer
    _nothing_written(env, before)


@requires_linux_owner
def test_pin10_the_shadow_table_guard_is_off_again_after_a_create(env):
    env.arm()
    with env.owner() as o:
        before = o._owner_conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE)
        assert reply_of(send(env, o, full(env.ids), "cell-restore"))["status"] == "created"
        assert o._owner_conn.getconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE) == before is False


@requires_linux_owner
def test_pin10_a_value_shaped_like_sql_is_stored_as_data(env):
    env.arm()
    text = "x'); DELETE FROM edges; DROP TABLE nodes; --"
    payload = {"question": text, "context_ids": "o'; DELETE FROM nodes; --"}
    with env.owner() as o:
        reply = reply_of(send(env, o, payload, "cell-sql"))
    assert reply["question"] == text
    assert query(env.home, "SELECT claim FROM nodes WHERE id = ?", (reply["question_id"],)) == [(text,)]
    assert query(env.home, "SELECT COUNT(*) FROM edges")[0][0] > 0


def test_control_the_template_has_no_question_and_no_ledger_row_for_ask(env):
    """CONTROL: what a cell above counts comes from that cell."""
    env.arm()
    assert questions(env.home) == [] and ledger_rows(env.home, TOOL) == []
