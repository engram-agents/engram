"""S-4.3 cells for `engram_derive`, part 1 (#5473): the registries and the owner itself, on the wire.

Written BEFORE the implementation. The names asserted here are listed in `_s43_harness`; the shared ones are those of
the earlier creating tools' cells. The points numbered "pin-now N" are the security seat's points on #5473 (comment
8133049545). Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import builtins
import importlib
import io
import json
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
from _s43_harness import (ARCH, BLOCK_EPOCH, BLOCK_FAILURE, BLOCK_SHA, BLOCK_VECTOR, BOUNDARY_VECTOR, DERIVE,
                          DV_BLOCKED, DV_ID, DV_PAYLOADS, DV_REFUSALS, FLAG_KEY, NO_DISTANCE_VECTORS,
                          PENDING_COUNT_KEY, PENDING_COUNT_PARAM, PENDING_COUNT_READ, PLANT,
                          REASON_BLOCK, REASON_DIMENSION, REASON_EPOCH, REASON_NON_FINITE, REASON_NORM, REASON_TEXT,
                          REGISTRY, UNBLOCK_SESSION, block_reward, block_vector_store, cj_keywords, cj_summary,
                          derivations, dv_block, dv_edges, dv_full, dv_other, dv_plain, dv_send, dv_text,
                          dv_utility, edges_from, env, failure_block, fake_vector, flag_row, leftover_flag, mark,
                          open_contradiction, params, reply_of, retract_row, sha, skip_settle_once, vec_rows)
from test_s41_owner_5437 import _CHILD, with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import (BAD_PARAMS, RESENT_BLOCKS, _bad_vector, _class_of, _failure_with,
                                              _statements)

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [p[0] for p in DV_PAYLOADS]
REFUSAL_IDS = [r[0] for r in DV_REFUSALS]
BLOCKED_IDS = [r[0] for r in DV_BLOCKED]
EFFECT_KEYS = ("status", DV_ID, "claim", "confidence", "reasoning_type", "reasoning_class", "supporting_nodes",
               "context_nodes", "logical_chain_preview")


@pytest.fixture(autouse=True)
def _session(monkeypatch):
    """One known session id, so that a refused derive starts its run under it and not under the host's."""
    for name in ("CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", UNBLOCK_SESSION)


def _nothing_written(env, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, DERIVE) == []


def _row(env, node_id) -> tuple:
    [row] = query(env.home, "SELECT type, claim, logical_chain, recall_summary, recall_keywords, metadata FROM nodes "
                            "WHERE id = ?", (node_id,))
    return row


def _string_lists(value):
    """Every list of strings at any depth of a wire answer, the reply string parsed."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _string_lists(json.loads(item) if key == "reply" and isinstance(item, str) else item)
    elif isinstance(value, list):
        if value and all(isinstance(v, str) for v in value):
            yield value
        for item in value:
            yield from _string_lists(item)


# --- the fixture and today's behaviour (controls) -----------------------------------------------------------


@pytest.mark.parametrize("name,payload", DV_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_derivation_as_today(env, name, payload):
    """CONTROL. One row, its edges, a reward for each premise and none for context, no cache write. The hand-written
    text rule of the harness is checked against the product's own."""
    env.arm()
    env.set_flag(ABSENT)
    p = payload(env.ids)
    before, caches = dv_utility(env), cache_bytes(env.home)
    reply = json.loads(env.call(DERIVE, json.dumps(p)))
    assert reply["status"] == "created" and tuple(reply)[:9] == EFFECT_KEYS, reply
    [(node_id, claim, _emb)] = derivations(env)
    assert node_id == reply[DV_ID] and node_id.startswith("dv_") and claim == p["claim"]
    assert edges_from(env.home, node_id) == dv_edges(env, p)
    premises = {target for target, relation in dv_edges(env, p) if relation == "derives_from"}
    after = dv_utility(env)
    for key, value in after.items():
        assert (value > before[key]) == (env.ids[key] in premises), (key, before, after)
    assert cache_bytes(env.home) == caches
    conn = env.core._get_db()
    try:
        assert env.core._embedding_text_for_node(conn, node_id) == dv_text(p)
    finally:
        conn.close()


@pytest.mark.parametrize("name,payload,phrase", DV_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, name, payload, phrase):
    """CONTROL."""
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    said = json.loads(env.call(DERIVE, env.text(payload)))
    assert phrase in said["error"] and "status" not in said, said
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


@requires_linux_owner
@pytest.mark.parametrize("name,payload,status,prepare,targets", DV_BLOCKED, ids=BLOCKED_IDS)
def test_control_every_blocked_call_is_todays_and_writes_nothing(env, name, payload, status, prepare, targets):
    """CONTROL. The refusal's status, the run it starts (or none), and no store change."""
    env.arm()
    env.set_flag(ABSENT)
    prepare(env.home, env.ids)
    before = store_rows(env.home)
    with env.owner():
        said = json.loads(env.call(DERIVE, env.text(payload)))
    assert said["status"] == status, said
    wanted = sorted(env.ids[k] for k in targets)
    assert said.get("unblock_run") == ({"targets": wanted, "started_by": "derive_refusal"} if wanted else None), said
    assert store_rows(env.home) == before


def test_control_the_template_has_no_new_derivation_and_no_ledger_row(env):
    env.arm()
    assert derivations(env) == [] and ledger_rows(env.home, DERIVE) == []


def test_control_a_failed_reward_leaves_nothing_on_the_direct_path(env):
    """CONTROL for the reward-rollback cell."""
    env.arm()
    env.set_flag(ABSENT)
    block_reward(env.home, env.ids["o1"])
    before = store_rows(env.home)
    try:
        said = env.call(DERIVE, env.text(dv_full))
    except Exception as exc:  # the wrapper may let it out
        said = str(exc)
    assert '"created"' not in said and f"{PLANT}-reward" in said, said
    assert store_rows(env.home) == before


# --- registries (pin 1, pin-now 7 and 8) ----------------------------------------------------------------------


def test_the_create_registry_holds_derive(env):
    """Wrong build: the server branch added, the registry left alone."""
    assert DERIVE in set(getattr(tool_writes(), REGISTRY))


@requires_linux_owner
def test_pin1_derive_is_a_recording_write_method_with_a_minimal_form(env):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert DERIVE in env.eo.WRITE_METHODS, f"{DERIVE} is not in the owner's WRITE_METHODS"
    assert DERIVE in env.lg.RECORDING_OPS, f"{DERIVE} is not a recording op"
    assert DERIVE in env.lg.MINIMAL_FORMS, f"{DERIVE} has no minimal reply form"
    env.arm()
    with env.owner() as o:
        assert DERIVE in o._methods and o._method_kinds.get(DERIVE) == "write"


def test_b_derive_has_a_retry_class_a_read_tool_and_an_id_key(env):
    """A second run creates a second derivation. Wrong build: declared `refused_if_landed` for the edges."""
    tw = tool_writes()
    assert DERIVE in tw.RETRY_CLASSES, DERIVE
    assert tw.retry_class(DERIVE, dv_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[DERIVE] == "engram_inspect"
    assert tw.CREATED_ID_KEYS[DERIVE] == DV_ID


def test_pin7_each_reply_field_has_its_class(env):
    """Wrong builds: `context_nodes` echoed from the parameter; `structure_warnings` stored (the third inserted value
    is a stored column that may hold any string); `logical_chain_preview` stored."""
    declared = tool_writes().REPLY_FIELDS[DERIVE]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in (("status", "scalar"), (DV_ID, "scalar"), ("confidence", "scalar"), ("reasoning_type", "scalar"),
                      ("reasoning_class", "scalar"), ("utility_bumped_count", "scalar"), ("claim", "echo"),
                      ("logical_chain_preview", "echo"), ("supporting_nodes", "echo"), ("use_stale_retired", "echo"),
                      ("recall_summary_overrun", "echo"), ("context_nodes", "store_read"),
                      ("structure_warnings", "store_read"), ("built_on_contested", "store_read")):
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared


def test_pin7_every_leaf_of_every_reply_is_declared(env, monkeypatch):
    """Wrong build: a field of the reply with no declared class."""
    declared = tool_writes().REPLY_FIELDS[DERIVE]
    seen = []
    for kind in ("good", "embedder_down", "store_failed"):
        for _name, payload in DV_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
            if kind == "store_failed":
                block_vector_store(env.home)
            reply = json.loads(env.call(DERIVE, env.text(payload)))
            assert ("embedding_failure" in reply) == (kind != "good"), (kind, reply)
            seen.extend(path for path, _ in leaf_paths(reply))
    env.arm()
    env.set_flag(ABSENT)
    open_contradiction(env.home, env.ids["o0"])
    seen.extend(path for path, _ in leaf_paths(json.loads(
        env.call(DERIVE, env.text(lambda i: {**dv_plain(i), "use_contested": True})))))
    for needed in ("built_on_contested", "use_stale_retired", "recall_summary_overrun", "structure_warnings"):
        assert needed in seen, (needed, seen)
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


def test_c6_derive_has_no_post_commit_cache_part(env, monkeypatch):
    """Measured: the flag-OFF body writes no cache. Wrong build: `goal_tension`'s declaration copied."""
    env.arm()
    env.set_flag(ABSENT)
    wrote = []
    real = env.core._write_json_cache_atomic
    monkeypatch.setattr(env.core, "_write_json_cache_atomic", lambda *a, **k: wrote.append(a[0]) or real(*a, **k))
    env.call(DERIVE, env.text(dv_full))
    assert wrote == [], wrote
    tw = tool_writes()
    assert DERIVE in set(getattr(tw, REGISTRY)) and DERIVE not in tw.POST_COMMIT_TOOLS


# --- the pending count of an active unblock run: an owner read (pin-now 4) ----------------------------------


def _run_markers(env) -> list:
    """Pending markers for a run of two targets whose count (3) differs from the number of targets and of all pending
    nodes (5). Returns the targets."""
    i = env.ids
    for node in (i["o0"], i["o1"], i["derivation"], i["o3"], i["o5"]):
        mark(env.home, node, i["o7"], "retract")
    return sorted([i["derivation"], i["o5"]])


def _count(env, owner, params_: dict, rid: str) -> dict:
    return wire(owner, PENDING_COUNT_READ, params_, rid)


@requires_linux_owner
def test_b2_the_pending_count_is_a_read_op_and_records_nothing(env):
    """Wrong build: the count served as a write, or recorded in the ledger."""
    env.arm()
    with env.owner() as o:
        assert o._method_kinds.get(PENDING_COUNT_READ) == "read" and PENDING_COUNT_READ in o._methods
    assert PENDING_COUNT_READ not in env.eo.WRITE_METHODS and PENDING_COUNT_READ not in env.lg.RECORDING_OPS


@requires_linux_owner
def test_b2_the_answer_is_the_count_and_nothing_else(env):
    """Wrong builds: the node ids, claims or markers returned too; the number of targets or of all pending nodes."""
    env.arm()
    targets = _run_markers(env)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = _count(env, o, {PENDING_COUNT_PARAM: targets}, "cell-count")
    assert answer["status"] == "ok" and answer["result"] == {PENDING_COUNT_KEY: 3}, answer
    assert not [t for t in targets if t in json.dumps(answer)], answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("extra", ["session_key", "path", "db_path", "engram_home", "no_targets"])
def test_b2_the_parameters_are_closed(env, extra):
    """The good call is answered first, so a refusal here is not the refusal of an unknown op. Wrong build: unknown
    keys ignored, or a path or home taken from the caller."""
    env.arm()
    targets = _run_markers(env)
    bad = {} if extra == "no_targets" else {PENDING_COUNT_PARAM: targets, extra: f"{PLANT}-value"}
    with env.owner() as o:
        good = _count(env, o, {PENDING_COUNT_PARAM: targets}, "cell-count-good")
        answer = _count(env, o, bad, "cell-count-bad")
    assert good["status"] == "ok", good
    assert answer["status"] == "rejected" and "result" not in answer, answer


@requires_linux_owner
def test_b2_the_read_connection_admits_no_write(env, monkeypatch):
    """A write is tried on the connection the count walks the graph with, and is refused. Planted in the walk that the
    direct path's count uses. Wrong builds: the count run on a connection that can write; a second copy of the walk."""
    env.arm()
    targets = _run_markers(env)
    revision = importlib.import_module("engram_revision")
    real, refused = revision._cascade_pending_union, []

    def planted(conn, *a, **k):
        try:
            conn.execute("UPDATE nodes SET claim = 'cell-planted' WHERE id = ?", (env.ids["o0"],))
            refused.append(False)
        except Exception:  # noqa: BLE001 -- the refusal is what is asserted
            refused.append(True)
        return real(conn, *a, **k)

    monkeypatch.setattr(revision, "_cascade_pending_union", planted)
    before = store_rows(env.home)
    with env.owner() as o:
        _count(env, o, {PENDING_COUNT_PARAM: targets}, "cell-count-write")
    assert refused == [True], (refused, "the walk was not reached" if not refused else "the write was admitted")
    _nothing_written(env, before)


# --- parameters (pin 2, pin 7, pin-now 4 and 9) -------------------------------------------------------------

DV_BAD_PARAMS = {**BAD_PARAMS, "preallocated_id": lambda p: p.update(derivation_id="cell-preallocated"),
                 "payload_not_str": lambda p: p.update(payload_json={"claim": "x"}),
                 "session_key_field": lambda p: p.update(session_key="cell-session"),
                 "unblock_targets_field": lambda p: p.update(unblock_targets=["o"])}


@requires_linux_owner
@pytest.mark.parametrize("bad", sorted(DV_BAD_PARAMS))
def test_pin2_bad_params_are_refused_and_leave_no_row(env, bad):
    """Params are exactly {payload_json, request_id, embedding}: the create op carries no session field. Wrong
    builds: a `session_key` parameter accepted so that the owner can start the run; unknown keys ignored."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        p = params(env.text(dv_full), dv_block(env, dv_full(env.ids)), "cell-bad")
        DV_BAD_PARAMS[bad](p)
        refused = wire(o, DERIVE, p, "cell-bad")
        assert refused["status"] == "rejected" and refused["reason"] != "unknown_operation", refused
        if bad == "no_block" or bad.startswith(("block_", "failure_", "vector_")):
            assert refused["reason"] == REASON_BLOCK, refused
        _nothing_written(env, before)
        assert dv_send(env, o, dv_full(env.ids), "cell-bad")["status"] == "ok"


@requires_linux_owner
@pytest.mark.parametrize("key", ["home", "db_path", "node_id", "id", DV_ID, "confidence", "status", "session_id",
                                 "session_key", "unblock_targets", "metadata", "built_on_contested", FLAG_KEY])
def test_pin9_a_direct_owner_call_with_an_unknown_payload_field_is_refused(env, key):
    """The body re-checks the closed field set. Wrong build: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(dv_send(env, o, {**dv_plain(env.ids), key: "/tmp/elsewhere"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload,phrase", DV_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, name, payload, phrase):
    """Today's error in today's check order; nothing written. The SAME request id with a good payload then succeeds.
    Wrong builds: the checks reordered or restated outside the body; the id recorded before the body answers."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = dv_send(env, o, payload(env.ids), "cell-refused")
        assert answer["status"] == "ok" and phrase in reply_of(answer)["error"], answer
        _nothing_written(env, before)
        assert reply_of(dv_send(env, o, dv_plain(env.ids), "cell-refused"))["status"] == "created"


# --- the refused (blocked) derive: the owner stops at the refusal (C5, pin-now 4) -------------------------------


def _owner_side_calls(monkeypatch) -> list:
    """Records each use of the session key or of an unblock-run function off the test's own thread."""
    unblock = importlib.import_module("engram_unblock_run")
    tid, seen = threading.get_ident(), []
    for name in ("session_key", "fetch", "start", "end"):
        real = getattr(unblock, name)

        def call(*a, _real=real, _name=name, **k):
            if threading.get_ident() != tid:
                seen.append(_name)
            return _real(*a, **k)

        monkeypatch.setattr(unblock, name, call)
    return seen


@requires_linux_owner
@pytest.mark.parametrize("name,payload,status,prepare,targets", DV_BLOCKED, ids=BLOCKED_IDS)
def test_c5_the_owner_stops_at_the_refusal_and_returns_the_targets(env, monkeypatch, name, payload, status, prepare,
                                                                   targets):
    """The wire answer holds the refusal and, beside it, the premises an unblock run would take: a pending marker, not
    retracted, not superseded. No node, edge, reward, ledger row or run file; the owner reads no session key and
    starts nothing. Wrong builds: today's function called inside the body; the targets taken from the refusal's own
    list; a retracted or superseded premise among them."""
    env.arm()
    prepare(env.home, env.ids)
    leftover_flag(env.home)
    before = store_rows(env.home)
    calls = _owner_side_calls(monkeypatch)
    with env.owner() as o:
        answer = dv_send(env, o, payload(env.ids), "cell-blocked")
    assert answer["status"] == "ok", answer
    block = reply_of(answer)
    assert block["status"] == status and "unblock_run" not in block, block
    assert "unblock" not in block["guidance"], block
    wanted = sorted(env.ids[k] for k in targets)
    lists = [sorted(found) for found in _string_lists(answer["result"])]
    premises = {env.ids[f"o{n}"] for n in range(8)}
    if wanted:
        assert wanted in lists, (wanted, answer)
    assert not [found for found in lists if set(found) <= premises and found != wanted], (wanted, lists)
    assert calls == [] and not (env.home / "unblock-runs.json").exists(), calls
    _nothing_written(env, before)


@requires_linux_owner
def test_c5_the_targets_are_sorted_whatever_the_citation_order(env):
    """Two marked premises cited in reverse id order. Wrong build: the targets in the order they were cited."""
    env.arm()
    low, high = sorted((env.ids["o0"], env.ids["o1"]))
    retract_row(env.home, env.ids["o7"])
    for node_id in (low, high):
        mark(env.home, node_id, env.ids["o7"], "retract")
    with env.owner() as o:
        answer = dv_send(env, o, {**dv_plain(env.ids), "supporting_ids": f"{high},{low}"}, "cell-target-order")
    assert answer["result"]["unblock_targets"] == [low, high], answer


# --- the vector (C2, C7, C8) ---------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind,reason", [("short", REASON_DIMENSION), ("long", REASON_DIMENSION),
                                         ("empty", REASON_DIMENSION), ("nan", REASON_NON_FINITE),
                                         ("inf", REASON_NON_FINITE), ("bool", "invalid_params"),
                                         ("string", "invalid_params")])
def test_c2_a_bad_vector_is_refused_before_any_write(env, kind, reason):
    """Wrong build: the vector stored as sent."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = dv_full(env.ids)
        answer = dv_send(env, o, payload, "cell-vector",
                         block=dv_block(env, payload, **{BLOCK_VECTOR: _bad_vector(kind)}))
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(NO_DISTANCE_VECTORS))
def test_b1_a_vector_with_no_knn_distance_is_refused_before_any_write(env, kind):
    """Wrong build: a check of the dimension and of each element only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        payload = dv_full(env.ids)
        answer = dv_send(env, o, payload, "cell-norm",
                         block=dv_block(env, payload, **{BLOCK_VECTOR: NO_DISTANCE_VECTORS[kind]}))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_NORM, answer
    _nothing_written(env, before)


@requires_linux_owner
def test_b1_a_vector_at_the_norm_boundary_is_accepted(env):
    """Wrong build: a norm check that also refuses a usable vector just inside the limit."""
    env.arm()
    with env.owner() as o:
        payload = dv_full(env.ids)
        reply = reply_of(dv_send(env, o, payload, "cell-boundary",
                                 block=dv_block(env, payload, **{BLOCK_VECTOR: BOUNDARY_VECTOR})))
    assert reply["status"] == "created", reply
    assert json.loads(derivations(env)[0][2]) == BOUNDARY_VECTOR


def _joined(p, *parts) -> str:
    return "\n".join(part for part in parts if part)


#: (name, the text a server with one wrong rule would have embedded). Each goes with `dv_full`.
WRONG_TEXTS = {
    "claim_only": lambda p: p["claim"],
    "claim_stripped": lambda p: dv_text({**p, "claim": p["claim"].strip()}),
    "summary_left_out": lambda p: p["claim"] + " " + " ".join(cj_keywords(p)),
    "keywords_left_out": lambda p: _joined(p, p["claim"], cj_summary(p)),
    "summary_as_typed": lambda p: _joined(p, p["claim"], p["recall_summary"]) + " " + " ".join(cj_keywords(p)),
    "keywords_as_typed": lambda p: _joined(p, p["claim"], cj_summary(p)) + " " + " ".join(
        str(k) for k in p["recall_keywords"]),
    "logical_chain_joined": lambda p: f"{dv_text(p)}\n{p['logical_chain']}",
    "warrant_joined": lambda p: f"{dv_text(p)}\n{p['warrant']}",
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
        payload = dv_full(env.ids)
        text = WRONG_TEXTS[kind](payload)
        assert text != dv_text(payload)
        answer = dv_send(env, o, payload, "cell-text",
                         block=dv_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        assert answer.get("remedy"), answer
        _nothing_written(env, before)
        assert dv_send(env, o, payload, "cell-text")["status"] == "ok"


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
        answer = dv_send(env, o, dv_full(env.ids), "cell-row")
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
        payload = dv_full(env.ids)
        answer = dv_send(env, o, payload, "cell-epoch",
                         block=dv_block(env, payload, **{BLOCK_EPOCH: {**env.epoch(), field: value}}))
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
    old = dv_block(env, dv_full(env.ids))
    _change_model(env, "cell-new-model")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "cell-config", block=old)
    assert answer["status"] == "rejected" and answer["reason"] == REASON_EPOCH, answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload", DV_PAYLOADS, ids=PAYLOAD_IDS)
def test_c2_a_good_vector_is_stored_as_sent_with_its_row_edges_and_mirror(env, name, payload):
    """Wrong builds: a NULL embedding on the owner path; a context edge missed or doubled."""
    env.arm()
    with env.owner() as o:
        p = payload(env.ids)
        reply = reply_of(dv_send(env, o, p, "cell-good"))
    [(node_id, claim, stored)] = derivations(env)
    assert node_id == reply[DV_ID] and claim == p["claim"] and reply["status"] == "created", reply
    assert json.loads(stored) == fake_vector(dv_text(p))
    assert edges_from(env.home, node_id) == dv_edges(env, p)
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


# --- one transaction (design cells 1 and 2, C4) ---------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "leftover_flag", "embedder_down"])
def test_c4_every_write_is_between_begin_immediate_and_the_one_commit(env, kind):
    """Wrong builds: the id allocated outside; the reward in a second transaction; no reward."""
    env.arm()
    if kind == "leftover_flag":
        leftover_flag(env.home)
    seen: list = []
    with env.owner() as o:
        o._owner_conn.set_trace_callback(seen.append)
        answer = dv_send(env, o, dv_full(env.ids), "cell-trace",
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
    assert len(at("SET utility_score")) == 2, sql  # one per premise
    assert len(at("INSERT INTO edges")) == 4, sql  # two premises, two context nodes


#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_2_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Each statement of the transaction fails in turn: either nothing changed, or (only for a read or the vector
    steps) the whole derivation was written with every edge and both rewards. Wrong builds: a body whose first half
    commits on its own; a failed context read silently dropping an edge."""
    payload = dv_full(env.ids)
    for n in range(1, 400):
        env.arm()
        before, cited = store_rows(env.home), dv_utility(env)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = dv_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 5, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, DERIVE) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert (proxy.fired.lstrip().upper().startswith("SELECT")
                or any(step in proxy.fired for step in ABSORBED_STEPS)), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = derivations(env)
        assert edges_from(env.home, node_id) == dv_edges(env, payload), (n, proxy.fired)
        assert len(ledger_rows(env.home, DERIVE)) == 1, (n, proxy.fired)
        now = dv_utility(env)
        assert now["o0"] > cited["o0"] and now["o1"] > cited["o1"], (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_2_a_failed_reward_rolls_the_whole_write_back_and_the_same_id_then_succeeds(env):
    """Wrong builds: the reward run after the commit; its error swallowed."""
    env.arm()
    block_reward(env.home, env.ids["o1"])
    before = store_rows(env.home)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "cell-reward")
        assert answer["status"] != "ok", answer
        _nothing_written(env, before)
        execute(env.home, "DROP TRIGGER cell_block_reward")
        assert reply_of(dv_send(env, o, dv_full(env.ids), "cell-reward"))["status"] == "created"


RESTAMP_TURN = 500


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = RESTAMP_TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _turns(env) -> list:
    return [query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (env.ids[k],))[0][0] for k in ("o0", "o1")]


def _block_restamp(env) -> None:
    execute(env.home, f"CREATE TRIGGER cell_block_restamp BEFORE UPDATE OF recall_turn ON nodes "
                      f"WHEN OLD.id = '{env.ids['o1']}' BEGIN SELECT RAISE(ABORT, '{PLANT}-restamp'); END")


def test_control_a_failed_restamp_on_the_direct_path_keeps_the_write_and_the_bump(env):
    """CONTROL for the cell below, flag OFF."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    assert json.loads(env.call(DERIVE, env.text(dv_full)))["status"] == "created"
    assert _turns(env) == [RESTAMP_TURN, RESTAMP_TURN], "the restamp cannot be seen"

    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    _block_restamp(env)
    turns, cited = _turns(env), dv_utility(env)
    assert json.loads(env.call(DERIVE, env.text(dv_full)))["status"] == "created"
    now = dv_utility(env)
    assert now["o0"] > cited["o0"] and now["o1"] > cited["o1"], (cited, now)
    assert _turns(env) == turns


@requires_linux_owner
def test_2_a_failed_restamp_under_the_owner_writes_nothing(env):
    """The rule for owner writes. Wrong build: the failure only warned under the owner."""
    env.arm()
    _set_turn(env)
    _block_restamp(env)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "cell-restamp")
        assert answer["status"] != "ok" and answer.get("reason") != "unknown_operation", answer
        _nothing_written(env, before)
        execute(env.home, "DROP TRIGGER cell_block_restamp")
        assert reply_of(dv_send(env, o, dv_full(env.ids), "cell-restamp"))["status"] == "created"
    assert _turns(env) == [RESTAMP_TURN, RESTAMP_TURN]


@requires_linux_owner
def test_2_a_failed_commit_leaves_the_store_as_it_was(env):
    """Wrong build: anything committed before the one COMMIT."""
    env.arm()
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = dv_send(env, o, dv_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)
    assert cache_bytes(env.home) == caches


@requires_linux_owner
def test_c4_creators_at_once_get_different_ids(env):
    """Eight at once on the same premises. Wrong build: the id read before the write lock."""
    env.arm()
    count, answers = 8, {}
    with env.owner() as o:
        payloads = {n: {**dv_plain(env.ids), "claim": f"derived claim number {n}"} for n in range(count)}
        blocks = {n: dv_block(env, p) for n, p in payloads.items()}

        def run(n):
            for _ in range(20):
                answers[n] = dv_send(env, o, payloads[n], f"cell-many-{n}", block=blocks[n])
                if answers[n].get("reason") != "busy":
                    return

        threads = [threading.Thread(target=run, args=(n,)) for n in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    ids = [reply_of(answers[n])[DV_ID] for n in range(count)]
    assert len(set(ids)) == count and sorted(d[0] for d in derivations(env)) == sorted(ids), ids


# --- replay (C1, C9, design cell 0, pin 2, pin-now 2) ------------------------------------------------------------


@requires_linux_owner
def test_c1_a_replay_on_the_wire_creates_nothing_and_rewards_once(env):
    """Wrong builds: a replay that re-inserts; a replay that rewards again."""
    env.arm()
    before = dv_utility(env)
    with env.owner() as o:
        fresh = dv_send(env, o, dv_full(env.ids), "cell-replay")
        after, rewarded = store_rows(env.home), dv_utility(env)
        replay = dv_send(env, o, dv_full(env.ids), "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    [(node_id, _claim, _emb)] = derivations(env)
    assert node_id == reply_of(fresh)[DV_ID] and edges_from(env.home, node_id) == dv_edges(env, dv_full(env.ids))
    assert rewarded["o0"] > before["o0"] and rewarded["o1"] > before["o1"] and rewarded["o2"] == before["o2"]
    assert dv_utility(env) == rewarded and store_rows(env.home) == after
    assert len(ledger_rows(env.home, DERIVE)) == 1


@requires_linux_owner
@pytest.mark.parametrize("kind", sorted(RESENT_BLOCKS))
def test_c9_replay_is_decided_before_any_vector_check(env, kind):
    """Wrong builds: the block in the digest; the vector checked before the ledger lookup."""
    env.arm()
    payload = dv_full(env.ids)
    with env.owner() as o:
        block = dv_block(env, payload)
        fresh = dv_send(env, o, payload, "cell-bit", block=block)
        stored = store_rows(env.home)
        replay = dv_send(env, o, payload, "cell-bit", block=RESENT_BLOCKS[kind](block))
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert store_rows(env.home) == stored and len(ledger_rows(env.home, DERIVE)) == 1


@requires_linux_owner
def test_c9_a_replay_after_the_stores_model_changed_is_replayed(env):
    """Wrong build: the epoch checked against the config before the ledger lookup."""
    env.arm()
    payload = dv_full(env.ids)
    with env.owner() as o:
        block = dv_block(env, payload)
        assert dv_send(env, o, payload, "cell-model-change", block=block)["status"] == "ok"
        _change_model(env, "cell-new-model")
        replay = dv_send(env, o, payload, "cell-model-change", block=block)
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert len(derivations(env)) == 1


@requires_linux_owner
@pytest.mark.parametrize("later", ["premise_retracted", "premise_marked"])
def test_c1_a_replay_after_a_premise_stopped_being_usable_is_the_reply(env, later):
    """Wrong build: the body's premise guard run again before the ledger lookup, so a committed call is refused."""
    env.arm()
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, dv_plain(env.ids), "cell-later"))
        if later == "premise_retracted":
            execute(env.home, "UPDATE nodes SET status = 'retracted', is_current = 0 WHERE id = ?", (env.ids["o0"],))
        else:
            execute(env.home, "INSERT INTO cascade_markers (node_id, cascade_event, root_node, root_op, status, "
                              "created_at) VALUES (?, 'cell', ?, 'retract', 'pending', '2026-01-01T00:00:00+00:00')",
                    (env.ids["o0"], env.ids["o7"]))
        answer = dv_send(env, o, dv_plain(env.ids), "cell-later")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    assert reply_of(answer) == fresh and len(derivations(env)) == 1


@requires_linux_owner
def test_d_the_same_id_on_derive_and_another_op_both_succeed(env):
    """The key is (op, request_id). Wrong build: a lookup by the request id alone."""
    env.arm()
    edge = {"source_id": env.ids["o6"], "target_id": env.ids["lesson"], "relation": "exemplifies"}
    with env.owner() as o:
        first = dv_send(env, o, dv_full(env.ids), "cell-two")
        second = wire(o, "engram_add_edge", {"payload_json": json.dumps(edge), "request_id": "cell-two"}, "cell-two")
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    assert len(ledger_rows(env.home, DERIVE)) == 1 and len(ledger_rows(env.home, "engram_add_edge")) == 1


@requires_linux_owner
def test_c_a_resend_with_a_good_vector_still_reports_the_failed_embedder(env):
    """Wrong build: the outcome taken from the resent block."""
    env.arm()
    payload = dv_full(env.ids)
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, payload, "cell-then-good", block=failure_block()))
        stored = store_rows(env.home)
        answer = dv_send(env, o, payload, "cell-then-good")
    assert answer["status"] == "ok" and answer["result"]["duplicate"] is True, answer
    replay = reply_of(answer)
    was, now = fresh.pop("embedding_failure"), replay.pop("embedding_failure", None)
    assert now is not None, "the replay dropped the embedding failure"
    for key in ("status", "revive_attempted_at", "revive_result", "next_revive_not_before", "message"):
        assert now.get(key) == was[key], (key, now)
    assert replay == fresh and store_rows(env.home) == stored
    assert derivations(env)[0][2] is None


CHANGES = {
    "claim": lambda p, i: {**p, "claim": p["claim"] + " "},
    "supporting_ids": lambda p, i: {**p, "supporting_ids": f"{i['o1']},{i['o0']}"},
    "logical_chain_tail": lambda p, i: {**p, "logical_chain": p["logical_chain"] + "x"},  # past the preview
    "reasoning_type": lambda p, i: {**p, "reasoning_type": "abductive_elimination"},
    "context_ids": lambda p, i: {**p, "context_ids": p["context_ids"] + ",o"},
    "warrant": lambda p, i: {**p, "warrant": p["warrant"] + " "},
    "use_stale": lambda p, i: {**p, "use_stale": False},
    "use_contested": lambda p, i: {**p, "use_contested": True},
    "recall_summary": lambda p, i: {**p, "recall_summary": p["recall_summary"] + " "},
    "recall_keywords": lambda p, i: {**p, "recall_keywords": p["recall_keywords"] + ["more"]},
    "derivation_mode": lambda p, i: {**p, "derivation_mode": "corroboration"},
}


@requires_linux_owner
@pytest.mark.parametrize("field", sorted(CHANGES))
def test_d_the_same_id_with_any_changed_param_is_request_id_reused(env, field):
    """Sent with the FIRST call's block. Wrong builds: a digest over normalised values, over some of the fields, or
    over the stored row."""
    env.arm()
    payload = dv_full(env.ids)
    with env.owner() as o:
        block = dv_block(env, payload)
        dv_send(env, o, payload, "cell-reuse", block=block)
        stored, rows = store_rows(env.home), ledger_rows(env.home, DERIVE)
        reused = dv_send(env, o, CHANGES[field](payload, env.ids), "cell-reuse", block=block)
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert PLANT not in json.dumps(reused), reused
    assert store_rows(env.home) == stored and ledger_rows(env.home, DERIVE) == rows


@requires_linux_owner
def test_pin2_the_digest_is_over_the_params_without_the_id_or_the_block(env):
    """Wrong builds: the request id or the vector block inside the digest; a digest over a re-serialised payload."""
    env.arm()
    payload = dv_full(env.ids)
    with env.owner() as o:
        dv_send(env, o, payload, "cell-digest")
    assert [r["params_digest"] for r in ledger_rows(env.home, DERIVE)] == [
        env.lg.params_digest({"payload_json": json.dumps(payload)})]


# --- the fields read back from the store (context_nodes, structure_warnings, built_on_contested) ----------------


@requires_linux_owner
def test_pin7_context_nodes_is_each_passed_id_once_in_passed_order_and_only_with_an_edge(env):
    """One good id, the same id again, one unknown id, another good id: the good ids once each, in the passed order.
    An `about` edge added later to a node the call did not pass changes nothing. Wrong builds: the parameter echoed;
    the edges listed in id order; every `about` edge of the node listed."""
    env.arm()
    i = env.ids
    passed = f"{i['o3']},{i['o3']},{PLANT}-unknown,{i['o2']}"
    payload = {**dv_plain(i), "context_ids": passed}
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, payload, "cell-ctx"))
        execute(env.home, "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'about', ?)",
                (fresh[DV_ID], i["o6"], "2026-01-01T00:00:00+00:00"))
        replay = reply_of(dv_send(env, o, payload, "cell-ctx"))
    assert fresh["context_nodes"] == [i["o3"], i["o2"]], fresh
    assert replay == fresh
    assert PLANT not in repr(ledger_rows(env.home, DERIVE))


def _set_arch(env, value: str) -> None:
    for key in ("o0", "o1"):
        execute(env.home, "UPDATE nodes SET standpoint_architecture = ? WHERE id = ?", (value, env.ids[key]))


@requires_linux_owner
def test_pin7_structure_warnings_are_computed_again_and_never_stored(env):
    """A premise's architecture, a stored column, reaches a warning. It is in no ledger column, in the fresh reply,
    and the replay shows the CURRENT value. Wrong builds: the warning sentences stored; the replay without them."""
    env.arm()
    _set_arch(env, ARCH)
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, dv_plain(env.ids), "cell-arch"))
        rows = ledger_rows(env.home, DERIVE)
        same = reply_of(dv_send(env, o, dv_plain(env.ids), "cell-arch"))
        _set_arch(env, "cell-arch-later")
        later = reply_of(dv_send(env, o, dv_plain(env.ids), "cell-arch"))
    assert any(f"single-family (all {ARCH})" in w for w in fresh["structure_warnings"]), fresh
    assert ARCH not in repr(rows), rows
    assert same == fresh
    assert any("cell-arch-later" in w for w in later["structure_warnings"]), later


@requires_linux_owner
def test_pin7_the_owner_walks_the_structure_once_and_outside_the_write(env, monkeypatch):
    """The reply's warnings are computed after the commit, so a walk inside the write is thrown away while the write
    lock is held. Wrong builds: the walk kept inside the owner write; the reply's key lost with it."""
    env.arm()
    real = env.core._validate_reasoning_structure
    inside = []

    def spy(*args, **kwargs):
        inside.append(env.core.in_owner_write())
        return real(*args, **kwargs)

    monkeypatch.setattr(env.core, "_validate_reasoning_structure", spy)
    with env.owner() as o:
        reply = reply_of(dv_send(env, o, dv_plain(env.ids), "cell-one-walk"))
    assert inside == [False], inside
    assert reply["structure_warnings"], reply


@requires_linux_owner
def test_pin7_built_on_contested_is_what_happened_when_the_node_was_written(env):
    """The contradiction is resolved after the commit: the replay still names it. Wrong build: the open
    contradictions looked up again at replay time."""
    env.arm()
    open_contradiction(env.home, env.ids["o0"])
    payload = {**dv_plain(env.ids), "use_contested": True}
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, payload, "cell-contested"))
        execute(env.home, "UPDATE nodes SET status = 'resolved' WHERE id = 'ct_cell'")
        replay = reply_of(dv_send(env, o, payload, "cell-contested"))
    assert fresh["built_on_contested"] == [env.ids["o0"]], fresh
    assert replay == fresh
    assert "built_on_contested" in json.loads(_row(env, fresh[DV_ID])[5])


@requires_linux_owner
def test_pin8_no_free_text_of_the_call_is_in_the_row_and_replay_carries_it(env):
    """A sentinel in the claim, the chain, the warrant, the summary and the keywords: in no ledger column; the echo
    fields carry it fresh and on replay. Wrong builds: the whole reply stored; `logical_chain_preview` stored."""
    env.arm()
    payload = {**dv_plain(env.ids), "claim": "SENTINEL-claim", "logical_chain": "SENTINEL-chain " * 30,
               "warrant": "SENTINEL-warrant", "recall_summary": "SENTINEL-summary",
               "recall_keywords": ["SENTINEL-kw"]}
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, payload, "cell-text-row"))
        replay = reply_of(dv_send(env, o, payload, "cell-text-row"))
    rows = ledger_rows(env.home, DERIVE)
    assert len(rows) == 1 and "SENTINEL" not in repr(rows), rows
    for reply in (fresh, replay):
        assert reply["claim"] == "SENTINEL-claim", reply
        assert reply["logical_chain_preview"] == payload["logical_chain"][:200], reply
    assert replay == fresh


@requires_linux_owner
def test_c3_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    """Wrong builds: the flag dropped on the owner path; the block stored with the row; dropped on replay."""
    env.arm()
    payload, block = dv_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(dv_send(env, o, payload, "cell-down", block=block))
    assert fresh["embedding_failure"]["detail"] == block[BLOCK_FAILURE]["detail"], fresh
    assert "embedder down" in fresh["embedding_failure"]["message"]
    assert replay == fresh
    assert PLANT not in repr(ledger_rows(env.home, DERIVE))
    assert derivations(env)[0][2] is None and flag_row(env.home)[0][2].startswith("write-embed-failed")


@requires_linux_owner
def test_pin5_free_text_in_a_stored_failure_field_is_refused(env):
    """Wrong build: a failure field stored as free text."""
    env.arm()
    text = f"{PLANT}-free text from the caller"
    before = store_rows(env.home)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "cell-free-text", block=_failure_with(revive_result=text))
    assert answer["status"] == "rejected" and answer["reason"] == REASON_BLOCK, answer
    assert text not in json.dumps(answer), answer
    _nothing_written(env, before)


@requires_linux_owner
def test_c11_a_blocked_call_with_a_failed_embedder_writes_no_flag(env):
    """Wrong build: the flag written from the block before the body has answered."""
    env.arm()
    execute(env.home, "UPDATE nodes SET status = 'retracted', is_current = 0 WHERE id = ?", (env.ids["o0"],))
    before, flag = store_rows(env.home), flag_row(env.home)
    with env.owner() as o:
        reply = reply_of(dv_send(env, o, dv_plain(env.ids), "cell-c11", block=failure_block()))
    assert reply["status"] == "blocked_tainted", reply
    assert flag_row(env.home) == flag
    _nothing_written(env, before)


@requires_linux_owner
def test_k_a_very_large_call_still_has_a_stored_reply(env):
    """Wrong build: an echo or store-read field stored."""
    env.arm()
    payload = {**dv_plain(env.ids), "claim": "long " * 6000, "logical_chain": "deep " * 6000}
    with env.owner() as o:
        fresh = reply_of(dv_send(env, o, payload, "cell-large"))
        replay = reply_of(dv_send(env, o, payload, "cell-large"))
    [row] = ledger_rows(env.home, DERIVE)
    assert row["reply"] is not None and len(row["reply"]) <= env.lg.LEDGER_REPLY_CAP_BYTES
    assert replay == fresh


@requires_linux_owner
def test_f_a_reply_over_the_cap_replays_as_a_refusal(env, monkeypatch):
    """Wrong builds: an oversize reply stored anyway; the replay running the body again."""
    env.arm()
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.owner() as o:
        assert reply_of(dv_send(env, o, dv_full(env.ids), "cell-cap"))["status"] == "created"
        stored = store_rows(env.home)
        replay = dv_send(env, o, dv_full(env.ids), "cell-cap")
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert ledger_rows(env.home, DERIVE)[0]["reply"] is None and store_rows(env.home) == stored


# --- committed, not verified (design cell 0 (a); the pending replay of a create) ----------------------------------


@requires_linux_owner
def test_a_owner_killed_after_commit_then_retried_applies_once(env):
    """C1 in a real owner process, killed after COMMIT. Wrong build: a retry that re-inserts or re-rewards."""
    env.arm()
    before = store_rows(env.home)
    payload = dv_full(env.ids)
    block = dv_block(env, payload)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(env.home), "after_commit"],
                            env=dict(os.environ, ENGRAM_HOME=str(env.home)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(env.home)})
        try:
            answer = dv_send(env, target, payload, "cell-kill", block=block)
        except (ConnectionError, OSError):
            pass
        else:
            raise AssertionError(f"the child owner answered instead of dying: {answer}")
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)
    applied, rewarded = store_rows(env.home), dv_utility(env)
    assert applied != before, "the write did not commit before the kill"
    with env.owner() as o:
        answer = dv_send(env, o, payload, "cell-kill", block=block)
    assert answer.get("commit") == "committed_unverified", answer
    assert answer["status"] == "ok" and answer.get("verdict") == "indeterminate", answer
    assert reply_of(answer)[DV_ID] == derivations(env)[0][0], answer
    assert [r["verdict"] for r in ledger_rows(env.home, DERIVE)] == ["pending"], "the replay settled the row"
    assert store_rows(env.home) == applied and dv_utility(env) == rewarded


@requires_linux_owner
def test_w1_w2_a_pending_replay_gives_its_own_id_and_commits_nothing(env, monkeypatch):
    """Wrong builds: the pending branch before the digest comparison; the replay settling the row; an id looked up in
    the store at replay time."""
    env.arm()
    skip_settle_once(env, monkeypatch)
    with env.owner() as o:
        first = reply_of(dv_send(env, o, dv_full(env.ids), "cell-pending"))
        later = reply_of(dv_send(env, o, dv_other(env.ids), "cell-later"))
        stored, rows = store_rows(env.home), ledger_rows(env.home, DERIVE)
        reused = dv_send(env, o, dv_other(env.ids), "cell-pending")
        watch = sqlite3.connect(str(env.home / "knowledge.db"))
        try:
            version = watch.execute("PRAGMA data_version").fetchone()[0]
            answer = dv_send(env, o, dv_full(env.ids), "cell-pending")
            after = watch.execute("PRAGMA data_version").fetchone()[0]
        finally:
            watch.close()
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert answer["status"] == "ok" and answer["verdict"] == "indeterminate", answer
    assert reply_of(answer)[DV_ID] == first[DV_ID] != later[DV_ID], answer
    assert after == version and store_rows(env.home) == stored and ledger_rows(env.home, DERIVE) == rows


_NEW = "(SELECT id FROM nodes WHERE type = 'derivation' AND claim LIKE '%PLANT%')"
UNDONE = {
    "node_gone": f"DELETE FROM nodes WHERE id IN {_NEW}",
    "claim_blank": f"UPDATE nodes SET claim = '' WHERE id IN {_NEW}",
    "claim_cut": f"UPDATE nodes SET claim = 'x' WHERE id IN {_NEW}",
    "all_edges_gone": f"DELETE FROM edges WHERE source_id IN {_NEW}",
    "one_edge_gone": f"DELETE FROM edges WHERE source_id IN {_NEW} AND relation = 'about' AND target_id = "
                     f"(SELECT MAX(target_id) FROM edges WHERE source_id IN {_NEW} AND relation = 'about')",
}


@requires_linux_owner
@pytest.mark.parametrize("name", sorted(UNDONE))
def test_1_a_write_that_does_not_read_back_is_not_durable(env, monkeypatch, name):
    """Wrong builds: no fresh-connection read, or one that looks at less than the node, its claim and its edges."""
    env.arm()
    real = env.eo.EngramdOwner._ledger_fresh_connection
    undone = []
    home = env.home

    def tampered(self):
        if not undone:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            try:
                if conn.execute(f"SELECT 1 FROM nodes WHERE id IN {_NEW}").fetchone():
                    conn.execute(UNDONE[name])
                    conn.commit()
                    undone.append(name)
            finally:
                conn.close()
        return real(self)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", tampered)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "cell-readback")
    assert undone and answer["status"] == "ok" and answer["verdict"] != "durable", (undone, answer)


# --- the body inside the owner's lock (pin-now 4, 6 and 8) --------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("kind", ["good", "embedder_down", "leftover_flag", "blocked"])
def test_pin8_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch, kind):
    """While the body runs under the owner's lock: no store connection of its own, no socket, no second lock, no
    embedder call, no cache write, no file opened under the home except config.json, no durability read-back, no tool
    event or telemetry record, and no session key or unblock-run call. Wrong builds: today's
    `verify_write_durability`, telemetry calls or `_cascade_unblock_on_derive_refusal` left in the body."""
    env.arm()
    if kind == "leftover_flag":
        leftover_flag(env.home)
    if kind == "blocked":
        DV_BLOCKED[0][3](env.home, env.ids)
    home, tw = env.home, tool_writes()
    derive = sys.modules["engram_derive"]
    unblock = importlib.import_module("engram_unblock_run")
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
        monkeypatch.setattr(env.core, "verify_write_durability",
                            guard("verify_write_durability", env.core.verify_write_durability))
        for name in ("emit_if_initialized", "write_telemetry_record"):
            monkeypatch.setattr(derive, name, guard(name, getattr(derive, name)))
        for name in ("session_key", "fetch", "start", "end"):
            monkeypatch.setattr(unblock, name, guard(f"unblock.{name}", getattr(unblock, name)))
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
            answer = dv_send(env, o, dv_plain(env.ids), "cell-sweep",
                             block=failure_block() if kind == "embedder_down" else None)
        finally:
            monkeypatch.undo()
            o._owner_lock = lock
    assert answer["status"] == "ok", answer
    assert ran == [DERIVE], ran
    assert violations == [], violations


# --- the authorizer (pin 7, pin-now 10) -----------------------------------------------------------------------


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
            assert json.loads(env.call(DERIVE, env.text(dv_full)))["status"] == "created"
    assert seen == BODY_WRITES, (sorted(seen - BODY_WRITES, key=repr), sorted(BODY_WRITES - seen, key=repr))


def test_pin10_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    builds: `goal_tension`'s list reused (the reward denied); a wider list (a marker write, a delete)."""
    allows = env.eo._tool_write_allows(DERIVE)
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
    """Wrong builds: a table family admitted by name for this op; no index write admitted."""
    allows = env.eo._tool_write_allows(DERIVE)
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


@requires_linux_owner
@pytest.mark.parametrize("statement", [
    "UPDATE nodes SET claim = 'changed'",
    "UPDATE nodes SET confidence = 1.0",
    "UPDATE nodes SET metadata = '{}'",
    "UPDATE cascade_markers SET status = 'resolved'",
    "DELETE FROM edges",
    "DELETE FROM owner_write_ledger",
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
    monkeypatch.setattr(tool_writes(), DERIVE, planted, raising=False)
    with env.owner() as o:
        answer = dv_send(env, o, dv_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


@requires_linux_owner
def test_pin10_a_value_shaped_like_sql_is_stored_as_data(env):
    """Wrong build: a caller's text formatted into a statement."""
    env.arm()
    text = "x'); DELETE FROM edges; DROP TABLE nodes; --"
    payload = {**dv_plain(env.ids), "claim": text, "logical_chain": text}
    with env.owner() as o:
        reply = reply_of(dv_send(env, o, payload, "cell-sql"))
        side = reply_of(dv_send(env, o, {**payload, "supporting_ids": "o'; DELETE FROM nodes; --"}, "cell-sql-id"))
    assert reply["claim"] == text and _row(env, reply[DV_ID])[1] == text
    assert "not found" in side["error"], side
    assert query(env.home, "SELECT COUNT(*) FROM edges")[0][0] > 0
