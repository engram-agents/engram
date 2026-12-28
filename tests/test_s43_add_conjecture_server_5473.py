"""S-4.3 cells for `engram_add_conjecture`, part 2 (#5473): what the agent sees from the server, flag ON against flag
OFF.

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
                          CJ_ID, CJ_OVERRUN, CJ_PAYLOADS, CJ_REFUSALS, CONJECTURE, DIMENSION, FLAG_KEY,
                          NO_DISTANCE_VECTORS, PARAM_BLOCK, PLANT, REASON_DIMENSION, REASON_EPOCH,
                          REASON_NON_FINITE, REASON_NORM, REASON_TEXT, SEARCH_TOOL, TEXT_BUILDER, block_reward,
                          block_vector_store, cj_edges, cj_full, cj_other, cj_plain, cj_refused, cj_text,
                          cj_utility, conjectures, edges_from, env, fake_vector, flag_row, leftover_flag, sha,
                          skip_settle_once, vec_rows)
from test_s43_ask_server_5473 import _answers, _events, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [p[0] for p in CJ_PAYLOADS]
REFUSAL_IDS = [r[0] for r in CJ_REFUSALS]
#: what a create's reply calls the text to search with.
SEARCH_TEXT = "claim text"


def on_call(env, owner, text) -> str:
    """One flag-ON call that reached the owner as exactly one ping and one op: no second op for the reward."""
    owner.seen.clear()
    reply = env.call(CONJECTURE, text)
    asked_owner(owner, CONJECTURE)
    return reply


def off_arm(env, mp, payload_json, prepare=None, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if prepare:
        prepare(home)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(CONJECTURE, payload_json)
    return reply, store_rows(home), home, fake


# --- controls: flag OFF ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CJ_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(CONJECTURE, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, CONJECTURE) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, monkeypatch, kind):
    seen = []
    for _ in range(2):
        with monkeypatch.context() as m:
            reply, store, home, _fake = off_arm(env, m, env.text(cj_full), with_embedder=kind != "no_embedder",
                                                fail=-1 if kind == "embedder_down" else 0)
        seen.append((normalised(reply, home), store))
    assert seen[0] == seen[1]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_control_the_flag_off_unverified_reply_is_todays(env, monkeypatch, verdict):
    """CONTROL: the direct path keeps its own read-back and its own text."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
    assert list(reply) == ["status", CJ_ID, "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert reply[CJ_ID] == conjectures(env.home)[0][0]


# --- K1 and K4 of the design read (comment 8162477850) ----------------------------------------------------------


def test_k1_a_keyword_ending_in_half_an_emoji_is_the_same_on_and_off(env, monkeypatch):
    """The keywords are stored as escaped JSON, so the row takes them; the embedder refuses the text. Today: created,
    `embedding_failure` in the reply, the restore flag set. NAMED WRONG BUILD: `prepare_write_embedding` as it is,
    answering "skipped" for a text that cannot be encoded, so no vector is stored and the agent is not told."""
    text = json.dumps({**cj_plain(env.ids), "recall_keywords": ["fine", "cut \ud83d"]})
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text)
    assert json.loads(off)["status"] == "created" and "embedding_failure" in json.loads(off), off
    off_flag = flag_row(off_home)[0]
    assert off_flag[2].startswith("write-embed-failed"), off_flag
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert store_rows(env.home) == off_store
    assert flag_row(env.home)[0][:2] == off_flag[:2]
    assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
    [(node_id, _claim, stored)] = conjectures(env.home)
    assert stored is None and not vec_rows(env, node_id)


def test_k4_a_call_over_the_request_limit_is_refused_by_name_with_nothing_written(env, monkeypatch):
    """NAMED DIFFERENCE: a call this long works with the flag off and cannot reach the owner (1 MiB per request).
    One cell for the shared path. Wrong builds: the direct path as a fallback; a reply that does not name it."""
    text = json.dumps({**cj_plain(env.ids), "basis": "\u754c" * 200_000}, ensure_ascii=False)
    with monkeypatch.context() as m:
        off, _store, _home, _fake = off_arm(env, m, text)
    assert json.loads(off)["status"] == "created", off
    with env.on() as o:
        env.embedder(monkeypatch)
        before, caches = store_rows(env.home), cache_bytes(env.home)
        o.seen.clear()
        reply = env.call(CONJECTURE, text)
        assert "request_too_large" in reply and '"created"' not in reply, reply[:600]
        assert served(o) == ["ping"], served(o)
        assert store_rows(env.home) == before and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, CONJECTURE) == []


# --- 3a: old path and new path end equal (C2, C3, the reward) -----------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", CJ_PAYLOADS, ids=PAYLOAD_IDS)
def test_3a_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Equal replies (key order and the overrun note included), stores (embedding, restore flag, recall fields,
    utility and restamp of the cited nodes), vector mirror and cache files. Named difference: the ledger table.
    Wrong builds: the reward left off the owner path or done twice; the overrun note or a recall field dropped; a
    server that embeds the claim alone."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)[CJ_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[CJ_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    [(_node_id, claim, stored)] = conjectures(home)
    assert claim == payload(env.ids)["claim"] and (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(cj_text(payload(env.ids)))
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
        assert len(fake.revives) == len(off_fake.revives)
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("name,payload,error", CJ_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, error):
    """Wrong builds: the server answering a refusal itself in other words; a refusal recorded under the id."""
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
        assert ledger_rows(home, CONJECTURE) == []
        retry = json.loads(on_call(env, o, env.text(cj_full)))
    assert retry["status"] == "created", retry
    assert len(ledger_rows(home, CONJECTURE)) == 1


@pytest.mark.parametrize("key", ["node_id", "id", CJ_ID, "confidence", "session_id", "home", "db_path", FLAG_KEY])
def test_pin9_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch, key):
    """Wrong build: the closed field set not checked before the owner is asked."""
    env.embedder(monkeypatch)
    text = json.dumps({**cj_plain(env.ids), key: env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(CONJECTURE, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(CONJECTURE, text) == off
        assert CONJECTURE not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, CONJECTURE) == []
        on_call(env, o, env.text(cj_plain))  # the flag is honoured at all


def test_11_both_arms_run_the_same_body(env, monkeypatch):
    """Wrong build: a second copy of the statements written for the owner."""
    epistemic = sys.modules["engram_epistemic"]
    real, threads = epistemic._add_conjecture_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(epistemic, "_add_conjecture_impl", spy)
    monkeypatch.setattr(env.srv, "_add_conjecture_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(CONJECTURE, env.text(cj_full))
    with env.on() as o:
        on_call(env, o, env.text(cj_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- the reward (C1) -------------------------------------------------------------------------------------------


def test_c1_the_cited_nodes_are_rewarded_as_off_and_not_again_by_a_second_call_of_the_same_id(env, monkeypatch):
    """Utility of the two cited nodes after the fresh call equals the flag-OFF call's; unchanged by the replay; the
    uncited node untouched. Wrong builds: a second reward sent by the server; a reward on replay; no reward."""
    env.embedder(monkeypatch)
    with monkeypatch.context() as m:
        off_arm(env, m, env.text(cj_full))
    off = cj_utility(env)
    with env.on() as o, env.pinned_request_id("cell-reward"):
        env.embedder(monkeypatch)
        before = cj_utility(env)
        on_call(env, o, env.text(cj_full))
        fresh = cj_utility(env)
        on_call(env, o, env.text(cj_full))
        replayed = cj_utility(env)
    assert fresh == off == replayed, (off, fresh, replayed)
    assert fresh["o0"] > before["o0"] and fresh["o1"] > before["o1"] and fresh["o2"] == before["o2"]


def test_2_a_failed_reward_writes_nothing_with_the_flag_on(env, monkeypatch):
    """The reward's UPDATE fails: no node, no ledger row, and the agent is not told it was created. Wrong builds: the
    reward in a second transaction or a second op; its failure swallowed."""
    env.embedder(monkeypatch)
    with env.on() as o:
        block_reward(env.home, env.ids["o0"])
        before = store_rows(env.home)
        reply = on_call(env, o, env.text(cj_full))
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and ledger_rows(env.home, CONJECTURE) == []


# --- what the server sends (C7, C9, pin-now 1, 4, 6) ----------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CJ_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, name, payload):
    """Params are exactly {payload_json, request_id, embedding}; the hash and the vector are of the text the row
    will be embedded from. Wrong builds: the claim alone; the recall fields as typed (not stripped, not capped);
    an id derived from the payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    wanted = cj_text(payload(env.ids))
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
        on_call(env, o, env.text(cj_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


def test_pin1_one_text_builder_serves_both_sides(env, monkeypatch):
    """Wrong build: the server or the owner joining the recall fields itself."""
    real = getattr(env.core, TEXT_BUILDER)
    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, TEXT_BUILDER, lambda *a, **k: real(*a, **k) + " and more")
    wanted = cj_text(cj_full(env.ids)) + " and more"
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(cj_full)))
        sent = o.seen[-1][1][PARAM_BLOCK]
    assert reply["status"] == "created", reply
    assert sent[BLOCK_SHA] == sha(wanted) and [t for t, _ in fake.embeds] == [wanted]
    assert json.loads(conjectures(env.home)[0][2]) == fake_vector(wanted)


def test_pin9_the_id_is_allocated_by_the_owner_not_by_the_server(env, monkeypatch):
    """Wrong build: an id reserved by the server before the call."""
    env.embedder(monkeypatch)
    with env.on() as o:
        real, raced = env.ec.write, []

        def racing(method, params, **kw):
            if method == CONJECTURE and not raced:
                env.set_flag(False)
                raced.append(json.loads(env.call(CONJECTURE, env.text(cj_plain)))[CJ_ID])
                env.set_flag(True)
            return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "write", racing)
        reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
        assert raced, f"flag ON: the owner was not asked to run {CONJECTURE}; it served {served(o)}"
    assert reply["status"] == "created" and reply[CJ_ID] != raced[0], (reply, raced)
    assert len(conjectures(env.home)) == 2


@pytest.mark.parametrize("kind", ["good", "recovered", "still_failing"])
def test_pin6_every_embedder_call_is_in_the_server_and_before_the_owner_is_asked(env, monkeypatch, kind):
    """Wrong builds: the owner embedding; a reload inside a write transaction."""
    fake = env.embedder(monkeypatch, fail={"good": 0, "recovered": 1, "still_failing": -1}[kind])
    text, tid = env.text(cj_full), threading.get_ident()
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
            asked_first.append(CONJECTURE in served(o))

        fake.on_revive = probe
        real = fake.embed

        def embed(*a):
            asked_first.append(CONJECTURE in served(o))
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
            replies = [json.loads(env.call(CONJECTURE, env.text(cj_full))) for _ in range(2)]
            assert (CONJECTURE in served(o)) is flag, served(o)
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
    text = env.text(cj_full)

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
    payload_json = env.text(cj_full)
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
    [(node_id, _claim, stored)] = conjectures(home)
    assert stored is None and edges_from(home, node_id) == cj_edges(env.ids)
    assert flag_row(home)[0][2].startswith("write-embed-failed: store"), flag_row(home)
    [row] = ledger_rows(home, CONJECTURE)
    assert PLANT not in repr(row), row
    differing = {name for name in off_store if off_store[name] != store_rows(home)[name]}
    assert differing <= {"embedding_restore_state"}, differing


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
@pytest.mark.parametrize("name,payload,error", CJ_REFUSALS, ids=REFUSAL_IDS)
def test_c11_a_refused_call_changes_no_flag(env, monkeypatch, name, payload, error, fail):
    """Wrong build: the flag set by the server when its embedder fails, before it knows the call is refused."""
    with env.on() as o:
        home = env.home
        leftover_flag(home)
        env.embedder(monkeypatch, fail=fail)
        before = store_rows(home)
        reply = json.loads(on_call(env, o, env.text(payload)))
        assert reply == {"error": error(env.ids)}, reply
        assert store_rows(home) == before and ledger_rows(home, CONJECTURE) == []


@pytest.mark.parametrize("name,payload,error", CJ_REFUSALS, ids=REFUSAL_IDS)
def test_a_call_the_body_refuses_is_not_embedded(env, monkeypatch, name, payload, error):
    """Wrong builds: the server embedding without looking at the claim, the basis, the summary's length or the
    confidence."""
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        reply = json.loads(on_call(env, o, env.text(payload)))
    assert reply == {"error": error(env.ids)}, reply
    assert fake.embeds == [], fake.embeds


@pytest.mark.parametrize("field", ["claim", "recall_summary"])
def test_a_call_whose_row_cannot_hold_its_text_is_not_embedded(env, monkeypatch, field):
    """The insert refuses a row with half an emoji, so today's path never reaches the embedder. Wrong build: the
    server's "row text" without that field."""
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        with contextlib.suppress(Exception):
            env.call(CONJECTURE, json.dumps({**cj_plain(env.ids), field: "cut \ud83d"}))
        asked_owner(o, CONJECTURE)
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
        reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
        assert CONJECTURE not in served(o), served(o)
    assert reply.get("status") == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy"), reply
    assert store_rows(env.home) == store and ledger_rows(env.home, CONJECTURE) == []


def test_b1_the_server_sends_a_vector_at_the_norm_boundary(env, monkeypatch):
    """Wrong build: a server-side norm check stricter than the owner's."""
    env.embedder(monkeypatch, vector=lambda t: BOUNDARY_VECTOR)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(cj_full)))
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
        reply = json.loads(on_call(env, o, env.text(cj_full)))
    assert reply["status"] == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy") and CJ_ID not in reply, reply
    assert store_rows(env.home) == store


# --- replay, lost acks, telemetry (C1, C6, C9, pin 8) ---------------------------------------------------------------


def test_c1_a_lost_ack_is_resent_unchanged_and_creates_one_conjecture(env, monkeypatch):
    """Wrong builds: a fresh id, or a fresh embed, on the resend; a second reward."""
    payload_json = env.text(cj_full)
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
        reply = env.call(CONJECTURE, payload_json)
        ops = [p for method, p in o.seen if method == CONJECTURE]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, CONJECTURE)) == 1


def test_c6_and_pin8_a_replay_is_unmarked_and_emits_nothing_more(env, monkeypatch):
    """Telemetry as the flag-OFF call, none on replay (`reached` excluded by name); no cache written. Wrong builds:
    an event added for the owner path; a freshness marker inside the reply; a cache rebuild copied from
    `goal_tension`."""
    text = env.text(cj_full)
    env.embedder(monkeypatch)
    events = _events(env, monkeypatch)
    wrote, real = [], env.core._write_json_cache_atomic
    monkeypatch.setattr(env.core, "_write_json_cache_atomic", lambda *a, **k: wrote.append(a[0]) or real(*a, **k))
    env.arm()
    env.set_flag(ABSENT)
    env.call(CONJECTURE, text)
    off_events = list(events)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        events.clear()
        wrote.clear()
        fresh = on_call(env, o, text)
        fresh_events = list(events)
        store, rows = store_rows(home), ledger_rows(home, CONJECTURE)
        events.clear()
        replay = on_call(env, o, text)
    assert replay == fresh
    for reply in (fresh, replay):
        assert not all_keys(json.loads(reply)) & {"duplicate", "replayed", "verdict", "fresh", "post_commit"}, reply
    assert fresh_events == off_events and events == [] and wrote == [], (off_events, fresh_events, events, wrote)
    assert store_rows(home) == store and ledger_rows(home, CONJECTURE) == rows


def test_d_the_same_id_with_another_claim_echoes_nothing(env, monkeypatch):
    """Wrong build: the refusal of a reused id quoting either call's text."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-reuse"):
        on_call(env, o, env.text(cj_full))
        store = store_rows(env.home)
        reply = json.loads(on_call(env, o, env.text(cj_other)))
    assert reply["status"] == "rejected" and reply["reason"] == "request_id_reused", reply
    assert PLANT not in json.dumps(reply), reply
    assert store_rows(env.home) == store


def test_pin7_a_replay_after_later_edits_answers_as_the_first(env, monkeypatch):
    """Confidence, claim and summary edited after the commit: the second reply equals the first, the overrun note
    included. Wrong builds: confidence or the note read from the node on replay."""
    text = json.dumps({**cj_full(env.ids), "recall_summary": "s" * 200})
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-later-edit"):
        fresh = on_call(env, o, text)
        execute(env.home, "UPDATE nodes SET confidence = 0.11, claim = 'edited', recall_summary = 'short' "
                          "WHERE type = 'conjecture'")
        replay = on_call(env, o, text)
    assert replay == fresh and CJ_OVERRUN in json.loads(fresh), (fresh, replay)


# --- committed but unverified (failure shape a; pin 3) ----------------------------------------------------------

VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
def test_a_an_unverified_create_is_reported_field_by_field(env, monkeypatch, verdict):
    """Wrong builds: a success reply for an unverified write; the owner's remedy passed through; the cite sentence
    dropped; a second reward on the second call."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
    text = env.text(cj_full)
    with env.on() as o, env.pinned_request_id("cell-unverified"):
        fresh = json.loads(on_call(env, o, text))
        rewarded = cj_utility(env)
        replay = json.loads(on_call(env, o, text))
    assert fresh["status"] == VERDICTS[verdict], fresh
    [(node_id, claim, _emb)] = conjectures(env.home)
    assert fresh[CJ_ID] == node_id and fresh.get("durability"), fresh
    assert fresh["attempted"] == {"claim": claim}, fresh
    error = fresh["error"].lower()
    for phrase in ("do not retry", "second", tool_writes().READ_TOOLS[CONJECTURE]):
        assert phrase in error, (phrase, error)
    assert CITE_SENTENCE in fresh["error"], fresh["error"]
    said = json.dumps(fresh).lower()
    assert "request_id" not in said and "request id" not in said and "request-id" not in said, fresh
    assert not all_keys(fresh) & {"duplicate", "replayed", "verdict"}
    assert replay == fresh and len(ledger_rows(env.home, CONJECTURE)) == 1
    assert cj_utility(env) == rewarded


def test_a_a_resend_that_finds_a_pending_row_still_gives_the_created_id(env, monkeypatch):
    """Wrong builds: the pending replay answered as a refusal with no id; answered as a success."""
    env.embedder(monkeypatch)
    skip_settle_once(env, monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(CONJECTURE, env.text(cj_plain)))
        ops = [p for method, p in o.seen if method == CONJECTURE]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
    [(node_id, _claim, _emb)] = conjectures(env.home)
    assert [r["verdict"] for r in ledger_rows(env.home, CONJECTURE)] == ["pending"]
    assert reply["status"] == "durability_indeterminate" and reply.get(CJ_ID) == node_id, reply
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
        reply = json.loads(env.call(CONJECTURE, env.text(cj_plain)))
        assert CONJECTURE in served(o), served(o)
    assert reply["status"] in ("unavailable", "rejected") and CJ_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and SEARCH_TEXT in said, said
    assert "nothing was written" not in said, said
    assert len(conjectures(env.home)) == 1


def test_a_a_replay_that_cannot_be_reproduced_names_the_search(env, monkeypatch):
    """Wrong build: "read the current state back" with no way to."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        reply = json.loads(env.call(CONJECTURE, env.text(cj_plain)))
    assert reply["status"] == "rejected" and reply["reason"] == "replayed_unreproducible", reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and SEARCH_TEXT in said and "nothing was written" not in said, said
    assert len(conjectures(env.home)) == 1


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
    """No id to give: no `conjecture_id`, do not retry, the search named. Wrong build: the search text added only to
    the unknown-outcome replies."""
    env.embedder(monkeypatch)
    with env.on() as o:
        reason = NO_ID_PATHS[path](env, monkeypatch, o)
        real, answers = env.ec.write, []

        def spy(method, params, **kw):
            answers.append(real(method, params, **kw))
            return answers[-1]

        monkeypatch.setattr(env.ec, "write", spy)
        o.seen.clear()
        reply = json.loads(env.call(CONJECTURE, env.text(cj_plain)))
        assert CONJECTURE in served(o), served(o)
    last = answers[-1]
    assert isinstance(last, env.ec.Rejected) and (last.reason, last.commit) == (reason, "committed_unverified"), last
    assert reply["status"] == "durability_indeterminate" and reply.get(CJ_ID) is None, reply
    said = json.dumps(reply)
    assert "do not retry" in said.lower() and SEARCH_TOOL in said and SEARCH_TEXT in said, said
    assert len(conjectures(env.home)) == 1


def test_c_a_replay_after_the_vector_was_filled_in_answers_as_the_first(env, monkeypatch):
    """Wrong build: the replay looking at the node's embedding to decide."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-filled"):
        block_vector_store(env.home)
        fresh = on_call(env, o, env.text(cj_plain))
        assert "store" in json.loads(fresh)["embedding_failure"]["message"], fresh
        execute(env.home, "DROP TRIGGER cell_block_vector")
        execute(env.home, "UPDATE nodes SET embedding = ? WHERE type = 'conjecture'",
                (json.dumps(fake_vector(cj_text(cj_plain(env.ids)))),))
        replay = on_call(env, o, env.text(cj_plain))
    assert replay == fresh


# --- the server never opens the store (pin 4) -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["fresh_and_replay", "embedder_down", "leftover_flag", "refused"])
def test_pin4_the_server_opens_the_store_zero_times(env, monkeypatch, kind):
    """The text build, the vector, the failure, the flag and the reward included. Wrong build: any read or reward
    left in the server."""
    text = env.text(cj_refused if kind == "refused" else cj_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(CONJECTURE, env.text(cj_full))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(CONJECTURE, env.text(cj_full))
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
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    for key in ("agent_steps", "human_steps"):
        assert reply.get(key) and all(isinstance(s, str) and s.strip() for s in reply[key]), (key, reply)
    assert FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches


def test_5_an_owner_that_refuses_is_rejected_with_its_reason(env, monkeypatch):
    """Wrong builds: a fallback to the direct path on a refusal; the reason dropped."""
    env.embedder(monkeypatch)
    with env.on() as o:
        store = store_rows(env.home)
        o._methods[CONJECTURE] = lambda *a, **k: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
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
    reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    ops = [r for r in owner.requests if r["method"] == CONJECTURE]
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
    reply = json.loads(env.call(CONJECTURE, env.text(cj_full)))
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
        on_call(env, o, env.text(cj_full))
    assert calls, "the write transport did not ask the shared helper"


# --- values that are no string (design read on the sibling tool, D1 and D2) ----------------------------------------

#: values today's body accepts: (field, value). Each works with the flag OFF, so it must with the flag ON.
ODD_VALUES = {
    "summary_number": ("recall_summary", 5),
    "summary_null": ("recall_summary", None),
    "keywords_string": ("recall_keywords", "a,b"),
    "keywords_mixed": ("recall_keywords", [1, "x", None, True, "x"]),
    "context_zero": ("context_ids", 0),
    "context_null": ("context_ids", None),
    "confidence_true": ("initial_confidence", True),
    "confidence_nan_word": ("initial_confidence", "nan"),
    "confidence_padded_word": ("initial_confidence", " 0.2 "),
    # K2 (design read, comment 8162477850). Wrong build: an echo that joins the cited ids without `str()`.
    "context_mixed": ("context_ids", [5, None, "x"]),
    # the JSON literal `NaN`; the clamp makes it 0.6
    "confidence_nan_literal": ("initial_confidence", float("nan")),
}


@pytest.mark.parametrize("case", sorted(ODD_VALUES))
def test_d1_an_odd_value_that_works_today_is_the_same_on_and_off(env, monkeypatch, case):
    """Equal replies, stores and vector, with an embedder present. Wrong builds: the server's text built from a
    value the body discards (the owner then refuses the vector); a value refused by the server that the body
    accepts."""
    field, value = ODD_VALUES[case]
    text = json.dumps({**cj_plain(env.ids), field: value})
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, text)
        off_vec = vec_rows(env, json.loads(off)[CJ_ID])
    assert json.loads(off)["status"] == "created", off
    with env.on() as o:
        env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert store_rows(env.home) == off_store
    [(node_id, _claim, stored)] = conjectures(env.home)
    assert stored is not None and vec_rows(env, node_id) == off_vec


#: values today's body raises on: (field, value).
RAISING_VALUES = {"claim_number": ("claim", 5), "claim_list": ("claim", ["x"]), "basis_number": ("basis", 5),
                  "context_number": ("context_ids", 5), "context_true": ("context_ids", True),
                  # K3 (design read): half an emoji where a row column or a cited id takes it, a NUL, a huge number
                  "claim_surrogate": ("claim", "cut \ud83d"), "basis_surrogate": ("basis", "cut \ud83d"),
                  "summary_surrogate": ("recall_summary", "cut \ud83d"),
                  "context_surrogate": ("context_ids", ["cut \ud83d"]), "claim_nul": ("claim", "a\x00b"),
                  "confidence_huge": ("initial_confidence", 10 ** 400)}


@pytest.mark.parametrize("case", sorted(RAISING_VALUES))
def test_control_an_odd_value_today_raises_on_writes_nothing(env, monkeypatch, case):
    """CONTROL: what the flag-ON cell below compares with. `context_ids` raises AFTER the insert; nothing stays."""
    field, value = RAISING_VALUES[case]
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    before = store_rows(env.home)
    with contextlib.suppress(Exception):
        assert '"created"' not in env.call(CONJECTURE, json.dumps({**cj_plain(env.ids), field: value}))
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
            assert '"created"' not in env.call(CONJECTURE, json.dumps({**cj_plain(env.ids), field: value}))
        assert store_rows(env.home) == before and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, CONJECTURE) == []
        on_call(env, o, env.text(cj_plain))  # the flag is honoured at all
