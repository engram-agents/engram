"""S-4.3 cells for `engram_goal_tension`, part 1 (#5473): the registries and the owner itself, on the wire.

Written BEFORE the implementation. The names asserted here are listed in `_s43_harness`; the shared ones are those of
the `engram_ask` cells. The points numbered "pin-now N" are the security seat's points on #5473 (comment
8133049545).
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
from _s43_harness import (BLOCK_EPOCH, BLOCK_FAILURE, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, BOUNDARY_VECTOR,
                          DIMENSION, FLAG_KEY, GT_PAYLOADS, GT_REFUSALS, NO_DISTANCE_VECTORS, NOT_ANALYZED, PARAM_BLOCK, PLANT,
                          REASON_BLOCK, REASON_DIMENSION, REASON_EPOCH, REASON_NON_FINITE, REASON_NORM, REASON_TEXT,
                          REGISTRY, TENSION, TENSION_ID, block_vector_store, cached_principles, edges_from, env,
                          failure_block, fake_vector, flag_row, gt_block, gt_full, gt_other, gt_plain, gt_refused,
                          gt_send, leftover_flag, params, reply_of, sha, skip_settle_once, tension_edges,
                          tension_text, tensions, utility, vec_rows)
from test_s41_owner_5437 import _CHILD, with_fault
from test_s43_ask_owner_5473 import INDEX_WRITES, VERBS, _indexed, index_rows

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [p[0] for p in GT_PAYLOADS]
REFUSAL_IDS = [r[0] for r in GT_REFUSALS]


def _nothing_written(env, before):
    assert store_rows(env.home) == before and ledger_rows(env.home, TENSION) == []


def _statements(sql_list):
    return [" ".join(s.split()) for s in sql_list if not s.startswith("--")]


def _row(env, node_id) -> tuple:
    [row] = query(env.home, "SELECT type, claim, logical_chain, status FROM nodes WHERE id = ?", (node_id,))
    return row


def _goal_utility(env) -> list:
    return [utility(env.home, env.ids["goal"]), utility(env.home, env.ids["goal_paused"])]


def _wait_for_no_triggers_entry(env, node_id):
    """Take the new node out of the cache on disk, so a later rebuild is visible."""
    path = env.home / "principle_triggers.json"
    cache = json.loads(path.read_text())
    assert cache.pop(node_id, None) is not None, "the fresh call did not put the tension in the cache"
    path.write_text(json.dumps(cache), encoding="utf-8")


# --- the fixture and today's behaviour (controls) -----------------------------------------------------------


@pytest.mark.parametrize("name,payload", GT_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_tension_as_today(env, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the two edges, no utility reward, the cache entry."""
    env.arm()
    env.set_flag(ABSENT)
    before = _goal_utility(env)
    p = payload(env.ids)
    text = env.call(TENSION, json.dumps(p))
    [(node_id, claim, _emb)] = tensions(env.home)
    claims = {g: query(env.home, "SELECT claim FROM nodes WHERE id = ?", (p[g],))[0][0]
              for g in ("goal_id_a", "goal_id_b")}
    assert text == json.dumps({
        "status": "created",
        TENSION_ID: node_id,
        "goals": {"goal_a": {"id": p["goal_id_a"], "claim": claims["goal_id_a"]},
                  "goal_b": {"id": p["goal_id_b"], "claim": claims["goal_id_b"]}},
        "description": p["description"],
        "analysis": p.get("analysis") or NOT_ANALYZED,
    })
    assert claim == tension_text(p)
    assert _row(env, node_id) == ("goal_tension", tension_text(p), p.get("analysis") or None, "open")
    assert edges_from(env.home, node_id) == tension_edges(env.ids)
    assert _goal_utility(env) == before
    assert cached_principles(env.home, node_id) == sorted([env.ids["goal"], env.ids["goal_paused"]])


@pytest.mark.parametrize("name,payload,error", GT_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, name, payload, error):
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    assert env.call(TENSION, env.text(payload)) == json.dumps({"error": error(env.ids)})
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


def test_control_the_template_has_no_tension_and_no_ledger_row(env):
    env.arm()
    assert tensions(env.home) == [] and ledger_rows(env.home, TENSION) == []


# --- registries (pin 1, pin-now 7 and 8) ----------------------------------------------------------------------


def test_the_create_registry_holds_goal_tension(env):
    assert TENSION in set(getattr(tool_writes(), REGISTRY))


@requires_linux_owner
def test_pin1_goal_tension_is_a_recording_write_method_with_a_minimal_form(env):
    assert TENSION in env.eo.WRITE_METHODS, f"{TENSION} is not in the owner's WRITE_METHODS"
    assert TENSION in env.lg.RECORDING_OPS, f"{TENSION} is not a recording op"
    assert TENSION in env.lg.MINIMAL_FORMS, f"{TENSION} has no minimal reply form"
    env.arm()
    with env.owner() as o:
        assert TENSION in o._methods and o._method_kinds.get(TENSION) == "write"


def test_b_goal_tension_has_a_retry_class_and_a_read_tool(env):
    """A second run creates a second tension. Mutant: declared `converges`."""
    tw = tool_writes()
    assert TENSION in tw.RETRY_CLASSES, TENSION
    assert tw.retry_class(TENSION, gt_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[TENSION] == "engram_inspect"


def _class_of(declared: dict, path: str) -> "str | None":
    covering = [p for p in declared if path_matches(p, path)]
    return declared[max(covering, key=len)] if covering else None


def test_pin7_each_reply_field_has_the_class_the_security_read_gives(env):
    """Mutants: a goal claim declared `scalar` (stored); `description` or `analysis` stored."""
    declared = tool_writes().REPLY_FIELDS[TENSION]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in (("status", "scalar"), (TENSION_ID, "scalar"), ("description", "echo"), ("analysis", "echo"),
                      ("goals.goal_a.claim", "store_read"), ("goals.goal_b.claim", "store_read"),
                      ("goals.goal_a.id", "scalar"), ("goals.goal_b.id", "scalar")):
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared


def test_pin7_every_leaf_of_every_reply_is_declared(env, monkeypatch):
    declared = tool_writes().REPLY_FIELDS[TENSION]
    seen = []
    for kind in ("good", "embedder_down", "store_failed"):
        for _name, payload in GT_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
            if kind == "store_failed":
                block_vector_store(env.home)
            reply = json.loads(env.call(TENSION, env.text(payload)))
            assert ("embedding_failure" in reply) == (kind != "good"), (kind, reply)
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


@pytest.mark.parametrize("side", ["goal_a", "goal_b"])
def test_pin7_an_undeclared_goals_sub_key_is_refused_before_it_can_be_stored(env, side):
    """A new key inside `goals` would otherwise enter the ledger row as it is. Mutant: the sub-key check dropped."""
    tw = tool_writes()
    goal = {"id": "gl_x", "claim": "c"}
    reply = {"status": "created", "goals": {"goal_a": dict(goal), "goal_b": dict(goal)}}
    tw.minimal_form(TENSION, reply)
    reply["goals"][side]["note"] = "text of a goal"
    with pytest.raises(ValueError, match="no declared field class"):
        tw.minimal_form(TENSION, reply)


@pytest.mark.parametrize("goals", ["text of a goal", ["text of a goal"], None], ids=["text", "list", "null"])
def test_pin7_a_goals_field_that_is_no_dict_is_refused_before_it_can_be_stored(env, goals):
    """`goals` is read by its sub-paths, so another shape has no declared class. Mutant: it stored as a scalar."""
    with pytest.raises(ValueError, match="no declared field class"):
        tool_writes().minimal_form(TENSION, {"status": "created", "goals": goals})


def test_pin8_goal_tension_is_declared_to_have_a_post_commit_part(env, monkeypatch):
    """Measured, not only listed: the flag-OFF body reaches a cache write, so the declaration must hold the tool.
    Mutant: the tool left out of POST_COMMIT_TOOLS (a committed write whose reply cannot be given then skips its
    rebuild)."""
    env.arm()
    env.set_flag(ABSENT)
    real, wrote = env.core._write_json_cache_atomic, []
    monkeypatch.setattr(env.core, "_write_json_cache_atomic", lambda *a, **k: wrote.append(a[0]) or real(*a, **k))
    env.call(TENSION, env.text(gt_full))
    assert [os.path.basename(str(p)) for p in wrote] == ["principle_triggers.json"], wrote
    assert TENSION in tool_writes().POST_COMMIT_TOOLS


# --- parameters (pin 2, pin 7, pin-now 4 and 9) -------------------------------------------------------------


def _failure_with(**changes) -> dict:
    return {BLOCK_FAILURE: {**failure_block()[BLOCK_FAILURE], **changes}}


FAILURE_KEYS = ("detail", "revive_attempted_at", "revive_result", "next_revive_not_before")


def _failure_without(key) -> dict:
    return {BLOCK_FAILURE: {k: v for k, v in failure_block()[BLOCK_FAILURE].items() if k != key}}


BAD_PARAMS = {
    "extra_key": lambda p: p.update(caller="someone"),
    "session_field": lambda p: p.update(session_id="cell-session"),
    "preallocated_id": lambda p: p.update(tension_id="cell-preallocated"),
    "no_request_id": lambda p: p.pop("request_id"),
    "long_request_id": lambda p: p.update(request_id="r" * 129),
    "payload_not_str": lambda p: p.update(payload_json={"description": "x"}),
    "no_block": lambda p: p.pop(PARAM_BLOCK),
    "block_not_a_dict": lambda p: p.update({PARAM_BLOCK: "a vector"}),
    "block_empty": lambda p: p.update({PARAM_BLOCK: {}}),
    "block_two_kinds": lambda p: p.update({PARAM_BLOCK: {**p[PARAM_BLOCK], BLOCK_SKIPPED: True}}),
    "block_unknown_key": lambda p: p.update({PARAM_BLOCK: {**p[PARAM_BLOCK], "session_id": "cell-session"}}),
    "failure_not_a_dict": lambda p: p.update({PARAM_BLOCK: {BLOCK_FAILURE: f"{PLANT}-down"}}),
    "failure_unknown_key": lambda p: p.update({PARAM_BLOCK: _failure_with(session_id="cell-session")}),
    "failure_detail_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(detail={"text": f"{PLANT}-down"})}),
    "failure_revive_result_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(revive_result=7)}),
    "failure_attempted_at_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(revive_attempted_at=[PLANT])}),
    "failure_not_before_not_str": lambda p: p.update({PARAM_BLOCK: _failure_with(next_revive_not_before={})}),
    "block_computed_and_failure": lambda p: p.update({PARAM_BLOCK: {**p[PARAM_BLOCK], **failure_block()}}),
    "block_failure_and_skipped": lambda p: p.update({PARAM_BLOCK: {**failure_block(), BLOCK_SKIPPED: True}}),
    "failure_empty": lambda p: p.update({PARAM_BLOCK: {BLOCK_FAILURE: {}}}),
    "vector_not_a_list": lambda p: p[PARAM_BLOCK].update({BLOCK_VECTOR: ",".join(["0.5"] * DIMENSION)}),
    **{f"failure_without_{key}": (lambda p, key=key: p.update({PARAM_BLOCK: _failure_without(key)}))
       for key in FAILURE_KEYS},
    **{f"failure_null_{key}": (lambda p, key=key: p.update({PARAM_BLOCK: _failure_with(**{key: None})}))
       for key in FAILURE_KEYS},
}


@requires_linux_owner
@pytest.mark.parametrize("bad", sorted(BAD_PARAMS))
def test_pin2_bad_params_are_refused_and_leave_no_row(env, bad):
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        p = params(env.text(gt_full), gt_block(env, gt_full(env.ids)), "cell-bad")
        BAD_PARAMS[bad](p)
        refused = wire(o, TENSION, p, "cell-bad")
        assert refused["status"] == "rejected" and refused["reason"] != "unknown_operation", refused
        if bad == "no_block" or bad.startswith(("block_", "failure_", "vector_")):
            assert refused["reason"] == REASON_BLOCK, refused
        _nothing_written(env, before)
        assert gt_send(env, o, gt_full(env.ids), "cell-bad")["status"] == "ok"


@requires_linux_owner
@pytest.mark.parametrize("key", ["home", "db_path", "node_id", "id", TENSION_ID, "session_id", FLAG_KEY])
def test_pin9_a_direct_owner_call_with_an_unknown_payload_field_is_refused(env, key):
    """The body re-checks the closed field set. Mutant: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(gt_send(env, o, {**gt_plain(env.ids), key: "/tmp/elsewhere"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload,error", GT_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, name, payload, error):
    """Today's error in today's check order; no node, no edge, no ledger row, no id used, no flag or cache change.
    The SAME request id with a good payload then succeeds."""
    env.arm()
    leftover_flag(env.home)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        answer = gt_send(env, o, payload(env.ids), "cell-refused")
        assert reply_of(answer) == {"error": error(env.ids)}, answer
        _nothing_written(env, before)
        assert cache_bytes(env.home) == caches
        assert reply_of(gt_send(env, o, gt_full(env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
def test_c11_a_refused_call_with_a_failed_embedder_writes_no_flag(env):
    for prepare in (lambda home: None, lambda home: leftover_flag(home, "per-node-failures (cell)")):
        env.arm()
        prepare(env.home)
        before, flag = store_rows(env.home), flag_row(env.home)
        with env.owner() as o:
            reply = reply_of(gt_send(env, o, gt_refused(env.ids), "cell-c11", block=failure_block()))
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
        answer = gt_send(env, o, gt_full(env.ids), "cell-free-text", block=_failure_with(**{key: text}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_BLOCK, answer
    assert text not in json.dumps(answer), answer
    assert text not in repr(ledger_rows(env.home, TENSION))
    _nothing_written(env, before)


# --- the vector (C2, C7, C8) ---------------------------------------------------------------------------------


def _bad_vector(kind):
    good = fake_vector("x")
    return {"short": good[:-1], "long": good + [0.5], "empty": [], "nan": [math.nan] + good[1:],
            "inf": good[:-1] + [math.inf], "bool": [True] + good[1:], "string": ["0.5"] + good[1:]}[kind]


@requires_linux_owner
@pytest.mark.parametrize("kind,reason", [("short", REASON_DIMENSION), ("long", REASON_DIMENSION),
                                         ("empty", REASON_DIMENSION), ("nan", REASON_NON_FINITE),
                                         ("inf", REASON_NON_FINITE), ("bool", "invalid_params"),
                                         ("string", "invalid_params")])
def test_c2_a_bad_vector_is_refused_before_any_write(env, kind, reason):
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = gt_full(env.ids)
        answer = gt_send(env, o, payload, "cell-vector",
                         block=gt_block(env, payload, **{BLOCK_VECTOR: _bad_vector(kind)}))
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(NO_DISTANCE_VECTORS))
def test_b1_a_vector_with_no_knn_distance_is_refused_before_any_write(env, kind):
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        payload = gt_full(env.ids)
        answer = gt_send(env, o, payload, "cell-norm",
                         block=gt_block(env, payload, **{BLOCK_VECTOR: NO_DISTANCE_VECTORS[kind]}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_NORM, answer
    _nothing_written(env, before)


@requires_linux_owner
def test_b1_a_vector_at_the_norm_boundary_is_accepted(env):
    env.arm()
    with env.owner() as o:
        payload = gt_full(env.ids)
        reply = reply_of(gt_send(env, o, payload, "cell-boundary",
                                 block=gt_block(env, payload, **{BLOCK_VECTOR: BOUNDARY_VECTOR})))
    assert reply["status"] == "created", reply
    assert json.loads(tensions(env.home)[0][2]) == BOUNDARY_VECTOR


#: (payload, the text a server with one wrong rule would have embedded).
WRONG_TEXTS = {
    "root_cause_left_out": (gt_full, lambda p: p["description"]),
    "root_cause_only": (gt_full, lambda p: p["analysis"]),
    "another_join": (gt_full, lambda p: f"{p['description']}\nRoot cause analysis: {p['analysis']}"),
    "stripped": (gt_full, lambda p: tension_text({k: v.strip() for k, v in p.items()})),
    "label_without_analysis": (gt_plain, lambda p: f"{p['description']}\n\nRoot cause analysis: "),
    "fixed_reply_text_joined": (gt_plain, lambda p: f"{p['description']}\n\nRoot cause analysis: {NOT_ANALYZED}"),
    "blank_analysis_left_out": (lambda i: {**gt_plain(i), "analysis": "  "}, lambda p: p["description"]),
    "empty": (gt_plain, lambda p: ""),
}


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(WRONG_TEXTS))
def test_c7_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, kind):
    """C7. Mutant: the owner trusts the hash it was sent, or refuses after committing the node."""
    make, wrong = WRONG_TEXTS[kind]
    env.arm()
    leftover_flag(env.home)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        payload = make(env.ids)
        text = wrong(payload)
        assert text != tension_text(payload)
        answer = gt_send(env, o, payload, "cell-text",
                         block=gt_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        assert answer.get("remedy"), answer
        _nothing_written(env, before)
        assert cache_bytes(env.home) == caches
        assert gt_send(env, o, payload, "cell-text")["status"] == "ok"


@requires_linux_owner
def test_c7_the_owner_builds_the_text_from_the_inserted_row(env, monkeypatch):
    """The row-side text function answers something else in the owner's thread only; the owner must see that.
    Mutant: the owner hashes a text made from the request's parameters."""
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
        answer = gt_send(env, o, gt_full(env.ids), "cell-row")
    assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, (answer, called)
    assert called, "the owner never built the text from the row"
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("field,value", [("model", f"{PLANT}-other-model"), ("dimension", 768),
                                         ("normalisation", "unit-length")])
def test_c8_a_vector_of_another_epoch_is_refused_by_name(env, field, value):
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = gt_full(env.ids)
        answer = gt_send(env, o, payload, "cell-epoch",
                         block=gt_block(env, payload, **{BLOCK_EPOCH: {**env.epoch(), field: value}}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    assert answer.get("remedy") and PLANT not in json.dumps(answer), answer
    _nothing_written(env, before)


@requires_linux_owner
def test_c8_the_epoch_is_checked_against_the_config_of_the_served_store(env):
    """The store's configured model changes; a vector of the OLD model is refused. Mutant: the owner compares
    with the default model."""
    env.arm()
    old = gt_block(env, gt_full(env.ids))
    path = env.home / "config.json"
    cfg = json.loads(path.read_text())
    cfg["embedding"] = {"model": "cell-new-model"}
    path.write_text(json.dumps(cfg), encoding="utf-8")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = gt_send(env, o, gt_full(env.ids), "cell-config", block=old)
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("payload", [gt_plain, gt_full], ids=["without_analysis", "with_analysis"])
def test_c2_a_good_vector_is_stored_as_sent_with_its_mirror(env, payload):
    env.arm()
    with env.owner() as o:
        p = payload(env.ids)
        reply = reply_of(gt_send(env, o, p, "cell-good"))
    [(node_id, claim, stored)] = tensions(env.home)
    assert node_id == reply[TENSION_ID] and claim == tension_text(p)
    assert json.loads(stored) == fake_vector(tension_text(p))
    assert _row(env, node_id) == ("goal_tension", tension_text(p), p.get("analysis") or None, "open")
    assert edges_from(env.home, node_id) == tension_edges(env.ids)
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


# --- one transaction (design cells 1 and 2, C4) ---------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "leftover_flag", "embedder_down"])
def test_c4_every_write_is_between_begin_immediate_and_the_one_commit(env, kind):
    """The id allocation, the node, both edges, the vector, the flag and the ledger row all before the one COMMIT,
    and no utility update. Mutants: an id allocated outside the transaction; a reward added."""
    env.arm()
    if kind == "leftover_flag":
        leftover_flag(env.home)
    goals = _goal_utility(env)
    seen: list = []
    with env.owner() as o:
        o._owner_conn.set_trace_callback(seen.append)
        answer = gt_send(env, o, gt_full(env.ids), "cell-trace",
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
              "INSERT INTO owner_write_ledger"]
    if kind != "embedder_down":
        needed.append("SET embedding")
    if kind != "good":
        needed.append("INSERT INTO embedding_restore_state")
    for fragment in needed:
        found = at(fragment)
        assert found and all(begin < n < commit for n in found), (fragment, found, begin, commit)
    assert len(at("INSERT INTO edges")) >= 2 and not at("utility_score ="), sql
    assert _goal_utility(env) == goals


#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
VECTOR_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_2_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Each statement of the transaction fails in turn: either nothing changed (store, caches, ledger) or, for the
    vector steps only, the whole tension was written. Mutant: a body whose first half commits on its own."""
    payload = gt_full(env.ids)
    for n in range(1, 300):
        env.arm()
        before, caches = store_rows(env.home), cache_bytes(env.home)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = gt_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 5, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before and cache_bytes(env.home) == caches, (n, proxy.fired)
            assert ledger_rows(env.home, TENSION) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in VECTOR_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = tensions(env.home)
        assert len(edges_from(env.home, node_id)) == 2, (n, proxy.fired)
        assert len(ledger_rows(env.home, TENSION)) == 1, (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_pin8_a_failed_commit_leaves_the_store_and_the_caches_as_they_were(env):
    """Cache files byte-identical when the commit fails. NAMED MUTANT: the rebuild run inside the transaction."""
    env.arm()
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = gt_send(env, o, gt_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)
    assert cache_bytes(env.home) == caches


@requires_linux_owner
def test_c4_creators_at_once_get_different_ids(env):
    env.arm()
    count, answers = 8, {}
    with env.owner() as o:
        payloads = {n: {**gt_plain(env.ids), "description": f"tension number {n}"} for n in range(count)}
        blocks = {n: gt_block(env, p) for n, p in payloads.items()}

        def run(n):
            for _ in range(20):
                answers[n] = gt_send(env, o, payloads[n], f"cell-many-{n}", block=blocks[n])
                if answers[n].get("reason") != "busy":
                    return

        threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    ids = [reply_of(answers[n])[TENSION_ID] for n in range(count)]
    assert len(set(ids)) == count and sorted(t[0] for t in tensions(env.home)) == sorted(ids), ids
    assert all(node_id.startswith("gt_") for node_id in ids), ids


# --- the rebuild, a post-commit part (contract point 5; pin-now 8; C6) ------------------------------------------


@requires_linux_owner
def test_c6_the_rebuild_runs_after_the_commit_outside_the_owners_transaction(env, monkeypatch):
    """At the moment of the one cache write, another connection sees the node and the owner's connection is in no
    transaction. Mutant: the rebuild run by the body through the lent connection."""
    env.arm()
    real, seen = env.core._write_json_cache_atomic, []
    home = env.home
    with env.owner() as o:
        def spy(path, *a, **k):
            other = sqlite3.connect(str(home / "knowledge.db"), timeout=0)
            try:
                visible = other.execute("SELECT COUNT(*) FROM nodes WHERE type = 'goal_tension'").fetchone()[0]
            finally:
                other.close()
            seen.append((os.path.basename(str(path)), visible, o._owner_conn.in_transaction))
            return real(path, *a, **k)

        monkeypatch.setattr(env.core, "_write_json_cache_atomic", spy)
        reply = reply_of(gt_send(env, o, gt_full(env.ids), "cell-after"))
    assert seen == [("principle_triggers.json", 1, False)], seen
    assert cached_principles(env.home, reply[TENSION_ID]) == sorted([env.ids["goal"], env.ids["goal_paused"]])


@requires_linux_owner
def test_c6_a_replay_runs_the_rebuild_again(env):
    """The node is taken out of the cache between the call and its replay. Mutant: replay without the rebuild."""
    env.arm()
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, gt_full(env.ids), "cell-again"))
        _wait_for_no_triggers_entry(env, fresh[TENSION_ID])
        replay = reply_of(gt_send(env, o, gt_full(env.ids), "cell-again"))
    assert replay == fresh
    assert cached_principles(env.home, fresh[TENSION_ID]) == sorted([env.ids["goal"], env.ids["goal_paused"]])


@requires_linux_owner
def test_c6_a_failed_rebuild_never_fails_the_committed_write(env, monkeypatch):
    """Fresh and replay answer as a good call does, the cache files are left as they were, and nothing about the
    failure is in the reply. Mutant: the rebuild's exception passed on."""
    def broken(*a, **k):
        raise OSError(f"{PLANT}-cache cannot be written")

    env.arm()
    caches = cache_bytes(env.home)
    monkeypatch.setattr(env.core, "_write_json_cache_atomic", broken)
    with env.owner() as o:
        first = gt_send(env, o, gt_plain(env.ids), "cell-broken")
        second = gt_send(env, o, gt_plain(env.ids), "cell-broken")
    fresh, replay = reply_of(first), reply_of(second)
    assert first["verdict"] == "durable" and fresh["status"] == "created" and replay == fresh, (first, second)
    assert sorted(fresh) == sorted(["status", TENSION_ID, "goals", "description", "analysis"]), fresh
    assert len(tensions(env.home)) == 1 and cache_bytes(env.home) == caches


@requires_linux_owner
def test_c6_an_owner_killed_before_the_rebuild_rebuilds_on_the_retry(env):
    """A real owner process killed after the commit, at the cache write. The retry creates nothing and the cache
    then holds the tension."""
    env.arm()
    payload = gt_full(env.ids)
    block = gt_block(env, payload)
    caches = cache_bytes(env.home)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(env.home), "at_rebuild"],
                            env=dict(os.environ, ENGRAM_HOME=str(env.home)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(env.home)})
        try:
            answer = gt_send(env, target, payload, "cell-kill-rebuild", block=block)
        except (ConnectionError, OSError):
            pass
        else:
            raise AssertionError(f"the child owner answered instead of dying: {answer}")
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)
    [(node_id, _claim, _emb)] = tensions(env.home)
    assert cache_bytes(env.home) == caches, "the cache was written before the kill point"
    with env.owner() as o:
        replay = reply_of(gt_send(env, o, payload, "cell-kill-rebuild", block=block))
    assert replay[TENSION_ID] == node_id and len(tensions(env.home)) == 1
    assert cached_principles(env.home, node_id) == sorted([env.ids["goal"], env.ids["goal_paused"]])


@requires_linux_owner
def test_c6_a_committed_write_with_no_reply_still_rebuilds(env, monkeypatch):
    """The replay of a reply too large to keep is a refusal, and still owes the rebuild. Mutant: the tool left out
    of the declaration."""
    env.arm()
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, gt_full(env.ids), "cell-cap-rebuild"))
        _wait_for_no_triggers_entry(env, fresh[TENSION_ID])
        replay = gt_send(env, o, gt_full(env.ids), "cell-cap-rebuild")
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert cached_principles(env.home, fresh[TENSION_ID]) == sorted([env.ids["goal"], env.ids["goal_paused"]])


# --- replay (C1, C9, design cell 0, pin 2, pin-now 2) ------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("payload", [gt_plain, gt_full], ids=["without_analysis", "with_analysis"])
def test_c1_a_replay_on_the_wire_creates_nothing_and_answers_the_same_id(env, payload):
    """One node, exactly two `tensions` edges, no reward. Mutants: a replay that re-inserts; one edge."""
    env.arm()
    goals = _goal_utility(env)
    with env.owner() as o:
        fresh = gt_send(env, o, payload(env.ids), "cell-replay")
        after = store_rows(env.home)
        replay = gt_send(env, o, payload(env.ids), "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    [(node_id, _claim, _emb)] = tensions(env.home)
    assert node_id == reply_of(fresh)[TENSION_ID] and node_id.startswith("gt_")
    assert edges_from(env.home, node_id) == tension_edges(env.ids)
    assert query(env.home, "SELECT COUNT(*) FROM edges WHERE target_id = ?", (node_id,)) == [(0,)]
    assert _goal_utility(env) == goals
    assert store_rows(env.home) == after and len(ledger_rows(env.home, TENSION)) == 1


def _nudged(vector):
    return [math.nextafter(vector[0], 2.0)] + vector[1:]


RESENT_BLOCKS = {
    "one_bit": lambda b: {**b, BLOCK_VECTOR: _nudged(b[BLOCK_VECTOR])},
    "another_text_hash": lambda b: {**b, BLOCK_SHA: sha("something else")},
    "another_model": lambda b: {**b, BLOCK_EPOCH: {**b[BLOCK_EPOCH], "model": "cell-model"}},
    "wrong_dimension": lambda b: {**b, BLOCK_VECTOR: b[BLOCK_VECTOR][:-1]},
    "embedder_now_down": lambda b: failure_block(),
    "embedder_now_absent": lambda b: {BLOCK_SKIPPED: True},
}


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(RESENT_BLOCKS))
def test_c9_replay_is_decided_before_any_vector_check(env, kind):
    env.arm()
    payload = gt_full(env.ids)
    with env.owner() as o:
        block = gt_block(env, payload)
        fresh = gt_send(env, o, payload, "cell-bit", block=block)
        stored = store_rows(env.home)
        replay = gt_send(env, o, payload, "cell-bit", block=RESENT_BLOCKS[kind](block))
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert store_rows(env.home) == stored and len(ledger_rows(env.home, TENSION)) == 1


@requires_linux_owner
def test_c9_a_replay_after_the_stores_model_changed_is_replayed(env):
    """The store's configured model changes between the call and its replay. Mutant: the vector's epoch checked
    against the config before the ledger lookup."""
    env.arm()
    payload = gt_full(env.ids)
    with env.owner() as o:
        block = gt_block(env, payload)
        assert gt_send(env, o, payload, "cell-model-change", block=block)["status"] == "ok"
        path = env.home / "config.json"
        cfg = json.loads(path.read_text())
        cfg["embedding"] = {"model": "cell-new-model"}
        path.write_text(json.dumps(cfg), encoding="utf-8")
        replay = gt_send(env, o, payload, "cell-model-change", block=block)
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert len(tensions(env.home)) == 1


@requires_linux_owner
def test_d_the_same_id_on_goal_tension_and_another_op_both_succeed(env):
    """The key is (op, request_id). Mutant: a lookup by the request id alone."""
    env.arm()
    edge = {"source_id": env.ids["o6"], "target_id": env.ids["lesson"], "relation": "exemplifies"}
    with env.owner() as o:
        first = gt_send(env, o, gt_full(env.ids), "cell-two")
        second = wire(o, "engram_add_edge", {"payload_json": json.dumps(edge), "request_id": "cell-two"}, "cell-two")
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    assert len(ledger_rows(env.home, TENSION)) == 1 and len(ledger_rows(env.home, "engram_add_edge")) == 1


@requires_linux_owner
def test_c_a_resend_with_a_good_vector_still_reports_the_failed_embedder(env):
    env.arm()
    payload = gt_full(env.ids)
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, payload, "cell-then-good", block=failure_block()))
        stored = store_rows(env.home)
        answer = gt_send(env, o, payload, "cell-then-good")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    replay = reply_of(answer)
    was, now = fresh.pop("embedding_failure"), replay.pop("embedding_failure", None)
    assert now is not None, "the replay dropped the embedding failure"
    for key in ("status", "revive_attempted_at", "revive_result", "next_revive_not_before", "message"):
        assert now.get(key) == was[key], (key, now)
    assert replay == fresh
    assert store_rows(env.home) == stored
    [(_node, _claim, vector)] = tensions(env.home)
    assert vector is None


CHANGES = {
    "goal_id_a": lambda p, i: {**p, "goal_id_a": i["goal_paused"]},
    "goals_swapped": lambda p, i: {**p, "goal_id_a": p["goal_id_b"], "goal_id_b": p["goal_id_a"]},
    "description": lambda p, i: {**p, "description": p["description"] + " "},
    "analysis": lambda p, i: {**p, "analysis": p["analysis"] + " "},
    "analysis_dropped": lambda p, i: {k: v for k, v in p.items() if k != "analysis"},
}


@requires_linux_owner
@pytest.mark.parametrize("field", sorted(CHANGES))
def test_d_the_same_id_with_any_changed_param_is_request_id_reused(env, field):
    env.arm()
    payload = gt_full(env.ids)
    with env.owner() as o:
        block = gt_block(env, payload)
        gt_send(env, o, payload, "cell-reuse", block=block)
        stored, rows = store_rows(env.home), ledger_rows(env.home, TENSION)
        reused = gt_send(env, o, CHANGES[field](payload, env.ids), "cell-reuse", block=block)
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert PLANT not in json.dumps(reused), reused
    assert store_rows(env.home) == stored and ledger_rows(env.home, TENSION) == rows


@requires_linux_owner
def test_pin2_the_digest_is_over_the_params_without_the_id_or_the_block(env):
    env.arm()
    payload = gt_full(env.ids)
    with env.owner() as o:
        gt_send(env, o, payload, "cell-digest")
    assert [r["params_digest"] for r in ledger_rows(env.home, TENSION)] == [
        env.lg.params_digest({"payload_json": json.dumps(payload)})]


# --- what the row holds (pin 8, pin-now 7; contract point 6) ------------------------------------------------------


@requires_linux_owner
def test_pin8_no_text_of_the_call_or_of_a_goal_is_in_the_row_and_replay_carries_it(env):
    """A unique sentinel in `description`, in `analysis` and in each goal's claim: in no ledger column, in the fresh
    reply and in the replay. Mutants: the whole reply stored; a goal claim stored."""
    env.arm()
    sentinels = {"goal": "SENTINEL-goal-claim-a", "goal_paused": "SENTINEL-goal-claim-b"}
    for key, sentinel in sentinels.items():
        execute(env.home, "UPDATE nodes SET claim = ? WHERE id = ?", (sentinel, env.ids[key]))
    payload = {**gt_plain(env.ids), "description": "SENTINEL-description", "analysis": "SENTINEL-analysis"}
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, payload, "cell-text-row"))
        replay = reply_of(gt_send(env, o, payload, "cell-text-row"))
    rows = ledger_rows(env.home, TENSION)
    assert len(rows) == 1 and "SENTINEL" not in repr(rows), rows
    for reply in (fresh, replay):
        assert reply["goals"]["goal_a"] == {"id": env.ids["goal"], "claim": sentinels["goal"]}, reply
        assert reply["goals"]["goal_b"] == {"id": env.ids["goal_paused"], "claim": sentinels["goal_paused"]}
        assert (reply["description"], reply["analysis"]) == ("SENTINEL-description", "SENTINEL-analysis")


@requires_linux_owner
def test_pin7_a_goal_claim_edited_after_the_commit_is_read_fresh_on_replay(env):
    """`store-read`: the replay shows the claim as it is now. Mutant: the claims kept in the row or in memory."""
    env.arm()
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, gt_full(env.ids), "cell-edited"))
        execute(env.home, "UPDATE nodes SET claim = 'edited afterwards' WHERE id = ?", (env.ids["goal"],))
        replay = reply_of(gt_send(env, o, gt_full(env.ids), "cell-edited"))
    assert replay["goals"]["goal_a"]["claim"] == "edited afterwards", replay
    assert replay["goals"]["goal_b"] == fresh["goals"]["goal_b"]


@requires_linux_owner
@pytest.mark.parametrize("gone,kept", [("goal_a", "goal_b"), ("goal_b", "goal_a")])
def test_d3_a_goal_deleted_before_the_replay_keeps_its_id_and_has_no_claim(env, gone, kept):
    """A `store-read` field whose node is no longer there is left out, inside the nested field too: that goal has
    its `id` and no `claim` key, the other goal is whole, and the rest of the reply is the fresh one. Mutants: the
    replay raises; the whole `goals` field is dropped."""
    env.arm()
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, gt_full(env.ids), "cell-deleted"))
        execute(env.home, "DELETE FROM nodes WHERE id = ?", (fresh["goals"][gone]["id"],))
        answer = gt_send(env, o, gt_full(env.ids), "cell-deleted")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    replay = reply_of(answer)
    assert replay == {**fresh, "goals": {**fresh["goals"], gone: {"id": fresh["goals"][gone]["id"]}}}, replay
    assert replay["goals"][kept] == fresh["goals"][kept]


@requires_linux_owner
def test_pin7_an_absent_analysis_reads_not_analyzed_yet_fresh_and_on_replay(env):
    env.arm()
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, gt_plain(env.ids), "cell-none"))
        replay = reply_of(gt_send(env, o, gt_plain(env.ids), "cell-none"))
    assert fresh["analysis"] == replay["analysis"] == NOT_ANALYZED


@requires_linux_owner
def test_c3_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    env.arm()
    payload, block = gt_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(gt_send(env, o, payload, "cell-down", block=block))
    assert fresh["embedding_failure"]["detail"] == block[BLOCK_FAILURE]["detail"], fresh
    assert replay == fresh
    assert PLANT not in repr(ledger_rows(env.home, TENSION))
    [(_node, _claim, stored)] = tensions(env.home)
    assert stored is None and flag_row(env.home)[0][2].startswith("write-embed-failed")


@requires_linux_owner
def test_k_a_very_large_call_still_has_a_stored_reply(env):
    env.arm()
    payload = {**gt_plain(env.ids), "description": "long " * 6000, "analysis": "deep " * 6000}
    with env.owner() as o:
        fresh = reply_of(gt_send(env, o, payload, "cell-large"))
        replay = reply_of(gt_send(env, o, payload, "cell-large"))
    [row] = ledger_rows(env.home, TENSION)
    assert row["reply"] is not None and len(row["reply"]) <= env.lg.LEDGER_REPLY_CAP_BYTES
    assert replay == fresh


@requires_linux_owner
def test_f_a_reply_over_the_cap_replays_as_a_refusal(env, monkeypatch):
    env.arm()
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.owner() as o:
        assert reply_of(gt_send(env, o, gt_full(env.ids), "cell-cap"))["status"] == "created"
        stored = store_rows(env.home)
        replay = gt_send(env, o, gt_full(env.ids), "cell-cap")
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert ledger_rows(env.home, TENSION)[0]["reply"] is None and store_rows(env.home) == stored


# --- committed, not verified (design cell 0 (a); the pending replay of a create) ----------------------------------


@requires_linux_owner
def test_a_owner_killed_after_commit_then_retried_applies_once(env):
    env.arm()
    before = store_rows(env.home)
    payload = gt_full(env.ids)
    block = gt_block(env, payload)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(env.home), "after_commit"],
                            env=dict(os.environ, ENGRAM_HOME=str(env.home)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(env.home)})
        try:
            answer = gt_send(env, target, payload, "cell-kill", block=block)
        except (ConnectionError, OSError):
            pass
        else:
            raise AssertionError(f"the child owner answered instead of dying: {answer}")
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)
    applied = store_rows(env.home)
    assert applied != before, "the write did not commit before the kill"
    with env.owner() as o:
        answer = gt_send(env, o, payload, "cell-kill", block=block)
    assert answer.get("commit") == "committed_unverified", answer
    assert answer["status"] == "ok" and answer.get("verdict") == "indeterminate", answer
    assert reply_of(answer)[TENSION_ID] == tensions(env.home)[0][0], answer
    assert [r["verdict"] for r in ledger_rows(env.home, TENSION)] == ["pending"], "the replay settled the row"
    assert store_rows(env.home) == applied and len(tensions(env.home)) == 1


@requires_linux_owner
def test_w1_the_id_of_a_pending_replay_is_the_one_in_its_own_row(env, monkeypatch):
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        first = reply_of(gt_send(env, o, gt_full(env.ids), "cell-own-id"))
        later = reply_of(gt_send(env, o, gt_other(env.ids), "cell-later"))
        answer = gt_send(env, o, gt_full(env.ids), "cell-own-id")
    assert answer["status"] == "ok" and answer["verdict"] == "indeterminate", answer
    assert reply_of(answer)[TENSION_ID] == first[TENSION_ID] != later[TENSION_ID], answer


@requires_linux_owner
def test_w1_w2_a_pending_row_refuses_another_payload_and_a_replay_commits_nothing(env, monkeypatch):
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        gt_send(env, o, gt_full(env.ids), "cell-pending")
        stored, rows = store_rows(env.home), ledger_rows(env.home, TENSION)
        assert [r["verdict"] for r in rows] == ["pending"]
        reused = gt_send(env, o, gt_other(env.ids), "cell-pending")
        watch = sqlite3.connect(str(env.home / "knowledge.db"))
        try:
            version = watch.execute("PRAGMA data_version").fetchone()[0]
            answer = gt_send(env, o, gt_full(env.ids), "cell-pending")
            after = watch.execute("PRAGMA data_version").fetchone()[0]
        finally:
            watch.close()
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert "gt_" not in json.dumps(reused), reused
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    assert after == version and store_rows(env.home) == stored and ledger_rows(env.home, TENSION) == rows


UNDONE = {
    "node_gone": "DELETE FROM nodes WHERE type = 'goal_tension'",
    "claim_blank": "UPDATE nodes SET claim = '' WHERE type = 'goal_tension'",
    "claim_cut": "UPDATE nodes SET claim = 'x' WHERE type = 'goal_tension'",
    "one_edge_gone": "DELETE FROM edges WHERE relation = 'tensions' AND target_id = "
                     "(SELECT MAX(target_id) FROM edges WHERE relation = 'tensions')",
    "other_edge_gone": "DELETE FROM edges WHERE relation = 'tensions' AND target_id = "
                       "(SELECT MIN(target_id) FROM edges WHERE relation = 'tensions')",
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(UNDONE))
def test_1_a_write_that_does_not_read_back_is_not_durable(env, monkeypatch, name):
    env.arm()
    real = env.eo.EngramdOwner._ledger_fresh_connection
    undone = []
    home = env.home

    def tampered(self):
        if not undone:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            try:
                if conn.execute("SELECT 1 FROM nodes WHERE type = 'goal_tension'").fetchone():
                    conn.execute(UNDONE[name])
                    conn.commit()
                    undone.append(name)
            finally:
                conn.close()
        return real(self)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", tampered)
    with env.owner() as o:
        answer = gt_send(env, o, gt_full(env.ids), "cell-readback")
    assert undone and answer["status"] == "ok" and answer["verdict"] != "durable", (undone, answer)


# --- the body inside the owner's lock (pin-now 6 and 8) -----------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "embedder_down", "leftover_flag"])
def test_pin8_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch, kind):
    """While the body runs under the owner's lock: no store connection of its own, no socket, no second lock, no
    embedder call, no cache write, no file opened under the home except config.json. Mutants: the body's own
    `verify_write_durability`; the rebuild run inside the body."""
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
            answer = gt_send(env, o, gt_full(env.ids), "cell-sweep",
                             block=failure_block() if kind == "embedder_down" else None)
        finally:
            monkeypatch.undo()
            o._owner_lock = lock
    assert answer["status"] == "ok", answer
    assert ran == [TENSION], ran
    assert violations == [], violations


# --- the authorizer (pin 7, pin-now 10) -----------------------------------------------------------------------

#: What `_goal_tension_impl` writes, by hand: the statements of the body, `_stamp_new_node` and the flag. No
#: utility reward and no savepoint. Triggers, the text index and the vector tables are left out.
FLAG_COLUMNS = ("not_fully_restored", "null_count", "cause", "updated_at")
BODY_WRITES = (
    {("insert", t, None) for t in ("nodes", "edges", "edit_history", "sequences", "embedding_restore_state")}
    | {("update", "sequences", "last_num")}
    | {("update", "nodes", c) for c in ("importance_base", "importance_score", "recall_turn", "embedding")}
    | {("update", "embedding_restore_state", c) for c in FLAG_COLUMNS})


def test_control_the_hand_list_is_what_the_direct_path_writes(env, monkeypatch):
    """CONTROL for the allowlist cell: the authorizer records the direct path's own statements."""
    seen: set = set()

    def record(action, arg1, arg2, db, trigger):
        if trigger is None:
            if action in VERBS and not _indexed(arg1):
                seen.add((VERBS[action], arg1, arg2 if action == sqlite3.SQLITE_UPDATE else None))
            elif action == sqlite3.SQLITE_SAVEPOINT:
                seen.add(("savepoint", arg1, arg2))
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
            assert json.loads(env.call(TENSION, env.text(gt_full)))["status"] == "created"
    assert seen == BODY_WRITES, (sorted(seen - BODY_WRITES, key=repr), sorted(BODY_WRITES - seen, key=repr))


def test_pin10_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Mutant:
    `ask`'s list reused (a utility update and a savepoint this tool has no use for)."""
    allows = env.eo._tool_write_allows(TENSION)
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


def test_pin10_the_index_tables_are_admitted_as_for_the_other_create(env):
    """The measured set of the `ask` cells, asked of this op on every index write it could be given."""
    allows = env.eo._tool_write_allows(TENSION)
    for verb, table, column, trigger in INDEX_WRITES:
        code = {v: k for k, v in VERBS.items()}[verb]
        assert allows(code, table, column, "main", trigger), (verb, table, column, trigger)
        assert not allows(code, table, column, "temp", trigger), (verb, table, column, trigger)
    for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
        assert not allows(code, "nodes_fts_config", None, "main", None)


def test_pin10_the_index_tables_are_admitted_exactly_as_measured(env):
    """The authorizer asked about every write on every table of the two indexes, with each trigger and column.
    Mutant: a table family admitted by name for this op."""
    allows = env.eo._tool_write_allows(TENSION)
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


@requires_linux_owner
@pytest.mark.parametrize("statement", [
    "UPDATE nodes SET utility_score = 1",
    "UPDATE nodes SET claim = 'changed'",
    "DELETE FROM edges",
    "DELETE FROM owner_write_ledger",
    "DELETE FROM nodes_fts",
])
def test_pin10_a_planted_body_is_refused_at_the_statement(env, monkeypatch, statement):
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
    monkeypatch.setattr(tool_writes(), TENSION, planted, raising=False)
    with env.owner() as o:
        answer = gt_send(env, o, gt_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


@requires_linux_owner
def test_pin10_a_value_shaped_like_sql_is_stored_as_data(env):
    env.arm()
    text = "x'); DELETE FROM edges; DROP TABLE nodes; --"
    with env.owner() as o:
        reply = reply_of(gt_send(env, o, {**gt_plain(env.ids), "description": text, "analysis": text}, "cell-sql"))
    assert reply["description"] == text
    assert _row(env, reply[TENSION_ID])[2] == text
    assert query(env.home, "SELECT COUNT(*) FROM edges")[0][0] > 0
