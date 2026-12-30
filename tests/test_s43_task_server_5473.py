"""S-4.3 step 4 cells for `engram_add_task`, part 2 (#5473): what the agent sees from the server, flag ON against
flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import json
import os
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, OpenSpy, asked_owner, cache_bytes, ledger_rows, metadata, normalised, query,
                          served, store_rows, tool_writes, execute)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, CITE_SENTENCE, FLAG_KEY, PARAM_BLOCK,
                          PLANT, SEARCH_TOOL, TASK, TK_ID, TK_PAYLOADS, TK_REFUSALS, all_utility, block_reward, env,
                          edges_from, fake_vector, flag_row, sha, tk_full, tk_goal, tk_nodes, tk_parent, tk_plain,
                          tk_rewarded, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [n for n, _ in TK_PAYLOADS]
REFUSAL_IDS = [r[0] for r in TK_REFUSALS]


def on_call(env, owner, text, tool=TASK) -> str:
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
    reply = env.call(TASK, payload_json)
    return reply, store_rows(home), home, fake


# --- controls: flag OFF -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", TK_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(TASK, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, TASK) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_control_the_flag_off_unverified_reply_is_todays(env, monkeypatch, verdict):
    """CONTROL: the direct path keeps its own read-back and its own inline text."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    reply = json.loads(env.call(TASK, env.text(tk_full)))
    assert list(reply) == ["status", TK_ID, "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert reply[TK_ID] == tk_nodes(env)[0][0]


# --- old path and new path end equal ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", TK_PAYLOADS, ids=PAYLOAD_IDS)
def test_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Equal replies (key order included), stores (the row, the edges, the history row, utility, the parent), vector
    mirror and cache files. Named difference: the ledger table. Wrong builds: the flag branch missing in the wrapper;
    another anchor, edge or history row on the owner path."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)[TK_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[TK_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    [(_node_id, _claim, stored)] = tk_nodes(env)
    assert (stored is None) == (kind != "good")
    if kind == "good":
        assert json.loads(stored) == fake_vector(payload(env.ids)["description"])
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("name,payload,error,embeds_nothing", TK_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, error, embeds_nothing):
    """K1, K2. Wrong builds: the server answering a refusal in other words; the server embedding a call it can tell
    the body refuses; a rollback() put back."""
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, _off_home, _fake = off_arm(env, m, text)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        store, caches = store_rows(env.home), cache_bytes(env.home)
        on = on_call(env, o, text)
        assert on == off == json.dumps(error(env.ids))
        assert store_rows(env.home) == store and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, TASK) == []
    if embeds_nothing:
        assert fake.embeds == [], fake.embeds


@pytest.mark.parametrize("blob", ['["SENTINEL-secret"]', "not json SENTINEL-secret", '"SENTINEL-secret"'],
                         ids=["list", "invalid", "text"])
def test_k4_a_parent_blob_that_is_no_object_is_replaced_on_as_off(env, monkeypatch, capsys, blob):
    """The log line names the node and the type, no text of the blob."""
    outcomes = []
    for on in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", (blob, env.ids["task"]))
        env.embedder(monkeypatch)
        with env.owner() as o:
            env.set_flag(on)
            o.seen.clear()
            capsys.readouterr()
            reply = env.call(TASK, env.text(tk_parent))
            assert served(o) == (["ping", TASK] if on else []), served(o)
        err = capsys.readouterr().err
        lines = [line for line in err.splitlines() if env.ids["task"] in line and TASK in line]
        assert len(lines) == 1 and "SENTINEL" not in err, err
        assert metadata(env.home, env.ids["task"]) == {"scope": "milestone"}
        outcomes.append((normalised(reply, env.home), store_rows(env.home)))
    assert outcomes[0] == outcomes[1]


def test_k7_with_the_flag_off_a_held_state_lock_is_waited_for_as_today(env, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    state = env.home / "principle-trigger-state.json"
    state.write_text(json.dumps({env.ids["goal"]: {"enactments": 3}}), encoding="utf-8")
    fd = os.open(str(state) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    timer = threading.Timer(0.5, os.close, (fd,))
    timer.start()
    try:
        reply = json.loads(env.call(TASK, env.text(tk_goal)))
    finally:
        timer.join()
    assert reply["status"] == "created" and "post_commit" not in reply, reply
    assert json.loads(state.read_text())[env.ids["goal"]]["enactments"] == 0


# --- K10: implements --------------------------------------------------------------------------------------------


def test_k10_implements_as_a_list_and_as_text_and_the_goal_among_them(env, monkeypatch):
    """Both edges to the goal and ONE reward. Wrong build: the replay or the owner path reading a list another way
    than the body does."""
    ids = [env.ids["goal"], env.ids["o0"], env.ids["goal"]]
    goal_alone = None
    with monkeypatch.context() as m:
        off_arm(env, m, env.text(tk_goal))
        goal_alone = all_utility(env)[env.ids["goal"]]
    replies = {}
    for kind, value in {"list": ids, "text": " , ".join(ids)}.items():
        text = json.dumps({**tk_goal(env.ids), "implements_ids": value})
        with monkeypatch.context() as m:
            off, off_store, off_home, _fake = off_arm(env, m, text)
        with env.on() as o, env.pinned_request_id(f"cell-k10-{kind}"):
            home = env.home
            env.embedder(monkeypatch)
            fresh = on_call(env, o, text)
            replay = on_call(env, o, text)
        assert replay == fresh
        assert normalised(fresh, home) == normalised(off, off_home)
        assert store_rows(home) == off_store
        [(node_id, _claim, _emb)] = tk_nodes(env)
        assert edges_from(home, node_id) == sorted([(env.ids["goal"], "serves"), (env.ids["goal"], "about"),
                                                    (env.ids["o0"], "about")])
        assert all_utility(env)[env.ids["goal"]] == goal_alone
        replies[kind] = json.loads(fresh)["implements"]
    assert replies["list"] == replies["text"] == ids, replies


# --- K11: the embed rule ----------------------------------------------------------------------------------------

K11_FIELDS = ("description", "goal_id", "implements_ids", "parent_task_id", "scope")
K11_VALUES = [("null", None), ("empty", ""), ("blank", "  "), ("five", 5), ("zero", 0), ("true", True),
              ("false", False), ("list", ["x"]), ("dict", {"a": 1})]


def _k11_outcome(env, fake, call) -> dict:
    """What one call did: its reply or that it raised, the embed calls, and the new node's vector."""
    try:
        reply, raised = call(), None
    except Exception as exc:  # noqa: BLE001 -- the direct path raises for some values
        reply, raised = None, type(exc).__name__
    return {"reply": reply, "raised": raised, "embeds": [t for t, _ in fake.embeds],
            "nodes": [stored is None for _id, _claim, stored in tk_nodes(env)]}


def _k11(env, monkeypatch, text) -> "tuple[dict, dict]":
    env.arm()
    env.set_flag(ABSENT)
    with monkeypatch.context() as m:
        fake = env.embedder(m)
        off = _k11_outcome(env, fake, lambda: normalised(env.call(TASK, text), env.home))
    with env.on() as o:
        store = store_rows(env.home)
        fake = env.embedder(monkeypatch)
        o.seen.clear()
        on = _k11_outcome(env, fake, lambda: normalised(env.call(TASK, text), env.home))
        asked_owner(o, TASK)
        assert on["raised"] is None, on  # the server answers, whatever the body does
        if off["nodes"]:
            assert on == off, (off, on)
            assert off["nodes"] == [False] and len(off["embeds"]) == 1, off
            return off, on
        assert on["nodes"] == [], (off, on)
        assert store_rows(env.home) == store and ledger_rows(env.home, TASK) == []
        if off["raised"]:
            assert json.loads(on["reply"])["status"] == "rejected", on
        else:
            assert on["reply"] == off["reply"], (off, on)
    return off, on


@pytest.mark.parametrize("value", [v for _, v in K11_VALUES], ids=[n for n, _ in K11_VALUES])
@pytest.mark.parametrize("field", K11_FIELDS)
def test_k11_every_field_with_every_odd_value_embeds_and_creates_as_the_direct_path_does(env, monkeypatch, field,
                                                                                         value):
    """Wrong builds: an embed condition stricter than the body (a node stored with no vector and no word about it);
    one that raises where the body answers; a node created where the direct path raises."""
    off, on = _k11(env, monkeypatch, json.dumps({**tk_full(env.ids), field: value}))
    if field == "description" or (field == "scope" and not off["nodes"]):
        assert on["embeds"] == [], on


def test_k11_an_unknown_scope_embeds_nothing(env, monkeypatch):
    off, on = _k11(env, monkeypatch, json.dumps({**tk_full(env.ids), "scope": "sometime"}))
    assert off["nodes"] == [] and on["embeds"] == [], (off, on)


def test_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch):
    """Wrong build: the closed field set not checked before the owner is asked."""
    env.embedder(monkeypatch)
    text = json.dumps({**tk_plain(env.ids), "node_id": env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(TASK, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(TASK, text) == off
        assert TASK not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, TASK) == []
        on_call(env, o, env.text(tk_plain))  # the flag is honoured at all


def test_both_arms_run_the_same_body(env, monkeypatch):
    """Wrong build: a second copy of the statements written for the owner."""
    module = sys.modules["engram_tasks"]
    real, threads = module._add_task_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(module, "_add_task_impl", spy)
    monkeypatch.setattr(env.srv, "_add_task_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(TASK, env.text(tk_full))
    with env.on() as o:
        on_call(env, o, env.text(tk_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- what the server sends --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", TK_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, name, payload):
    """Wrong builds: another text embedded; an id derived from the payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    wanted = payload(env.ids)["description"]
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
        on_call(env, o, env.text(tk_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


# --- replay, lost acks ------------------------------------------------------------------------------------------


def test_a_second_call_of_the_same_id_creates_nothing_and_gives_the_first_answer(env, monkeypatch):
    """Wrong builds: a second node or a second reward on replay."""
    env.embedder(monkeypatch)
    with monkeypatch.context() as m:
        off_arm(env, m, env.text(tk_full))
    off = all_utility(env)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        env.embedder(monkeypatch)
        before = all_utility(env)
        first = on_call(env, o, env.text(tk_full))
        fresh, store = all_utility(env), store_rows(env.home)
        second = on_call(env, o, env.text(tk_full))
    assert second == first
    assert all_utility(env) == fresh == off and store_rows(env.home) == store
    assert {k for k in fresh if fresh[k] > before[k]} == tk_rewarded(tk_full(env.ids), env.ids)
    assert len(tk_nodes(env)) == 1 and len(ledger_rows(env.home, TASK)) == 1


def test_a_lost_ack_is_resent_unchanged_and_creates_one_node(env, monkeypatch):
    """Wrong builds: a fresh id, or a fresh embed, on the resend; the reward given twice."""
    payload_json = env.text(tk_full)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        reply = env.call(TASK, payload_json)
        ops = [p for method, p in o.seen if method == TASK]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, TASK)) == 1


def test_a_failed_reward_writes_nothing_with_the_flag_on(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        block_reward(env.home, env.ids["o0"])
        before = store_rows(env.home)
        reply = on_call(env, o, env.text(tk_full))
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and ledger_rows(env.home, TASK) == []


# --- committed but unverified, outcome unknown ------------------------------------------------------------------


def test_an_unverified_create_names_the_created_id(env, monkeypatch):
    """Wrong builds: a success reply for an unverified write; the id left out."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: "indeterminate")
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(tk_full)))
    [(node_id, _claim, _emb)] = tk_nodes(env)
    assert reply["status"] == "durability_indeterminate" and reply[TK_ID] == node_id, reply
    assert reply["attempted"] == {"description": tk_full(env.ids)["description"]}, reply
    assert CITE_SENTENCE in reply["error"] and tool_writes().READ_TOOLS[TASK] in reply["error"], reply


def test_an_unknown_outcome_names_the_search_with_the_right_text_field(env, monkeypatch):
    """Wrong builds: "read the current state back" with no way to; another tool's text field named."""
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(TASK, env.text(tk_plain)))
        assert TASK in served(o), served(o)
    assert reply["status"] == "unavailable" and TK_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and "description text" in said, said
    assert len(tk_nodes(env)) == 1


# --- the server never opens the store; the owner down -----------------------------------------------------------


def test_the_server_opens_the_store_zero_times(env, monkeypatch):
    """Wrong build: a read, a reward, a rebuild or the durability read-back left in the server."""
    text = env.text(tk_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(TASK, text)  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(TASK, text)
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o:
        env.embedder(monkeypatch)
        spy.records.clear()
        on_call(env, o, text)
    # the owner's post-commit rebuild runs on the owner's own lent connection
    assert spy.records == [], spy.records


def test_owner_down_is_unavailable_and_nothing_is_read_or_written(env, monkeypatch):
    """NAMED WRONG BUILD: fall back to direct when nothing is listening."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(TASK, env.text(tk_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable" and FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches


# --- K12: moved and used afterwards -----------------------------------------------------------------------------


def test_k12_a_task_filed_on_is_moved_and_used_as_a_parent_as_one_filed_off(env, monkeypatch):
    """Wrong build: a row of the owner path that `engram_update_task` or a later create cannot use."""
    results = []
    for on in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(monkeypatch)
        with env.owner() as o:
            env.set_flag(on)
            o.seen.clear()
            created = json.loads(env.call(TASK, env.text(tk_goal)))
            child = json.loads(env.call(TASK, json.dumps(
                {"description": f"{PLANT}-child", "parent_task_id": created[TK_ID]})))
            assert served(o) == (["ping", TASK] * 2 if on else []), served(o)
            moved = env.call("engram_update_task", json.dumps(
                {"task_id": created[TK_ID], "new_status": "done", "note": "finished"}))
        assert json.loads(moved)["status"] == "updated" and child["parent_task"] == created[TK_ID], (moved, child)
        rows = query(env.home, "SELECT id, type, claim, status, importance_base FROM nodes WHERE type = 'task' "
                               "ORDER BY id")
        results.append((normalised(moved, env.home), rows, metadata(env.home, created[TK_ID])["scope"],
                        edges_from(env.home, child[TK_ID])))
    assert results[0] == results[1]
