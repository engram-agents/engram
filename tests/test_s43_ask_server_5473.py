"""S-4.3 cells for `engram_ask`, part 2 (#5473): what the agent sees from the server, flag ON against flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag.
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FakeOwner, OpenSpy, all_keys, asked_owner, cache_bytes, execute, ledger_rows,
                          normalised, served, store_rows, tool_writes)
from _s43_harness import (BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, CITE_SENTENCE, DIMENSION, FLAG_KEY,
                          PARAM_BLOCK, PAYLOADS, PLANT, REACHED_EVENT, REASON_DIMENSION, REASON_EPOCH,
                          REASON_NON_FINITE, REASON_TEXT, REFUSALS, SEARCH_TOOL, TEXT_BUILDER, TOOL,
                          BOUNDARY_VECTOR, NO_DISTANCE_VECTORS, REASON_NORM,
                          block_vector_store, edges_from, env, fake_vector, flag_row, full, leftover_flag, other,
                          plain, questions, refused_missing, sha, skip_settle_once, utility,
                          vec_rows)

__all__ = ["env"]

pytestmark = requires_linux_owner

REFUSAL_IDS = [r[0] for r in REFUSALS]


def on_call(env, owner, text) -> str:
    owner.seen.clear()
    reply = env.call(TOOL, text)
    asked_owner(owner, TOOL)
    return reply


def off_arm(env, mp, payload_json, prepare=None, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy: (reply, store, home, embedder)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if prepare:
        prepare(home)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    reply = env.call(TOOL, payload_json)
    return reply, store_rows(home), home, fake


# --- controls: flag OFF ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", PAYLOADS, ids=[p[0] for p in PAYLOADS])
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(TOOL, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, TOOL) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, monkeypatch, kind):
    """CONTROL for cell 3a's instrument."""
    seen = []
    for _ in range(2):
        with monkeypatch.context() as m:
            reply, store, home, _fake = off_arm(env, m, env.text(full), with_embedder=kind != "no_embedder",
                                                fail=-1 if kind == "embedder_down" else 0)
        seen.append((normalised(reply, home), store))
    assert seen[0] == seen[1]


# --- 3a: old path and new path end equal (C2, C3) ------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", PAYLOADS, ids=[p[0] for p in PAYLOADS])
def test_3a_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Cell 3a, C2 and C3. Equal replies, stores (the embedding and the restore flag included), vector mirror and
    cache files. Named difference: the ledger table. Mutants: an echo filled from the raw payload where the body
    strips it; the flag dropped on the owner path; another vector on one path."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake = off_arm(env, m, text, with_embedder=kind != "no_embedder", fail=fail)
        off_vec = vec_rows(env, json.loads(off)["question_id"])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)["question_id"]) == off_vec
    assert {k: v and normalised(v.decode(), home) for k, v in cache_bytes(home).items()} == \
           {k: v and normalised(v.decode(), off_home) for k, v in off_cache.items()}
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
        assert len(fake.revives) == len(off_fake.revives)
    if kind == "embedder_down":
        assert "embedder down" in json.loads(on)["embedding_failure"]["message"]
        assert flag_row(home)[0][0] == 1 and flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


@pytest.mark.parametrize("name,payload", REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload):
    text = env.text(payload)
    with monkeypatch.context() as m:
        off, _store, off_home, _fake = off_arm(env, m, text)
    with env.on() as o, env.pinned_request_id("cell-refused"):
        home = env.home
        env.embedder(monkeypatch)
        store, caches = store_rows(home), cache_bytes(home)
        o.seen.clear()
        on = env.call(TOOL, text)
        assert normalised(on, home) == normalised(off, off_home)
        assert store_rows(home) == store and cache_bytes(home) == caches
        assert ledger_rows(home, TOOL) == []
        retry = json.loads(on_call(env, o, env.text(full)))
    assert retry["status"] == "created", retry
    assert len(ledger_rows(home, TOOL)) == 1


def test_pin6_a_body_refusal_is_answered_by_the_owner(env, monkeypatch):
    """A refusal that needs the store is the owner's: the server asked it. Mutant: the server reading the store
    to validate `bears_on`."""
    env.embedder(monkeypatch)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(refused_missing)))
    assert "not found" in reply["error"], reply


@pytest.mark.parametrize("key", ["node_id", "id", "session_id", "home", "db_path", FLAG_KEY])
def test_pin9_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch, key):
    """Byte-equal ON and OFF, nothing sent to the owner, no row."""
    env.embedder(monkeypatch)
    text = json.dumps({**plain(env.ids), key: env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(TOOL, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(TOOL, text) == off
        assert TOOL not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, TOOL) == []
        on_call(env, o, env.text(plain))  # the flag is honoured at all


def test_11_both_arms_run_the_same_body(env, monkeypatch):
    """`engram_derive._ask_impl` runs on both paths: here with the flag OFF, in the owner with it ON. Mutant: a
    second copy of the statements written for the owner."""
    derive = sys.modules["engram_derive"]
    real, threads = derive._ask_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(derive, "_ask_impl", spy)
    monkeypatch.setattr(env.srv, "_ask_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(TOOL, env.text(full))
    with env.on() as o:
        on_call(env, o, env.text(full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- what the server sends (C7, C9, pin-now 1, 4, 6) ----------------------------------------------------------------


def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch):
    """Params are exactly {payload_json, request_id, embedding}. The hash is of the question as the row holds it
    (not stripped), the vector is of that text, the epoch is the store's. No session field, no node id. Mutants:
    an id derived from the payload; a stripped text; a hard-coded model."""
    fake = env.embedder(monkeypatch)
    text = env.text(full)
    question = full(env.ids)["question"]
    with env.on() as o:
        path = env.home / "config.json"
        cfg = json.loads(path.read_text())
        cfg["embedding"] = {"model": "cell-configured-model"}
        path.write_text(json.dumps(cfg), encoding="utf-8")
        ids = []
        for _ in range(2):
            reply = json.loads(on_call(env, o, text))
            assert reply["status"] == "created", reply
            sent = o.seen[-1][1]
            assert set(sent) == {"payload_json", "request_id", PARAM_BLOCK}, sorted(sent)
            assert sent["payload_json"] == text
            block = sent[PARAM_BLOCK]
            assert set(block) == {BLOCK_VECTOR, BLOCK_SHA, BLOCK_EPOCH}, sorted(block)
            assert block[BLOCK_SHA] == sha(question) and block[BLOCK_VECTOR] == fake_vector(question)
            assert block[BLOCK_EPOCH] == env.epoch() and block[BLOCK_EPOCH]["model"] == "cell-configured-model"
            ids.append(sent["request_id"])
    assert ids[0] != ids[1] and all(0 < len(i.encode()) <= 128 for i in ids), ids
    assert [t for t, _ in fake.embeds] == [question, question]


def test_the_server_says_skipped_when_it_has_no_embedder(env):
    with env.on() as o:
        on_call(env, o, env.text(full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


def test_pin1_one_text_builder_serves_both_sides(env, monkeypatch):
    """The pure text rule is changed once; server and owner both follow, so the call still binds. Mutant: the
    server holding its own copy of the rule (the owner then refuses the vector)."""
    real = getattr(env.core, TEXT_BUILDER, None)
    assert real is not None, f"engram_core.{TEXT_BUILDER} does not exist: the text rule is not factored out"
    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, TEXT_BUILDER, lambda *a, **k: real(*a, **k) + " and more")
    wanted = full(env.ids)["question"] + " and more"
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(full)))
        sent = o.seen[-1][1][PARAM_BLOCK]
    assert reply["status"] == "created", reply
    assert sent[BLOCK_SHA] == sha(wanted) and [t for t, _ in fake.embeds] == [wanted]
    assert json.loads(questions(env.home)[0][2]) == fake_vector(wanted)


def test_pin9_the_id_is_allocated_by_the_owner_not_by_the_server(env, monkeypatch):
    """Another writer creates a question between the server's preparation and the owner's op. Both get their own
    id. Mutant: an id allocated before the send."""
    env.embedder(monkeypatch)
    with env.on() as o:
        real, raced = env.ec.write, []

        def racing(method, params, **kw):
            if method == TOOL and not raced:
                env.set_flag(False)
                raced.append(json.loads(env.call(TOOL, env.text(plain)))["question_id"])
                env.set_flag(True)
            return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "write", racing)
        reply = json.loads(env.call(TOOL, env.text(full)))
        assert raced, f"flag ON: the owner was not asked to run {TOOL}; it served {served(o)}"
    assert reply["status"] == "created" and reply["question_id"] != raced[0], (reply, raced)
    assert len(questions(env.home)) == 2


@pytest.mark.parametrize("kind", ["good", "recovered", "still_failing"])
def test_pin6_every_embedder_call_is_in_the_server_and_outside_any_transaction(env, monkeypatch, kind):
    """The embed, the retry and the model reload run on the server's thread, before the owner is asked, with the
    store's write lock free. Mutants: the owner embedding; a reload inside a write transaction."""
    fake = env.embedder(monkeypatch, fail={"good": 0, "recovered": 1, "still_failing": -1}[kind])
    text, tid = env.text(full), threading.get_ident()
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
            asked_first.append(TOOL in served(o))

        fake.on_revive = probe
        real = fake.embed

        def embed(*a):
            asked_first.append(TOOL in served(o))
            return real(*a)

        fake.embed = embed
        reply = json.loads(on_call(env, o, text))
    assert reply["status"] == "created", reply
    assert {t for _, t in fake.embeds + fake.revives} == {tid}, "an embedder call off the server's thread"
    assert asked_first and not any(asked_first), asked_first
    assert len(fake.revives) == (0 if kind == "good" else 1) and len(free) == len(fake.revives) and all(free), free
    assert ("embedding_failure" in reply) == (kind == "still_failing"), reply
    assert (questions(env.home)[0][2] is None) == (kind == "still_failing")


def test_c3_the_cooldown_is_todays(env, monkeypatch):
    """Two calls with the embedder down: one reload, and the second reply says `cooldown`, on both paths."""
    results = []
    for flag in (False, True):
        env.arm()
        env.set_flag(flag)
        fake = env.embedder(monkeypatch, fail=-1)
        with env.owner() as o:
            replies = [json.loads(env.call(TOOL, env.text(full))) for _ in range(2)]
            assert (TOOL in served(o)) is flag, served(o)
        results.append((len(fake.revives), len(fake.embeds),
                        [r["embedding_failure"]["revive_result"] for r in replies], flag_row(env.home)[0][:2]))
    assert results[0] == results[1] and results[1][2] == ["still-failing", "cooldown"], results


# --- the restore flag and the vector's own store step (C10, C11) ----------------------------------------------------


@pytest.mark.parametrize("cause,all_embedded", [("write-embed-failed: left over", True),
                                                ("write-embed-failed: left over", False),
                                                ("regeneration-pending", True)],
                         ids=["cleared", "rewritten_for_other_debt", "another_cause_kept"])
def test_c10_a_good_vector_treats_a_leftover_flag_as_today(env, monkeypatch, cause, all_embedded):
    """Mutant: the flag left as it was on the owner path (the first two), or cleared whatever its cause."""
    text = env.text(full)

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
        assert flag_row(env.home)[0][0] == (0 if all_embedded else 1)


def test_c10_a_failed_vector_store_keeps_the_node_and_names_the_store_stage(env, monkeypatch):
    """The vector is good and the owner's own store step fails. The node, its edges, the audit row, the reward
    and the ledger row commit; only the vector is skipped; the flag names `store`; the reply is not "embedder
    down"; the exception's text is in neither the reply nor the row, the detail being a code. Mutants: the whole
    call rolled back; the failure reported as embedder down; the exception text stored or returned."""
    payload_json = env.text(full)
    with monkeypatch.context() as m:
        off, off_store, _off_home, _fake = off_arm(env, m, payload_json, prepare=block_vector_store)
    assert "store error" in json.loads(off)["embedding_failure"]["message"]
    with env.on() as o, env.pinned_request_id("cell-store"):
        home = env.home
        block_vector_store(home)
        fake = env.embedder(monkeypatch)
        q0 = utility(home, env.ids["o0"])
        fresh = json.loads(on_call(env, o, payload_json))
        replay = json.loads(on_call(env, o, payload_json))
    assert fresh["status"] == "created" and not fake.revives, fresh
    failure = fresh["embedding_failure"]
    assert failure["status"] == "failed" and "store" in failure["message"], failure
    assert "embedder down" not in failure["message"] and "/mcp" not in failure["message"], failure
    assert PLANT not in json.dumps(failure), failure
    assert failure["detail"] and len(failure["detail"].split()) == 1, failure
    assert replay == fresh
    [(node_id, _claim, stored)] = questions(home)
    assert stored is None and len(edges_from(home, node_id)) == 4 and utility(home, env.ids["o0"]) > q0
    assert flag_row(home)[0][2].startswith("write-embed-failed: store"), flag_row(home)
    [row] = ledger_rows(home, TOOL)
    assert PLANT not in repr(row), row
    differing = {name for name in off_store if off_store[name] != store_rows(home)[name]}
    assert differing <= {"embedding_restore_state"}, differing


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
@pytest.mark.parametrize("name,payload", REFUSALS, ids=REFUSAL_IDS)
def test_c11_a_refused_call_changes_no_flag(env, monkeypatch, name, payload, fail):
    """C11. Mutants: the server setting the flag itself; the owner writing it before the body runs."""
    with env.on() as o:
        home = env.home
        leftover_flag(home)
        env.embedder(monkeypatch, fail=fail)
        before = store_rows(home)
        o.seen.clear()
        reply = json.loads(env.call(TOOL, env.text(payload)))
        assert "error" in reply, reply
        assert store_rows(home) == before and ledger_rows(home, TOOL) == []
        on_call(env, o, env.text(plain))  # the flag is honoured at all


BAD_VECTORS = {
    "short": (lambda t: fake_vector(t)[:-1], REASON_DIMENSION),
    "long": (lambda t: fake_vector(t) + [0.5], REASON_DIMENSION),
    "nan": (lambda t: [math.nan] * DIMENSION, REASON_NON_FINITE),
    "inf": (lambda t: [math.inf] + fake_vector(t)[1:], REASON_NON_FINITE),
    **{kind: (lambda t, v=v: v, REASON_NORM) for kind, v in NO_DISTANCE_VECTORS.items()},
}


@pytest.mark.parametrize("kind", sorted(BAD_VECTORS))
def test_c2_the_server_refuses_a_bad_vector_before_the_call(env, monkeypatch, kind):
    """Pin-now 1: checked on the server before the op is sent (and again in the owner). Mutant: sent as it is."""
    vector, reason = BAD_VECTORS[kind]
    env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch, vector=vector)
    store = store_rows(env.home)
    with env.owner() as o:
        reply = json.loads(env.call(TOOL, env.text(full)))
        assert TOOL not in served(o), served(o)
    assert reply.get("status") == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy"), reply
    assert store_rows(env.home) == store and ledger_rows(env.home, TOOL) == []


def test_b1_the_server_sends_a_vector_at_the_norm_boundary(env, monkeypatch):
    """CONTROL: the server's check does not refuse a usable vector."""
    env.embedder(monkeypatch, vector=lambda t: BOUNDARY_VECTOR)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(full)))
    assert reply["status"] == "created" and "embedding_failure" not in reply, reply


@pytest.mark.parametrize("field,value,reason", [(BLOCK_SHA, sha("another text"), REASON_TEXT),
                                                (BLOCK_EPOCH, "other_model", REASON_EPOCH)],
                         ids=["text", "model"])
def test_c7_c8_the_agent_is_told_the_refusal_by_name_and_what_to_do(env, monkeypatch, field, value, reason):
    """The block is altered on its way, so the owner refuses; the server passes the name and a next step on."""
    env.embedder(monkeypatch)
    with env.on() as o:
        real = env.ec.write

        def altered(method, params, **kw):
            block = dict(params.get(PARAM_BLOCK) or {})
            block[field] = {**block[field], "model": "cell-model"} if value == "other_model" else value
            return real(method, {**params, PARAM_BLOCK: block}, **kw)

        store = store_rows(env.home)
        monkeypatch.setattr(env.ec, "write", altered)
        reply = json.loads(on_call(env, o, env.text(full)))
    assert reply["status"] == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy") and "question_id" not in reply, reply
    assert store_rows(env.home) == store


# --- replay, lost acks, telemetry (C1, C6, C9, pin 8, pin-now 2 and 3) ----------------------------------------------


def test_c1_a_lost_ack_is_resent_unchanged_and_creates_one_question(env, monkeypatch):
    """The first answer is lost after the owner committed. The server resends the SAME params (id and block) and
    embeds once. The agent gets the success reply with the one node's id. Mutant: a fresh id, or a fresh embed,
    on the resend."""
    payload_json = env.text(full)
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
        reply = env.call(TOOL, payload_json)
        ops = [p for method, p in o.seen if method == TOOL]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, TOOL)) == 1


EMIT_NAMES = ("emit_if_initialized", "write_telemetry_record")


def _events(env, mp) -> list:
    """Every telemetry and tool event, the wrapper-level `reached` one left out by name. Every loaded module that
    carries an emit function is patched, whatever its name."""
    got: list = []

    def note(event_type):
        if event_type != REACHED_EVENT:
            got.append(event_type)

    def emit_stub(event_type, *a, **k):
        note(event_type)

    def record_stub(manifest_id, event_type, *a, **k):
        note(event_type)

    stubs = {"emit_if_initialized": emit_stub, "write_telemetry_record": record_stub}
    for module in list(sys.modules.values()):
        for name, stub in stubs.items():
            if callable(getattr(module, "__dict__", {}).get(name)):
                mp.setattr(module, name, stub)
    emitter = sys.modules["engram_log_emitter"].Emitter
    mp.setattr(emitter, "emit", lambda self, event_type, *a, **k: note(event_type))
    _prove_capture(env, got, stubs)
    return got


def _prove_capture(env, got: list, stubs: dict) -> None:
    """The control of the capture: a sentinel through each patched surface is seen, and no loaded module still
    holds an unpatched emit function. Leaves `got` empty."""
    log = sys.modules["engram_log_emitter"]
    env.srv.write_telemetry_record(manifest_id="control", event_type="control.record", fields={})
    env.srv.emit_if_initialized("control.emit", 20, {})
    log.emit_if_initialized("control.module", 20, {})
    log.Emitter.emit(None, "control.emitter", 20, {})
    assert got == ["control.record", "control.emit", "control.module", "control.emitter"], got
    missed = [(getattr(m, "__name__", "?"), n) for m in list(sys.modules.values()) for n, stub in stubs.items()
              if callable(getattr(m, "__dict__", {}).get(n)) and m.__dict__[n] is not stub]
    assert not missed, missed
    got.clear()


def test_control_the_event_capture_sees_a_sentinel(env, monkeypatch):
    """CONTROL for the event count below, whose lists are empty by construction for `ask`."""
    env.arm()
    assert _events(env, monkeypatch) == []


def test_c6_and_pin8_a_replay_is_unmarked_and_emits_nothing_more(env, monkeypatch):
    """A replayed call answers the same bytes, carries no duplicate / replayed / verdict / fresh key at any depth,
    changes nothing, and emits the events the fresh call emits under the flag-OFF count (`reached` excluded).
    Mutants: a partial strip; a freshness marker inside the reply; an event added for the owner path."""
    text = env.text(full)
    env.embedder(monkeypatch)
    events = _events(env, monkeypatch)
    env.arm()
    env.set_flag(ABSENT)
    env.call(TOOL, text)
    off_events = list(events)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        events.clear()
        fresh = on_call(env, o, text)
        fresh_events = list(events)
        store, rows, caches = store_rows(home), ledger_rows(home, TOOL), cache_bytes(home)
        events.clear()
        replay = on_call(env, o, text)
    assert replay == fresh
    for reply in (fresh, replay):
        assert not all_keys(json.loads(reply)) & {"duplicate", "replayed", "verdict", "fresh"}, reply
    assert fresh_events == off_events and events == [], (off_events, fresh_events, events)
    assert store_rows(home) == store and ledger_rows(home, TOOL) == rows and cache_bytes(home) == caches


def test_d_the_same_id_with_another_question_echoes_nothing(env, monkeypatch):
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-reuse"):
        on_call(env, o, env.text(full))
        store = store_rows(env.home)
        reply = json.loads(on_call(env, o, env.text(other)))
    assert reply["status"] == "rejected" and reply["reason"] == "request_id_reused", reply
    assert PLANT not in json.dumps(reply), reply
    assert store_rows(env.home) == store


# --- committed but unverified (failure shape a; pin 3) ----------------------------------------------------------

VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
def test_a_an_unverified_create_is_reported_field_by_field(env, monkeypatch, verdict):
    """Status, the created id, the attempted question, `durability`, and an `error` holding the remedy of the
    `appends` class and the read tool, with no request-id wording. A replay answers the same and creates
    nothing. Mutant: a success reply for an unverified write; the owner's remedy passed through."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
    text = env.text(plain)
    with env.on() as o, env.pinned_request_id("cell-unverified"):
        fresh = json.loads(on_call(env, o, text))
        replay = json.loads(on_call(env, o, text))
    assert fresh["status"] == VERDICTS[verdict], fresh
    [(node_id, claim, _emb)] = questions(env.home)
    assert fresh["question_id"] == node_id and fresh.get("durability"), fresh
    assert claim in json.dumps(fresh), fresh
    error = fresh["error"].lower()
    for phrase in ("do not retry", "second", tool_writes().READ_TOOLS[TOOL]):
        assert phrase in error, (phrase, error)
    assert CITE_SENTENCE in fresh["error"], fresh["error"]
    said = json.dumps(fresh).lower()
    assert "request_id" not in said and "request id" not in said and "request-id" not in said, fresh
    assert not all_keys(fresh) & {"duplicate", "replayed", "verdict"}
    assert replay == fresh and len(ledger_rows(env.home, TOOL)) == 1


# --- a create whose id the agent never got (design read, cell A) ----------------------------------------------------


def _answers(env, mp, *replacements):
    """Every op still reaches the owner and runs. The n-th answer the server gets is `replacements[n]` (a function of
    the request id) instead of the owner's own; a None, and every later answer, is the owner's own."""
    real, count = env.ec.write, []

    def patched(method, params, **kw):
        answer = real(method, params, **kw)
        n = len(count)
        count.append(method)
        if n < len(replacements) and replacements[n] is not None:
            return replacements[n](kw.get("request_id"))
        return answer

    mp.setattr(env.ec, "write", patched)


def _lost(env, owner):
    return lambda rid: env.ec.Unavailable(str(owner.socket_path), 1.0, ["a"], ["h"], request_id=rid, reason="timeout")


def test_a_a_resend_that_finds_a_pending_row_still_gives_the_created_id(env, monkeypatch):
    """(i) The row's verdict never got written and the first answer is lost. The resend's reply names the one node.
    Mutant: today's text, built from the params alone, which says to inspect an id it does not give."""
    env.embedder(monkeypatch)
    skip_settle_once(env, monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(TOOL, env.text(plain)))
        ops = [p for method, p in o.seen if method == TOOL]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
    [(node_id, _claim, _emb)] = questions(env.home)
    assert [r["verdict"] for r in ledger_rows(env.home, TOOL)] == ["pending"]
    assert reply["status"] == "durability_indeterminate" and reply.get("question_id") == node_id, reply
    assert "message" not in reply and reply["durability"]["commit"] == "committed_unverified", reply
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
    """(ii) The server committed nothing it can name: no id to give, so the reply names the search tool. Mutant:
    today's "read the current state back", or `engram_inspect` with no id."""
    env.embedder(monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, *UNKNOWN_OUTCOMES[kind](env, o))
        o.seen.clear()
        reply = json.loads(env.call(TOOL, env.text(plain)))
        assert TOOL in served(o), served(o)
    assert reply["status"] in ("unavailable", "rejected") and "question_id" not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said, said
    assert "nothing was written" not in said, said
    assert len(questions(env.home)) == 1


def test_a_a_replay_that_cannot_be_reproduced_names_the_search(env, monkeypatch):
    """(ii) The stored reply is over the cap and the first answer is lost: no id to give."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        reply = json.loads(env.call(TOOL, env.text(plain)))
    assert reply["status"] == "rejected" and reply["reason"] == "replayed_unreproducible", reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and "nothing was written" not in said, said
    assert len(questions(env.home)) == 1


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
    """The owner refuses with `commit: committed_unverified` and no reply, so the server builds the failure shape
    from the params alone: no id to inspect. Mutant: the search text added only to the unknown-outcome replies."""
    env.embedder(monkeypatch)
    with env.on() as o:
        reason = NO_ID_PATHS[path](env, monkeypatch, o)
        real, answers = env.ec.write, []

        def spy(method, params, **kw):
            answers.append(real(method, params, **kw))
            return answers[-1]

        monkeypatch.setattr(env.ec, "write", spy)
        o.seen.clear()
        reply = json.loads(env.call(TOOL, env.text(plain)))
        assert TOOL in served(o), served(o)
    last = answers[-1]  # the path under test is the one the owner took
    assert isinstance(last, env.ec.Rejected) and (last.reason, last.commit) == (reason, "committed_unverified"), last
    assert reply["status"] == "durability_indeterminate" and reply.get("question_id") is None, reply
    said = json.dumps(reply)
    assert "do not retry" in said.lower() and SEARCH_TOOL in said, said
    assert len(questions(env.home)) == 1


# --- a replay tells what happened then (design read, cell C) --------------------------------------------------------


def test_c_a_replay_after_the_vector_was_filled_in_answers_as_the_first(env, monkeypatch):
    """The vector's store step failed, the vector is filled in later, the call is replayed: the same reply. Mutant:
    the replay looks at the node's embedding to decide whether anything failed."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-filled"):
        block_vector_store(env.home)
        fresh = on_call(env, o, env.text(plain))
        assert "store" in json.loads(fresh)["embedding_failure"]["message"], fresh
        execute(env.home, "DROP TRIGGER cell_block_vector")
        execute(env.home, "UPDATE nodes SET embedding = ? WHERE type = 'question'",
                (json.dumps(fake_vector(plain(env.ids)["question"])),))
        replay = on_call(env, o, env.text(plain))
    assert replay == fresh


# --- the server never opens the store (pin 4) -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["fresh_and_replay", "embedder_down", "leftover_flag", "refused"])
def test_pin4_the_server_opens_the_store_zero_times(env, monkeypatch, kind):
    """Counted, with the flag ON: the text build, the vector, the failure and the flag included. Mutants: the
    server reading the row or the config from the store; running today's embed wrapper on its own connection."""
    text = env.text(refused_missing if kind == "refused" else full)
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    env.call(TOOL, env.text(refused_missing))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(TOOL, env.text(full))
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
    reply = json.loads(env.call(TOOL, env.text(full)))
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
        o._methods[TOOL] = lambda *a, **k: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.call(TOOL, env.text(full)))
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
    reply = json.loads(env.call(TOOL, env.text(full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    ops = [r for r in owner.requests if r["method"] == TOOL]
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
    reply = json.loads(env.call(TOOL, env.text(full)))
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
        on_call(env, o, env.text(full))
    assert calls, "the write transport did not ask the shared helper"
