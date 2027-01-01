"""S-4.3 cells for `engram_goal_tension`, part 2 (#5473): what the agent sees from the server, flag ON against flag
OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import sqlite3
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FakeOwner, OpenSpy, all_keys, asked_owner, cache_bytes, execute, ledger_rows,
                          normalised, served, store_rows, tool_writes)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, BOUNDARY_VECTOR, CITE_SENTENCE,
                          DIMENSION, FLAG_KEY, GT_PAYLOADS, GT_REFUSALS, NO_DISTANCE_VECTORS, NOT_ANALYZED,
                          PARAM_BLOCK, PLANT, REASON_DIMENSION, REASON_EPOCH, REASON_NON_FINITE, REASON_NORM,
                          REASON_TEXT, SEARCH_TOOL, TENSION, TENSION_ID, TEXT_BUILDER, block_vector_store,
                          cached_principles, edges_from, env, fake_vector, flag_row, gt_full, gt_other, gt_plain,
                          gt_refused, leftover_flag, sha, skip_settle_once, tension_edges, tension_text, tensions,
                          vec_rows)
from test_s43_ask_server_5473 import _answers, _events, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [p[0] for p in GT_PAYLOADS]
REFUSAL_IDS = [r[0] for r in GT_REFUSALS]


def on_call(env, owner, text) -> str:
    owner.seen.clear()
    reply = env.call(TENSION, text)
    asked_owner(owner, TENSION)
    return reply


def off_arm(env, mp, payload_json, prepare=None, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if prepare:
        prepare(home)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(TENSION, payload_json)
    return reply, store_rows(home), home, fake


def _caches(home) -> dict:
    return {k: v and normalised(v.decode(), home) for k, v in cache_bytes(home).items()}


def _spy_cache_writes(env, mp) -> list:
    real, wrote = env.core._write_json_cache_atomic, []
    mp.setattr(env.core, "_write_json_cache_atomic",
               lambda path, *a, **k: wrote.append(os.path.basename(str(path))) or real(path, *a, **k))
    return wrote


# --- controls: flag OFF ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", GT_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(TENSION, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, TENSION) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, monkeypatch, kind):
    seen = []
    for _ in range(2):
        with monkeypatch.context() as m:
            reply, store, home, _fake = off_arm(env, m, env.text(gt_full), with_embedder=kind != "no_embedder",
                                                fail=-1 if kind == "embedder_down" else 0)
        seen.append((normalised(reply, home), store, _caches(home)))
    assert seen[0] == seen[1]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_control_the_flag_off_unverified_reply_is_todays(env, monkeypatch, verdict):
    """CONTROL: the direct path keeps its own read-back and its own text."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    reply = json.loads(env.call(TENSION, env.text(gt_full)))
    assert list(reply) == ["status", TENSION_ID, "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert reply[TENSION_ID] == tensions(env.home)[0][0]


# --- 3a: old path and new path end equal (C2, C3) ------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", GT_PAYLOADS, ids=PAYLOAD_IDS)
def test_3a_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Equal replies (key order included), stores (the embedding and the restore flag included), vector mirror and
    cache files. Named difference: the ledger table."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)[TENSION_ID])
        off_cache = _caches(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[TENSION_ID]) == off_vec
    assert _caches(home) == off_cache
    [(node_id, claim, stored)] = tensions(home)
    assert edges_from(home, node_id) == tension_edges(env.ids) and claim == tension_text(payload(env.ids))
    assert (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(tension_text(payload(env.ids)))
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
        assert len(fake.revives) == len(off_fake.revives)
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("name,payload,error", GT_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, error):
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, off_home, _fake = off_arm(env, m, text)
    with env.on() as o, env.pinned_request_id("cell-refused"):
        home = env.home
        env.embedder(monkeypatch)
        store, caches = store_rows(home), cache_bytes(home)
        on = on_call(env, o, text)  # the owner answers a refusal, the required-field ones included
        assert on == off == json.dumps({"error": error(env.ids)})
        assert store_rows(home) == store and cache_bytes(home) == caches
        assert ledger_rows(home, TENSION) == []
        retry = json.loads(on_call(env, o, env.text(gt_full)))
    assert retry["status"] == "created", retry
    assert len(ledger_rows(home, TENSION)) == 1


@pytest.mark.parametrize("key", ["node_id", "id", TENSION_ID, "session_id", "home", "db_path", FLAG_KEY])
def test_pin9_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch, key):
    env.embedder(monkeypatch)
    text = json.dumps({**gt_plain(env.ids), key: env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(TENSION, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(TENSION, text) == off
        assert TENSION not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, TENSION) == []
        on_call(env, o, env.text(gt_plain))  # the flag is honoured at all


def test_11_both_arms_run_the_same_body(env, monkeypatch):
    """Mutant: a second copy of the statements written for the owner."""
    epistemic = sys.modules["engram_epistemic"]
    real, threads = epistemic._goal_tension_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(epistemic, "_goal_tension_impl", spy)
    monkeypatch.setattr(env.srv, "_goal_tension_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(TENSION, env.text(gt_full))
    with env.on() as o:
        on_call(env, o, env.text(gt_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- what the server sends (C7, C9, pin-now 1, 4, 6) ----------------------------------------------------------------


@pytest.mark.parametrize("payload", [gt_plain, gt_full], ids=["without_analysis", "with_analysis"])
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, payload):
    """Params are exactly {payload_json, request_id, embedding}; the hash and the vector are of the claim the row
    will hold. Mutants: the analysis left out; an id derived from the payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    claim = tension_text(payload(env.ids))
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
            assert block[BLOCK_SHA] == sha(claim) and block[BLOCK_VECTOR] == fake_vector(claim)
            assert block[BLOCK_EPOCH] == env.epoch()
            ids.append(sent["request_id"])
    assert ids[0] != ids[1] and all(0 < len(i.encode()) <= 128 for i in ids), ids
    assert [t for t, _ in fake.embeds] == [claim, claim]


def test_the_server_says_skipped_when_it_has_no_embedder(env):
    with env.on() as o:
        on_call(env, o, env.text(gt_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


def test_pin1_one_text_builder_serves_both_sides(env, monkeypatch):
    real = getattr(env.core, TEXT_BUILDER)
    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, TEXT_BUILDER, lambda *a, **k: real(*a, **k) + " and more")
    wanted = tension_text(gt_full(env.ids)) + " and more"
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(gt_full)))
        sent = o.seen[-1][1][PARAM_BLOCK]
    assert reply["status"] == "created", reply
    assert sent[BLOCK_SHA] == sha(wanted) and [t for t, _ in fake.embeds] == [wanted]
    assert json.loads(tensions(env.home)[0][2]) == fake_vector(wanted)


def test_pin9_the_id_is_allocated_by_the_owner_not_by_the_server(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        real, raced = env.ec.write, []

        def racing(method, params, **kw):
            if method == TENSION and not raced:
                env.set_flag(False)
                raced.append(json.loads(env.call(TENSION, env.text(gt_plain)))[TENSION_ID])
                env.set_flag(True)
            return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "write", racing)
        reply = json.loads(env.call(TENSION, env.text(gt_full)))
        assert raced, f"flag ON: the owner was not asked to run {TENSION}; it served {served(o)}"
    assert reply["status"] == "created" and reply[TENSION_ID] != raced[0], (reply, raced)
    assert len(tensions(env.home)) == 2


@pytest.mark.parametrize("kind", ["good", "recovered", "still_failing"])
def test_pin6_every_embedder_call_is_in_the_server_and_before_the_owner_is_asked(env, monkeypatch, kind):
    """The embed, the retry and the model reload run on the server's thread, before the owner is asked, with the
    store's write lock free. Mutants: the owner embedding; a reload inside a write transaction."""
    fake = env.embedder(monkeypatch, fail={"good": 0, "recovered": 1, "still_failing": -1}[kind])
    text, tid = env.text(gt_full), threading.get_ident()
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
            asked_first.append(TENSION in served(o))

        fake.on_revive = probe
        real = fake.embed

        def embed(*a):
            asked_first.append(TENSION in served(o))
            return real(*a)

        fake.embed = embed
        reply = json.loads(on_call(env, o, text))
    assert reply["status"] == "created", reply
    assert {t for _, t in fake.embeds + fake.revives} == {tid}, "an embedder call off the server's thread"
    assert asked_first and not any(asked_first), asked_first
    assert len(fake.revives) == (0 if kind == "good" else 1) and len(free) == len(fake.revives) and all(free), free
    assert ("embedding_failure" in reply) == (kind == "still_failing"), reply


@pytest.mark.parametrize("field", ["goal_id_a", "goal_id_b", "description"])
def test_pin6_a_call_refused_for_a_blank_field_never_reaches_the_embedder(env, monkeypatch, field):
    """Flag OFF refuses such a call before any embedding. Mutant: the vector computed before the field check."""
    fake = env.embedder(monkeypatch)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(lambda i: {**gt_full(i), field: "   "})))
    assert "error" in reply and fake.embeds == [] and fake.revives == [], (reply, fake.embeds)


def test_pin6_a_call_refused_for_one_goal_given_twice_never_reaches_the_embedder(env, monkeypatch):
    """Flag OFF refuses it before any embedding, and the server can see it without the store. Mutant: the vector
    computed for two equal ids."""
    fake = env.embedder(monkeypatch, fail=-1)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(lambda i: {**gt_full(i), "goal_id_b": i["goal"]})))
    assert reply == {"error": "Cannot create tension between a goal and itself."}, reply
    assert fake.embeds == [] and fake.revives == [], (fake.embeds, fake.revives)


def test_c3_the_cooldown_is_todays(env, monkeypatch):
    """Two calls with the embedder down: one reload, and the second reply says `cooldown`, on both paths."""
    results = []
    for flag in (False, True):
        env.arm()
        env.set_flag(flag)
        fake = env.embedder(monkeypatch, fail=-1)
        with env.owner() as o:
            replies = [json.loads(env.call(TENSION, env.text(gt_full))) for _ in range(2)]
            assert (TENSION in served(o)) is flag, served(o)
        results.append((len(fake.revives), len(fake.embeds),
                        [r["embedding_failure"]["revive_result"] for r in replies], flag_row(env.home)[0][:2]))
    assert results[0] == results[1] and results[1][2] == ["still-failing", "cooldown"], results


# --- the restore flag and the vector's own store step (C10, C11) ----------------------------------------------------


@pytest.mark.parametrize("cause,all_embedded", [("write-embed-failed: left over", True),
                                                ("write-embed-failed: left over", False),
                                                ("regeneration-pending", True)],
                         ids=["cleared", "rewritten_for_other_debt", "another_cause_kept"])
def test_c10_a_good_vector_treats_a_leftover_flag_as_today(env, monkeypatch, cause, all_embedded):
    """NAMED MUTANT: the flag left as it was on the owner path."""
    text = env.text(gt_full)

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
    payload_json = env.text(gt_full)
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
    [(node_id, _claim, stored)] = tensions(home)
    assert stored is None and edges_from(home, node_id) == tension_edges(env.ids)
    assert flag_row(home)[0][2].startswith("write-embed-failed: store"), flag_row(home)
    [row] = ledger_rows(home, TENSION)
    assert PLANT not in repr(row), row
    differing = {name for name in off_store if off_store[name] != store_rows(home)[name]}
    assert differing <= {"embedding_restore_state"}, differing


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
@pytest.mark.parametrize("name,payload,error", GT_REFUSALS, ids=REFUSAL_IDS)
def test_c11_a_refused_call_changes_no_flag(env, monkeypatch, name, payload, error, fail):
    with env.on() as o:
        home = env.home
        leftover_flag(home)
        env.embedder(monkeypatch, fail=fail)
        before = store_rows(home)
        reply = json.loads(on_call(env, o, env.text(payload)))
        assert reply == {"error": error(env.ids)}, reply
        assert store_rows(home) == before and ledger_rows(home, TENSION) == []


BAD_VECTORS = {
    "short": (lambda t: fake_vector(t)[:-1], REASON_DIMENSION),
    "long": (lambda t: fake_vector(t) + [0.5], REASON_DIMENSION),
    "nan": (lambda t: [math.nan] * DIMENSION, REASON_NON_FINITE),
    "inf": (lambda t: [math.inf] + fake_vector(t)[1:], REASON_NON_FINITE),
    **{kind: (lambda t, v=v: v, REASON_NORM) for kind, v in NO_DISTANCE_VECTORS.items()},
}


@pytest.mark.parametrize("kind", sorted(BAD_VECTORS))
def test_c2_the_server_refuses_a_bad_vector_before_the_call(env, monkeypatch, kind):
    vector, reason = BAD_VECTORS[kind]
    env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch, vector=vector)
    store = store_rows(env.home)
    with env.owner() as o:
        reply = json.loads(env.call(TENSION, env.text(gt_full)))
        assert TENSION not in served(o), served(o)
    assert reply.get("status") == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy"), reply
    assert store_rows(env.home) == store and ledger_rows(env.home, TENSION) == []


def test_b1_the_server_sends_a_vector_at_the_norm_boundary(env, monkeypatch):
    env.embedder(monkeypatch, vector=lambda t: BOUNDARY_VECTOR)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(gt_full)))
    assert reply["status"] == "created" and "embedding_failure" not in reply, reply


@pytest.mark.parametrize("field,value,reason", [(BLOCK_SHA, sha("another text"), REASON_TEXT),
                                                (BLOCK_EPOCH, "other_model", REASON_EPOCH)],
                         ids=["text", "model"])
def test_c7_c8_the_agent_is_told_the_refusal_by_name_and_what_to_do(env, monkeypatch, field, value, reason):
    env.embedder(monkeypatch)
    with env.on() as o:
        real = env.ec.write

        def altered(method, params, **kw):
            block = dict(params.get(PARAM_BLOCK) or {})
            block[field] = {**block[field], "model": "cell-model"} if value == "other_model" else value
            return real(method, {**params, PARAM_BLOCK: block}, **kw)

        store = store_rows(env.home)
        monkeypatch.setattr(env.ec, "write", altered)
        reply = json.loads(on_call(env, o, env.text(gt_full)))
    assert reply["status"] == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy") and TENSION_ID not in reply, reply
    assert store_rows(env.home) == store


# --- replay, lost acks, telemetry, the rebuild (C1, C6, C9, pin 8) ---------------------------------------------------


def test_c1_a_lost_ack_is_resent_unchanged_and_creates_one_tension(env, monkeypatch):
    payload_json = env.text(gt_full)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        real, lost = env.ec.write, []

        def lossy(method, params, **kw):
            answer = real(method, params, **kw)
            if lost:
                return answer
            lost.append(1)
            return env.ec.Unavailable(str(o.socket_path), 1.0, ["a"], ["h"], request_id=kw.get("request_id"),
                                      reason="timeout")

        monkeypatch.setattr(env.ec, "write", lossy)
        reply = env.call(TENSION, payload_json)
        ops = [p for method, p in o.seen if method == TENSION]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, TENSION)) == 1


def test_c6_and_pin8_a_replay_is_unmarked_emits_nothing_more_and_rebuilds_again(env, monkeypatch):
    """Telemetry as the flag-OFF call, none on replay (`reached` excluded by name). The cache is written once by the
    flag-OFF call, once by the fresh flag-ON call and once by the replay. Mutants: an event added for the owner
    path; the rebuild skipped on replay; the rebuild run twice."""
    text = env.text(gt_full)
    env.embedder(monkeypatch)
    events = _events(env, monkeypatch)
    wrote = _spy_cache_writes(env, monkeypatch)
    env.arm()
    env.set_flag(ABSENT)
    env.call(TENSION, text)
    off_events, off_writes = list(events), list(wrote)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        events.clear()
        wrote.clear()
        fresh = on_call(env, o, text)
        fresh_events, fresh_writes = list(events), list(wrote)
        store, rows, caches = store_rows(home), ledger_rows(home, TENSION), cache_bytes(home)
        events.clear()
        wrote.clear()
        replay = on_call(env, o, text)
        replay_events, replay_writes = list(events), list(wrote)
    assert replay == fresh
    for reply in (fresh, replay):
        assert not all_keys(json.loads(reply)) & {"duplicate", "replayed", "verdict", "fresh", "cache_rebuild"}, reply
    assert fresh_events == off_events and replay_events == [], (off_events, fresh_events, replay_events)
    assert off_writes == fresh_writes == replay_writes == ["principle_triggers.json"], \
        (off_writes, fresh_writes, replay_writes)
    assert store_rows(home) == store and ledger_rows(home, TENSION) == rows and cache_bytes(home) == caches


def test_c6_a_failed_rebuild_gives_the_same_reply_on_and_off(env, monkeypatch):
    def broken(*a, **k):
        raise OSError(f"{PLANT}-cache cannot be written")

    text = env.text(gt_full)
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, "_write_json_cache_atomic", broken)
    off_home = env.arm()
    env.set_flag(ABSENT)
    off_caches = cache_bytes(off_home)
    off = env.call(TENSION, text)
    assert json.loads(off)["status"] == "created" and cache_bytes(off_home) == off_caches, off
    with env.on() as o:
        caches = cache_bytes(env.home)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert cache_bytes(env.home) == caches and len(tensions(env.home)) == 1


def test_d_the_same_id_with_another_description_echoes_nothing(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-reuse"):
        on_call(env, o, env.text(gt_full))
        store = store_rows(env.home)
        reply = json.loads(on_call(env, o, env.text(gt_other)))
    assert reply["status"] == "rejected" and reply["reason"] == "request_id_reused", reply
    assert PLANT not in json.dumps(reply), reply
    assert store_rows(env.home) == store


# --- committed but unverified (failure shape a; pin 3) ----------------------------------------------------------

VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
def test_a_an_unverified_create_is_reported_field_by_field(env, monkeypatch, verdict):
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
    text = env.text(gt_plain)
    with env.on() as o, env.pinned_request_id("cell-unverified"):
        fresh = json.loads(on_call(env, o, text))
        replay = json.loads(on_call(env, o, text))
    assert fresh["status"] == VERDICTS[verdict], fresh
    [(node_id, claim, _emb)] = tensions(env.home)
    assert fresh[TENSION_ID] == node_id and fresh.get("durability"), fresh
    assert claim in json.dumps(fresh), fresh
    error = fresh["error"].lower()
    for phrase in ("do not retry", "second", tool_writes().READ_TOOLS[TENSION]):
        assert phrase in error, (phrase, error)
    assert CITE_SENTENCE in fresh["error"], fresh["error"]
    said = json.dumps(fresh).lower()
    assert "request_id" not in said and "request id" not in said and "request-id" not in said, fresh
    assert not all_keys(fresh) & {"duplicate", "replayed", "verdict"}
    assert replay == fresh and len(ledger_rows(env.home, TENSION)) == 1


def test_a_a_resend_that_finds_a_pending_row_still_gives_the_created_id(env, monkeypatch):
    env.embedder(monkeypatch)
    skip_settle_once(env, monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(TENSION, env.text(gt_plain)))
        ops = [p for method, p in o.seen if method == TENSION]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
    [(node_id, _claim, _emb)] = tensions(env.home)
    assert [r["verdict"] for r in ledger_rows(env.home, TENSION)] == ["pending"]
    assert reply["status"] == "durability_indeterminate" and reply.get(TENSION_ID) == node_id, reply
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
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, *UNKNOWN_OUTCOMES[kind](env, o))
        o.seen.clear()
        reply = json.loads(env.call(TENSION, env.text(gt_plain)))
        assert TENSION in served(o), served(o)
    assert reply["status"] in ("unavailable", "rejected") and TENSION_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and "description text" in said, said
    assert "nothing was written" not in said, said
    assert len(tensions(env.home)) == 1


def test_a_a_replay_that_cannot_be_reproduced_names_the_search(env, monkeypatch):
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        reply = json.loads(env.call(TENSION, env.text(gt_plain)))
    assert reply["status"] == "rejected" and reply["reason"] == "replayed_unreproducible", reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and "nothing was written" not in said, said
    assert len(tensions(env.home)) == 1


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
    """No id to give: no `tension_id`, do not retry, the search named; and the rebuild of the committed write still
    ran."""
    env.embedder(monkeypatch)
    with env.on() as o:
        reason = NO_ID_PATHS[path](env, monkeypatch, o)
        real, answers = env.ec.write, []

        def spy(method, params, **kw):
            answers.append(real(method, params, **kw))
            return answers[-1]

        monkeypatch.setattr(env.ec, "write", spy)
        o.seen.clear()
        reply = json.loads(env.call(TENSION, env.text(gt_plain)))
        assert TENSION in served(o), served(o)
    last = answers[-1]
    assert isinstance(last, env.ec.Rejected) and (last.reason, last.commit) == (reason, "committed_unverified"), last
    assert reply["status"] == "durability_indeterminate" and reply.get(TENSION_ID) is None, reply
    said = json.dumps(reply)
    assert "do not retry" in said.lower() and SEARCH_TOOL in said, said
    [(node_id, _claim, _emb)] = tensions(env.home)
    assert cached_principles(env.home, node_id) == sorted([env.ids["goal"], env.ids["goal_paused"]])


def test_c_a_replay_after_the_vector_was_filled_in_answers_as_the_first(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-filled"):
        block_vector_store(env.home)
        fresh = on_call(env, o, env.text(gt_plain))
        assert "store" in json.loads(fresh)["embedding_failure"]["message"], fresh
        execute(env.home, "DROP TRIGGER cell_block_vector")
        execute(env.home, "UPDATE nodes SET embedding = ? WHERE type = 'goal_tension'",
                (json.dumps(fake_vector(tension_text(gt_plain(env.ids)))),))
        replay = on_call(env, o, env.text(gt_plain))
    assert replay == fresh
    assert json.loads(fresh)["analysis"] == NOT_ANALYZED


# --- the server never opens the store (pin 4) -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["fresh_and_replay", "embedder_down", "leftover_flag", "refused"])
def test_pin4_the_server_opens_the_store_zero_times(env, monkeypatch, kind):
    """The text build, the vector, the failure, the flag, the goal claims and the rebuild included."""
    text = env.text(gt_refused if kind == "refused" else gt_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(TENSION, env.text(gt_refused))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(TENSION, env.text(gt_full))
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
    """NAMED MUTANT 'fall back to direct when nothing is listening'."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch, fail=fail)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(TENSION, env.text(gt_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    for key in ("agent_steps", "human_steps"):
        assert reply.get(key) and all(isinstance(s, str) and s.strip() for s in reply[key]), (key, reply)
    assert FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches


def test_5_an_owner_that_refuses_is_rejected_with_its_reason(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        store = store_rows(env.home)
        o._methods[TENSION] = lambda *a, **k: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.call(TENSION, env.text(gt_full)))
        opened = list(spy.records)
    assert reply.get("status") == "rejected" and reply["reason"] == "cell_refusal", reply
    assert "the cell says no" in json.dumps(reply) and "agent_steps" not in reply
    assert opened == [] and store_rows(env.home) == store


def test_5_an_owner_that_never_answers_the_op_is_unavailable(env, fake_owner, monkeypatch):
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store = store_rows(home)
    owner = fake_owner({"contract_version": env.ec.CONTRACT_VERSION, "store_path": str(env.core.DB_PATH)})
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(TENSION, env.text(gt_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    ops = [r for r in owner.requests if r["method"] == TENSION]
    assert ops and all(r["params"] == ops[0]["params"] for r in ops), owner.methods()
    assert opened == [] and store_rows(home) == store


@pytest.mark.parametrize("kind", ["another_store", "unnamed"])
def test_pin5_an_owner_of_another_store_gets_no_op(env, fake_owner, monkeypatch, kind):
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
    reply = json.loads(env.call(TENSION, env.text(gt_full)))
    opened = list(spy.records)
    assert reply.get("status") == "rejected" and str(env.core.DB_PATH) in json.dumps(reply), reply
    if kind == "another_store":
        assert elsewhere in json.dumps(reply), reply
    assert owner.methods() == ["ping"], owner.methods()
    assert opened == [] and store_rows(home) == store


def test_pin5_the_store_identity_check_is_the_shared_helper(env, monkeypatch):
    calls = []
    real = env.core._owner_store_identity
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, "_owner_store_identity", lambda *a, **k: calls.append(1) or real(*a, **k))
    with env.on() as o:
        on_call(env, o, env.text(gt_full))
    assert calls, "the write transport did not ask the shared helper"


# --- an `analysis` or `description` that is no string (design read, D1 and D2) ------------------------------------

#: (value, what the claim ends in, the reply's `analysis`): what today's body does with each.
NON_STRING_ANALYSIS = [(5, "Root cause analysis: 5", 5), (True, "Root cause analysis: True", True),
                       (0, None, NOT_ANALYZED)]


@pytest.mark.parametrize("value,ending,shown", NON_STRING_ANALYSIS, ids=["number", "true", "zero"])
def test_d1_a_non_string_analysis_is_the_same_on_and_off(env, monkeypatch, value, ending, shown):
    """These work today, so the flag-ON call must too, with an embedder present: equal replies, stores and vector.
    Mutant: the analysis joined only when it is a string (the owner then refuses the server's vector, or both
    paths stop storing it)."""
    text = json.dumps({**gt_plain(env.ids), "analysis": value})
    claim = gt_plain(env.ids)["description"] + (f"\n\n{ending}" if ending else "")
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, text)
        off_vec = vec_rows(env, json.loads(off)[TENSION_ID])
    assert json.loads(off)["analysis"] == shown and tensions(off_home)[0][1] == claim, off
    with env.on() as o:
        env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert store_rows(env.home) == off_store
    [(node_id, stored_claim, stored)] = tensions(env.home)
    assert stored_claim == claim and json.loads(stored) == fake_vector(claim)
    assert vec_rows(env, node_id) == off_vec


@pytest.mark.parametrize("field,value", [("analysis", ["x"]), ("description", 5)],
                         ids=["analysis_list", "description_number"])
def test_d2_a_value_today_raises_on_writes_nothing_with_the_flag_on(env, monkeypatch, field, value):
    """No node, no edge, no ledger row. What the call answers (a reply or an exception) is not settled and not
    asserted. Mutant: the owner path storing the value as text."""
    env.embedder(monkeypatch)
    with env.on() as o:
        before, caches = store_rows(env.home), cache_bytes(env.home)
        with contextlib.suppress(Exception):
            env.call(TENSION, json.dumps({**gt_plain(env.ids), field: value}))
        assert store_rows(env.home) == before and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, TENSION) == []
        on_call(env, o, env.text(gt_plain))  # the flag is honoured at all
