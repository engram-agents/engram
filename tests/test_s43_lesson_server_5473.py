"""S-4.3 step 6 cells for `engram_add_lesson`, part 2 (#5473): what the agent sees from the server, flag ON against
flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import json
import logging
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, OpenSpy, cache_bytes, execute, ledger_rows, normalised, query, served, store_rows)
from _s43_harness import (BLOCK_SHA, CITE_SENTENCE, FLAG_KEY, LESSON, LS_HINT, LS_ID, LS_PAYLOADS, LS_READ,
                          LS_REFUSALS, LS_SIMILAR_KEYS, NO_DISTANCE_VECTORS, PARAM_BLOCK, PLANT, env, fake_vector,
                          incident_index, ls_full, ls_marked, ls_nodes, ls_plain, ls_text, sha, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [n for n, _ in LS_PAYLOADS]
REFUSAL_IDS = [r[0] for r in LS_REFUSALS]
ASKED = ["ping", LS_READ, "ping", LESSON]


def on_call(env, owner, text, asked=ASKED) -> str:
    """One flag-ON call that reached the owner: the read, then the write."""
    owner.seen.clear()
    reply = env.call(LESSON, text)
    assert served(owner) == asked, served(owner)
    return reply


def off_arm(env, mp, payload_json, with_embedder=True, prepare=None, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if prepare:
        prepare(home, env.ids)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(LESSON, payload_json)
    return reply, store_rows(home), home, fake


def texts(fake) -> list:
    """The texts this server process embedded: the calls of this thread. The in-process owner answers from the lent
    vector on its own threads, which the fake records too."""
    return [t for t, thread in fake.embeds if thread == threading.get_ident()]


def plant_twin(env) -> str:
    """A lesson with the claim of `ls_plain`, filed with the flag off: the search finds it by words and by vector."""
    env.set_flag(ABSENT)
    reply = json.loads(env.call(LESSON, env.text(ls_plain)))
    assert reply["status"] == "created", reply
    return reply[LS_ID]


def once_each(values: list) -> list:
    return list(dict.fromkeys(values))


def no_similar_keys(reply: str) -> dict:
    said = json.loads(reply)
    assert not set(said) & set(LS_SIMILAR_KEYS), said
    return said


# --- controls: flag OFF -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", LS_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(LESSON, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, LESSON) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


# --- old path and new path end equal (C1, C5, L6, L12) ----------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", LS_PAYLOADS, ids=PAYLOAD_IDS)
def test_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Equal replies (key order and the similar list included), stores, vector mirror and cache files. Wrong builds:
    the read after the write (the new lesson in its own list); the list or its keys lost or out of order."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)[LS_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    reply = json.loads(on)
    assert vec_rows(env, reply[LS_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    assert reply[LS_ID] not in [m["id"] for m in reply.get("similar_existing_lessons", [])], reply
    [(_node_id, _claim, stored)] = ls_nodes(env)
    assert (stored is None) == (kind != "good")
    if kind != "good":
        assert reply["similar_existing_incomplete"] == {"ran": "keywords", "reason": "no_query_vector"}, reply
    if kind == "embedder_down":
        assert texts(fake) == texts(off_fake) and "embedding_failure" in reply, (texts(fake), texts(off_fake))


@pytest.mark.parametrize("name,payload,calls", [("plain", ls_plain, 1), ("full", ls_full, 2)], ids=["plain", "recall"])
def test_c5_the_claim_is_embedded_once_and_a_text_with_recall_fields_once_more(env, monkeypatch, name, payload,
                                                                              calls):
    """The direct path embeds the probe and then the stored text, so twice whatever the fields. Wrong builds: the
    probe vector embedded again for the write; the probe vector sent for a text with recall fields."""
    with monkeypatch.context() as m:
        _off, _store, _home, off_fake = off_arm(env, m, env.text(payload))
    wanted = [payload(env.ids)["claim"], ls_text(payload(env.ids))]
    assert texts(off_fake) == wanted
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        on_call(env, o, env.text(payload))
        read, write = o.seen[1][1], o.seen[3][1]
    assert texts(fake) == once_each(wanted) and len(texts(fake)) == calls, texts(fake)
    assert read["vectors"]["texts"] == [wanted[0]] and read["claim"] == wanted[0], read["claim"]
    assert write[PARAM_BLOCK][BLOCK_SHA] == sha(wanted[1])
    assert set(write) == {"payload_json", "request_id", PARAM_BLOCK}, sorted(write)


def test_l6_the_list_is_there_and_a_resend_never_holds_the_new_lesson(env, monkeypatch):
    """The first answer is lost and the call goes out again. Wrong build: the read after the write."""
    env.embedder(monkeypatch)
    with env.on() as o:
        twin = plant_twin(env)
        env.set_flag(True)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(LESSON, env.text(ls_plain)))
        assert served(o).count(LESSON) == 2, served(o)
    found = [m["id"] for m in reply["similar_existing_lessons"]]
    assert twin in found and reply[LS_ID] not in found and reply[LS_ID] != twin, reply
    assert reply["consolidation_hint"] == LS_HINT and len(ls_nodes(env)) == 2


def test_l6_the_same_matches_on_as_off(env, monkeypatch):
    """Both halves run. Wrong build: the list or its hint lost, or in another place among the keys."""
    env.embedder(monkeypatch)
    replies = []
    for flag in (False, True):
        env.arm()
        plant_twin(env)
        with env.owner() as o:
            env.set_flag(flag)
            replies.append(normalised(env.call(LESSON, env.text(ls_full)), env.home))
            assert (LS_READ in served(o)) == flag, served(o)
    off, on = (json.loads(r) for r in replies)
    assert replies[0] == replies[1] and off["similar_existing_lessons"] and "similar_existing_incomplete" not in on, on


# --- a read that is refused or fails never stops the write (C2, L7) ---------------------------------------------


FAILURES = [("owner_refused", "deadline_exceeded", "deadline"), ("owner_unavailable", "timeout", "deadline"),
            ("owner_refused", "invalid_vectors", "search_failed"), ("owner_refused", "unknown_operation",
            "search_failed"), ("owner_unavailable", "down", "search_failed"), ("client_raised", "OSError",
            "search_failed"), ("client_unavailable", "ImportError", "search_failed"),
            ("owner_store_mismatch", "different", "search_failed"), ("answer_unusable", "", "search_failed")]


@pytest.mark.parametrize("word,cause,reason", FAILURES, ids=[f"{w}-{c or 'none'}" for w, c, _ in FAILURES])
def test_l7_a_failed_read_still_creates_the_lesson_and_says_so(env, monkeypatch, word, cause, reason):
    """Wrong builds: an empty list and no key; the write stopped."""
    env.embedder(monkeypatch)
    with env.on() as o:
        monkeypatch.setattr(env.srv, "_internal_read_via_owner",
                            lambda method, params: (None, env.srv.InternalReadFailure(word, cause)))
        reply = json.loads(on_call(env, o, env.text(ls_plain), asked=["ping", LESSON]))
    assert reply["status"] == "created" and len(ls_nodes(env)) == 1, reply
    assert reply["similar_existing_incomplete"] == {"ran": "none", "reason": reason}, reply
    assert "similar_existing_lessons" not in reply and "consolidation_hint" not in reply, reply


def test_l7_a_read_the_owner_refuses_still_creates_the_lesson(env, monkeypatch):
    env.embedder(monkeypatch)
    real = env.srv._lent_block
    monkeypatch.setattr(env.srv, "_lent_block", lambda text, vector: {**real(text, vector), "texts": ["other"]})
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(ls_plain), asked=["ping", LS_READ, "ping", LESSON]))
    assert reply["status"] == "created", reply
    assert reply["similar_existing_incomplete"] == {"ran": "none", "reason": "search_failed"}, reply


def _no_index(env, mp):
    def none_there(*a, **k):
        raise env.core.SemanticSearchNotRun("vector_index_unavailable")

    mp.setattr(env.core, "_semantic_search", none_there)


@pytest.mark.parametrize("why", ["no_vector_index", "deadline", "too_large"])
def test_l7_a_search_that_did_not_run_in_full_keeps_what_was_found(env, monkeypatch, why):
    """Wrong build: `similar_existing_incomplete` left out when the answer arrived."""
    env.embedder(monkeypatch)
    with env.on() as o:
        twin = plant_twin(env)
        env.set_flag(True)
        if why == "no_vector_index":
            _no_index(env, monkeypatch)
            wanted = {"ran": "keywords", "reason": "vector_index_unavailable"}
        elif why == "deadline":
            monkeypatch.setattr(env.eo, "SIMILAR_SEARCH_DEADLINE_S", 0.0)
            wanted = {"ran": "none", "reason": "deadline"}
        else:
            tool_reads = sys.modules["engram_tool_reads"]
            real = tool_reads.add_lesson_read
            monkeypatch.setattr(tool_reads, "add_lesson_read",
                                lambda claim, window, max_bytes: real(claim, window, 10))
            wanted = {"ran": "none", "reason": "too_large"}
        reply = json.loads(on_call(env, o, env.text(ls_plain)))
    assert reply["status"] == "created" and reply["similar_existing_incomplete"] == wanted, reply
    found = [m["id"] for m in reply.get("similar_existing_lessons", [])]
    assert (twin in found) == (why == "no_vector_index"), reply


# --- refusals (L1, C3) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload,phrase,payload_only,prepare", LS_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, phrase, payload_only,
                                                            prepare):
    """Wrong builds: the server answering in other words; a call the payload alone refuses read or embedded; the list
    put into every reply."""
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, _off_home, _fake = off_arm(env, m, text, prepare=prepare)
    with env.on() as o:
        prepare(env.home, env.ids)
        fake = env.embedder(monkeypatch)
        store, caches = store_rows(env.home), cache_bytes(env.home)
        on = on_call(env, o, text, asked=["ping", LESSON] if payload_only else ASKED)
        assert on == off and phrase in no_similar_keys(on)["error"], (on, off)
        assert store_rows(env.home) == store and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, LESSON) == []
    if payload_only:
        assert fake.embeds == [], fake.embeds


def test_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch):
    env.embedder(monkeypatch)
    text = json.dumps({**ls_plain(env.ids), "node_id": env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(LESSON, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(LESSON, text) == off
        assert served(o) == [], served(o)
        assert store_rows(env.home) == store
        on_call(env, o, env.text(ls_plain))  # the flag is honoured at all


# --- L15: every reply that is not "created" ---------------------------------------------------------------------


def test_l15_owner_down_holds_no_similar_key_and_nothing_is_read_or_written(env, monkeypatch):
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = no_similar_keys(env.call(LESSON, env.text(ls_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable" and FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches


def test_l15_an_unknown_outcome_holds_no_similar_key(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        plant_twin(env)
        env.set_flag(True)
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        o.seen.clear()
        reply = no_similar_keys(env.call(LESSON, env.text(ls_plain)))
        assert LS_READ in served(o) and LESSON in served(o), served(o)
    assert reply["status"] == "unavailable" and LS_ID not in reply, reply
    assert "claim text" in json.dumps(reply), reply


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_l15_an_unverified_write_holds_no_similar_key(env, monkeypatch, verdict):
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
    with env.on() as o:
        twin = plant_twin(env)
        env.set_flag(True)
        reply = no_similar_keys(on_call(env, o, env.text(ls_plain)))
    [node_id] = [row[0] for row in ls_nodes(env) if row[0] != twin]
    assert reply["status"] != "created" and reply[LS_ID] == node_id, reply
    assert CITE_SENTENCE in reply["error"], reply


def test_l15_an_owner_refusal_of_the_write_holds_no_similar_key(env, monkeypatch):
    env.embedder(monkeypatch)
    real = env.core.prepare_write_embedding
    with env.on() as o:
        plant_twin(env)
        env.set_flag(True)
        monkeypatch.setattr(env.core, "prepare_write_embedding",
                            lambda text, row_text=None: {**real(text, row_text), "text_sha256": sha("other")})
        store = store_rows(env.home)
        reply = no_similar_keys(on_call(env, o, env.text(ls_full)))
        assert reply["status"] == "rejected" and store_rows(env.home) == store, reply


def test_l15_a_body_refusal_after_the_read_holds_no_similar_key(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o:
        plant_twin(env)
        env.set_flag(True)
        store = store_rows(env.home)
        payload = {**ls_plain(env.ids), "incident_ids": "ob_9999"}
        reply = no_similar_keys(on_call(env, o, json.dumps(payload)))
        assert "not found" in reply["error"] and store_rows(env.home) == store, reply


# --- L8, L9: what other texts reach -----------------------------------------------------------------------------


def test_l8_another_lessons_text_is_in_the_reply_and_nowhere_else(env, monkeypatch, capsys, caplog):
    """Wrong builds: the list sent to the owner with the write; the list logged."""
    mark = "zebra5473marker"
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    other = json.loads(env.call(LESSON, json.dumps({
        **ls_plain(env.ids), "claim": f"{PLANT}-lesson-claim {mark} read the output before judging",
        "scaffolding_nudge": f"{mark}-nudge"})))
    with env.owner() as o:
        env.set_flag(True)
        capsys.readouterr()
        with caplog.at_level(logging.DEBUG):
            reply = on_call(env, o, env.text(ls_plain))
        sent = o.seen[3][1]
    said = {m["id"]: m for m in json.loads(reply)["similar_existing_lessons"]}
    assert mark in said[other["lesson_id"]]["claim"] and mark in said[other["lesson_id"]]["scaffolding_nudge"], said
    streams = capsys.readouterr()
    assert mark not in repr(ledger_rows(env.home, LESSON))
    assert mark not in caplog.text and mark not in streams.err and mark not in streams.out
    assert mark not in json.dumps(sent)


def test_l9_the_reply_is_the_same_fresh_and_on_replay(env, monkeypatch):
    """A resend is answered from the ledger row, which holds no text of the call."""
    env.embedder(monkeypatch)
    with env.on() as o:
        fresh = normalised(on_call(env, o, env.text(ls_marked)), env.home)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        replay = normalised(env.call(LESSON, env.text(ls_marked)), env.home)
        assert served(o).count(LESSON) == 2, served(o)
    assert replay == fresh and "SENTINEL" not in repr(ledger_rows(env.home, LESSON))


# --- L11: the embed rule ----------------------------------------------------------------------------------------

L11_FIELDS = ("claim", "incident_ids", "scaffolding_nudge", "logical_chain", "reasoning_type", "context_ids",
              "situation_pattern", "bypass_prose_check", "prevention_type", "tripwire_priority", "recall_summary",
              "recall_keywords", "generalized_by")
L11_VALUES = [("null", None), ("empty", ""), ("blank", "  "), ("five", 5), ("zero", 0), ("true", True),
              ("false", False), ("list", ["x"]), ("dict", {"a": 1}), ("empty_list", []), ("empty_dict", {})]


def _outcome(env, fake, text) -> dict:
    try:
        reply, raised = normalised(env.call(LESSON, text), env.home), None
    except Exception as exc:  # noqa: BLE001 -- the direct path raises for some values
        reply, raised = None, type(exc).__name__
    return {"reply": reply, "raised": raised, "embeds": texts(fake),
            "nodes": [stored is None for _id, _claim, stored in ls_nodes(env)]}


@pytest.mark.parametrize("value", [v for _, v in L11_VALUES], ids=[n for n, _ in L11_VALUES])
@pytest.mark.parametrize("field", L11_FIELDS)
def test_l11_every_field_with_every_odd_value_creates_as_the_direct_path_does(env, monkeypatch, field, value):
    """Wrong builds: an embed condition stricter than the body (a node with no vector and no word about it); one that
    raises where the body answers; a node created where the direct path raises. The calls to the embedder are those
    of the direct path, each text once (C5)."""
    text = json.dumps({**ls_full(env.ids), field: value})
    env.arm()
    env.set_flag(ABSENT)
    with monkeypatch.context() as m:
        off = _outcome(env, env.embedder(m), text)
    with env.on() as o:
        store = store_rows(env.home)
        fake = env.embedder(monkeypatch)
        o.seen.clear()
        on = _outcome(env, fake, text)
        assert LESSON in served(o), served(o)
        assert on["raised"] is None, on
        if off["nodes"]:
            assert on["reply"] == off["reply"] and on["nodes"] == off["nodes"] == [False], (off, on)
            assert on["embeds"] == once_each(off["embeds"]), (off, on)
            return
        assert on["nodes"] == [] and store_rows(env.home) == store and ledger_rows(env.home, LESSON) == [], (off, on)
        if off["raised"]:
            assert no_similar_keys(on["reply"])["status"] == "rejected" and on["embeds"] == [], on
        else:
            assert on["reply"] == off["reply"], (off, on)


# --- L4, L5 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", [False, True], ids=["off", "on"])
def test_l4_an_incident_of_two_lessons_names_the_later_one(env, monkeypatch, flag):
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    with env.owner() as o:
        env.set_flag(flag)
        o.seen.clear()
        first = json.loads(env.call(LESSON, env.text(ls_plain)))
        second = json.loads(env.call(LESSON, json.dumps({**ls_plain(env.ids), "claim": f"{PLANT}-second one"})))
        assert served(o) == (ASKED * 2 if flag else []), served(o)
    assert incident_index(env.home)[env.ids["o0"]]["lesson_id"] == second[LS_ID] != first[LS_ID]
    env.core._rebuild_incidents_cache()
    assert incident_index(env.home)[env.ids["o0"]]["lesson_id"] == second[LS_ID]


def test_l5_with_the_flag_off_a_failed_index_update_keeps_the_lesson_as_today(env, monkeypatch):
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)

    def fails(*a, **k):
        raise env.core.IncidentIndexLockTimeout("held")

    monkeypatch.setattr(env.core, "_incident_index_lock", fails)
    reply = json.loads(env.call(LESSON, env.text(ls_plain)))
    assert reply["status"] == "created" and "post_commit" not in reply, reply


def test_l5_with_the_flag_on_a_held_index_lock_keeps_the_lesson(env, monkeypatch):
    env.embedder(monkeypatch)

    def fails(*a, **k):
        raise env.core.IncidentIndexLockTimeout("held")

    with env.on() as o:
        monkeypatch.setattr(env.core, "_incident_index_lock", fails)
        reply = json.loads(on_call(env, o, env.text(ls_plain)))
    assert reply["status"] == "created" and len(ls_nodes(env)) == 1, reply


# --- L13: used afterwards ---------------------------------------------------------------------------------------


def _hook():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "src/engram/hooks/claude/engram-lesson-tripwire-hook.py"
    spec = importlib.util.spec_from_file_location("lesson_tripwire_hook_cell", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_l13_a_lesson_filed_on_fires_and_is_used_as_one_filed_off(env, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))  # loading the hook adds to it
    results = []
    for flag in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(monkeypatch)
        with env.owner() as o:
            env.set_flag(flag)
            o.seen.clear()
            made = json.loads(env.call(LESSON, env.text(ls_full)))
            assert served(o) == (ASKED if flag else []), served(o)
        env.set_flag(ABSENT)
        hook = _hook()
        hits = hook.check_command("git push --force", hook.load_tripwires(env.home / "knowledge.db"))
        assert [h["node_id"] for h in hits] == [made[LS_ID]], hits
        more = env.call("engram_lesson_register_incident",
                        json.dumps({"lesson_id": made[LS_ID], "incident_id": env.ids["o7"]}))
        updated = env.call("engram_update_lesson", json.dumps(
            {"node_id": made[LS_ID], "updates": {"scaffolding_nudge": "new nudge"}}))
        assert json.loads(more)["status"] == "created" and json.loads(updated)["status"] == "updated", (more, updated)
        index = incident_index(env.home)
        results.append((index[env.ids["o7"]], index[env.ids["o0"]], hits))
    assert results[0] == results[1]


# --- the server never opens the store; lost acks; one body ------------------------------------------------------


def test_the_server_opens_the_store_zero_times(env, monkeypatch):
    """Wrong build: a read, a rebuild or the durability read-back left in the server."""
    text = env.text(ls_full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(LESSON, text)  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(LESSON, text)
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o:
        env.embedder(monkeypatch)
        spy.records.clear()
        on_call(env, o, text)
    assert spy.records == [], spy.records


def test_a_lost_ack_is_resent_unchanged_and_creates_one_node(env, monkeypatch):
    payload_json = env.text(ls_full)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake = off_arm(env, m, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        reply = env.call(LESSON, payload_json)
        ops = [p for method, p in o.seen if method == LESSON]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(texts(fake)) == 2
    assert len(ledger_rows(home, LESSON)) == 1


# -- the vector made for the search, when the write takes it over (three cells by Aleph, from the read of PR 5622)


def test_a_failed_read_of_the_epoch_still_creates_the_lesson_with_its_vector(env, monkeypatch):
    """Wrong build: the epoch's exception leaves the tool, and the lesson is not written."""
    env.embedder(monkeypatch)
    with env.on() as o:
        env.epoch()
        publish = sys.modules["engram_embedding_publish"]
        real, calls = publish.current_epoch, []

        def first_fails():
            calls.append(1)
            if len(calls) == 1:
                raise OSError("config")
            return real()

        monkeypatch.setattr(publish, "current_epoch", first_fails)
        reply = json.loads(on_call(env, o, env.text(ls_plain)))
        [(_id, _claim, stored)] = ls_nodes(env)
    assert reply["status"] == "created" and "embedding_failure" not in reply and stored is not None, reply


def test_a_probe_vector_the_store_cannot_hold_is_not_sent_with_the_write(env, monkeypatch):
    """The embedder gives one bad vector, then good ones. Wrong build: the bad one goes with the write."""
    made = []

    def vector(text):
        made.append(text)
        return NO_DISTANCE_VECTORS["zero"] if len(made) == 1 else fake_vector(text)

    env.embedder(monkeypatch, vector=vector)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(ls_plain)))
        rows = ls_nodes(env)
    assert reply["status"] == "created" and rows[0][2] is not None, reply


def test_a_model_changed_while_the_probe_is_made_is_refused_and_nothing_is_stored(env, monkeypatch):
    """Wrong build: the epoch is read after the vector, so the old model's vector is stored under the new name."""
    def vector(text):
        path = env.home / "config.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["embedding"] = {"model": "another/model"}
        path.write_text(json.dumps(config), encoding="utf-8")
        return fake_vector(text)

    env.embedder(monkeypatch, vector=vector)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(ls_plain)))
        rows = ls_nodes(env)
    assert reply["status"] == "rejected" and rows == [], (reply, [r[0] for r in rows])
