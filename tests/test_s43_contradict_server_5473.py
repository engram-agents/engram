"""S-4.3 cells for `engram_contradict`, part 2 (#5473): what the agent sees from the server, flag ON against flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import contextlib
import json
import math
import sqlite3
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FakeOwner, OpenSpy, all_keys, asked_owner, cache_bytes, execute, ledger_rows,
                          normalised, served, store_rows, tool_writes)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, BOUNDARY_VECTOR, CITE_SENTENCE,
                          CONTRADICT, CT_ID, CT_PARAM_ONLY_REFUSALS, CT_PAYLOADS, CT_REFUSALS, DIMENSION, FLAG_KEY,
                          NO_DISTANCE_VECTORS, NOT_ANALYZED, PARAM_BLOCK, PLANT, REACHED_EVENT, REASON_DIMENSION,
                          REASON_EPOCH, REASON_NON_FINITE, REASON_NORM, REASON_TEXT, SEARCH_TOOL, TEXT_BUILDER,
                          block_reward, block_vector_store, contradictions, ct_edges, ct_full, ct_other, ct_plain,
                          ct_refused, ct_text, ct_twice, ct_utility, edges_from, env, fake_vector, flag_row,
                          leftover_flag, sha, skip_settle_once, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [p[0] for p in CT_PAYLOADS]
REFUSAL_IDS = [r[0] for r in CT_REFUSALS]
#: what a create's reply calls the text to search with.
SEARCH_TEXT = "description text"
TOOL_EVENT = "engram.tool.engram_call"


def on_call(env, owner, text) -> str:
    """One flag-ON call that reached the owner as exactly one ping and one op: no second op for the reward."""
    owner.seen.clear()
    reply = env.call(CONTRADICT, text)
    asked_owner(owner, CONTRADICT)
    return reply


def off_arm(env, mp, payload_json, prepare=None, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if prepare:
        prepare(home)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(CONTRADICT, payload_json)
    return reply, store_rows(home), home, fake


def _recorded(env, mp, raising: bool = False) -> list:
    """Every tool event and telemetry record as (surface, event, body, thread), the wrapper's `reached` left out by
    name. Every loaded module that carries an emit function is patched. Leaves a sentinel-proven, empty list.
    `raising`: the tool event's emit raises, for TOOL_EVENT only."""
    got: list = []

    def note(surface, event_type, body):
        if event_type != REACHED_EVENT:
            got.append((surface, event_type, body, threading.get_ident()))

    def emit_stub(event_type, level=None, data=None, *a, **k):
        if raising and event_type == TOOL_EVENT:
            raise RuntimeError("cell: the emitter failed")
        note("emit", event_type, data)

    def record_stub(manifest_id, event_type, fields=None, *a, **k):
        note("record", event_type, fields)

    for module in list(sys.modules.values()):
        for name, stub in (("emit_if_initialized", emit_stub), ("write_telemetry_record", record_stub)):
            if callable(getattr(module, "__dict__", {}).get(name)):
                mp.setattr(module, name, stub)
    emitter = sys.modules["engram_log_emitter"].Emitter
    mp.setattr(emitter, "emit",
               lambda self, event_type, level=None, data=None, *a, **k: note("method", event_type, data))
    derive = sys.modules["engram_derive"]
    derive.emit_if_initialized("control.emit", 20, {})
    derive.write_telemetry_record(manifest_id="control", event_type="control.record", fields={})
    emitter.emit(None, "control.method", 20, {})
    assert [g[1] for g in got] == ["control.emit", "control.record", "control.method"], got
    got.clear()
    return got


def _shape(events) -> list:
    return [(surface, event, body) for surface, event, body, _thread in events]


def _calls(events) -> list:
    return [g for g in events if g[1] == TOOL_EVENT]


# --- controls: flag OFF ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CT_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(CONTRADICT, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, CONTRADICT) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, monkeypatch, kind):
    seen = []
    for _ in range(2):
        with monkeypatch.context() as m:
            reply, store, home, _fake = off_arm(env, m, env.text(ct_full), with_embedder=kind != "no_embedder",
                                                fail=-1 if kind == "embedder_down" else 0)
        seen.append((normalised(reply, home), store))
    assert seen[0] == seen[1]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_control_the_flag_off_unverified_reply_is_todays_and_emits_nothing(env, monkeypatch, verdict):
    """CONTROL: the direct path keeps its own read-back and its own text, and returns before the tool event."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    events = _recorded(env, monkeypatch)
    reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
    assert list(reply) == ["status", CT_ID, "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert reply[CT_ID] == contradictions(env.home)[0][0]
    assert _calls(events) == [], events


def test_control_the_flag_off_tool_event_is_one_emit_and_one_record(env, monkeypatch):
    """CONTROL for the telemetry cells: what one direct call emits."""
    env.arm()
    env.set_flag(ABSENT)
    events = _recorded(env, monkeypatch)
    reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
    assert [(g[0], g[1]) for g in events] == [("emit", TOOL_EVENT), ("record", TOOL_EVENT)], events
    assert events[0][2] == {"tool_name": CONTRADICT, "target_id": env.ids["o0"], "target_id_b": env.ids["o1"],
                            "action_type": "contradict", "result_status": "created",
                            "result_node_id": reply[CT_ID]}, events


# --- 3a: old path and new path end equal (C2, C3, the reward) -----------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", CT_PAYLOADS, ids=PAYLOAD_IDS)
def test_3a_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Equal replies (key order, the two linked claims, the root-cause default), stores (embedding, restore flag,
    utility and restamp of both sides), vector mirror and cache files. Named difference: the ledger table. Wrong
    builds: the reward left off the owner path or done twice; a server that embeds the description alone."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)[CT_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[CT_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    [(_node_id, claim, stored)] = contradictions(home)
    assert claim == ct_text(payload(env.ids)) and (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(ct_text(payload(env.ids)))
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
        assert len(fake.revives) == len(off_fake.revives)
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("name,payload,error,prepare", CT_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, error, prepare):
    """Wrong builds: the server answering a refusal itself in other words; a refusal recorded under the id; a tool
    event for a refused call."""
    text = env.text(payload)
    good = env.text({**ct_full(env.ids), "node_id_a": env.ids["o5"], "node_id_b": env.ids["o6"]})
    with monkeypatch.context() as m:
        off, _store, off_home, _fake = off_arm(env, m, text, prepare=lambda home: prepare(home, env.ids))
    with env.on() as o, env.pinned_request_id("cell-refused"):
        home = env.home
        prepare(home, env.ids)
        env.embedder(monkeypatch)
        events = _recorded(env, monkeypatch)
        store, caches = store_rows(home), cache_bytes(home)
        on = on_call(env, o, text)  # the owner answers a refusal, the required-field ones included
        assert on == off == json.dumps({"error": error(env.ids)})
        assert store_rows(home) == store and cache_bytes(home) == caches
        assert ledger_rows(home, CONTRADICT) == [] and events == [], events
        retry = json.loads(on_call(env, o, good))
    assert retry["status"] == "created", retry
    assert len(ledger_rows(home, CONTRADICT)) == 1


#: what a definite failure must not say: that the outcome is open, or that the agent should read back or send again.
NOT_DEFINITE = ("pending", "unverified", "indeterminate", "unknown", "durability", "may have", "may or may not",
                "cannot be confirmed", "re-verif", "read it back", "read the current state", "search for it",
                "engram_inspect", "engram_query", "retry", "resend", "try again", "call again", "send it again",
                "repeat the call", "then repeat")


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
def test_pin6_one_node_named_twice_is_a_definite_failure_with_the_flag_on(env, monkeypatch, fail):
    """The design seat's ruling: today's missing refusal stays as it is with the flag OFF (its own issue), and with the
    flag ON the agent gets a DEFINITE failure: nothing was written, with no word that the outcome is open and no
    invitation to read back or send again ("do not retry" is allowed). No node, edge, reward, flag, ledger row or
    tool event.

    Named wrong builds: the owner's catch-all answer reaching the agent as "the outcome is unknown ... may have
    committed"; and today's `<op>_write_failed` answer passed through with its remedy "retry with the SAME
    request_id", which the agent cannot do and which would fail again. Also: one side of the contradiction kept.

    Where the refusal is made (the owner, or the server comparing the two ids) is left open, and so is whether the
    server embeds first: with the flag ON it embeds before the owner can refuse anything."""
    with env.on() as o:
        home = env.home
        leftover_flag(home)
        env.embedder(monkeypatch, fail=fail)
        events = _recorded(env, monkeypatch)
        before = store_rows(home)
        reply = json.loads(env.call(CONTRADICT, env.text(ct_twice)))  # a reply, not an exception
        assert reply.get("status") in (None, "rejected"), reply
        assert not set(reply) & {CT_ID, "commit", "durability", "attempted", "conflicts"}, reply
        said = json.dumps(reply).lower()
        assert "nothing was written" in said, reply
        for allowed in ("do not retry", "do not resend"):
            said = said.replace(allowed, "")
        assert not [w for w in NOT_DEFINITE if w in said], ([w for w in NOT_DEFINITE if w in said], reply)
        assert store_rows(home) == before and ledger_rows(home, CONTRADICT) == []
        assert events == [], events
        on_call(env, o, env.text(ct_plain))  # the flag is honoured at all


@pytest.mark.parametrize("key", ["node_id", "id", CT_ID, "confidence", "session_id", "session_key", "home",
                                 "db_path", FLAG_KEY])
def test_pin9_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch, key):
    """Wrong build: the closed field set not checked before the owner is asked."""
    env.embedder(monkeypatch)
    text = json.dumps({**ct_plain(env.ids), key: env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(CONTRADICT, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(CONTRADICT, text) == off
        assert CONTRADICT not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, CONTRADICT) == []
        on_call(env, o, env.text(ct_plain))  # the flag is honoured at all


def test_11_both_arms_run_the_same_body(env, monkeypatch):
    """Wrong build: a second copy of the statements written for the owner."""
    derive = sys.modules["engram_derive"]
    real, threads = derive._contradict_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(derive, "_contradict_impl", spy)
    monkeypatch.setattr(env.srv, "_contradict_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(CONTRADICT, env.text(ct_full))
    with env.on() as o:
        on_call(env, o, env.text(ct_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- the reward (C1) -------------------------------------------------------------------------------------------


def test_c1_both_sides_are_rewarded_as_off_and_not_again_by_a_second_call_of_the_same_id(env, monkeypatch):
    """Utility of the two sides after the fresh call equals the flag-OFF call's; unchanged by the replay; the unnamed
    node untouched. Wrong builds: a second reward sent by the server; a reward on replay; no reward."""
    env.embedder(monkeypatch)
    with monkeypatch.context() as m:
        off_arm(env, m, env.text(ct_full))
    off = ct_utility(env)
    with env.on() as o, env.pinned_request_id("cell-reward"):
        env.embedder(monkeypatch)
        before = ct_utility(env)
        on_call(env, o, env.text(ct_full))
        fresh = ct_utility(env)
        on_call(env, o, env.text(ct_full))
        replayed = ct_utility(env)
    assert fresh == off == replayed, (off, fresh, replayed)
    assert fresh["o0"] > before["o0"] and fresh["o1"] > before["o1"] and fresh["o2"] == before["o2"]


def test_2_a_failed_reward_writes_nothing_with_the_flag_on(env, monkeypatch):
    """The reward's UPDATE fails: no node, no ledger row, no tool event, and the agent is not told it was created.
    Wrong builds: the reward in a second transaction or a second op; its failure swallowed."""
    env.embedder(monkeypatch)
    with env.on() as o:
        block_reward(env.home, env.ids["o1"])
        events = _recorded(env, monkeypatch)
        before = store_rows(env.home)
        reply = on_call(env, o, env.text(ct_full))
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and ledger_rows(env.home, CONTRADICT) == []
        assert _calls(events) == [], events


# --- what the server sends (C7, C9, pin-now 1, 4, 6) ----------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CT_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, name, payload):
    """Params are exactly {payload_json, request_id, embedding}; the hash and the vector are of the joined claim the
    row will hold. Wrong builds: the description alone; the default "Not analyzed yet" joined; the two parts
    stripped; an id derived from the payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    wanted = ct_text(payload(env.ids))
    with env.on() as o:
        ids = []
        for _ in range(2):
            reply = json.loads(on_call(env, o, text))
            assert reply["status"] == "created", reply
            sent = o.seen[-1][1]
            assert set(sent) == {"payload_json", "request_id", PARAM_BLOCK}, sorted(sent)
            assert sent["payload_json"] == text
            block = sent[PARAM_BLOCK]
            assert set(block) == {BLOCK_VECTOR, BLOCK_SHA, BLOCK_EPOCH}, sorted(block)
            assert block[BLOCK_SHA] == sha(wanted) and block[BLOCK_VECTOR] == fake_vector(wanted)
            assert block[BLOCK_EPOCH] == env.epoch()
            ids.append(sent["request_id"])
    assert ids[0] != ids[1] and all(0 < len(i.encode()) <= 128 for i in ids), ids
    assert [t for t, _ in fake.embeds] == [wanted, wanted]


def test_the_server_says_skipped_when_it_has_no_embedder(env):
    """Wrong builds: a failure block, or no block, for a server with no embedder."""
    with env.on() as o:
        on_call(env, o, env.text(ct_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


def test_pin1_one_text_builder_serves_both_sides(env, monkeypatch):
    """Wrong build: the server or the owner-side row check joining the text itself."""
    real = getattr(env.core, TEXT_BUILDER)
    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, TEXT_BUILDER, lambda *a, **k: real(*a, **k) + " and more")
    wanted = ct_text(ct_full(env.ids)) + " and more"
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(ct_full)))
        sent = o.seen[-1][1][PARAM_BLOCK]
    assert reply["status"] == "created", reply
    assert sent[BLOCK_SHA] == sha(wanted) and [t for t, _ in fake.embeds] == [wanted]
    assert json.loads(contradictions(env.home)[0][2]) == fake_vector(wanted)


def test_pin9_the_id_is_allocated_by_the_owner_not_by_the_server(env, monkeypatch):
    """Wrong build: an id reserved by the server before the call."""
    env.embedder(monkeypatch)
    with env.on() as o:
        real, raced = env.ec.write, []

        def racing(method, params, **kw):
            if method == CONTRADICT and not raced:
                env.set_flag(False)
                raced.append(json.loads(env.call(CONTRADICT, env.text(ct_plain)))[CT_ID])
                env.set_flag(True)
            return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "write", racing)
        reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
        assert raced, f"flag ON: the owner was not asked to run {CONTRADICT}; it served {served(o)}"
    assert reply["status"] == "created" and reply[CT_ID] != raced[0], (reply, raced)
    assert len(contradictions(env.home)) == 2


@pytest.mark.parametrize("kind", ["good", "recovered", "still_failing"])
def test_pin6_every_embedder_call_is_in_the_server_and_before_the_owner_is_asked(env, monkeypatch, kind):
    """Wrong builds: the owner embedding; a reload inside a write transaction."""
    fake = env.embedder(monkeypatch, fail={"good": 0, "recovered": 1, "still_failing": -1}[kind])
    text, tid = env.text(ct_full), threading.get_ident()
    free, asked_first = [], []
    with env.on() as o:
        home = env.home

        def probe():
            conn = sqlite3.connect(str(home / "knowledge.db"), timeout=0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
                free.append(True)
            except sqlite3.OperationalError:
                free.append(False)
            finally:
                conn.close()
            asked_first.append(CONTRADICT in served(o))

        fake.on_revive = probe
        real = fake.embed

        def embed(*a):
            asked_first.append(CONTRADICT in served(o))
            return real(*a)

        fake.embed = embed
        reply = json.loads(on_call(env, o, text))
    assert reply["status"] == "created", reply
    assert {t for _, t in fake.embeds + fake.revives} == {tid}, "an embedder call off the server's thread"
    assert asked_first and not any(asked_first), asked_first
    assert len(fake.revives) == (0 if kind == "good" else 1) and len(free) == len(fake.revives) and all(free), free
    assert ("embedding_failure" in reply) == (kind == "still_failing"), reply


def test_c3_the_cooldown_is_todays(env, monkeypatch):
    """Two calls with the embedder down: one reload, the second reply says `cooldown`, on both paths. Wrong
    builds: a reload on every call; no revive on the server."""
    results = []
    for flag in (False, True):
        env.arm()
        env.set_flag(flag)
        fake = env.embedder(monkeypatch, fail=-1)
        with env.owner() as o:
            replies = [json.loads(env.call(CONTRADICT, env.text(ct_full))) for _ in range(2)]
            assert (CONTRADICT in served(o)) is flag, served(o)
        results.append((len(fake.revives), len(fake.embeds),
                        [r["embedding_failure"]["revive_result"] for r in replies], flag_row(env.home)[0][:2]))
    assert results[0] == results[1] and results[1][2] == ["still-failing", "cooldown"], results


# --- the restore flag and the vector's own store step (C10, C11) ----------------------------------------------------


@pytest.mark.parametrize("cause,all_embedded", [("write-embed-failed: left over", True),
                                                ("write-embed-failed: left over", False),
                                                ("regeneration-pending", True)],
                         ids=["cleared", "rewritten_for_other_debt", "another_cause_kept"])
def test_c10_a_good_vector_treats_a_leftover_flag_as_today(env, monkeypatch, cause, all_embedded):
    """NAMED WRONG BUILD: the flag left as it was on the owner path."""
    text = env.text(ct_full)

    def prepare(home):
        leftover_flag(home, cause, all_embedded)

    with monkeypatch.context() as m:
        _off, off_store, off_home, _fake = off_arm(env, m, text, prepare=prepare)
    off_flag = flag_row(off_home)[0]
    with env.on() as o:
        prepare(env.home)
        env.embedder(monkeypatch)
        on_call(env, o, text)
    assert store_rows(env.home) == off_store
    assert flag_row(env.home)[0][:2] == off_flag[:2]
    if cause.startswith("write-embed-failed"):
        assert not (flag_row(env.home)[0][2] or "").startswith("write-embed-failed"), flag_row(env.home)


def test_c10_a_failed_vector_store_keeps_the_node_and_names_the_store_stage(env, monkeypatch):
    """Wrong builds: the whole write rolled back; "embedder down" said for a store failure; the exception's text
    stored."""
    payload_json = env.text(ct_full)
    with monkeypatch.context() as m:
        off, off_store, _off_home, _fake = off_arm(env, m, payload_json, prepare=block_vector_store)
    assert "store error" in json.loads(off)["embedding_failure"]["message"]
    with env.on() as o, env.pinned_request_id("cell-store"):
        home = env.home
        block_vector_store(home)
        fake = env.embedder(monkeypatch)
        fresh = json.loads(on_call(env, o, payload_json))
        replay = json.loads(on_call(env, o, payload_json))
    assert fresh["status"] == "created" and not fake.revives, fresh
    failure = fresh["embedding_failure"]
    assert failure["status"] == "failed" and "store" in failure["message"], failure
    assert "embedder down" not in failure["message"] and PLANT not in json.dumps(failure), failure
    assert failure["detail"] and len(failure["detail"].split()) == 1, failure
    assert replay == fresh
    [(node_id, _claim, stored)] = contradictions(home)
    assert stored is None and edges_from(home, node_id) == ct_edges(env.ids["o0"], env.ids["o1"])
    assert flag_row(home)[0][2].startswith("write-embed-failed: store"), flag_row(home)
    [row] = ledger_rows(home, CONTRADICT)
    assert PLANT not in repr(row), row
    differing = {name for name in off_store if off_store[name] != store_rows(home)[name]}
    assert differing <= {"embedding_restore_state"}, differing


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
@pytest.mark.parametrize("name,payload,error,prepare", CT_REFUSALS, ids=REFUSAL_IDS)
def test_c11_a_refused_call_changes_no_flag(env, monkeypatch, name, payload, error, prepare, fail):
    """Wrong build: the flag set by the server when its embedder fails, before it knows the call is refused."""
    with env.on() as o:
        home = env.home
        leftover_flag(home)
        prepare(home, env.ids)
        env.embedder(monkeypatch, fail=fail)
        before = store_rows(home)
        reply = json.loads(on_call(env, o, env.text(payload)))
        assert reply == {"error": error(env.ids)}, reply
        assert store_rows(home) == before and ledger_rows(home, CONTRADICT) == []


@pytest.mark.parametrize("name,payload,error,prepare",
                         [r for r in CT_REFUSALS if r[0] in CT_PARAM_ONLY_REFUSALS],
                         ids=[r[0] for r in CT_REFUSALS if r[0] in CT_PARAM_ONLY_REFUSALS])
def test_a_call_refused_from_its_params_is_not_embedded(env, monkeypatch, name, payload, error, prepare):
    """The refusals the server can see without the store. (One that needs the store is embedded first: the server
    opens none.) Wrong build: the server embedding without looking at the three required fields."""
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        reply = json.loads(on_call(env, o, env.text(payload)))
    assert reply == {"error": error(env.ids)}, reply
    assert fake.embeds == [], fake.embeds


@pytest.mark.parametrize("field", ["description", "root_cause"])
def test_a_call_whose_row_cannot_hold_its_text_is_not_embedded(env, monkeypatch, field):
    """Both texts are in the claim column, so the insert refuses half an emoji in either and today's path never
    reaches the embedder. Wrong build: the server's "row text" without that part."""
    with env.on() as o:
        before = store_rows(env.home)
        fake = env.embedder(monkeypatch)
        with contextlib.suppress(Exception):
            assert '"created"' not in env.call(CONTRADICT, json.dumps({**ct_plain(env.ids), field: "cut \ud83d"}))
        asked_owner(o, CONTRADICT)
        assert store_rows(env.home) == before and ledger_rows(env.home, CONTRADICT) == []
    assert fake.embeds == [], fake.embeds


BAD_VECTORS = {
    "short": (lambda t: fake_vector(t)[:-1], REASON_DIMENSION),
    "long": (lambda t: fake_vector(t) + [0.5], REASON_DIMENSION),
    "nan": (lambda t: [math.nan] * DIMENSION, REASON_NON_FINITE),
    "inf": (lambda t: [math.inf] + fake_vector(t)[1:], REASON_NON_FINITE),
    **{kind: (lambda t, v=v: v, REASON_NORM) for kind, v in NO_DISTANCE_VECTORS.items()},
}


@pytest.mark.parametrize("kind", sorted(BAD_VECTORS))
def test_c2_the_server_refuses_a_bad_vector_before_the_call(env, monkeypatch, kind):
    """Wrong build: the vector sent on unchecked."""
    vector, reason = BAD_VECTORS[kind]
    env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch, vector=vector)
    store = store_rows(env.home)
    with env.owner() as o:
        reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
        assert CONTRADICT not in served(o), served(o)
    assert reply.get("status") == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy"), reply
    assert store_rows(env.home) == store and ledger_rows(env.home, CONTRADICT) == []


def test_b1_the_server_sends_a_vector_at_the_norm_boundary(env, monkeypatch):
    """Wrong build: a server-side norm check stricter than the owner's."""
    env.embedder(monkeypatch, vector=lambda t: BOUNDARY_VECTOR)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(ct_full)))
    assert reply["status"] == "created" and "embedding_failure" not in reply, reply


@pytest.mark.parametrize("field,value,reason", [(BLOCK_SHA, sha("another text"), REASON_TEXT),
                                                (BLOCK_EPOCH, "other_model", REASON_EPOCH)],
                         ids=["text", "model"])
def test_c7_c8_the_agent_is_told_the_refusal_by_name_and_what_to_do(env, monkeypatch, field, value, reason):
    """Wrong build: the owner's refusal reason or remedy lost in the server."""
    env.embedder(monkeypatch)
    with env.on() as o:
        real = env.ec.write

        def altered(method, params, **kw):
            block = dict(params.get(PARAM_BLOCK) or {})
            block[field] = {**block[field], "model": "cell-model"} if value == "other_model" else value
            return real(method, {**params, PARAM_BLOCK: block}, **kw)

        store = store_rows(env.home)
        monkeypatch.setattr(env.ec, "write", altered)
        reply = json.loads(on_call(env, o, env.text(ct_full)))
    assert reply["status"] == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy") and CT_ID not in reply, reply
    assert store_rows(env.home) == store


# --- replay, lost acks, telemetry (C1, C6, C9, pin 8) ---------------------------------------------------------------


def test_c1_a_lost_ack_is_resent_unchanged_and_creates_one_contradiction(env, monkeypatch):
    """Wrong builds: a fresh id, or a fresh embed, on the resend; a second reward."""
    payload_json = env.text(ct_full)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = env.call(CONTRADICT, payload_json)
        ops = [p for method, p in o.seen if method == CONTRADICT]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, CONTRADICT)) == 1


def test_c6_a_fresh_call_emits_the_tool_event_once_and_a_replay_none(env, monkeypatch):
    """The event and its outcome record are the flag-OFF call's, field for field, both made on the server's thread;
    the replay of the same request id makes none, its reply is the same bytes and carries no marker at any depth.
    `engram.telemetry.reached` is excluded by name. Wrong builds: no event on the owner path; the body emitting inside
    the owner as well; an event on replay; freshness read from a marker put into the reply."""
    text = env.text(ct_full)
    env.embedder(monkeypatch)
    events = _recorded(env, monkeypatch)
    env.arm()
    env.set_flag(ABSENT)
    env.call(CONTRADICT, text)
    off_events = _shape(events)
    assert len(off_events) == 2, off_events
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        events.clear()
        fresh = on_call(env, o, text)
        fresh_events = list(events)
        store, rows = store_rows(home), ledger_rows(home, CONTRADICT)
        events.clear()
        replay = on_call(env, o, text)
    assert _shape(fresh_events) == off_events, (off_events, fresh_events)
    assert {g[3] for g in fresh_events} == {threading.get_ident()}, fresh_events
    assert events == [], events
    assert replay == fresh
    for reply in (fresh, replay):
        assert not all_keys(json.loads(reply)) & {"duplicate", "replayed", "verdict", "fresh", "post_commit"}, reply
    assert store_rows(home) == store and ledger_rows(home, CONTRADICT) == rows


def test_c6_freshness_is_the_owners_answer_beside_the_reply(env, monkeypatch):
    """The owner's first answer is altered to say `duplicate`, outside the reply, with no resend: no tool event. Wrong
    builds: freshness decided by the server's own state (a first send of an id), or from anything in the reply."""
    env.embedder(monkeypatch)
    with env.on() as o:
        events = _recorded(env, monkeypatch)
        real, altered = env.ec.write, []

        def as_duplicate(method, params, **kw):
            answer = real(method, params, **kw)
            altered.append(answer.result["duplicate"])
            return env.ec.Ok({**answer.result, "duplicate": True}, kw.get("request_id"))

        monkeypatch.setattr(env.ec, "write", as_duplicate)
        reply = json.loads(on_call(env, o, env.text(ct_full)))
    assert altered == [False], altered
    assert reply["status"] == "created" and events == [], (reply, events)


def test_c6_a_call_whose_first_answer_was_lost_emits_the_tool_event_once(env, monkeypatch):
    """One agent call: the write is made once, its answer is lost, the resend is answered from the ledger. The server
    has emitted nothing for this write, so it emits once. A CHOICE of these cells: the issue says once per fresh call
    and none on replay, and does not name this case. Wrong builds: the event tied to `duplicate` alone (none); one per
    send (two)."""
    env.embedder(monkeypatch)
    with env.on() as o:
        events = _recorded(env, monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
        ops = [p for method, p in o.seen if method == CONTRADICT]
        assert len(ops) == 2, served(o)
    assert reply["status"] == "created", reply
    assert [(g[0], g[1]) for g in events] == [("emit", TOOL_EVENT), ("record", TOOL_EVENT)], events


def test_c6_a_failing_emitter_is_todays_and_never_fails_the_write(env, monkeypatch):
    """Wrong builds: the server's emit unprotected (a committed write then reads as an error); no `init_failed`
    record."""
    text = env.text(ct_full)
    env.embedder(monkeypatch)
    events = _recorded(env, monkeypatch, raising=True)
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(CONTRADICT, text)
    off_events, off_home = _shape(events), env.home
    assert off_events == [("record", TOOL_EVENT, {"outcome": "init_failed"})], off_events
    with env.on() as o:
        events.clear()
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert _shape(events) == off_events, events


def test_d_the_same_id_with_another_description_echoes_nothing_and_emits_nothing(env, monkeypatch):
    """Wrong build: the refusal of a reused id quoting either call's text or a linked claim."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-reuse"):
        on_call(env, o, env.text(ct_full))
        store = store_rows(env.home)
        events = _recorded(env, monkeypatch)
        reply = json.loads(on_call(env, o, env.text(ct_other)))
    assert reply["status"] == "rejected" and reply["reason"] == "request_id_reused", reply
    said = json.dumps(reply)
    assert PLANT not in said and "Fixture claim" not in said, reply
    assert store_rows(env.home) == store and events == [], events


def test_pin7_a_replay_after_a_side_was_edited_shows_the_current_claim(env, monkeypatch):
    """Wrong build: the server keeping the first reply, or the owner a stored claim."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-later-edit"):
        fresh = json.loads(on_call(env, o, env.text(ct_plain)))
        execute(env.home, "UPDATE nodes SET claim = 'edited-a' WHERE id = ?", (env.ids["o0"],))
        replay = json.loads(on_call(env, o, env.text(ct_plain)))
    assert fresh["root_cause"] == NOT_ANALYZED, fresh
    fresh["conflicts"]["node_a"]["claim"] = "edited-a"
    assert replay == fresh


# --- committed but unverified (failure shape a; pin 3) ----------------------------------------------------------

VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
def test_a_an_unverified_create_is_reported_field_by_field(env, monkeypatch, verdict):
    """No tool event, as today's direct path gives none. Wrong builds: a success reply for an unverified write; the
    owner's remedy passed through; the cite sentence dropped; a second reward on the second call; a linked claim or a
    `created` event for an unverified write."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
    text = env.text(ct_full)
    with env.on() as o, env.pinned_request_id("cell-unverified"):
        events = _recorded(env, monkeypatch)
        fresh = json.loads(on_call(env, o, text))
        rewarded = ct_utility(env)
        replay = json.loads(on_call(env, o, text))
    assert fresh["status"] == VERDICTS[verdict], fresh
    [(node_id, _claim, _emb)] = contradictions(env.home)
    assert fresh[CT_ID] == node_id and fresh.get("durability"), fresh
    assert fresh["attempted"] == {"description": ct_full(env.ids)["description"]}, fresh
    assert "conflicts" not in fresh, fresh
    error = fresh["error"].lower()
    for phrase in ("do not retry", "second", tool_writes().READ_TOOLS[CONTRADICT]):
        assert phrase in error, (phrase, error)
    assert CITE_SENTENCE in fresh["error"], fresh["error"]
    said = json.dumps(fresh).lower()
    assert "request_id" not in said and "request id" not in said and "request-id" not in said, fresh
    assert not all_keys(fresh) & {"duplicate", "replayed", "verdict"}
    assert replay == fresh and len(ledger_rows(env.home, CONTRADICT)) == 1
    assert ct_utility(env) == rewarded and events == [], events


def test_a_a_resend_that_finds_a_pending_row_still_gives_the_created_id(env, monkeypatch):
    """Wrong builds: the pending replay answered as a refusal with no id; answered as a success."""
    env.embedder(monkeypatch)
    skip_settle_once(env, monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(CONTRADICT, env.text(ct_plain)))
        ops = [p for method, p in o.seen if method == CONTRADICT]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
    [(node_id, _claim, _emb)] = contradictions(env.home)
    assert [r["verdict"] for r in ledger_rows(env.home, CONTRADICT)] == ["pending"]
    assert reply["status"] == "durability_indeterminate" and reply.get(CT_ID) == node_id, reply
    assert reply["durability"]["commit"] == "committed_unverified", reply
    assert CITE_SENTENCE in reply["error"] and "do not retry" in reply["error"].lower(), reply


UNKNOWN_OUTCOMES = {
    "both_sends_unanswered": lambda env, o: (_lost(env, o), _lost(env, o)),
    "resend_refused": lambda env, o: (_lost(env, o), lambda rid: env.ec.Rejected(
        "busy", "the owner was busy", "try later", request_id=rid)),
    "unusable_answer": lambda env, o: (lambda rid: object(),),
    "ack_with_no_reply": lambda env, o: (lambda rid: env.ec.Ok({}, rid),),
    "internal_error": lambda env, o: (lambda rid: env.ec.Rejected(
        "internal_error", "the owner failed", "none", request_id=rid),),
}


@pytest.mark.parametrize("kind", sorted(UNKNOWN_OUTCOMES))
def test_a_an_unknown_outcome_of_a_create_names_the_search(env, monkeypatch, kind):
    """Wrong builds: "read the current state back" with no way to; another tool's text field named."""
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, *UNKNOWN_OUTCOMES[kind](env, o))
        o.seen.clear()
        reply = json.loads(env.call(CONTRADICT, env.text(ct_plain)))
        assert CONTRADICT in served(o), served(o)
    assert reply["status"] in ("unavailable", "rejected") and CT_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and SEARCH_TEXT in said, said
    assert "nothing was written" not in said, said
    assert len(contradictions(env.home)) == 1


def test_a_a_replay_that_cannot_be_reproduced_names_the_search(env, monkeypatch):
    """Wrong build: "read the current state back" with no way to."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        reply = json.loads(env.call(CONTRADICT, env.text(ct_plain)))
    assert reply["status"] == "rejected" and reply["reason"] == "replayed_unreproducible", reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and SEARCH_TEXT in said and "nothing was written" not in said, said
    assert len(contradictions(env.home)) == 1


def _pending_and_over_cap(env, mp, owner):
    skip_settle_once(env, mp)
    mp.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    _answers(env, mp, _lost(env, owner))
    return "replayed_unreproducible"


def _unverified_and_unbuildable(env, mp, owner):
    def broken(*a, **k):
        raise RuntimeError("cell: the reply cannot be built")

    mp.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")
    mp.setattr(tool_writes(), "render", broken)
    return "committed_reply_unbuildable"


NO_ID_PATHS = {"pending_row_over_cap": _pending_and_over_cap, "unbuildable_reply": _unverified_and_unbuildable}


@pytest.mark.parametrize("path", sorted(NO_ID_PATHS))
def test_a_committed_unverified_with_no_id_names_the_search(env, monkeypatch, path):
    """No id to give: no `contradiction_id`, do not retry, the search named. Wrong build: the search text added only
    to the unknown-outcome replies."""
    env.embedder(monkeypatch)
    with env.on() as o:
        reason = NO_ID_PATHS[path](env, monkeypatch, o)
        real, answers = env.ec.write, []

        def spy(method, params, **kw):
            answers.append(real(method, params, **kw))
            return answers[-1]

        monkeypatch.setattr(env.ec, "write", spy)
        o.seen.clear()
        reply = json.loads(env.call(CONTRADICT, env.text(ct_plain)))
        assert CONTRADICT in served(o), served(o)
    last = answers[-1]
    assert isinstance(last, env.ec.Rejected) and (last.reason, last.commit) == (reason, "committed_unverified"), last
    assert reply["status"] == "durability_indeterminate" and reply.get(CT_ID) is None, reply
    said = json.dumps(reply)
    assert "do not retry" in said.lower() and SEARCH_TOOL in said and SEARCH_TEXT in said, said
    assert len(contradictions(env.home)) == 1


def test_c_a_replay_after_the_vector_was_filled_in_answers_as_the_first(env, monkeypatch):
    """Wrong build: the replay looking at the node's embedding to decide."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-filled"):
        block_vector_store(env.home)
        fresh = on_call(env, o, env.text(ct_plain))
        assert "store" in json.loads(fresh)["embedding_failure"]["message"], fresh
        execute(env.home, "DROP TRIGGER cell_block_vector")
        execute(env.home, "UPDATE nodes SET embedding = ? WHERE type = 'contradiction'",
                (json.dumps(fake_vector(ct_text(ct_plain(env.ids)))),))
        replay = on_call(env, o, env.text(ct_plain))
    assert replay == fresh


# --- the server never opens the store (pin 4) -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["fresh_and_replay", "embedder_down", "leftover_flag", "refused"])
def test_pin4_the_server_opens_the_store_zero_times(env, monkeypatch, kind):
    """The text build, the two sides' checks and claims, the vector, the failure, the flag and the reward included.
    Wrong build: any read or reward left in the server."""
    text = env.text(ct_refused if kind == "refused" else ct_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(CONTRADICT, env.text(ct_full))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(CONTRADICT, env.text(ct_full))
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o, env.pinned_request_id("cell-opens"):
        if kind == "leftover_flag":
            leftover_flag(env.home)
        env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
        spy.records.clear()
        on_call(env, o, text)
        if kind == "fresh_and_replay":
            on_call(env, o, text)
    assert spy.records == [], spy.records


# --- owner down, refusing, silent, another store (design cells 4, 5; pin 5) ---------------------------------------


@pytest.fixture
def fake_owner(env):
    made = []

    def make(ping_result):
        made.append(FakeOwner(env, ping_result))
        return made[-1]

    yield make
    for f in made:
        f.close()


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
def test_4_owner_down_is_unavailable_and_nothing_is_read_or_written(env, monkeypatch, fail):
    """NAMED WRONG BUILD: fall back to direct when nothing is listening."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch, fail=fail)
    events = _recorded(env, monkeypatch)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    for key in ("agent_steps", "human_steps"):
        assert reply.get(key) and all(isinstance(s, str) and s.strip() for s in reply[key]), (key, reply)
    assert FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches
    assert _calls(events) == [], events


def test_5_an_owner_that_refuses_is_rejected_with_its_reason(env, monkeypatch):
    """Wrong builds: a fallback to the direct path on a refusal; the reason dropped."""
    env.embedder(monkeypatch)
    with env.on() as o:
        store = store_rows(env.home)
        o._methods[CONTRADICT] = lambda *a, **k: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
        opened = list(spy.records)
    assert reply.get("status") == "rejected" and reply["reason"] == "cell_refusal", reply
    assert "the cell says no" in json.dumps(reply) and "agent_steps" not in reply
    assert opened == [] and store_rows(env.home) == store


def test_5_an_owner_that_never_answers_the_op_is_unavailable(env, fake_owner, monkeypatch):
    """Wrong builds: a fallback to the direct path on a timeout; a resend under another id."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store = store_rows(home)
    owner = fake_owner({"contract_version": env.ec.CONTRACT_VERSION, "store_path": str(env.core.DB_PATH)})
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    ops = [r for r in owner.requests if r["method"] == CONTRADICT]
    assert ops and all(r["params"] == ops[0]["params"] for r in ops), owner.methods()
    assert opened == [] and store_rows(home) == store


@pytest.mark.parametrize("kind", ["another_store", "unnamed"])
def test_pin5_an_owner_of_another_store_gets_no_op(env, fake_owner, monkeypatch, kind):
    """Wrong build: the op sent without checking which store the owner serves."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store = store_rows(home)
    elsewhere = str(env.base / "elsewhere" / "knowledge.db")
    ping = {"contract_version": env.ec.CONTRACT_VERSION}
    if kind == "another_store":
        ping["store_path"] = elsewhere
    owner = fake_owner(ping)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(CONTRADICT, env.text(ct_full)))
    opened = list(spy.records)
    assert reply.get("status") == "rejected" and str(env.core.DB_PATH) in json.dumps(reply), reply
    if kind == "another_store":
        assert elsewhere in json.dumps(reply), reply
    assert owner.methods() == ["ping"], owner.methods()
    assert opened == [] and store_rows(home) == store


def test_pin5_the_store_identity_check_is_the_shared_helper(env, monkeypatch):
    """Wrong build: a second inline copy of the store check."""
    calls = []
    real = env.core._owner_store_identity
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, "_owner_store_identity", lambda *a, **k: calls.append(1) or real(*a, **k))
    with env.on() as o:
        on_call(env, o, env.text(ct_full))
    assert calls, "the write transport did not ask the shared helper"


# --- values that are no string ------------------------------------------------------------------------------------

#: `root_cause` values today's body accepts: it only formats them into the claim, so every JSON value works, and the
#: reply carries the value itself (or the default text when it is falsy).
ODD_VALUES = {
    "number": 5,
    "true": True,
    "zero": 0,
    "false": False,
    "list": ["a", "b"],
    "empty_list": [],
    "object": {"k": "v"},
    "nan_literal": float("nan"),
    # the list's text is its repr, which writes the half emoji as an escape, so the row can hold it
    "list_with_half_an_emoji": ["cut \ud83d"],
}


@pytest.mark.parametrize("case", sorted(ODD_VALUES))
def test_d1_an_odd_root_cause_that_works_today_is_the_same_on_and_off(env, monkeypatch, case):
    """Equal replies, stores and vector, with an embedder present. Wrong builds: the root cause joined only when it is
    a string; the default text sent for a value the body keeps; a value refused by the server."""
    text = json.dumps({**ct_plain(env.ids), "root_cause": ODD_VALUES[case]})
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, text)
        off_vec = vec_rows(env, json.loads(off)[CT_ID])
    assert json.loads(off)["status"] == "created", off
    with env.on() as o:
        env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert store_rows(env.home) == off_store
    [(node_id, _claim, stored)] = contradictions(env.home)
    assert stored is not None and vec_rows(env, node_id) == off_vec


#: values today's body raises on: (field, value).
RAISING_VALUES = {
    "a_number": ("node_id_a", 5), "a_list": ("node_id_a", ["x"]), "b_true": ("node_id_b", True),
    "description_number": ("description", 5), "description_list": ("description", ["x"]),
    "description_surrogate": ("description", "cut \ud83d"), "root_cause_surrogate": ("root_cause", "cut \ud83d"),
    "a_surrogate": ("node_id_a", "cut \ud83d"), "description_nul": ("description", "a\x00b"),
    "root_cause_nul": ("root_cause", "a\x00b"),
}


@pytest.mark.parametrize("case", sorted(RAISING_VALUES))
def test_control_an_odd_value_today_raises_on_writes_nothing(env, monkeypatch, case):
    """CONTROL: what the flag-ON cell below compares with."""
    field, value = RAISING_VALUES[case]
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    before = store_rows(env.home)
    with contextlib.suppress(Exception):
        assert '"created"' not in env.call(CONTRADICT, json.dumps({**ct_plain(env.ids), field: value}))
    assert store_rows(env.home) == before


@pytest.mark.parametrize("case", sorted(RAISING_VALUES))
def test_d2_a_value_today_raises_on_writes_nothing_with_the_flag_on(env, monkeypatch, case):
    """No node, no edge, no ledger row, and no "created". What the call answers (a reply or an exception) is not
    settled and not asserted. Wrong build: the owner path storing the value as text."""
    field, value = RAISING_VALUES[case]
    env.embedder(monkeypatch)
    with env.on() as o:
        before, caches = store_rows(env.home), cache_bytes(env.home)
        with contextlib.suppress(Exception):
            assert '"created"' not in env.call(CONTRADICT, json.dumps({**ct_plain(env.ids), field: value}))
        assert store_rows(env.home) == before and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, CONTRADICT) == []
        on_call(env, o, env.text(ct_plain))  # the flag is honoured at all
