"""S-4.3 cells for `engram_derive`, part 2 (#5473): what the agent sees from the server, flag ON against flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag. Each docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import math
import sys
import threading
import time
from datetime import timedelta

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FakeOwner, OpenSpy, all_keys, cache_bytes, execute, ledger_rows, normalised,
                          served, store_rows, tool_writes)
from _s43_harness import (ARCH, BLOCK_EPOCH, BLOCK_SHA, BLOCK_SKIPPED, BLOCK_VECTOR, BOUNDARY_VECTOR, CITE_SENTENCE,
                          DERIVE, DIMENSION, DV_BLOCKED, DV_ID, DV_PARAM_ONLY_REFUSALS, DV_PAYLOADS, DV_REFUSALS,
                          FLAG_KEY, NO_DISTANCE_VECTORS, PARAM_BLOCK, PENDING_COUNT_KEY, PENDING_COUNT_PARAM,
                          PENDING_COUNT_READ, PLANT, REACHED_EVENT, REASON_DIMENSION,
                          REASON_EPOCH, REASON_NON_FINITE, REASON_NORM, REASON_TEXT, SEARCH_TOOL, TEXT_BUILDER,
                          UNBLOCK_SESSION, block_reward, block_vector_store, derivations, dv_full, dv_other,
                          dv_plain, dv_refused, dv_text, dv_utility, env, fake_vector, flag_row, leftover_flag, mark,
                          open_contradiction, sha, skip_settle_once, vec_rows)
from test_s43_ask_server_5473 import _answers, _lost

__all__ = ["env"]

pytestmark = requires_linux_owner

PAYLOAD_IDS = [p[0] for p in DV_PAYLOADS]
REFUSAL_IDS = [r[0] for r in DV_REFUSALS]
BLOCKED_IDS = [r[0] for r in DV_BLOCKED]
#: what a create's reply calls the text to search with.
SEARCH_TEXT = "claim text"
TOOL_EVENT = "engram.tool.engram_call"
CREATED_SITE, BLOCKED_SITE = "server.engram_derive.created", "server.engram_derive.blocked"
WRAPPER_MANIFEST = "server.py:engram_derive"


@pytest.fixture(autouse=True)
def _session(monkeypatch):
    """One known session id, so that a refused derive starts its run under it and not under the host's."""
    for name in ("CLAUDE_SESSION_ID", "ANTHROPIC_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", UNBLOCK_SESSION)


def _unblock():
    return importlib.import_module("engram_unblock_run")


def _run(env):
    """(targets, started_by) of the session's run on the current home, or None. Needs a running owner."""
    view = _unblock().fetch(env.home, UNBLOCK_SESSION, touch=False)
    assert view["unavailable"] is None, view
    return None if view["run"] is None else (list(view["run"]["targets"]), view["run"]["started_by"])


def on_call(env, owner, text) -> str:
    """One flag-ON call whose create op reached the owner exactly once, after one ping. A blocked call may then ask
    the owner for the run."""
    owner.seen.clear()
    reply = env.call(DERIVE, text)
    got = served(owner)
    assert got[:2] == ["ping", DERIVE] and got.count(DERIVE) == 1, f"flag ON: the owner served {got}"
    return reply


def off_arm(env, mp, payload_json, prepare=None, with_embedder=True, **embedder):
    """One flag-OFF call on a fresh copy, with an owner for the unblock run: (reply, store, home, embedder, run)."""
    home = env.arm()
    env.set_flag(ABSENT)
    if prepare:
        prepare(home)
    fake = env.embedder(mp, **embedder) if with_embedder else None
    with env.owner():
        reply = env.call(DERIVE, payload_json)
        run = _run(env)
    return reply, store_rows(home), home, fake, run


def _recorded(env, mp, raising: bool = False) -> list:
    """Every tool event and telemetry record as (surface, event, body, thread, site or manifest id). `reached` is
    listed apart, in `.reached`. Leaves sentinel-proven, empty lists."""
    class Events(list):
        reached: list

    got = Events()
    got.reached = []

    def note(surface, event_type, body, key):
        entry = (surface, event_type, body, threading.get_ident(), key)
        (got.reached if event_type == REACHED_EVENT else got).append(entry)

    def emit_stub(event_type, level=None, data=None, *a, **k):
        if raising and event_type == TOOL_EVENT:
            raise RuntimeError("cell: the emitter failed")
        note("emit", event_type, data, k.get("site"))

    def record_stub(manifest_id, event_type, fields=None, *a, **k):
        note("record", event_type, fields, manifest_id)

    for module in list(sys.modules.values()):
        for name, stub in (("emit_if_initialized", emit_stub), ("write_telemetry_record", record_stub)):
            if callable(getattr(module, "__dict__", {}).get(name)):
                mp.setattr(module, name, stub)
    emitter = sys.modules["engram_log_emitter"].Emitter
    mp.setattr(emitter, "emit",
               lambda self, event_type, level=None, data=None, *a, **k: note("method", event_type, data, None))
    derive = sys.modules["engram_derive"]
    derive.emit_if_initialized("control.emit", 20, {})
    derive.write_telemetry_record(manifest_id="control", event_type="control.record", fields={})
    emitter.emit(None, "control.method", 20, {})
    env.srv.write_telemetry_record(manifest_id="control", event_type=REACHED_EVENT, fields={})
    assert [g[1] for g in got] == ["control.emit", "control.record", "control.method"], got
    assert len(got.reached) == 1, got.reached
    got.clear()
    got.reached.clear()
    return got


def _shape(events) -> list:
    return [(surface, event, body, key) for surface, event, body, _thread, key in events]


def _calls(events) -> list:
    return [g for g in events if g[1] == TOOL_EVENT]


def _pair(events, site) -> None:
    assert [(g[0], g[1], g[4]) for g in events] == [("emit", TOOL_EVENT, site), ("record", TOOL_EVENT, site)], events


# --- controls: flag OFF ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,payload", DV_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_flag_off_never_asks_the_owner(env, monkeypatch, name, payload):
    """CONTROL."""
    env.embedder(monkeypatch)
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(DERIVE, env.text(payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, DERIVE) == []
    assert replies[0] == replies[1] and json.loads(replies[0])["status"] == "created", replies[0]


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, monkeypatch, kind):
    """CONTROL."""
    seen = []
    for _ in range(2):
        with monkeypatch.context() as m:
            reply, store, home, _fake, _run_ = off_arm(env, m, env.text(dv_full), with_embedder=kind != "no_embedder",
                                                       fail=-1 if kind == "embedder_down" else 0)
        seen.append((normalised(reply, home), store))
    assert seen[0] == seen[1]


@pytest.mark.parametrize("verdict", ["indeterminate", "not_durable"])
def test_control_the_flag_off_unverified_reply_is_todays_and_emits_nothing(env, monkeypatch, verdict):
    """CONTROL: the direct path returns before the tool event."""
    env.arm()
    env.set_flag(ABSENT)
    word = {"indeterminate": env.core.DURABILITY_INDETERMINATE, "not_durable": env.core.DURABILITY_NOT_DURABLE}
    monkeypatch.setattr(env.core, "verify_write_durability", lambda *a, **k: (word[verdict], {"cell": verdict}))
    events = _recorded(env, monkeypatch)
    reply = json.loads(env.call(DERIVE, env.text(dv_full)))
    assert list(reply) == ["status", DV_ID, "durability", "error"], reply
    assert reply["durability"] == {"cell": verdict} and "alpha#" in reply["error"], reply
    assert events == [], events


def test_control_the_flag_off_created_event_is_one_emit_and_one_record(env, monkeypatch):
    """CONTROL for the telemetry cells: what one direct call emits, and one `reached`."""
    env.arm()
    env.set_flag(ABSENT)
    events = _recorded(env, monkeypatch)
    reply = json.loads(env.call(DERIVE, env.text(dv_full)))
    _pair(events, CREATED_SITE)
    assert events[0][2] == {"tool_name": DERIVE, "supporting_ids_count": 2,
                            "reasoning_type": "abductive_best_explanation",
                            "premise_validation_warnings": reply.get("structure_warnings") or [],
                            "result_status": "created", "result_node_id": reply[DV_ID]}, events
    assert [(g[0], g[4]) for g in events.reached] == [("record", WRAPPER_MANIFEST)], events.reached


@pytest.mark.parametrize("name,payload,status,prepare,targets", DV_BLOCKED, ids=BLOCKED_IDS)
def test_control_the_flag_off_blocked_event_is_one_emit_and_one_record(env, monkeypatch, name, payload, status,
                                                                       prepare, targets):
    """CONTROL."""
    events = _recorded(env, monkeypatch)
    off_arm(env, monkeypatch, env.text(payload), prepare=lambda home: prepare(home, env.ids), with_embedder=False)
    _pair(events, BLOCKED_SITE)
    cited = len(payload(env.ids)["supporting_ids"].split(","))
    assert events[0][2] == {"tool_name": DERIVE, "supporting_ids_count": cited,
                            "reasoning_type": "deductive_modus_ponens", "premise_validation_warnings": [],
                            "result_status": status, "result_node_id": None}, events


def test_control_no_flag_off_tool_event_when_the_reply_raises_after_the_read_back(env, monkeypatch):
    """CONTROL, and the rule the flag-ON build must not change: today the event follows the reply's construction, so a
    raise there (after the write read back) emits none. Wrong build: the emit moved into a `finally`."""
    env.arm()
    env.set_flag(ABSENT)
    events = _recorded(env, monkeypatch)

    def broken(*a, **k):
        raise RuntimeError("cell: the reply cannot be built")

    monkeypatch.setattr(env.core, "_recall_summary_overrun_note", broken)
    with pytest.raises(RuntimeError, match="cell: the reply cannot be built"):
        env.call(DERIVE, env.text(dv_full))
    assert len(derivations(env)) == 1 and events == [], events


# --- 3a: old path and new path end equal (C2, C3, the reward) -----------------------------------------------------


@pytest.mark.parametrize("kind", ["good", "embedder_down", "no_embedder"])
@pytest.mark.parametrize("name,payload", DV_PAYLOADS, ids=PAYLOAD_IDS)
def test_3a_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, monkeypatch, name, payload, kind):
    """Equal replies (key order, context nodes, warnings, preview), stores (embedding, restore flag, utility,
    restamp), vector mirror and cache files. Named difference: the ledger table. Wrong builds: the reward left off the
    owner path or done twice; a server that embeds the claim alone; `context_nodes` echoed."""
    text = env.text(payload)
    fail = -1 if kind == "embedder_down" else 0
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake, _r = off_arm(env, m, text, with_embedder=kind != "no_embedder",
                                                         fail=fail)
        off_vec = vec_rows(env, json.loads(off)[DV_ID])
        off_cache = cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        fake = env.embedder(monkeypatch, fail=fail) if kind != "no_embedder" else None
        on = on_call(env, o, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert vec_rows(env, json.loads(on)[DV_ID]) == off_vec
    assert cache_bytes(home) == off_cache
    [(_node_id, _claim, stored)] = derivations(env)
    assert (stored is None) == (kind != "good")
    if fake:
        assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]
        assert len(fake.revives) == len(off_fake.revives)
    if kind == "embedder_down":
        assert flag_row(home)[0][2].startswith("write-embed-failed"), flag_row(home)


def test_3a_built_on_contested_is_the_same_on_and_off(env, monkeypatch):
    """Wrong build: the field dropped, or the override not honoured, on the owner path."""
    text = env.text(lambda i: {**dv_plain(i), "use_contested": True})

    def prepare(home):
        open_contradiction(home, env.ids["o0"])

    with monkeypatch.context() as m:
        off, off_store, off_home, _f, _r = off_arm(env, m, text, prepare=prepare)
    assert json.loads(off)["built_on_contested"] == [env.ids["o0"]], off
    with env.on() as o:
        prepare(env.home)
        env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home) and store_rows(env.home) == off_store


@pytest.mark.parametrize("name,payload,phrase", DV_REFUSALS, ids=REFUSAL_IDS)
def test_pin6_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, monkeypatch, name, payload, phrase):
    """Wrong builds: the server answering a refusal itself in other words; a refusal recorded under the id; a tool
    event or an unblock run for a refused call."""
    text = env.text(payload)
    good = env.text(dv_plain)
    with monkeypatch.context() as m:
        off, _store, off_home, _fake, _r = off_arm(env, m, text)
    with env.on() as o, env.pinned_request_id("cell-refused"):
        home = env.home
        env.embedder(monkeypatch)
        events = _recorded(env, monkeypatch)
        store, caches = store_rows(home), cache_bytes(home)
        on = on_call(env, o, text)
        assert on == off and phrase in json.loads(on)["error"], (on, off)
        assert served(o) == ["ping", DERIVE], served(o)
        assert store_rows(home) == store and cache_bytes(home) == caches
        assert ledger_rows(home, DERIVE) == [] and events == [], events
        retry = json.loads(on_call(env, o, good))
    assert retry["status"] == "created", retry
    assert len(ledger_rows(home, DERIVE)) == 1


@pytest.mark.parametrize("key", ["node_id", "id", DV_ID, "confidence", "session_id", "session_key",
                                 "unblock_targets", "db_path", FLAG_KEY])
def test_pin9_an_unknown_field_is_refused_the_same_with_no_owner_op(env, monkeypatch, key):
    """Wrong build: the closed field set not checked before the owner is asked."""
    env.embedder(monkeypatch)
    text = json.dumps({**dv_plain(env.ids), key: env.ids["o0"]})
    env.arm()
    env.set_flag(ABSENT)
    off = env.call(DERIVE, text)
    assert "Unknown fields" in off
    with env.on() as o:
        store = store_rows(env.home)
        assert env.call(DERIVE, text) == off
        assert DERIVE not in served(o), served(o)
        assert store_rows(env.home) == store and ledger_rows(env.home, DERIVE) == []
        on_call(env, o, env.text(dv_plain))  # the flag is honoured at all


def test_11_both_arms_run_the_same_body(env, monkeypatch):
    """Wrong build: a second copy of the statements written for the owner."""
    derive = sys.modules["engram_derive"]
    real, threads = derive._derive_impl, []

    def spy(*a, **k):
        threads.append(threading.get_ident())
        return real(*a, **k)

    env.embedder(monkeypatch)
    monkeypatch.setattr(derive, "_derive_impl", spy)
    monkeypatch.setattr(env.srv, "_derive_impl", spy)
    env.arm()
    env.set_flag(ABSENT)
    env.call(DERIVE, env.text(dv_full))
    with env.on() as o:
        on_call(env, o, env.text(dv_full))
    assert len(threads) == 2 and threads[0] == threading.get_ident() != threads[1], threads


# --- the refused (blocked) derive through the server (C5, pin-now 4) ----------------------------------------------


@pytest.mark.parametrize("name,payload,status,prepare,targets", DV_BLOCKED, ids=BLOCKED_IDS)
def test_c5_a_blocked_derive_is_the_same_on_and_off_and_starts_the_same_run(env, monkeypatch, name, payload, status,
                                                                            prepare, targets):
    """The reply to the byte, the guidance lines and `unblock_run` included; the same run (or none); no node, no
    ledger row. Wrong builds: the target list left in the reply; the server not running the unblock step; a run
    started for a refusal that starts none."""
    text = env.text(payload)

    def setup(home):
        prepare(home, env.ids)

    with monkeypatch.context() as m:
        off, _store, off_home, _fake, off_run = off_arm(env, m, text, prepare=setup)
    assert json.loads(off)["status"] == status, off
    wanted = sorted(env.ids[k] for k in targets)
    assert off_run == ((wanted, "derive_refusal") if wanted else None), off_run
    with env.on() as o:
        setup(env.home)
        env.embedder(monkeypatch)
        before = store_rows(env.home)
        on = on_call(env, o, text)
        run = _run(env)
    assert normalised(on, env.home) == normalised(off, off_home), (on, off)
    assert run == off_run
    assert store_rows(env.home) == before and ledger_rows(env.home, DERIVE) == []


@pytest.mark.timing
def test_c5_a_blocked_derive_answers_well_inside_the_lock_budget_and_the_run_starts(env, monkeypatch):
    """The owner's write lock budget is made 6 s. A build that runs today's unblock step inside the body waits for the
    lock it holds: it answers slowly and starts no run. Wrong build: today's function called inside the body."""
    env.embedder(monkeypatch)
    with env.on() as o:
        on_call(env, o, env.text(dv_plain))  # first-use work, outside the measurement
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        monkeypatch.setattr(env.eo, "OWNER_WRITE_LOCK_WAIT", 6.0)
        started = time.monotonic()
        reply = json.loads(on_call(env, o, env.text(dv_plain)))
        elapsed = time.monotonic() - started
        run = _run(env)
    assert run == ([env.ids["o0"]], "derive_refusal"), (run, reply)
    assert reply["status"] == "blocked_tainted" and "unblock run started for" in reply["guidance"], reply
    assert elapsed < 3.0, elapsed


def test_pin7_the_server_starts_the_run_under_its_own_session_and_sends_none_with_the_create(env, monkeypatch):
    """`session_key` answers by thread. The run is the server thread's, the owner asks for no key, and no create
    parameter carries one. Wrong builds: a session field on the create op; the owner reading its own environment."""
    unblock = _unblock()
    tid, asked = threading.get_ident(), []

    def key():
        asked.append(threading.get_ident())
        return UNBLOCK_SESSION if threading.get_ident() == tid else "cell-owner-session"

    env.embedder(monkeypatch)
    with env.on() as o:
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        monkeypatch.setattr(unblock, "session_key", key)
        on_call(env, o, env.text(dv_plain))
        sent = [p for method, p in o.seen if method == DERIVE]
        starts = [p for method, p in o.seen if method == "cascade_unblock_start"]
        run = _run(env)
    assert asked and set(asked) == {tid}, asked
    assert [set(p) for p in sent] == [{"payload_json", "request_id", PARAM_BLOCK}], sent
    assert UNBLOCK_SESSION not in json.dumps(sent) and "session" not in json.dumps(sent).lower(), sent
    assert [p["session_key"] for p in starts] == [UNBLOCK_SESSION], starts
    assert run == ([env.ids["o0"]], "derive_refusal"), run


def _other_run_setup(env, cited: str):
    """Markers on the cited premises and on an active run's targets; the run's count (3) differs from its number of
    targets (2: the template derivation and `o5`, with `o3` an ancestor of the first) and from all pending nodes."""
    i = env.ids
    for node in (i["o0"], i["o1"], i["derivation"], i["o3"], i["o5"]):
        mark(env.home, node, i["o7"], "retract")
    active = sorted([i["derivation"], i["o5"]])
    payload = {**dv_plain(i), "supporting_ids": {"other": f"{i['o0']},{i['o1']}", "subset": i["o5"]}[cited]}
    return active, json.dumps(payload)


def _with_active_run(env, monkeypatch, cited, flag, before_call=None):
    """(reply, run after the call) on a fresh arm with an active run."""
    env.arm()
    env.set_flag(flag)
    active, text = _other_run_setup(env, cited)
    env.embedder(monkeypatch)
    with env.owner() as o:
        assert _unblock().start(env.home, UNBLOCK_SESSION, active, "explicit")["ok"]
        with monkeypatch.context() as m:
            if before_call:
                before_call(m)
            reply = env.call(DERIVE, text)
        if flag is True:
            assert DERIVE in served(o), served(o)
        run = _run(env)
    assert run == (active, "explicit"), run
    return reply, run


@pytest.mark.parametrize("cited", ["other", "subset"])
def test_c5_with_a_run_already_active_the_pending_count_equals_flag_off(env, monkeypatch, cited):
    """Wrong builds: the number of targets, or of all pending nodes, given as the count; the active run replaced."""
    off, _ = _with_active_run(env, monkeypatch, cited, ABSENT)
    off_home = env.home
    assert "(3 pending)" in json.loads(off)["guidance"], off
    on, _ = _with_active_run(env, monkeypatch, cited, True)
    assert normalised(on, env.home) == normalised(off, off_home), (on, off)


@pytest.mark.parametrize("failure", ["unavailable", "rejected"])
def test_c5_a_failed_count_read_says_unavailable_and_keeps_the_refusal(env, monkeypatch, failure):
    """Every owner read other than the ping and the run read fails. The line says the count is unavailable; the
    status, the premises and the three choices stay. Wrong builds: the server counting from its own store open; a
    failed read turning into an error, a zero, or a second run."""
    failed = []

    def fail_reads(m):
        real = env.ec.read

        def read(method, params, *a, **k):
            if method in ("ping", "cascade_unblock_get"):
                return real(method, params, *a, **k)
            failed.append(method)
            if failure == "rejected":
                return env.ec.Rejected("cell_refusal", "the cell says no", "none", request_id=None)
            return env.ec.Unavailable("cell-socket", 1.0, ["a"], ["h"], request_id=None, reason="timeout")

        m.setattr(env.ec, "read", read)

    off, _ = _with_active_run(env, monkeypatch, "other", ABSENT)
    on, _ = _with_active_run(env, monkeypatch, "other", True, before_call=fail_reads)
    off, on = json.loads(off), json.loads(on)
    assert failed, "the count was not asked of the owner"
    line = on["guidance"].split("\n")[0]
    assert "unavailable" in line and "pending)" not in line.replace("unavailable pending)", ""), line
    assert "0 pending" not in on["guidance"], on
    for call in ("engram_cascade_frontier()", "engram_cascade_start_unblock("):
        assert call in on["guidance"], on
    assert {k: v for k, v in on.items() if k != "guidance"} == {k: v for k, v in off.items() if k != "guidance"}
    assert on["guidance"].split("\n")[1:] == off["guidance"].split("\n")[1:]


def test_c5_the_pending_count_is_one_owner_read_of_the_runs_targets(env, monkeypatch):
    """On the blocked path with a run already active the server asks the owner for the create, the run and the count,
    and nothing else. The count's line is the owner's answer. Wrong builds: the count taken from another read; the
    cited premises sent in place of the run's targets; the answer asked for and not used."""
    env.arm()
    env.set_flag(True)
    active, text = _other_run_setup(env, "other")
    env.embedder(monkeypatch)
    real, answers = env.ec.read, []

    def spy(method, params, *a, **k):
        got = real(method, params, *a, **k)
        if method == PENDING_COUNT_READ:
            answers.append(got)
            return env.ec.Ok({PENDING_COUNT_KEY: 41}, got.request_id)
        return got

    with env.owner() as o:
        assert _unblock().start(env.home, UNBLOCK_SESSION, active, "explicit")["ok"]
        monkeypatch.setattr(env.ec, "read", spy)
        o.seen.clear()
        reply = json.loads(env.call(DERIVE, text))
        asked = list(o.seen)
    assert {m for m, _ in asked} == {"ping", DERIVE, "cascade_unblock_get", PENDING_COUNT_READ}, served(o)
    assert [p for m, p in asked if m == PENDING_COUNT_READ] == [{PENDING_COUNT_PARAM: active}], asked
    [answer] = answers
    assert isinstance(answer, env.ec.Ok) and answer.result == {PENDING_COUNT_KEY: 3}, answer
    assert "(41 pending)" in reply["guidance"], reply


def _no_session(m):
    m.setattr(_unblock(), "session_key", lambda: None)


def _fetch_unavailable(m):
    m.setattr(_unblock(), "fetch", lambda *a, **k: {"run": None, "expired": None, "unavailable": "cell-unreachable"})


def _fetch_raises(m):
    def fetch(*a, **k):
        raise RuntimeError("cell: fetch failed")

    m.setattr(_unblock(), "fetch", fetch)


def _start_failed(m):
    m.setattr(_unblock(), "start", lambda *a, **k: {"ok": False, "error": "cell-start-failed"})


def _start_written(m):
    m.setattr(_unblock(), "start", lambda *a, **k: {"ok": False, "written": True, "error": "cell-written-unverified"})


GUIDANCE_FAILURES = {"no_session": _no_session, "fetch_unavailable": _fetch_unavailable,
                     "fetch_raises": _fetch_raises, "start_failed": _start_failed, "start_written": _start_written}


@pytest.mark.parametrize("kind", sorted(GUIDANCE_FAILURES))
def test_c5_a_failing_guidance_step_is_the_same_on_and_off(env, monkeypatch, kind):
    """Wrong builds: the server's copy of the step missing a branch; an error there replacing the refusal."""
    patch = GUIDANCE_FAILURES[kind]
    text = env.text(dv_plain)
    replies = []
    for flag in (ABSENT, True):
        env.arm()
        env.set_flag(flag)
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        with env.owner() as o, monkeypatch.context() as m:
            events = _recorded(env, m)
            patch(m)
            replies.append((normalised(env.call(DERIVE, text), env.home), _shape(events)))
            assert (DERIVE in served(o)) == (flag is True), served(o)
    assert replies[0] == replies[1]
    assert json.loads(replies[0][0])["status"] == "blocked_tainted"


def test_c5_an_expired_run_is_reported_the_same_on_and_off(env, monkeypatch):
    """The refusal that replaces an expired run is the last reply that can show it. Wrong build: the server's step
    without the expiry notice."""
    replies = []
    for flag in (ABSENT, True):
        env.arm()
        env.set_flag(flag)
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        mark(env.home, env.ids["o5"], env.ids["o7"], "retract")
        env.embedder(monkeypatch)
        with env.owner() as o:
            now = o._unblock_now()
            o._unblock_now = lambda: now
            assert _unblock().start(env.home, UNBLOCK_SESSION, [env.ids["o5"]], "explicit")["ok"]
            o._unblock_now = lambda: now + timedelta(hours=25)
            replies.append(env.call(DERIVE, env.text(dv_plain)))
            assert (DERIVE in served(o)) == (flag is True), served(o)
    off, on = (json.loads(r) for r in replies)
    assert off["unblock_run_expired"]["targets"] == [env.ids["o5"]], off
    assert on["guidance"] == off["guidance"] and set(on) == set(off), (on, off)
    assert on["unblock_run_expired"]["targets"] == [env.ids["o5"]], on


def test_c5_a_lost_first_answer_of_a_blocked_derive_starts_one_run_and_emits_once(env, monkeypatch):
    """A refused call has no ledger row, so the resend runs the body again. The server runs the step once. Wrong
    builds: the step or the event run once per send."""
    env.embedder(monkeypatch)
    with env.on() as o:
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        events = _recorded(env, monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(DERIVE, env.text(dv_plain)))
        ops = [p for method, p in o.seen if method == DERIVE]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        assert served(o).count("cascade_unblock_start") == 1, served(o)
    assert reply["status"] == "blocked_tainted" and reply["unblock_run"]["targets"] == [env.ids["o0"]], reply
    _pair(events, BLOCKED_SITE)


def test_c5_a_blocked_derive_with_both_answers_lost_starts_no_run_and_emits_nothing(env, monkeypatch):
    """The server has no refusal to act on. Wrong build: a run or an event made from the params alone."""
    env.embedder(monkeypatch)
    with env.on() as o:
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        events = _recorded(env, monkeypatch)
        _answers(env, monkeypatch, _lost(env, o), _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(DERIVE, env.text(dv_plain)))
        assert DERIVE in served(o) and "cascade_unblock_start" not in served(o), served(o)
    assert reply["status"] == "unavailable" and events == [], (reply, events)


# --- what the server sends (C7, C9, pin-now 1, 4, 6) ----------------------------------------------------------------


@pytest.mark.parametrize("name,payload", DV_PAYLOADS, ids=PAYLOAD_IDS)
def test_the_server_sends_the_payload_a_fresh_id_and_the_bound_vector(env, monkeypatch, name, payload):
    """Params are exactly {payload_json, request_id, embedding}; the hash and the vector are of the claim with the
    normalised summary and keywords. Wrong builds: the claim alone; the logical chain joined; an id derived from the
    payload."""
    fake = env.embedder(monkeypatch)
    text = env.text(payload)
    wanted = dv_text(payload(env.ids))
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
        on_call(env, o, env.text(dv_full))
        assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]


def test_pin1_one_text_builder_serves_both_sides(env, monkeypatch):
    """Wrong build: the server or the owner-side row check joining the text itself."""
    real = getattr(env.core, TEXT_BUILDER)
    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(env.core, TEXT_BUILDER, lambda *a, **k: real(*a, **k) + " and more")
    wanted = dv_text(dv_full(env.ids)) + " and more"
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(dv_full)))
        sent = o.seen[-1][1][PARAM_BLOCK]
    assert reply["status"] == "created", reply
    assert sent[BLOCK_SHA] == sha(wanted) and [t for t, _ in fake.embeds] == [wanted]
    assert json.loads(derivations(env)[0][2]) == fake_vector(wanted)


def test_pin9_the_id_is_allocated_by_the_owner_not_by_the_server(env, monkeypatch):
    """Wrong build: an id reserved by the server before the call."""
    env.embedder(monkeypatch)
    with env.on() as o:
        real, raced = env.ec.write, []

        def racing(method, params, **kw):
            if method == DERIVE and not raced:
                env.set_flag(False)
                raced.append(json.loads(env.call(DERIVE, env.text(dv_plain)))[DV_ID])
                env.set_flag(True)
            return real(method, params, **kw)

        monkeypatch.setattr(env.ec, "write", racing)
        reply = json.loads(env.call(DERIVE, env.text(dv_full)))
        assert raced, f"flag ON: the owner was not asked to run {DERIVE}; it served {served(o)}"
    assert reply["status"] == "created" and reply[DV_ID] != raced[0], (reply, raced)
    assert len(derivations(env)) == 2


@pytest.mark.parametrize("kind", ["good", "recovered", "still_failing"])
def test_pin6_every_embedder_call_is_in_the_server_and_before_the_owner_is_asked(env, monkeypatch, kind):
    """Wrong builds: the owner embedding; a reload inside a write transaction."""
    fake = env.embedder(monkeypatch, fail={"good": 0, "recovered": 1, "still_failing": -1}[kind])
    text, tid = env.text(dv_full), threading.get_ident()
    asked_first = []
    with env.on() as o:
        real_embed = fake.embed

        def embed(*a):
            asked_first.append(DERIVE in served(o))
            return real_embed(*a)

        fake.embed = embed
        fake.on_revive = lambda: asked_first.append(DERIVE in served(o))
        reply = json.loads(on_call(env, o, text))
    assert reply["status"] == "created", reply
    assert {t for _, t in fake.embeds + fake.revives} == {tid}, "an embedder call off the server's thread"
    assert asked_first and not any(asked_first), asked_first
    assert ("embedding_failure" in reply) == (kind == "still_failing"), reply


def test_c3_the_cooldown_is_todays(env, monkeypatch):
    """Two calls with the embedder down: one reload, the second says `cooldown`, on both paths. Wrong builds: a
    reload on every call; no revive on the server."""
    results = []
    for flag in (False, True):
        env.arm()
        env.set_flag(flag)
        fake = env.embedder(monkeypatch, fail=-1)
        with env.owner() as o:
            replies = [json.loads(env.call(DERIVE, env.text(dv_full))) for _ in range(2)]
            assert (DERIVE in served(o)) is flag, served(o)
        results.append((len(fake.revives), len(fake.embeds),
                        [r["embedding_failure"]["revive_result"] for r in replies], flag_row(env.home)[0][:2]))
    assert results[0] == results[1] and results[1][2] == ["still-failing", "cooldown"], results


# --- the restore flag and the vector's own store step (C10, C11) ----------------------------------------------------


@pytest.mark.parametrize("cause,all_embedded", [("write-embed-failed: left over", True),
                                                ("write-embed-failed: left over", False),
                                                ("regeneration-pending", True)],
                         ids=["cleared", "rewritten_for_other_debt", "another_cause_kept"])
def test_c10_a_good_vector_treats_a_leftover_flag_as_today(env, monkeypatch, cause, all_embedded):
    """Wrong build: the flag left as it was on the owner path."""
    text = env.text(dv_full)

    def prepare(home):
        leftover_flag(home, cause, all_embedded)

    with monkeypatch.context() as m:
        _off, off_store, off_home, _fake, _r = off_arm(env, m, text, prepare=prepare)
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
    payload_json = env.text(dv_full)
    with monkeypatch.context() as m:
        off, off_store, _off_home, _fake, _r = off_arm(env, m, payload_json, prepare=block_vector_store)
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
    assert derivations(env)[0][2] is None and flag_row(home)[0][2].startswith("write-embed-failed: store")
    [row] = ledger_rows(home, DERIVE)
    assert PLANT not in repr(row), row
    differing = {name for name in off_store if off_store[name] != store_rows(home)[name]}
    assert differing <= {"embedding_restore_state"}, differing


def _refusal_case(env, name):
    """(payload_json, prepare(home)) of a refusal row or a blocked row."""
    for row_name, payload, _phrase in DV_REFUSALS:
        if row_name == name:
            return env.text(payload), lambda home: None
    for row_name, payload, _status, prepare, _targets in DV_BLOCKED:
        if row_name == name:
            return env.text(payload), lambda home: prepare(home, env.ids)
    raise KeyError(name)


@pytest.mark.parametrize("fail", [0, -1], ids=["good_vector", "embedder_down"])
@pytest.mark.parametrize("name", REFUSAL_IDS + BLOCKED_IDS)
def test_c11_a_refused_call_changes_no_flag(env, monkeypatch, name, fail):
    """Wrong build: the flag set by the server when its embedder fails, before it knows the call is refused."""
    text, prepare = _refusal_case(env, name)
    with env.on() as o:
        home = env.home
        leftover_flag(home)
        prepare(home)
        env.embedder(monkeypatch, fail=fail)
        before = store_rows(home)
        reply = json.loads(on_call(env, o, text))
        assert reply.get("error") and reply.get("status") != "created", reply
        assert store_rows(home) == before and ledger_rows(home, DERIVE) == []


@pytest.mark.parametrize("name", DV_PARAM_ONLY_REFUSALS)
def test_a_call_refused_from_its_params_is_not_embedded(env, monkeypatch, name):
    """Wrong build: the server embedding without applying the body's own checks of the params."""
    text, _prepare = _refusal_case(env, name)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        reply = json.loads(on_call(env, o, text))
        assert reply.get("error"), reply
        assert fake.embeds == [], fake.embeds
        on_call(env, o, env.text(dv_plain))  # the flag is honoured at all


def test_a_call_whose_row_cannot_hold_its_text_is_not_embedded(env, monkeypatch):
    """Half an emoji in the claim: the insert refuses the row. Wrong build: the server's "row text" without it."""
    with env.on() as o:
        before = store_rows(env.home)
        fake = env.embedder(monkeypatch)
        reply = ""
        with contextlib.suppress(Exception):
            reply = env.call(DERIVE, json.dumps({**dv_plain(env.ids), "claim": "cut \ud83d"}))
        assert '"created"' not in reply, reply
        assert DERIVE in served(o), served(o)
        assert store_rows(env.home) == before and ledger_rows(env.home, DERIVE) == []
    assert fake.embeds == [], fake.embeds


def test_k1_a_keyword_ending_in_half_an_emoji_is_the_same_on_and_off(env, monkeypatch):
    """Today the node is created, the embedder fails and the reply says so. Wrong build: the block `skipped` for a
    text that only the embedder cannot encode, so the node is stored with no vector and nobody is told."""
    text = json.dumps({**dv_plain(env.ids), "recall_keywords": ["fine", "cut \ud83d"]})
    with monkeypatch.context() as m:
        off, off_store, off_home, off_fake, _r = off_arm(env, m, text)
    assert "embedding_failure" in json.loads(off), off
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert store_rows(env.home) == off_store
    assert [t for t, _ in fake.embeds] == [t for t, _ in off_fake.embeds]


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
        reply = json.loads(env.call(DERIVE, env.text(dv_full)))
        assert DERIVE not in served(o), served(o)
    assert reply.get("status") == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy"), reply
    assert store_rows(env.home) == store and ledger_rows(env.home, DERIVE) == []


def test_b1_the_server_sends_a_vector_at_the_norm_boundary(env, monkeypatch):
    """Wrong build: a server-side norm check stricter than the owner's."""
    env.embedder(monkeypatch, vector=lambda t: BOUNDARY_VECTOR)
    with env.on() as o:
        reply = json.loads(on_call(env, o, env.text(dv_full)))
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
            if PARAM_BLOCK in params:
                block = dict(params[PARAM_BLOCK])
                block[field] = {**block[field], "model": "cell-model"} if value == "other_model" else value
                params = {**params, PARAM_BLOCK: block}
            return real(method, params, **kw)

        store = store_rows(env.home)
        events = _recorded(env, monkeypatch)
        monkeypatch.setattr(env.ec, "write", altered)
        reply = json.loads(on_call(env, o, env.text(dv_full)))
    assert reply["status"] == "rejected" and reply["reason"] == reason, reply
    assert reply.get("remedy") and DV_ID not in reply, reply
    assert store_rows(env.home) == store and events == [], events


# --- replay, lost acks, telemetry (C1, C6, C9, pin 8) ---------------------------------------------------------------


def test_c1_a_lost_ack_is_resent_unchanged_and_creates_one_derivation(env, monkeypatch):
    """Wrong builds: a fresh id, or a fresh embed, on the resend; a second reward."""
    payload_json = env.text(dv_full)
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake, _r = off_arm(env, m, payload_json)
    with env.on() as o:
        fake = env.embedder(monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = env.call(DERIVE, payload_json)
        ops = [p for method, p in o.seen if method == DERIVE]
        assert len(ops) == 2 and ops[0] == ops[1], served(o)
        home = env.home
    assert normalised(reply, home) == normalised(off, off_home)
    assert store_rows(home) == off_store and len(fake.embeds) == 1
    assert len(ledger_rows(home, DERIVE)) == 1


@pytest.mark.parametrize("name,payload", [("plain", dv_plain), ("full", dv_full)], ids=["plain", "full"])
def test_c6_a_fresh_call_emits_the_tool_event_once_and_a_replay_none(env, monkeypatch, name, payload):
    """The event and its record are the flag-OFF call's, field for field (warnings included), both made on the
    server's thread; a replay of the same request id makes none, answers the same bytes and carries no marker at any
    depth. `reached` fires once per server call, replay included. Wrong builds: no event on the owner path; the body
    emitting inside the owner as well; an event on replay; `reached` moved behind the freshness test."""
    text = env.text(payload)
    env.embedder(monkeypatch)
    events = _recorded(env, monkeypatch)
    env.arm()
    env.set_flag(ABSENT)
    with env.owner():
        env.call(DERIVE, text)
    off_events, off_reached = _shape(events), _shape(events.reached)
    assert len(off_events) == 2 and len(off_reached) == 1, (off_events, off_reached)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        events.clear()
        events.reached.clear()
        fresh = on_call(env, o, text)
        fresh_events, fresh_reached = list(events), _shape(events.reached)
        store, rows = store_rows(home), ledger_rows(home, DERIVE)
        events.clear()
        events.reached.clear()
        replay = on_call(env, o, text)
        replay_reached = _shape(events.reached)
    assert normalised(json.dumps(_shape(fresh_events)), home) == normalised(json.dumps(off_events), home)
    assert {g[3] for g in fresh_events} == {threading.get_ident()}, fresh_events
    assert events == [], events
    assert fresh_reached == replay_reached == off_reached, (fresh_reached, replay_reached)
    assert replay == fresh
    for reply in (fresh, replay):
        assert not all_keys(json.loads(reply)) & {"duplicate", "replayed", "verdict", "fresh", "post_commit",
                                                  "unblock_targets"}, reply
    assert store_rows(home) == store and ledger_rows(home, DERIVE) == rows


def test_c6_a_failing_warnings_walk_after_the_commit_keeps_the_reply_and_the_event(env, monkeypatch):
    """Only the walk made after the commit raises: the node exists, so the agent gets its id, the event is made, and
    the warnings say they could not be computed. Wrong builds: `committed_reply_unbuildable`, which loses the id; the
    key left out, which reads as no warnings."""
    real = env.core._validate_reasoning_structure

    def walk(*args, **kwargs):
        if env.core.in_owner_write():
            return real(*args, **kwargs)
        raise RuntimeError("cell: the walk failed")

    text = env.text(dv_plain)
    env.embedder(monkeypatch)
    events = _recorded(env, monkeypatch)
    with env.on() as o:
        monkeypatch.setattr(env.core, "_validate_reasoning_structure", walk)
        events.clear()
        reply = json.loads(on_call(env, o, text))
    assert reply.get("status") == "created", reply
    [(node_id, _claim, _emb)] = derivations(env)
    assert reply[DV_ID] == node_id
    [warning] = reply["structure_warnings"]
    assert "could not be computed" in warning, warning
    [event] = [g for g in events if g[0] == "emit" and g[1] == TOOL_EVENT]
    assert event[2]["result_node_id"] == node_id and event[2]["premise_validation_warnings"] == [warning], event


@pytest.mark.parametrize("name,payload,status,prepare,targets", DV_BLOCKED, ids=BLOCKED_IDS)
def test_c6_a_blocked_call_emits_the_blocked_event_once_per_call(env, monkeypatch, name, payload, status, prepare,
                                                                 targets):
    """The flag-OFF event, once per agent call; a second call with the same id is a new refusal (no ledger row) and
    emits again. Wrong builds: no blocked event on the owner path; two (body and server); `result_status` lost."""
    text = env.text(payload)
    events = _recorded(env, monkeypatch)
    with monkeypatch.context() as m:
        off_arm(env, m, text, prepare=lambda home: prepare(home, env.ids), with_embedder=False)
    off_events, off_reached = _shape(events), _shape(events.reached)
    with env.on() as o, env.pinned_request_id("cell-blocked-twice"):
        prepare(env.home, env.ids)
        for _ in range(2):
            events.clear()
            events.reached.clear()
            on_call(env, o, text)
            assert _shape(events) == off_events and _shape(events.reached) == off_reached, (events, off_events)
            assert {g[3] for g in events} == {threading.get_ident()}, events


def test_c6_freshness_is_the_owners_answer_beside_the_reply(env, monkeypatch):
    """The owner's first answer is altered to say `duplicate`, with no resend: no tool event. Wrong builds: freshness
    decided by the server's own state, or from anything in the reply."""
    env.embedder(monkeypatch)
    with env.on() as o:
        events = _recorded(env, monkeypatch)
        real, altered = env.ec.write, []

        def as_duplicate(method, params, **kw):
            answer = real(method, params, **kw)
            altered.append(answer.result["duplicate"])
            return env.ec.Ok({**answer.result, "duplicate": True}, kw.get("request_id"))

        monkeypatch.setattr(env.ec, "write", as_duplicate)
        reply = json.loads(on_call(env, o, env.text(dv_full)))
    assert altered == [False], altered
    assert reply["status"] == "created" and events == [], (reply, events)


def test_c6_a_call_whose_first_answer_was_lost_emits_the_tool_event_once(env, monkeypatch):
    """Wrong builds: the event tied to `duplicate` alone (none); one per send (two)."""
    env.embedder(monkeypatch)
    with env.on() as o:
        events = _recorded(env, monkeypatch)
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(DERIVE, env.text(dv_full)))
        assert len([p for method, p in o.seen if method == DERIVE]) == 2, served(o)
    assert reply["status"] == "created", reply
    _pair(events, CREATED_SITE)


@pytest.mark.parametrize("blocked", [False, True], ids=["created", "blocked"])
def test_c6_a_failing_emitter_is_todays_and_never_fails_the_call(env, monkeypatch, blocked):
    """Wrong builds: the server's emit unprotected; no `init_failed` record; the unblock step skipped."""
    text = env.text(dv_plain)
    env.embedder(monkeypatch)
    events = _recorded(env, monkeypatch, raising=True)
    outcomes = []
    for flag in (ABSENT, True):
        env.arm()
        env.set_flag(flag)
        if blocked:
            mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        events.clear()
        with env.owner() as o:
            reply = env.call(DERIVE, text)
            assert (DERIVE in served(o)) == (flag is True), served(o)
        outcomes.append((normalised(reply, env.home), _shape(events)))
    site = BLOCKED_SITE if blocked else CREATED_SITE
    assert outcomes[0][1] == [("record", TOOL_EVENT, {"outcome": "init_failed"}, site)], outcomes[0]
    assert outcomes[0] == outcomes[1]


def test_d_the_same_id_with_another_claim_echoes_nothing_and_emits_nothing(env, monkeypatch):
    """Wrong build: the refusal of a reused id quoting either call's text."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-reuse"):
        on_call(env, o, env.text(dv_full))
        store = store_rows(env.home)
        events = _recorded(env, monkeypatch)
        reply = json.loads(on_call(env, o, env.text(dv_other)))
    assert reply["status"] == "rejected" and reply["reason"] == "request_id_reused", reply
    assert PLANT not in json.dumps(reply), reply
    assert store_rows(env.home) == store and events == [], events


def test_pin7_a_replay_after_a_premise_changed_is_not_blocked_and_shows_current_warnings(env, monkeypatch):
    """Wrong builds: the server keeping the first reply; a replay that refuses or starts an unblock run."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-later"):
        for key in ("o0", "o1"):
            execute(env.home, "UPDATE nodes SET standpoint_architecture = ? WHERE id = ?", (ARCH, env.ids[key]))
        fresh = json.loads(on_call(env, o, env.text(dv_plain)))
        execute(env.home, "UPDATE nodes SET standpoint_architecture = 'cell-arch-later' WHERE id IN (?, ?)",
                (env.ids["o0"], env.ids["o1"]))
        mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
        replay = json.loads(on_call(env, o, env.text(dv_plain)))
        run = _run(env)
    assert ARCH in json.dumps(fresh["structure_warnings"]), fresh
    assert "cell-arch-later" in json.dumps(replay["structure_warnings"]), replay
    assert run is None and replay["status"] == "created" and replay[DV_ID] == fresh[DV_ID], (run, replay)


def test_c6_a_replay_whose_warnings_cannot_be_computed_says_committed_and_emits_nothing(env, monkeypatch):
    """The replay computes `structure_warnings` again and that raises. The write is committed, so the owner still
    answers the created reply with the same id, and the warnings say they could not be computed; the first write stays
    as it was. Wrong builds: the warnings stored and not computed again; `committed_reply_unbuildable` or
    `internal_error`, which lose the id; a second node; a tool event."""
    env.embedder(monkeypatch)
    with env.on() as o, env.pinned_request_id("cell-unbuildable"):
        for key in ("o0", "o1"):
            execute(env.home, "UPDATE nodes SET standpoint_architecture = ? WHERE id = ?", (ARCH, env.ids[key]))
        events = _recorded(env, monkeypatch)
        fresh = json.loads(on_call(env, o, env.text(dv_plain)))
        assert fresh["status"] == "created" and fresh["structure_warnings"], fresh
        assert len(_calls(events)) == 2, events
        stored, rows = store_rows(env.home), ledger_rows(env.home, DERIVE)
        events.clear()
        raised = []

        def broken(*a, **k):
            raised.append(1)
            raise RuntimeError("cell: the warnings cannot be computed")

        for module in list(sys.modules.values()):
            if callable(getattr(module, "__dict__", {}).get("_validate_reasoning_structure")):
                monkeypatch.setattr(module, "_validate_reasoning_structure", broken)
        real, answers = env.ec.write, []

        def spy(method, params, **kw):
            answers.append(real(method, params, **kw))
            return answers[-1]

        monkeypatch.setattr(env.ec, "write", spy)
        replay = on_call(env, o, env.text(dv_plain))
    assert raised, "the replay did not compute the warnings again"
    [answer] = answers
    assert isinstance(answer, env.ec.Ok), answer
    said = json.loads(replay)
    assert said["status"] == "created" and said[DV_ID] == fresh[DV_ID], said
    [warning] = said["structure_warnings"]
    assert "could not be computed" in warning, warning
    assert events == [], events
    assert store_rows(env.home) == stored and ledger_rows(env.home, DERIVE) == rows
    assert len(derivations(env)) == 1


def test_2_a_failed_reward_writes_nothing_with_the_flag_on(env, monkeypatch):
    """Wrong builds: the reward in a second transaction or a second op; its failure swallowed."""
    env.embedder(monkeypatch)
    with env.on() as o:
        block_reward(env.home, env.ids["o1"])
        events = _recorded(env, monkeypatch)
        before = store_rows(env.home)
        o.seen.clear()
        reply = ""
        with contextlib.suppress(Exception):
            reply = env.call(DERIVE, env.text(dv_full))
        assert DERIVE in served(o), served(o)
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and ledger_rows(env.home, DERIVE) == []
        assert events == [], events


# --- committed but unverified (failure shape a; pin 3) ----------------------------------------------------------

VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
def test_a_an_unverified_create_is_reported_field_by_field(env, monkeypatch, verdict):
    """No tool event, as today's direct path gives none. Wrong builds: a success reply for an unverified write; the
    cite sentence dropped; warnings or context nodes in the failure shape."""
    env.embedder(monkeypatch)
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
    text = env.text(dv_full)
    with env.on() as o, env.pinned_request_id("cell-unverified"):
        events = _recorded(env, monkeypatch)
        fresh = json.loads(on_call(env, o, text))
        rewarded = dv_utility(env)
        replay = json.loads(on_call(env, o, text))
    assert fresh["status"] == VERDICTS[verdict], fresh
    [(node_id, _claim, _emb)] = derivations(env)
    assert fresh[DV_ID] == node_id and fresh.get("durability"), fresh
    assert fresh["attempted"] == {"claim": dv_full(env.ids)["claim"]}, fresh
    assert "context_nodes" not in fresh and "structure_warnings" not in fresh, fresh
    error = fresh["error"].lower()
    for phrase in ("do not retry", "second", tool_writes().READ_TOOLS[DERIVE]):
        assert phrase in error, (phrase, error)
    assert CITE_SENTENCE in fresh["error"], fresh["error"]
    said = json.dumps(fresh).lower()
    assert "request_id" not in said and "request id" not in said and "request-id" not in said, fresh
    assert not all_keys(fresh) & {"duplicate", "replayed", "verdict"}
    assert replay == fresh and len(ledger_rows(env.home, DERIVE)) == 1
    assert dv_utility(env) == rewarded and events == [], events


def test_a_a_resend_that_finds_a_pending_row_still_gives_the_created_id(env, monkeypatch):
    """Wrong builds: the pending replay answered as a refusal with no id; answered as a success."""
    env.embedder(monkeypatch)
    skip_settle_once(env, monkeypatch)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        o.seen.clear()
        reply = json.loads(env.call(DERIVE, env.text(dv_plain)))
        assert len([p for method, p in o.seen if method == DERIVE]) == 2, served(o)
    [(node_id, _claim, _emb)] = derivations(env)
    assert [r["verdict"] for r in ledger_rows(env.home, DERIVE)] == ["pending"]
    assert reply["status"] == "durability_indeterminate" and reply.get(DV_ID) == node_id, reply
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
    """No tool event: nothing says the write is `created`. Wrong builds: "read the current state back" with no way
    to; an answer with no usable reply read tolerantly, emitting a null node id."""
    env.embedder(monkeypatch)
    with env.on() as o:
        events = _recorded(env, monkeypatch)
        _answers(env, monkeypatch, *UNKNOWN_OUTCOMES[kind](env, o))
        o.seen.clear()
        reply = json.loads(env.call(DERIVE, env.text(dv_plain)))
        assert DERIVE in served(o), served(o)
    assert reply["status"] in ("unavailable", "rejected") and DV_ID not in reply, reply
    said = json.dumps(reply)
    assert SEARCH_TOOL in said and SEARCH_TEXT in said and "nothing was written" not in said, said
    assert len(derivations(env)) == 1 and events == [], events


def test_a_a_committed_unverified_answer_with_no_id_names_the_search(env, monkeypatch):
    """The stored reply is over the cap and the row is pending. Wrong build: the search named only for unknown
    outcomes."""
    env.embedder(monkeypatch)
    skip_settle_once(env, monkeypatch)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.on() as o:
        _answers(env, monkeypatch, _lost(env, o))
        reply = json.loads(env.call(DERIVE, env.text(dv_plain)))
        assert DERIVE in served(o), served(o)
    assert reply["status"] == "durability_indeterminate" and reply.get(DV_ID) is None, reply
    said = json.dumps(reply)
    assert "do not retry" in said.lower() and SEARCH_TOOL in said and SEARCH_TEXT in said, said


# --- the server never opens the store (pin 4) -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["fresh_and_replay", "embedder_down", "leftover_flag", "refused", "blocked",
                                  "blocked_with_active_run", "param_refused", "no_embedder"])
def test_pin4_the_server_opens_the_store_zero_times(env, monkeypatch, kind):
    """The text build, the premise checks, the warnings and context nodes, the vector, the flag, the reward, the
    refused call's targets and the active run's count, a refusal from the params and a server with no embedder.
    Wrong build: any read left in the server."""
    env.arm()
    env.set_flag(ABSENT)
    bare = env.core._embedder
    env.embedder(monkeypatch)
    env.call(DERIVE, env.text(dv_full))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(DERIVE, env.text(dv_full))
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o, env.pinned_request_id("cell-opens"):
        text = env.text(dv_refused if kind == "refused" else dv_full)
        if kind == "leftover_flag":
            leftover_flag(env.home)
        if kind == "blocked":
            mark(env.home, env.ids["o0"], env.ids["o7"], "retract")
            text = env.text(dv_plain)
        if kind == "blocked_with_active_run":
            active, text = _other_run_setup(env, "other")
            assert _unblock().start(env.home, UNBLOCK_SESSION, active, "explicit")["ok"]
        if kind == "param_refused":
            assert "same_premise_twice" in DV_PARAM_ONLY_REFUSALS
            text = _refusal_case(env, "same_premise_twice")[0]
        env.embedder(monkeypatch, fail=-1 if kind == "embedder_down" else 0)
        if kind == "no_embedder":
            monkeypatch.setattr(env.core, "_embedder", bare)
        spy.records.clear()
        reply = json.loads(on_call(env, o, text))
        if kind == "param_refused":
            assert "more than once" in reply.get("error", ""), reply
        if kind == "no_embedder":
            assert o.seen[-1][1][PARAM_BLOCK] == {BLOCK_SKIPPED: True}, o.seen[-1][1]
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
    reply = json.loads(env.call(DERIVE, env.text(dv_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    for key in ("agent_steps", "human_steps"):
        assert reply.get(key) and all(isinstance(s, str) and s.strip() for s in reply[key]), (key, reply)
    assert FLAG_KEY in json.dumps(reply), reply
    assert opened == [] and store_rows(home) == store and cache_bytes(home) == caches
    assert events == [], events


def test_5_an_owner_that_refuses_is_rejected_with_its_reason(env, monkeypatch):
    """Wrong builds: a fallback to the direct path on a refusal; the reason dropped."""
    env.embedder(monkeypatch)
    with env.on() as o:
        store = store_rows(env.home)
        events = _recorded(env, monkeypatch)
        o._methods[DERIVE] = lambda *a, **k: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.call(DERIVE, env.text(dv_full)))
        opened = list(spy.records)
    assert reply.get("status") == "rejected" and reply["reason"] == "cell_refusal", reply
    assert "the cell says no" in json.dumps(reply) and "agent_steps" not in reply
    assert opened == [] and store_rows(env.home) == store and events == [], events


def test_5_an_owner_that_never_answers_the_op_is_unavailable(env, fake_owner, monkeypatch):
    """Wrong builds: a fallback to the direct path on a timeout; a resend under another id."""
    home = env.arm()
    env.set_flag(True)
    env.embedder(monkeypatch)
    store = store_rows(home)
    owner = fake_owner({"contract_version": env.ec.CONTRACT_VERSION, "store_path": str(env.core.DB_PATH)})
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(DERIVE, env.text(dv_full)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    ops = [r for r in owner.requests if r["method"] == DERIVE]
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
    reply = json.loads(env.call(DERIVE, env.text(dv_full)))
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
        on_call(env, o, env.text(dv_full))
    assert calls, "the write transport did not ask the shared helper"


# --- values that are no string ------------------------------------------------------------------------------------

#: values today's body accepts.
ODD_VALUES = {
    "warrant_zero": ("warrant", 0), "warrant_empty_list": ("warrant", []),
    "warrant_half_an_emoji": ("warrant", "cut \ud83d"), "type_empty": ("reasoning_type", ""),
    "type_null": ("reasoning_type", None), "context_mixed": ("context_ids", [5, None, "x"]),
    "mode_number": ("derivation_mode", 5), "keywords_string": ("recall_keywords", "x"),
    "summary_number": ("recall_summary", 5), "contested_with_none": ("use_contested", True),
}


@pytest.mark.parametrize("case", sorted(ODD_VALUES))
def test_d1_an_odd_value_that_works_today_is_the_same_on_and_off(env, monkeypatch, case):
    """Equal replies, stores and vector. Wrong builds: a value refused or retyped by the server."""
    field, value = ODD_VALUES[case]
    text = json.dumps({**dv_plain(env.ids), field: value})
    with monkeypatch.context() as m:
        off, off_store, off_home, _fake, _r = off_arm(env, m, text)
        off_vec = vec_rows(env, json.loads(off)[DV_ID])
    assert json.loads(off)["status"] == "created", off
    with env.on() as o:
        env.embedder(monkeypatch)
        on = on_call(env, o, text)
    assert normalised(on, env.home) == normalised(off, off_home)
    assert store_rows(env.home) == off_store
    [(node_id, _claim, stored)] = derivations(env)
    assert stored is not None and vec_rows(env, node_id) == off_vec


#: values today's body raises on before it commits: (field, value).
RAISING_VALUES = {
    "ids_number": ("supporting_ids", 5), "ids_surrogate": ("supporting_ids", "cut \ud83d"),
    "claim_surrogate": ("claim", "cut \ud83d"), "claim_nul": ("claim", "a\x00b"),
    "chain_surrogate": ("logical_chain", "cut \ud83d"),
    "type_list": ("reasoning_type", ["x"]), "summary_surrogate": ("recall_summary", "cut \ud83d"),
    "context_surrogate": ("context_ids", "cut \ud83d"),
}


def _raising(env, case) -> str:
    field, value = RAISING_VALUES[case]
    return json.dumps({**dv_plain(env.ids), field: value})


@pytest.mark.parametrize("case", sorted(RAISING_VALUES))
def test_control_an_odd_value_today_raises_on_writes_nothing(env, monkeypatch, case):
    """CONTROL: what the flag-ON cell below compares with."""
    env.arm()
    env.set_flag(ABSENT)
    env.embedder(monkeypatch)
    before = store_rows(env.home)
    reply = ""
    with contextlib.suppress(Exception):
        reply = env.call(DERIVE, _raising(env, case))
    assert '"created"' not in reply and store_rows(env.home) == before, reply


@pytest.mark.parametrize("case", sorted(RAISING_VALUES))
def test_d2_a_value_today_raises_on_writes_nothing_with_the_flag_on(env, monkeypatch, case):
    """No node, edge, ledger row, "created" or tool event. What the call answers is not settled. Wrong build: the
    owner path storing the value as text."""
    env.embedder(monkeypatch)
    with env.on() as o:
        before, caches = store_rows(env.home), cache_bytes(env.home)
        events = _recorded(env, monkeypatch)
        reply = ""
        with contextlib.suppress(Exception):
            reply = env.call(DERIVE, _raising(env, case))
        assert '"created"' not in reply, reply
        assert store_rows(env.home) == before and cache_bytes(env.home) == caches
        assert ledger_rows(env.home, DERIVE) == [] and events == [], events
        on_call(env, o, env.text(dv_plain))  # the flag is honoured at all
