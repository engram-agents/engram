"""S-4.3 step 2 cells for `engram_add_trust_signal` and `engram_add_person`, part 2 (#5473): what the agent sees from
the server, flag ON against flag OFF. One body of cells, parametrised over the two tools.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import json
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, OpenSpy, asked_owner, cache_bytes, ledger_rows, normalised, query, served,
                          store_rows, tool_writes)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, CITE_SENTENCE, FLAG_KEY, PARAM_BLOCK,
                          S2_BODIES, S2_FULL, S2_ID_KEYS, S2_PAYLOADS, S2_PLAIN, S2_REFUSALS, S2_REWARDED,
                          S2_SEARCH_FIELDS, S2_TEXT, SEARCH_TOOL, STEP2_TOOLS, block_reward, env, fake_vector,
                          flag_row, s2_nodes, sha, utility, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [f"{t}-{n}" for t, n, _ in S2_PAYLOADS]
REFUSAL_IDS = [f"{r[0]}-{r[1]}" for r in S2_REFUSALS]


@pytest.fixture(autouse=True)
def _self_id(env):
    """The template's self-anchor, for the refusal that names it."""
    env.ids.setdefault("self", query(env.template, "SELECT id FROM nodes WHERE type = 'person' AND "
                                     "json_extract(metadata, '$.is_self') = 1")[0][0])


def on_call(env, owner, tool, text) -> str:
    """One flag-ON call that reached the owner as exactly one ping and one op."""
    owner.seen.clear()
    reply = env.call(tool, text)
    asked_owner(owner, tool)
    return reply


def off_arm(env, mp, tool, payload_json, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(tool, payload_json)
    return reply, store_rows(home), home, fake


def _cited(env) -> dict:
    return {env.ids[key]: utility(env.home, env.ids[key]) for key in ("o0", "o1", "o2")}


# --- controls: flag OFF -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool,name,payload", S2_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, tool, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(tool, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, tool) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_control_the_flag_off_unverified_reply_is_todays(env, monkeypatch, tool, verdict):
    """CONTROL: the direct path keeps its own read-back and its own inline text."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    reply = json.loads(env.call(tool, env.text(S2_FULL[tool])))
    assert list(reply) == ["status", S2_ID_KEYS[tool], "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert reply[S2_ID_KEYS[tool]] == s2_nodes(env, tool)[0][0]


# --- old path and new path end equal ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("tool,name,payload", S2_PAYLOADS, ids=PAYLOAD_IDS)
def test_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, tool, name, payload, kind):
    """Equal replies (key order included), stores (the row, both edges, the history rows, utility of the cited
    nodes), vector mirror and cache files. Named difference: the ledger table. Wrong builds: the flag branch missing
    in the wrapper; another anchor, edge or history row on the owner path."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, tool, text, with_embedder=kind != "no_embedder",
                                                     fail=fail)
        off_vec = vec_rows(env, json.loads(off)[S2_ID_KEYS[tool]])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, tool, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[S2_ID_KEYS[tool]]) == off_vec
    assert cache_bytes(home) == off_cache
    [(_node_id, _claim, stored)] = s2_nodes(env, tool)
    assert (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(S2_TEXT[tool](payload(env.ids)))
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("tool,name,payload,error,embeds_nothing", S2_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, tool, name, payload, error,
                                                            embeds_nothing):
    """Wrong builds: the server answering a refusal in other words; the server embedding a call it can tell the
    body refuses (`embeds_nothing`: a refusal that needs no look in the store)."""
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, _off_home, _fake = off_arm(env, m, tool, text)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        store, caches = store_rows(env.home), cache_bytes(env.home)
        on = on_call(env, o, tool, text)
        assert on == off == json.dumps(error(env.ids))
        assert store_rows(env.home) == store and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, tool) == []
    if embeds_nothing:
        assert fake.embeds == [], fake.embeds


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch, tool):
    """Wrong build: the closed field set not checked before the owner is asked."""
    env.embedder(monkeypatch)
    text = json.dumps({**S2_PLAIN[tool](env.ids), "node_id": env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(tool, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(tool, text) == off
        assert tool not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, tool) == []
        on_call(env, o, tool, env.text(S2_PLAIN[tool]))  # the flag is honoured at all


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_both_arms_run_the_same_body(env, monkeypatch, tool):
    """Wrong build: a second copy of the statements written for the owner."""
    module_name, function = S2_BODIES[tool]
    module = sys.modules[module_name]
    real, threads = getattr(module, function), []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(module, function, spy)
    monkeypatch.setattr(env.srv, function, spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(tool, env.text(S2_FULL[tool]))
    with env.on() as o:
        on_call(env, o, tool, env.text(S2_FULL[tool]))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- what the server sends --------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool,name,payload", S2_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, tool, name, payload):
    """Wrong builds: another text embedded; an id derived from the payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    wanted = S2_TEXT[tool](payload(env.ids))
    with env.on() as o:
        ids = []
        for _ in range(2):
            reply = json.loads(on_call(env, o, tool, text))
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


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_server_says_skipped_when_it_has_no_embedder(env, tool):
    with env.on() as o:
        on_call(env, o, tool, env.text(S2_FULL[tool]))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


# --- replay, lost acks ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_a_second_call_of_the_same_id_creates_nothing_and_gives_the_first_answer(env, monkeypatch, tool):
    """T4. Wrong builds: a second node or a second reward on replay."""
    env.embedder(monkeypatch)
    with monkeypatch.context() as m:
        off_arm(env, m, tool, env.text(S2_FULL[tool]))
    off = _cited(env)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        env.embedder(monkeypatch)
        before = _cited(env)
        first = on_call(env, o, tool, env.text(S2_FULL[tool]))
        fresh, store = _cited(env), store_rows(env.home)
        second = on_call(env, o, tool, env.text(S2_FULL[tool]))
    assert second == first
    assert _cited(env) == fresh == off and store_rows(env.home) == store
    assert {k for k in fresh if fresh[k] > before[k]} == S2_REWARDED[tool](S2_FULL[tool](env.ids), env.ids)
    assert len(s2_nodes(env, tool)) == 1 and len(ledger_rows(env.home, tool)) == 1


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_a_lost_ack_is_resent_unchanged_and_creates_one_node(env, monkeypatch, tool):
    """Wrong builds: a fresh id, or a fresh embed, on the resend."""
    payload_json = env.text(S2_FULL[tool])
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, tool, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        reply = env.call(tool, payload_json)
        ops = [p for method, p in o.seen if method == tool]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, tool)) == 1


@pytest.mark.parametrize("tool", [t for t in STEP2_TOOLS if t != "engram_add_trust_signal"])
def test_a_failed_reward_writes_nothing_with_the_flag_on(env, monkeypatch, tool):
    env.embedder(monkeypatch)
    with env.on() as o:
        block_reward(env.home, env.ids["o0"])
        before = store_rows(env.home)
        reply = on_call(env, o, tool, env.text(S2_FULL[tool]))
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and ledger_rows(env.home, tool) == []


# --- committed but unverified, outcome unknown ------------------------------------------------------------------


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_an_unverified_create_names_the_created_id(env, monkeypatch, tool):
    """Wrong builds: a success reply for an unverified write; the id left out."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")
    with env.on() as o:
        reply = json.loads(on_call(env, o, tool, env.text(S2_FULL[tool])))
    [(node_id, _claim, _emb)] = s2_nodes(env, tool)
    assert reply["status"] == "durability_indeterminate" and reply[S2_ID_KEYS[tool]] == node_id, reply
    field = S2_SEARCH_FIELDS[tool]
    assert reply["attempted"] == {field: S2_FULL[tool](env.ids)[field]}, reply
    assert CITE_SENTENCE in reply["error"] and tool_writes().READ_TOOLS[tool] in reply["error"], reply


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_an_unknown_outcome_names_the_search_with_the_right_text_field(env, monkeypatch, tool):
    """Wrong builds: "read the current state back" with no way to; another tool's text field named."""
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(tool, env.text(S2_PLAIN[tool])))
        assert tool in served(o), served(o)
    assert reply["status"] == "unavailable" and S2_ID_KEYS[tool] not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and f"{S2_SEARCH_FIELDS[tool]} text" in said, said
    assert len(s2_nodes(env, tool)) == 1


# --- the server never opens the store; the owner down -----------------------------------------------------------


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_server_opens_the_store_zero_times(env, monkeypatch, tool):
    """Wrong build: a read, a reward or the durability read-back left in the server."""
    text = env.text(S2_FULL[tool])
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(tool, text)  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(tool, text)
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o:
        env.embedder(monkeypatch)
        spy.records.clear()
        on_call(env, o, tool, text)
    assert spy.records == [], spy.records


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_owner_down_is_unavailable_and_nothing_is_read_or_written(env, monkeypatch, tool):
    """NAMED WRONG BUILD: fall back to direct when nothing is listening."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(tool, env.text(S2_FULL[tool])))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable" and FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches
