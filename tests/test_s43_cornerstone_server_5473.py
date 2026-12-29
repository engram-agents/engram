"""S-4.3 step 3 cells for `engram_add_cornerstone`, part 2 (#5473): what the agent sees from the server, flag ON
against flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import json
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, OpenSpy, asked_owner, cache_bytes, execute, ledger_rows, normalised, query, served,
                          store_rows, tool_writes)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, CITE_SENTENCE, CORNERSTONE, CS_ID,
                          CS_PAYLOADS, CS_REFUSALS, FLAG_KEY, PARAM_BLOCK, SEARCH_TOOL, all_utility, block_reward,
                          cs_full, cs_lists, cs_nodes, cs_plain, edges_from, edges_into, env, fake_vector, flag_row,
                          sha, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [n for n, _ in CS_PAYLOADS]
REFUSAL_IDS = [r[0] for r in CS_REFUSALS]


def on_call(env, owner, text, tool=CORNERSTONE) -> str:
    """One flag-ON call that reached the owner as exactly one ping and one op."""
    owner.seen.clear()
    reply = env.call(tool, text)
    asked_owner(owner, tool)
    return reply


def off_arm(env, mp, payload_json, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(CORNERSTONE, payload_json)
    return reply, store_rows(home), home, fake


# --- controls: flag OFF -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CS_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(CORNERSTONE, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, CORNERSTONE) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_control_the_flag_off_unverified_reply_is_todays(env, monkeypatch, verdict):
    """CONTROL: the direct path keeps its own read-back and its own inline text."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    reply = json.loads(env.call(CORNERSTONE, env.text(cs_full)))
    assert list(reply) == ["status", CS_ID, "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert reply[CS_ID] == cs_nodes(env)[0][0]


# --- old path and new path end equal ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", CS_PAYLOADS, ids=PAYLOAD_IDS)
def test_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """C1, C6, C9. Equal replies (key order included), stores (the row, both edge kinds, the history row, utility),
    vector mirror and cache files. Named difference: the ledger table. Wrong builds: the flag branch missing in the
    wrapper; another anchor, edge or history row on the owner path; a list rebuilt wrongly."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)[CS_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[CS_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    [(_node_id, _claim, stored)] = cs_nodes(env)
    assert (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(payload(env.ids)["title"])
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("name,payload,error,embeds_nothing", CS_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, error, embeds_nothing):
    """C4. Wrong builds: the server answering a refusal in other words; the server embedding a call it can tell the
    body refuses (`embeds_nothing`: a refusal that needs no look in the store)."""
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, _off_home, _fake = off_arm(env, m, text)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        store, caches = store_rows(env.home), cache_bytes(env.home)
        on = on_call(env, o, text)
        assert on == off == json.dumps(error(env.ids))
        assert store_rows(env.home) == store and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, CORNERSTONE) == []
    if embeds_nothing:
        assert fake.embeds == [], fake.embeds


# --- C7: the embed rule -----------------------------------------------------------------------------------------

C7_FIELDS = ("tag", "title", "new_frame", "prior_frame", "triggering_experience", "supporting_ids",
             "generalized_by")
C7_VALUES = [("null", None), ("empty", ""), ("blank", "  "), ("five", 5), ("true", True), ("list", ["x"]),
             ("dict", {"a": 1})]


def _c7_payload(env, field, value) -> str:
    good = {**cs_plain(env.ids), "prior_frame": "before", "triggering_experience": "why",
            "supporting_ids": env.ids["o0"], "generalized_by": env.ids["goal"]}
    return json.dumps({**good, field: value})


def _c7_outcome(env, fake, call) -> dict:
    """What one call did: its reply or that it raised, the embed calls, and the new node's vector."""
    try:
        reply, raised = call(), None
    except Exception as exc:  # noqa: BLE001 -- the direct path raises for some values
        reply, raised = None, type(exc).__name__
    nodes = cs_nodes(env)
    return {"reply": reply, "raised": raised, "embeds": [t for t, _ in fake.embeds],
            "nodes": [stored is None for _id, _claim, stored in nodes]}


@pytest.mark.parametrize("value", [v for _, v in C7_VALUES], ids=[n for n, _ in C7_VALUES])
@pytest.mark.parametrize("field", C7_FIELDS)
def test_c7_every_field_with_every_odd_value_embeds_and_creates_as_the_direct_path_does(env, monkeypatch, field,
                                                                                        value):
    """Wrong builds: an embed condition stricter than the body (a node stored with no vector and no word about it);
    one that raises where the body answers; a node created where the direct path raises."""
    env.arm()
    env.set_flag(ABSENT)
    text = _c7_payload(env, field, value)
    with monkeypatch.context() as m:
        fake = env.embedder(m)
        off = _c7_outcome(env, fake, lambda: normalised(env.call(CORNERSTONE, text), env.home))
    with env.on() as o:
        store = store_rows(env.home)
        fake = env.embedder(monkeypatch)
        o.seen.clear()
        on = _c7_outcome(env, fake, lambda: normalised(env.call(CORNERSTONE, text), env.home))
        asked_owner(o, CORNERSTONE)
        assert on["raised"] is None, on  # the server answers, whatever the body does
        if off["nodes"]:
            assert on == off, (off, on)
            assert off["nodes"] == [False] and len(off["embeds"]) == 1, off
            return
        assert on["nodes"] == [], (off, on)
        assert store_rows(env.home) == store and ledger_rows(env.home, CORNERSTONE) == []
        if off["raised"]:
            assert json.loads(on["reply"])["status"] == "rejected", on
        else:
            assert on["reply"] == off["reply"], (off, on)
        if field in ("tag", "title", "new_frame"):
            assert on["embeds"] == [], on


def test_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch):
    """Wrong build: the closed field set not checked before the owner is asked."""
    env.embedder(monkeypatch)
    text = json.dumps({**cs_plain(env.ids), "node_id": env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(CORNERSTONE, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(CORNERSTONE, text) == off
        assert CORNERSTONE not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, CORNERSTONE) == []
        on_call(env, o, env.text(cs_plain))  # the flag is honoured at all


def test_both_arms_run_the_same_body(env, monkeypatch):
    """Wrong build: a second copy of the statements written for the owner."""
    module = sys.modules["engram_cornerstone"]
    real, threads = module._add_cornerstone_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(module, "_add_cornerstone_impl", spy)
    monkeypatch.setattr(env.srv, "_add_cornerstone_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(CORNERSTONE, env.text(cs_full))
    with env.on() as o:
        on_call(env, o, env.text(cs_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- what the server sends --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CS_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, name, payload):
    """Wrong builds: another text embedded; an id derived from the payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    wanted = payload(env.ids)["title"]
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
            ids.append(sent["request_id"])
    assert ids[0] != ids[1], ids
    assert [t for t, _ in fake.embeds] == [wanted, wanted]


def test_the_server_says_skipped_when_it_has_no_embedder(env):
    with env.on() as o:
        on_call(env, o, env.text(cs_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


# --- replay, lost acks ------------------------------------------------------------------------------------------


def test_a_second_call_of_the_same_id_creates_nothing_and_gives_the_first_answer(env, monkeypatch):
    """C5. Wrong builds: a second node or a second reward on replay; a node rewarded that was not linked."""
    env.embedder(monkeypatch)
    with monkeypatch.context() as m:
        off_arm(env, m, env.text(cs_full))
    off = all_utility(env)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        env.embedder(monkeypatch)
        before = all_utility(env)
        first = on_call(env, o, env.text(cs_full))
        fresh, store = all_utility(env), store_rows(env.home)
        second = on_call(env, o, env.text(cs_full))
    assert second == first
    assert all_utility(env) == fresh == off and store_rows(env.home) == store
    assert {k for k in fresh if fresh[k] > before[k]} == set(cs_lists(cs_full(env.ids), env.ids)[0])
    assert len(cs_nodes(env)) == 1 and len(ledger_rows(env.home, CORNERSTONE)) == 1


def test_c10_a_lost_ack_is_resent_unchanged_and_creates_one_node(env, monkeypatch):
    """Wrong builds: a fresh id, or a fresh embed, on the resend; the reward given twice."""
    payload_json = env.text(cs_full)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        reply = env.call(CORNERSTONE, payload_json)
        ops = [p for method, p in o.seen if method == CORNERSTONE]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, CORNERSTONE)) == 1


def test_a_failed_reward_writes_nothing_with_the_flag_on(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        block_reward(env.home, env.ids["o0"])
        before = store_rows(env.home)
        reply = on_call(env, o, env.text(cs_full))
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and ledger_rows(env.home, CORNERSTONE) == []


# --- committed but unverified, outcome unknown ------------------------------------------------------------------


def test_an_unverified_create_names_the_created_id(env, monkeypatch):
    """Wrong builds: a success reply for an unverified write; the id left out."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(cs_full)))
    [(node_id, _claim, _emb)] = cs_nodes(env)
    assert reply["status"] == "durability_indeterminate" and reply[CS_ID] == node_id, reply
    assert reply["attempted"] == {"title": cs_full(env.ids)["title"]}, reply
    assert CITE_SENTENCE in reply["error"] and tool_writes().READ_TOOLS[CORNERSTONE] in reply["error"], reply


def test_an_unknown_outcome_names_the_search_with_the_right_text_field(env, monkeypatch):
    """Wrong builds: "read the current state back" with no way to; another tool's text field named."""
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(CORNERSTONE, env.text(cs_plain)))
        assert CORNERSTONE in served(o), served(o)
    assert reply["status"] == "unavailable" and CS_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and "title text" in said, said
    assert len(cs_nodes(env)) == 1


# --- the server never opens the store; the owner down -----------------------------------------------------------


def test_the_server_opens_the_store_zero_times(env, monkeypatch):
    """Wrong build: a read, a reward or the durability read-back left in the server."""
    text = env.text(cs_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(CORNERSTONE, text)  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(CORNERSTONE, text)
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o:
        env.embedder(monkeypatch)
        spy.records.clear()
        on_call(env, o, text)
    assert spy.records == [], spy.records


def test_owner_down_is_unavailable_and_nothing_is_read_or_written(env, monkeypatch):
    """NAMED WRONG BUILD: fall back to direct when nothing is listening."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(CORNERSTONE, env.text(cs_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable" and FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches


# --- C8: outgrown afterwards ------------------------------------------------------------------------------------


def test_c8_a_cornerstone_filed_on_can_be_outgrown_as_one_filed_off(env, monkeypatch):
    """Wrong build: a row or an edge of the owner path that `engram_outgrow_cornerstone` cannot roll forward."""
    results = []
    for on in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(monkeypatch)
        with env.owner() as o:
            env.set_flag(on)
            o.seen.clear()
            created = json.loads(env.call(CORNERSTONE, env.text(cs_full)))
            assert served(o) == (["ping", CORNERSTONE] if on else []), served(o)
            grown = env.call("engram_outgrow_cornerstone", json.dumps(
                {"old_cornerstone_id": created[CS_ID], "new_new_frame": "a later frame"}))
        said = json.loads(grown)
        assert "error" not in said, said
        new_id = said.get("new_cornerstone_id") or said.get("new_id")
        rows = query(env.home, "SELECT id, type, claim, metadata, is_current, supersedes, superseded_by FROM nodes "
                               "WHERE type = 'cornerstone' ORDER BY id")
        edges = query(env.home, "SELECT source_id, target_id, relation FROM edges ORDER BY 1, 2, 3")
        assert new_id and edges_from(env.home, new_id) and edges_into(env.home, new_id), said
        results.append((normalised(grown, env.home), store_rows(env.home), rows, edges))
    assert results[0] == results[1]


# --- C6: a list and a text ---------------------------------------------------------------------------------------


def test_c6_ids_as_a_list_and_as_text_give_one_reply_fresh_and_on_replay(env, monkeypatch):
    """Wrong build: the replay, or the owner path, reading a list another way than the body does."""
    supporting = [env.ids["o0"], "cell-gone", env.ids["o4"], env.ids["o0"], "cell-gone"]
    parents = [env.ids["goal"], env.ids["cornerstone"], env.ids["goal"]]
    forms = {"list": (supporting, parents), "text": (", ".join(supporting), ", ".join(parents))}
    replies = {}
    for kind, (sids, pids) in forms.items():
        text = json.dumps({**cs_plain(env.ids), "supporting_ids": sids, "generalized_by": pids})
        with monkeypatch.context() as m:
            off, _store, off_home, _fake = off_arm(env, m, text)
        with env.on() as o, env.pinned_request_id(f"cell-c6-{kind}"):
            home = env.home
            fresh = on_call(env, o, text)
            replay = on_call(env, o, text)
        assert replay == fresh
        assert normalised(fresh, home) == normalised(off, off_home)
        replies[kind] = normalised(fresh, home)
    assert replies["list"] == replies["text"], replies


# --- what the agent sees when the stored letters are wrong -------------------------------------------------------


def _says_committed_and_no_repeat(reply: str) -> None:
    said = json.loads(reply)
    assert said["status"] == "rejected" and said["reason"] == "committed_reply_unbuildable", said
    assert "the write is already committed" in said["error"], said
    assert f"{SEARCH_TOOL}, using the title text, before repeating" in said["remedy"], said
    assert "a repeat creates a second one" in said["remedy"], said
    assert "supporting" not in reply, said


def test_a_replay_with_bad_stored_letters_tells_the_agent_the_write_is_committed(env, monkeypatch):
    """Wrong build: a shortened list in a reply that reads as a success."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-letters-server"):
        env.embedder(monkeypatch)
        assert json.loads(on_call(env, o, env.text(cs_full)))["status"] == "created"
        [row] = ledger_rows(env.home, CORNERSTONE)
        [column] = [c for c, v in row.items() if isinstance(v, str) and '"$ids"' in v]
        assert '"$ids":"lmndlmnmd"' in row[column], row[column]
        execute(env.home, f"UPDATE owner_write_ledger SET {column} = replace({column}, 'lmndlmnmd', 'lmndlmnm') "
                          "WHERE method = ?", (CORNERSTONE,))
        reply = on_call(env, o, env.text(cs_full))
    _says_committed_and_no_repeat(reply)
    assert len(cs_nodes(env)) == 1


def test_a_fresh_answer_with_a_wrong_letter_count_tells_the_agent_the_write_is_committed(env, monkeypatch):
    """The fresh answer is rendered from the stored form too. Wrong build: the count not checked there."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(tool_writes(), "id_codes", lambda *a, **k: "l")
    with env.on() as o:
        reply = on_call(env, o, env.text(cs_full))
    _says_committed_and_no_repeat(reply)
    assert len(cs_nodes(env)) == 1
