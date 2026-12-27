"""S-4.1 cells, part 2 (#5437): what the agent sees from the server, flag ON against flag OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import threading
import time

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, EXPECTED, LEDGER, NOOPS, PLANT, SCENARIOS, Env, FakeOwner, OpenSpy, all_keys,
                          asked_owner, cache_bytes, leaf_paths, ledger_rows, metadata, normalised, query, execute, scenario,
                          served, store_rows, tool_writes, without_before_write)

pytestmark = requires_linux_owner

WRITES = [(s.name, s.tool, s.payload) for s in SCENARIOS]


@pytest.fixture(scope="module")
def env():
    e = Env()
    try:
        yield e
    finally:
        e.close()


@pytest.fixture
def fake(env):
    made = []

    def make(ping_result):
        made.append(FakeOwner(env, ping_result))
        return made[-1]

    yield make
    for f in made:
        f.close()


def on_call(env, owner, tool, text):
    owner.seen.clear()
    reply = env.call(tool, text)
    asked_owner(owner, tool)
    return reply


# --- controls: flag OFF -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_control_flag_off_never_asks_the_owner(env, scen):
    """CONTROL. Flag absent or false, an owner up: the body runs here, the owner is asked nothing, no ledger row
    is written, and the two spellings of OFF give one reply."""
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(scen.tool, env.text(scen.payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, scen.tool) == []
    assert replies[0] == replies[1] and "error" not in json.loads(replies[0]), replies[0]


@pytest.mark.parametrize("name,tool,payload", WRITES + NOOPS, ids=[w[0] for w in WRITES + NOOPS])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, name, tool, payload):
    """CONTROL for cell 3a's instrument: the same call on two copies of the store, both flag OFF, is equal under
    the normalisation, so a difference cell 3a finds comes from the path and not from the run."""
    text, seen = env.text(payload), []
    for _ in range(2):
        home = env.arm()
        env.set_flag(ABSENT)
        reply = env.call(tool, text)
        seen.append((normalised(reply, home), store_rows(home),
                     {k: v and normalised(v.decode(), home) for k, v in cache_bytes(home).items()}))
    assert seen[0] == seen[1]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_control_the_other_payload_is_a_valid_call(env, scen):
    """CONTROL: the second payload of each scenario is one the tool accepts."""
    env.arm()
    env.set_flag(ABSENT)
    assert "error" not in json.loads(env.call(scen.tool, env.text(scen.other)))


# --- 3a: old path and new path end equal ---------------------------------------------------------------------


@pytest.mark.parametrize("name,tool,payload", WRITES + NOOPS, ids=[w[0] for w in WRITES + NOOPS])
def test_3a_flag_off_and_flag_on_end_with_equal_stores_replies_and_caches(env, name, tool, payload):
    """Cell 3a. Two copies of one store, one call each. Equal replies, stores and cache files under the written
    normalisation (timestamps, the home path). Named differences: the ledger table (flag ON only).
    Mutants: an echo filled from the raw payload where the body strips or splits it (the padded node ids,
    description and alias string); a rebuild that runs on the pre-commit state."""
    text = env.text(payload)
    off_home = env.arm()
    env.set_flag(ABSENT)
    off = env.call(tool, text)
    off_store, off_cache = store_rows(off_home), cache_bytes(off_home)
    with env.on() as o:
        home = env.home
        on = on_call(env, o, tool, text)
    assert normalised(on, home) == normalised(off, off_home)
    assert store_rows(home) == off_store
    assert {k: v and normalised(v.decode(), home) for k, v in cache_bytes(home).items()} == \
           {k: v and normalised(v.decode(), off_home) for k, v in off_cache.items()}


def test_3a_retype_failure_keeps_the_tools_own_error_text(env, monkeypatch):
    """`retype_edge` has an error branch that calls rollback(); a lent connection raises there. The flag-ON
    reply must still be the tool's own error, field by field, with nothing changed and no ledger row."""
    import engram_revision

    def boom(*a, **k):
        raise RuntimeError("cell-boom")

    monkeypatch.setattr(engram_revision, "_cascade_recompute_confidence_transitive", boom)
    scen = scenario("retype_edge_confidence")
    env.arm()
    env.set_flag(ABSENT)
    off = json.loads(env.call(scen.tool, env.text(scen.payload)))
    assert "rolled back" in off["error"] and "cell-boom" in off["error"], off
    with env.on() as o:
        before = store_rows(env.home)
        on = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert on == off
    assert store_rows(env.home) == before and ledger_rows(env.home, scen.tool) == []


# --- request ids -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_the_server_sends_exactly_payload_and_a_fresh_request_id(env, scen):
    """One owner op per call, params exactly {payload_json, request_id}, the payload string passed through, and a
    new id for a new agent call. Mutant: an id derived from the payload."""
    text = env.text(scen.payload)
    with env.on() as o:
        ids = []
        for _ in range(2):
            on_call(env, o, scen.tool, text)
            params = o.seen[-1][1]
            assert set(params) == {"payload_json", "request_id"}, params
            assert params["payload_json"] == text
            assert isinstance(params["request_id"], str) and 0 < len(params["request_id"].encode()) <= 128
            ids.append(params["request_id"])
    assert ids[0] != ids[1]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_a_lost_ack_is_retried_with_the_same_id_and_writes_once(env, scen):
    """The first answer is lost after the owner committed. The server retries with the SAME id inside the call,
    so the agent gets the success reply and the write happened once.
    Mutant: a retry with a fresh id (an appending op writes twice, an edge op answers 'already exists')."""
    text = env.text(scen.payload)
    off_home = env.arm()
    env.set_flag(ABSENT)
    off = env.call(scen.tool, text)
    off_store = store_rows(off_home)
    with env.on() as o:
        real, lost = env.ec.write, []

        def lossy(method, params, **kw):
            answer = real(method, params, **kw)
            if lost:
                return answer
            lost.append(1)
            return env.ec.Unavailable(str(o.socket_path), 1.0, ["a"], ["h"], request_id=kw.get("request_id"),
                                      reason="timeout")

        with pytest.MonkeyPatch.context() as m:
            m.setattr(env.ec, "write", lossy)
            reply = env.call(scen.tool, text)
        ops = [p for meth, p in o.seen if meth == scen.tool]
        assert ops, f"flag ON: the owner was not asked to run {scen.tool}; it served {served(o)}"
        assert len(ops) == 2 and ops[0]["request_id"] == ops[1]["request_id"], served(o)
        home = env.home
    assert without_before_write(scen.tool, normalised(reply, home)) == \
           without_before_write(scen.tool, normalised(off, off_home))
    assert store_rows(home) == off_store
    assert len(ledger_rows(home, scen.tool)) == 1


# --- replay ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_0_a_replay_answers_the_same_reply_unmarked_and_changes_nothing(env, scen):
    """Cell 0 (a, c, i) and security pin 8. Same id, same payload: the reply equals the fresh one (nothing changed
    in between, so the store-read and rebuild parts agree too), carries no duplicate / replayed / verdict key at
    any depth, and the store and ledger are untouched. Mutants: a partial strip that removes only a top-level key;
    a replay that writes again. The before-write fields are left out of the comparison (undecided)."""
    text = env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        fresh = on_call(env, o, scen.tool, text)
        store, rows = store_rows(home), ledger_rows(home, scen.tool)
        replay = on_call(env, o, scen.tool, text)
    assert len(rows) == 1, rows
    assert without_before_write(scen.tool, replay) == without_before_write(scen.tool, fresh)
    for reply in (fresh, replay):
        assert not all_keys(json.loads(reply)) & {"duplicate", "replayed", "verdict"}, reply
    assert store_rows(home) == store and ledger_rows(home, scen.tool) == rows


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin2_the_ledger_row_holds_no_free_text_and_no_post_commit_key(env, scen):
    """Security pins 2 and 8: after a committed write the stored row holds no free text (note, reason, claim,
    nudge old or new, relation, alias, moment, name), no `cache_rebuild`, and its reply is under the cap.
    Mutants: storing the whole reply; storing the text of a store-read or echo field."""
    with env.on() as o:
        home = env.home
        on_call(env, o, scen.tool, env.text(scen.payload))
    rows = ledger_rows(home, scen.tool)
    assert len(rows) == 1, f"no ledger row for {scen.tool}"
    row = repr(rows[0])
    assert PLANT not in row, row
    assert "cache_rebuild" not in row, row
    assert rows[0]["reply"] is not None and len(rows[0]["reply"]) <= env.lg.LEDGER_REPLY_CAP_BYTES


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin2_the_digest_is_over_the_params_without_the_id(env, scen):
    """Security pin 2: `params_digest` of {payload_json}, the free text inside it included."""
    text = env.text(scen.payload)
    with env.on() as o:
        on_call(env, o, scen.tool, text)
        home = env.home
    assert [r["params_digest"] for r in ledger_rows(home, scen.tool)] == [env.lg.params_digest({"payload_json": text})]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_d_the_same_id_with_other_params_is_request_id_reused_and_echoes_nothing(env, scen):
    """Cell 0 (d) and the echo rule: a different payload under a used id is refused `request_id_reused`, carries
    none of the stored or echoed text, and changes nothing. Mutant: replay on a digest mismatch."""
    with env.on() as o, env.pinned_request_id("cell-reuse"):
        home = env.home
        on_call(env, o, scen.tool, env.text(scen.payload))
        store, rows = store_rows(home), ledger_rows(home, scen.tool)
        reply = json.loads(on_call(env, o, scen.tool, env.text(scen.other)))
    assert reply["status"] == "rejected" and reply["reason"] == "request_id_reused", reply
    assert PLANT not in json.dumps(reply), reply
    assert store_rows(home) == store and ledger_rows(home, scen.tool) == rows


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin6_a_refusal_is_the_same_on_and_off_and_leaves_no_row(env, scen):
    """Security pins 2 and 6: the tool's own refusal is equal on both paths, changes no store and no cache byte,
    records nothing, and the SAME id with a corrected payload then succeeds (so the two trust-tier gates and every
    other refusal behave alike). NAMED MUTANT 'insert the id, then write': the corrected retry is refused."""
    off_home = env.arm()
    env.set_flag(ABSENT)
    off = env.call(scen.tool, env.text(scen.refused))
    assert "error" in json.loads(off), off
    with env.on() as o, env.pinned_request_id("cell-refused"):
        home = env.home
        store, caches = store_rows(home), cache_bytes(home)
        on = on_call(env, o, scen.tool, env.text(scen.refused))
        assert normalised(on, home) == normalised(off, off_home)
        assert store_rows(home) == store and cache_bytes(home) == caches
        assert ledger_rows(home, scen.tool) == []
        retry = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert "error" not in retry and retry.get("status") not in ("rejected", "unavailable"), retry
    assert len(ledger_rows(home, scen.tool)) == 1


# --- replies that carry text: the price of store-read ------------------------------------------------------------


def test_price_a_replay_shows_the_current_task_description(env):
    """A replay after a later change shows the CURRENT text in the store-read field, while ids, numbers, enums
    and timestamps equal the original, and the row still carries no text. Mutant: the text stored in the row."""
    scen = scenario("update_task")
    with env.on() as o, env.pinned_request_id("cell-price-task"):
        home = env.home
        fresh = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        execute(home, "UPDATE nodes SET claim = ? WHERE id = ?", (f"{PLANT}-later-claim", env.ids["task"]))
        replay = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert replay.pop("description") == f"{PLANT}-later-claim", replay
    assert fresh.pop("description") == f"{PLANT}-task claim"
    assert replay == fresh
    assert PLANT not in repr(ledger_rows(home, scen.tool))


def test_price_a_replay_shows_the_current_special_moments_list(env):
    scen = scenario("add_special_moment")
    with env.on() as o:
        home = env.home
        with env.pinned_request_id("cell-price-moment"):
            fresh = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        on_call(env, o, scen.tool, env.text(scen.other))
        with env.pinned_request_id("cell-price-moment"):
            replay = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert [m["description"] for m in replay["special_moments"]] == [f"{PLANT}-moment", f"{PLANT}-other-moment"]
    assert len(fresh["special_moments"]) == 1
    assert len(metadata(home, env.ids["person"])["special_moments"]) == 2
    assert PLANT not in repr(ledger_rows(home, scen.tool))


def test_price_a_replay_shows_the_current_target_claim(env):
    scen = scenario("register_exemplar")
    with env.on() as o, env.pinned_request_id("cell-price-exemplar"):
        home = env.home
        fresh = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        execute(home, "UPDATE nodes SET claim = ? WHERE id = ?", (f"{PLANT}-later-claim", env.ids["cornerstone"]))
        replay = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert replay["target_claim"] == f"{PLANT}-later-claim" != fresh["target_claim"], (fresh, replay)
    assert PLANT not in repr(ledger_rows(home, scen.tool))


def test_k_a_full_moment_list_still_replays(env):
    """Cell 0 (k): the person's list at its cap is far over the reply cap; the stored row must not hold it, so
    the replay is never `replayed_unreproducible`. Mutant: storing the whole reply."""
    scen = scenario("add_special_moment")
    with env.on() as o, env.pinned_request_id("cell-full"):
        home, pn = env.home, env.ids["person"]
        meta = metadata(home, pn)
        meta["special_moments"] = [{"description": f"{PLANT}-{n} " + "x" * 400, "node_id": env.ids["o0"],
                                    "added_at": "2026-01-01T00:00:00+00:00"} for n in range(99)]
        execute(home, "UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps(meta), pn))
        fresh = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        replay = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert fresh["status"] == "added" and replay == fresh, replay
    assert fresh["slot_count"] == 100


# --- post-commit parts -------------------------------------------------------------------------------------------


REGISTRIES = ("error_incidents.json", "cornerstone_anchors.json", "principle_triggers.json")


def _caches_written(env, scen) -> list:
    """Measured with the flag OFF: which cache files does this call write?"""
    home = env.arm()
    env.set_flag(ABSENT)
    for name in REGISTRIES:
        (home / name).unlink(missing_ok=True)
    env.call(scen.tool, env.text(scen.payload))
    return [n for n in REGISTRIES if (home / n).exists()]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_0c_a_replay_runs_the_rebuild_again_and_only_that(env, scen):
    """A replay re-runs the post-commit part: the cache files the call writes, deleted after it, are rebuilt with
    the same content, the reply's rebuild value is the fresh one, and the graph and ledger are untouched.
    NAMED MUTANT: a replay that returns the stored reply and skips the rebuild."""
    written = _caches_written(env, scen)
    if not written:
        pytest.skip("this call writes no cache file (measured, flag OFF)")
    text = env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-rebuild"):
        home = env.home
        fresh = on_call(env, o, scen.tool, text)
        caches, store, rows = cache_bytes(home), store_rows(home), ledger_rows(home, scen.tool)
        for name in written:
            (home / name).unlink(missing_ok=True)
        replay = on_call(env, o, scen.tool, text)
    after = cache_bytes(home)
    for name in written:
        assert after[name] is not None, f"the replay did not rebuild {name}"
        assert normalised(after[name].decode(), home) == normalised(caches[name].decode(), home), name
    assert json.loads(replay).get("cache_rebuild") == json.loads(fresh).get("cache_rebuild")
    assert store_rows(home) == store and ledger_rows(home, scen.tool) == rows


def test_0c_a_replay_resets_the_enactment_count_again(env):
    """`_reset_principle_enactments` writes a file, not the store; it is part of the post-commit part. Running it
    again on a replay sets the count to 0 again, which is accepted. This cell says so."""
    scen = scenario("register_exemplar")
    cs = env.ids["cornerstone"]
    with env.on() as o, env.pinned_request_id("cell-reset"):
        home = env.home
        state = home / "principle-trigger-state.json"
        on_call(env, o, scen.tool, env.text(scen.payload))
        assert json.loads(state.read_text())[cs]["enactments"] == 0
        state.write_text(json.dumps({cs: {"last_fired_prompt": 1, "strength": 1.0, "enactments": 5, "fires": 1}}))
        on_call(env, o, scen.tool, env.text(scen.payload))
    assert json.loads(state.read_text())[cs]["enactments"] == 0


@pytest.mark.parametrize("name", ["add_edge", "register_exemplar", "update_lesson"])
def test_a_failed_rebuild_keeps_todays_value_and_the_write_stays(env, monkeypatch, name):
    """A rebuild that fails never fails a committed write and never reaches the stored reply; a replay computes
    it afresh."""
    scen = scenario(name)

    def broken(*a, **k):
        raise OSError("cell: disk full")

    with env.on() as o, env.pinned_request_id("cell-broken"):
        home = env.home
        before = store_rows(home)
        with monkeypatch.context() as m:
            m.setattr(env.core, "_write_json_cache_atomic", broken)
            fresh = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        assert fresh["status"] in ("created", "updated"), fresh
        assert fresh["cache_rebuild"] == {"status": "error", "detail": "cell: disk full"}, fresh
        assert store_rows(home) != before
        assert "cache_rebuild" not in repr(ledger_rows(home, scen.tool))
        replay = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert replay["cache_rebuild"]["status"] == "rebuilt", replay


# --- 3b / security pin 4: the server never opens the store -------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_3b_zero_direct_opens_on_a_fresh_call_and_a_replay(env, monkeypatch, scen):
    """Cell 3b and security pin 4, counted: with the flag ON the server thread opens knowledge.db (and asks
    `core._get_db`) zero times, on the fresh call and on the replay; post-commit parts run in the owner.
    Mutants: the server calling the rebuild itself; reading a store-read field itself."""
    text = env.text(scen.payload)
    env.arm()
    env.set_flag(ABSENT)
    env.call(scen.tool, env.text(scen.refused))  # the one-time bootstrap, outside the count
    spy = OpenSpy(env, monkeypatch)
    env.call(scen.tool, text)
    assert spy.records, "the spy cannot see a flag-OFF open"
    with env.on() as o, env.pinned_request_id("cell-opens"):
        spy.records.clear()
        on_call(env, o, scen.tool, text)
        on_call(env, o, scen.tool, text)
    assert spy.records == [], spy.records


# --- 4: owner down ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_4_owner_down_is_unavailable_and_nothing_is_read_or_written(env, monkeypatch, scen):
    """Cell 4. Flag ON, nothing listening: `unavailable` with both guidance fields, zero opens, store and cache
    files unchanged. NAMED MUTANT 'fall back to direct when nothing is listening': red here, and only here."""
    home = env.arm()
    env.set_flag(True)
    store, caches = store_rows(home), cache_bytes(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    for key in ("agent_steps", "human_steps"):
        assert reply.get(key) and all(isinstance(s, str) and s.strip() for s in reply[key]), (key, reply)
    assert opened == [], opened
    assert store_rows(home) == store and cache_bytes(home) == caches


# --- 5 and 5b: reached and refusing, reached and silent, wrong store -----------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_5_an_owner_that_refuses_is_rejected_with_its_reason(env, monkeypatch, scen):
    """Cell 5. `rejected` with the owner's reason, a different type from `unavailable`; no direct open, no write."""
    with env.on() as o:
        home = env.home
        store = store_rows(home)
        o._methods[scen.tool] = lambda *a, **k: {
            "status": "rejected", "reason": "cell_refusal", "detail": "the cell says no", "remedy": "none"}
        spy = OpenSpy(env, monkeypatch)
        reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
        opened = list(spy.records)
    assert reply.get("status") == "rejected" and reply["reason"] == "cell_refusal", reply
    assert "the cell says no" in json.dumps(reply) and "agent_steps" not in reply
    assert opened == [] and store_rows(home) == store


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_5_an_owner_that_never_answers_the_op_is_unavailable(env, fake, monkeypatch, scen):
    """Cell 5. The ping answers, the op gets no reply: `unavailable`, no direct open, no write; every attempt
    carries the same id (a second id could write twice)."""
    home = env.arm()
    env.set_flag(True)
    store = store_rows(home)
    owner = fake({"contract_version": env.ec.CONTRACT_VERSION, "store_path": str(env.core.DB_PATH)})
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    ops = [r for r in owner.requests if r["method"] == scen.tool]
    assert ops and len({r["params"]["request_id"] for r in ops}) == 1, owner.methods()
    assert opened == [] and store_rows(home) == store


@pytest.mark.parametrize("kind", ["another_store", "unnamed"])
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin5_an_owner_of_another_store_gets_no_op(env, fake, monkeypatch, scen, kind):
    """Security pin 5 and cell 5b: before sending a write the server knows the owner serves this store. Another
    store, or a ping naming none, is `rejected`; nothing but the ping is sent. NAMED MUTANT: the check
    'DB_PATH == home/knowledge.db' alone."""
    home = env.arm()
    env.set_flag(True)
    store = store_rows(home)
    other = str(env.base / "elsewhere" / "knowledge.db")
    ping = {"contract_version": env.ec.CONTRACT_VERSION}
    if kind == "another_store":
        ping["store_path"] = other
    owner = fake(ping)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    opened = list(spy.records)
    assert reply.get("status") == "rejected", reply
    assert str(env.core.DB_PATH) in json.dumps(reply), reply
    if kind == "another_store":
        assert other in json.dumps(reply), reply
    assert owner.methods() == ["ping"], owner.methods()
    assert opened == [] and store_rows(home) == store


def test_pin5_the_store_identity_check_is_the_shared_helper(env, monkeypatch):
    """The write transport asks `core._owner_store_identity`, not another inline comparison."""
    calls = []
    real = env.core._owner_store_identity

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(env.core, "_owner_store_identity", spy)
    scen = scenario("update_task")
    with env.on() as o:
        on_call(env, o, scen.tool, env.text(scen.payload))
    assert calls, "the write transport did not ask the shared helper"


# --- the committed-but-unverified shapes (failure shape a, d; security pin 3) -----------------------------------

CLASS_PHRASES = {
    "refused_if_landed": ("first write landed",),
    "converges": ("re-applying is safe",),
    "appends": ("do not retry", "second entry"),
}
VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


def _force_verdict(env, monkeypatch, verdict):
    """The owner's read-back hook: the ledger verdict of the committed write."""
    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)


def _values(reply):
    return {v.strip() if isinstance(v, str) else v for _, v in leaf_paths(reply)}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_a_an_unverified_write_is_reported_field_by_field(env, monkeypatch, scen, verdict):
    """Failure-shape cell a: status, the subject, the attempted values, `durability`, and an `error` holding the
    remedy of the op's retry class and its read tool, with no request-id wording. Control d: one op given the
    wrong class reddens only its own cells. Mutant: a mapping that passes the owner's remedy through."""
    _force_verdict(env, monkeypatch, verdict)
    with env.on() as o:
        reply = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert reply.get("status") == VERDICTS[verdict], reply
    assert reply.get("durability"), reply
    for key, value in scen.subject(env.ids).items():
        if key.startswith("*"):
            assert value in _values(reply), (value, reply)
        else:
            assert reply.get(key) == value, (key, reply)
    for alternatives in scen.attempted:
        assert any(a in _values(reply) for a in alternatives), (alternatives, reply)
    tw = tool_writes()
    error = reply["error"].lower()
    for phrase in CLASS_PHRASES[tw.retry_class(scen.tool, scen.payload(env.ids))]:
        assert phrase in error, (phrase, error)
    assert tw.READ_TOOLS[scen.tool] in reply["error"], reply["error"]
    text = json.dumps(reply).lower()
    assert "request_id" not in text and "request id" not in text and "request-id" not in text, reply
    assert not all_keys(reply) & {"duplicate", "replayed", "verdict"}


def _entries(env, home, scen) -> int:
    if scen.tool == "engram_update_task":
        return len(metadata(home, env.ids["task"]).get("status_history", []))
    return len(metadata(home, env.ids["person"]).get("special_moments", []))


@pytest.mark.parametrize("name", ["update_task_note", "add_special_moment"])
def test_pin3_an_unverified_append_replays_without_a_second_entry(env, monkeypatch, name):
    """Security pin 3: force the unverified verdict after the commit, then replay. Exactly one history or moment
    entry, the same reply, and a remedy that says not to retry and names the read tool."""
    scen = scenario(name)
    _force_verdict(env, monkeypatch, "indeterminate")
    text = env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-pin3"):
        home = env.home
        fresh = json.loads(on_call(env, o, scen.tool, text))
        replay = json.loads(on_call(env, o, scen.tool, text))
    assert fresh["status"] == "durability_indeterminate", fresh
    assert replay == fresh
    assert _entries(env, home, scen) == 1
    assert len(ledger_rows(home, scen.tool)) == 1
    assert "do not retry" in replay["error"].lower() and tool_writes().READ_TOOLS[scen.tool] in replay["error"]
    assert not any(w in replay["error"].lower() for w in ("request_id", "request id", "request-id")), replay


def test_control_the_write_ledger_table_exists(env):
    """CONTROL: the fixture store has the ledger, so a missing row above is the op's doing."""
    home = env.arm()
    assert query(home, "SELECT name FROM sqlite_master WHERE name = ?", (LEDGER,))
    assert {s.tool for s in SCENARIOS} == EXPECTED


# --- the write lend and the failures inside it -------------------------------------------------------------------


def _err(reply: dict) -> bool:
    return reply.get("status") in ("rejected", "unavailable") or "error" in reply


def test_savepoint_only_the_named_one_passes_the_write_lend(env):
    """The write lend admits the restamp savepoint by name and no other savepoint; a plain and a read lend
    refuse it too. The op's authorizer says the same. Mutant: a blanket SAVEPOINT allowance."""
    env.arm()
    home, core = env.home, env.core
    name = env.eo.USE_REWARD_SAVEPOINT
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        lent = core.LentConnection.for_write(conn, savepoints=(name,))
        conn.execute("BEGIN")
        for statement in (f"SAVEPOINT {name}", f"ROLLBACK TO SAVEPOINT {name}", f"RELEASE SAVEPOINT {name}"):
            lent.execute(statement)
        for statement in ("SAVEPOINT other", "RELEASE SAVEPOINT other", "ROLLBACK TO SAVEPOINT other", "ROLLBACK",
                          f"SAVEPOINT {name} ", "COMMIT"):
            with pytest.raises(Exception):
                lent.execute(statement)
        for other in (core.LentConnection(conn), core.LentConnection.for_read(sqlite3.connect(":memory:"))):
            with pytest.raises(Exception):
                other.execute(f"SAVEPOINT {name}")
    finally:
        conn.close()
    allows = env.eo._tool_write_allows("engram_register_exemplar")
    assert allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", name, None, None)
    assert not allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", "other", None, None)
    assert not env.eo._tool_write_allows("engram_add_edge")(sqlite3.SQLITE_SAVEPOINT, "BEGIN", name, None, None)


def test_savepoint_an_error_inside_it_rolls_the_whole_op_back(env, monkeypatch):
    """A restamp that fails inside its savepoint fails the whole owner write: no edge, no bump, no ledger row. The
    direct path keeps the write and drops only the restamp. Mutant: the owner path absorbing it too."""
    scen = scenario("register_exemplar")

    def broken(*a, **k):
        raise RuntimeError(f"{PLANT}-restamp")

    restamp = importlib.import_module("engram_restamp")
    monkeypatch.setattr(restamp, "restamp", broken)
    home = env.arm()
    env.set_flag(ABSENT)
    assert json.loads(env.call(scen.tool, env.text(scen.payload)))["status"] == "created"
    with env.on() as o:
        home = env.home
        before = store_rows(home)
        reply = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert _err(reply) and PLANT not in json.dumps(reply), reply
    assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


@pytest.mark.parametrize("name", ["update_lesson", "update_person", "set_trust_tier", "add_special_moment",
                                  "add_edge", "remove_edge", "retype_edge_confidence"])
def test_a_failed_audit_insert_fails_the_owner_write_only(env, name):
    """Under an owner write a failed edit_history insert rolls the op back and records nothing; with the flag OFF
    the same failure is swallowed and the write succeeds (a named difference of cell 3a). Mutant: `_log_edit`
    swallowing under an owner write."""
    scen = scenario(name)
    block = (f"CREATE TRIGGER cell_block_audit BEFORE INSERT ON edit_history "
             f"BEGIN SELECT RAISE(ABORT, '{PLANT}-audit'); END")
    home = env.arm()
    env.set_flag(ABSENT)
    execute(home, block)
    assert "error" not in json.loads(env.call(scen.tool, env.text(scen.payload)))
    with env.on() as o:
        home = env.home
        execute(home, block)
        before = store_rows(home)
        reply = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert _err(reply) and PLANT not in json.dumps(reply), reply
    assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


# --- what gets a ledger row ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,tool,payload", NOOPS, ids=[n[0] for n in NOOPS])
def test_a_call_that_wrote_nothing_gets_no_row_and_the_same_reply(env, name, tool, payload):
    """No row for a call that changed nothing, and its reply is the flag-OFF one. So `request_id_reused` holds
    for writing calls only: a no-op leaves nothing to compare a later call with the same id against."""
    text = env.text(payload)
    home = env.arm()
    env.set_flag(ABSENT)
    off = normalised(env.call(tool, text), home)
    with env.on() as o:
        home = env.home
        on = normalised(on_call(env, o, tool, text), home)
    assert on == off and ledger_rows(home, tool) == []


def test_wrote_nothing_is_measured_not_read_from_the_status(env, monkeypatch):
    """A planted body that writes a row and then answers "already exists" gets its ledger row, and the same id
    replays without a second write. Mutant: deciding by the status word."""
    tool, ids, tw = "engram_add_edge", env.ids, tool_writes()
    calls = []

    def planted(payload_json, finish):
        calls.append(payload_json)
        conn = env.core._get_db()
        conn.execute("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'about', ?)",
                     (ids["o7"], ids["o6"], "2026-01-01T00:00:00+00:00"))
        conn.commit()
        return finish(json.dumps({"status": "no_op_already_exists", "source_id": ids["o7"]}))

    monkeypatch.setattr(tw, "engram_add_edge", planted)
    with env.on() as o, env.pinned_request_id("cell-measured"):
        home = env.home
        fresh = on_call(env, o, tool, "{}")
        replay = on_call(env, o, tool, "{}")
    assert len(ledger_rows(home, tool)) == 1 and len(calls) == 1
    assert fresh == replay
    assert len(query(home, "SELECT 1 FROM edges WHERE source_id=? AND target_id=? AND relation='about'",
                     (ids["o7"], ids["o6"]))) == 1


# --- text that must stay out of the row ----------------------------------------------------------------------------


def test_lineage_an_unknown_model_id_is_echoed_not_stored(env):
    scen = scenario("set_person_lineage")
    text = json.dumps({"target_pn": env.ids["person"], "model_id": f"{PLANT}-model"})
    with env.on() as o, env.pinned_request_id("cell-lineage"):
        home = env.home
        fresh = json.loads(on_call(env, o, scen.tool, text))
        replay = json.loads(on_call(env, o, scen.tool, text))
    assert fresh["model_family"] == f"{PLANT}-model" and replay == fresh, (fresh, replay)
    assert PLANT not in repr(ledger_rows(home, scen.tool))


def test_a_skip_reason_is_stored_as_a_code_and_rebuilt_from_the_store(env):
    """One skip sentence carries the source node's quote_type as stored, which on an old row can be any string.
    The row holds neither it nor the sentence; the fresh reply and the replay both carry it. Mutant: storing the
    sentence."""
    scen, ids = scenario("retype_edge_confidence"), env.ids
    tool, text = scen.tool, env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-skip"):
        home = env.home
        execute(home, "UPDATE nodes SET type = 'observation_factual', quote_type = ? WHERE id = ?",
                (f"{PLANT}-quote-type", ids["derivation"]))
        fresh = json.loads(on_call(env, o, tool, text))
        replay = json.loads(on_call(env, o, tool, text))
    reason = fresh["confidence_recompute"]["reason"]
    assert f"{PLANT}-quote-type" in reason and replay == fresh, (fresh, replay)
    row = repr(ledger_rows(home, tool))
    assert PLANT not in row and "no usable quote_type" not in row, row


def test_a_convergence_warning_is_a_fixed_sentence_with_numbers(env, monkeypatch):
    """The warning is stored: it is fixed text with two numbers. The cell drives it and reads the row."""
    scen = scenario("retype_edge_confidence")

    def never_settles(conn, node_id):
        return {"node_id": node_id, "disposition": "recomputed", "old": 0.5, "new": 0.5}

    monkeypatch.setattr(env.core, "_recompute_node_confidence", never_settles)
    with env.on() as o, env.pinned_request_id("cell-warning"):
        home = env.home
        fresh = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        replay = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert "did NOT converge" in fresh["confidence_recompute"]["convergence_warning"] and replay == fresh
    assert PLANT not in repr(ledger_rows(home, scen.tool))


# --- the failure shape of a trust tier, and a reply over the cap ---------------------------------------------------


def test_an_unverified_trust_tier_names_the_requested_person_only(env, monkeypatch):
    scen = scenario("set_trust_tier")
    _force_verdict(env, monkeypatch, "not_durable")
    with env.on() as o:
        reply = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert set(reply) == {"status", "target_pn", "attempted", "durability", "error"}, reply
    assert reply["target_pn"] == env.ids["person"] and reply["attempted"] == {"tier": "known_external"}
    assert reply["status"] == "failed_not_durable"


@pytest.mark.parametrize("name", ["retype_edge_confidence", "retype_edge_rebuild"])
def test_a_retype_reply_over_the_cap_replays_as_a_refusal_never_truncated(env, monkeypatch, name):
    """`retype_edge` lists every node it changed, so its reply can grow past the cap. The row then holds no
    reply, and a replay says the write is committed and cannot be reproduced; it neither writes again nor skips
    the rebuild."""
    scen = scenario(name)
    written = _caches_written(env, scen)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 16)
    with env.on() as o, env.pinned_request_id("cell-over-cap"):
        home = env.home
        text = env.text(scen.payload)
        assert json.loads(on_call(env, o, scen.tool, text))["status"] == "retyped"
        store = store_rows(home)
        for cache in written:
            (home / cache).unlink(missing_ok=True)
        replay = json.loads(on_call(env, o, scen.tool, text))
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert "already committed" in replay["error"], replay
    assert ledger_rows(home, scen.tool)[0]["reply"] is None and store_rows(home) == store
    assert all((home / cache).exists() for cache in written)


# --- the old value of an updated field ------------------------------------------------------------------------------
# The ledger row holds the field's index in the node's own append-only `field_traces` and that entry's
# `changed_at`; the owner reads the old value from the node after the commit, and again on a replay.

TRACED = [("engram_update_person", "person", "relation", "pronouns"),
          ("engram_update_lesson", "lesson", "scaffolding_nudge", "scaffolding_nudge")]
_TRACED_IDS = ["update_person", "update_lesson"]


def _set_field(home, node_id, field, value):
    meta = metadata(home, node_id)
    if value is _UNSET:
        meta.pop(field, None)
    else:
        meta[field] = value
    execute(home, "UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps(meta), node_id))


_UNSET = object()


def _update(node_id, field, value) -> str:
    return json.dumps({"node_id": node_id, "updates": {field: value}})


@pytest.mark.parametrize("tool,node,field,other", TRACED, ids=_TRACED_IDS)
def test_old_value_is_shown_and_is_in_no_ledger_column(env, tool, node, field, other):
    with env.on() as o:
        home, nid = env.home, env.ids[node]
        _set_field(home, nid, field, f"{PLANT}-old-sentence")
        reply = json.loads(on_call(env, o, tool, _update(nid, field, "new")))
    assert reply["field_traces_delta"][field]["prior_value"] == f"{PLANT}-old-sentence", reply
    assert PLANT not in repr(ledger_rows(home, tool))


@pytest.mark.parametrize("tool,node,field,other", TRACED, ids=_TRACED_IDS)
def test_old_value_of_a_replay_survives_a_later_change(env, tool, node, field, other):
    """Mutant: reading the last entry instead of the stored index."""
    with env.on() as o:
        home, nid = env.home, env.ids[node]
        _set_field(home, nid, field, "first")
        with env.pinned_request_id("cell-old"):
            fresh = json.loads(on_call(env, o, tool, _update(nid, field, "second")))
        on_call(env, o, tool, _update(nid, field, "third"))
        with env.pinned_request_id("cell-old"):
            replay = json.loads(on_call(env, o, tool, _update(nid, field, "second")))
    assert fresh["field_traces_delta"][field]["prior_value"] == "first", fresh
    assert replay == fresh


@pytest.mark.parametrize("value", [None, "", 0, False], ids=["null", "empty", "zero", "false"])
def test_old_value_that_is_falsy_is_still_a_value(env, value):
    """Mutant: leaving the field out when the value is falsy."""
    tool = "engram_update_person"
    with env.on() as o, env.pinned_request_id("cell-null"):
        home, pn = env.home, env.ids["person"]
        _set_field(home, pn, "relation", _UNSET if value is None else value)
        fresh = json.loads(on_call(env, o, tool, _update(pn, "relation", "new")))
        replay = json.loads(on_call(env, o, tool, _update(pn, "relation", "new")))
    for reply in (fresh, replay):
        entry = reply["field_traces_delta"]["relation"]
        assert "prior_value" in entry and entry["prior_value"] == value and type(entry["prior_value"]) is type(value)


@pytest.mark.parametrize("tool,node,field,other", TRACED, ids=_TRACED_IDS)
def test_old_value_is_still_read_after_a_retraction(env, tool, node, field, other):
    """Retraction keeps the node's trace, so a replay after it shows the same old value."""
    with env.on() as o, env.pinned_request_id("cell-retracted"):
        home, nid = env.home, env.ids[node]
        _set_field(home, nid, field, "first")
        fresh = json.loads(on_call(env, o, tool, _update(nid, field, "second")))
        meta = metadata(home, nid)
        meta["retraction_reason"] = "cell"
        execute(home, "UPDATE nodes SET is_current = 0, status = 'retracted', metadata = ? WHERE id = ?",
                (json.dumps(meta), nid))
        replay = json.loads(on_call(env, o, tool, _update(nid, field, "second")))
    # the delta only: a lesson's cache rebuild is read from the store as it is now, so its counts may differ
    assert replay["field_traces_delta"][field]["prior_value"] == "first", replay
    assert replay["field_traces_delta"] == fresh["field_traces_delta"], replay


@pytest.mark.parametrize("gone", ["entry_removed", "changed_at_differs"])
def test_old_value_of_a_missing_entry_is_left_out_and_logged(env, caplog, gone):
    """An entry that is not at its index, or is not the one this write made (after a restore, say): the old value
    is left out, the owner logs one line, and the reply says nothing about a replay."""
    tool = "engram_update_person"
    with env.on() as o, env.pinned_request_id("cell-missing"):
        home, pn = env.home, env.ids["person"]
        _set_field(home, pn, "relation", "first")
        fresh = json.loads(on_call(env, o, tool, _update(pn, "relation", "second")))
        meta = metadata(home, pn)
        if gone == "entry_removed":
            meta["field_traces"]["relation"].pop()
        else:
            meta["field_traces"]["relation"][-1].update(changed_at="2001-01-01T00:00:00+00:00", prior_value="alien")
        execute(home, "UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps(meta), pn))
        caplog.clear()
        replay = json.loads(on_call(env, o, tool, _update(pn, "relation", "second")))
    changed_at = fresh["field_traces_delta"]["relation"]["changed_at"]
    assert replay["field_traces_delta"] == {"relation": {"changed_at": changed_at}}, replay
    assert replay["status"] == "updated" and not all_keys(replay) & {"duplicate", "replayed", "verdict"}
    assert [r for r in caplog.records if "old value" in r.getMessage()], caplog.text


def test_old_value_carries_no_replay_marker_at_any_depth(env):
    tool = "engram_update_person"
    planted = {"verdict": "durable", "inner": [{"duplicate": True, "replayed": 1, "kept": 2}]}
    with env.on() as o:
        home, pn = env.home, env.ids["person"]
        _set_field(home, pn, "relation", planted)
        reply = json.loads(on_call(env, o, tool, _update(pn, "relation", "new")))
    assert reply["field_traces_delta"]["relation"]["prior_value"] == {"inner": [{"kept": 2}]}, reply


# --- the two old values that come from a column: kept only inside their closed set ------------------------------------

STATUSES = ["planned", "active", "done", "blocked"]
TIERS = ["self", "primary_user", "user_family", "our_side", "known_external", "unknown", "suspect"]
OUTSIDE = [f"{PLANT}-free text, not a member", "", "Done ", "Our_Side", 7, None]


@pytest.mark.parametrize("tool,key", [("engram_update_task", "old_status"), ("engram_set_trust_tier", "from_tier")],
                         ids=["old_status", "from_tier"])
def test_the_stored_form_keeps_an_old_value_only_from_its_closed_set(env, tool, key):
    """Mutant: storing the value as it is."""
    tw = tool_writes()
    members = STATUSES if key == "old_status" else sorted(importlib.import_module("engram_trust").TIER_RANK)
    assert members
    for value in members:
        assert tw.minimal_form(tool, {key: value}) == {key: value}
    for value in OUTSIDE:
        assert tw.minimal_form(tool, {key: value}) == {key: None}, value


def _old_value_case(env, key):
    """(tool, node id, column, payload for a given old value) of the call that reports `key`."""
    if key == "old_status":
        nid = env.ids["task"]
        return "engram_update_task", nid, "status", lambda old: json.dumps(
            {"task_id": nid, "new_status": "done" if old != "done" else "active"})
    nid = env.ids["person"]
    return "engram_set_trust_tier", nid, "trust_tier", lambda old: json.dumps(
        {"target_pn": nid, "tier": "known_external" if old != "known_external" else "suspect"})


@pytest.mark.parametrize("key", ["old_status", "from_tier"])
def test_free_text_in_an_old_value_column_reaches_no_ledger_column(env, key):
    """Mutant: storing the column's value in the row."""
    free = f"{PLANT}-free text in an old column"
    with env.on() as o, env.pinned_request_id("cell-outside"):
        home = env.home
        tool, nid, column, payload = _old_value_case(env, key)
        execute(home, f"UPDATE nodes SET {column} = ? WHERE id = ?", (free, nid))
        fresh = json.loads(on_call(env, o, tool, payload(free)))
        replay = json.loads(on_call(env, o, tool, payload(free)))
    assert "error" not in fresh and replay == fresh, (fresh, replay)
    rows = ledger_rows(home, tool)
    assert len(rows) == 1 and PLANT not in repr(rows), rows


@pytest.mark.parametrize("key,old", [("old_status", s) for s in STATUSES] +
                         [("from_tier", t) for t in TIERS])
def test_an_in_set_old_value_is_kept_and_the_rebuilt_reply_equals_the_direct_one(env, key, old):
    """Mutant: a set that lacks a member."""
    if key == "from_tier":
        assert set(TIERS) == set(importlib.import_module("engram_trust").TIER_RANK)
    replies = []
    for flag in (False, True):
        home = env.arm()
        env.set_flag(flag)
        tool, nid, column, payload = _old_value_case(env, key)
        execute(home, f"UPDATE nodes SET {column} = ? WHERE id = ?", (old, nid))
        if not flag:
            reply = json.loads(env.call(tool, payload(old)))
        else:
            with env.owner() as o, env.pinned_request_id("cell-inside"):
                reply = json.loads(on_call(env, o, tool, payload(old)))
                assert json.loads(on_call(env, o, tool, payload(old))) == reply
        reply.pop("edit_history_id", None)
        replies.append(reply)
    assert replies[0][key] == old and replies[1] == replies[0], replies


# --- a committed write whose reply cannot be built (#5437) -------------------------------------------------------

#: one append, one refused-if-landed with a rebuild, one update.
UNBUILDABLE = ["add_edge", "add_special_moment", "update_task_note"]
BREAKS = {  # the three calls made after the commit
    "store_read": ("store_values", sqlite3.OperationalError("database is locked")),
    "run_post_commit": ("run_post_commit", RuntimeError(f"{PLANT}-post-commit text")),
    "render": ("render", KeyError(f"{PLANT}-render text")),
}


def _break(m, point):
    name, exc = BREAKS[point]

    def raiser(*a, **k):
        raise exc

    m.setattr(tool_writes(), name, raiser)
    return exc


def _answers(env, m) -> list:
    """What the owner answered to each write the server sent."""
    got: list = []
    real = env.ec.write

    def write(method, params, **kw):
        got.append(real(method, params, **kw))
        return got[-1]

    m.setattr(env.ec, "write", write)
    return got


def _times_written(env, home, scen) -> int:
    if scen.tool == "engram_add_edge":
        p = scen.payload(env.ids)
        return len(query(home, "SELECT 1 FROM edges WHERE source_id=? AND target_id=? AND relation=?",
                         (p["source_id"], p["target_id"], p["relation"])))
    return _entries(env, home, scen)


@pytest.mark.parametrize("replayed", [False, True], ids=["fresh", "replayed"])
@pytest.mark.parametrize("point", sorted(BREAKS))
@pytest.mark.parametrize("name", UNBUILDABLE)
def test_a_committed_write_whose_reply_cannot_be_built_says_it_is_committed(env, monkeypatch, caplog, name, point,
                                                                            replayed):
    scen = scenario(name)
    text = env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-unbuildable"):
        home = env.home
        if replayed:
            assert "error" not in json.loads(on_call(env, o, scen.tool, text))
        with monkeypatch.context() as m:
            exc = _break(m, point)
            got = _answers(env, m)
            caplog.clear()
            raw = on_call(env, o, scen.tool, text)
        written = store_rows(home)
        assert "error" not in json.loads(on_call(env, o, scen.tool, text))  # the replay, unbroken
        assert store_rows(home) == written
    reply = json.loads(raw)
    assert reply["status"] == "rejected" and reply["reason"] == "committed_reply_unbuildable", reply
    assert got[-1].commit == "committed", got[-1]
    assert "nothing was written" not in raw and "already committed" in reply["error"], reply
    assert "do not repeat" in reply["remedy"].lower(), reply
    assert type(exc).__name__ in reply["detail"], reply
    assert PLANT not in raw and "database is locked" not in raw, reply
    assert _times_written(env, home, scen) == 1 and len(ledger_rows(home, scen.tool)) == 1
    logged = [r for r in caplog.records if r.name == "engramd_owner" and r.exc_info and r.exc_info[1] is exc]
    assert logged, caplog.records


@pytest.mark.parametrize("replayed", [False, True], ids=["fresh", "replayed"])
@pytest.mark.parametrize("verdict", sorted(VERDICTS))
@pytest.mark.parametrize("name", UNBUILDABLE)
def test_an_unverified_write_whose_reply_cannot_be_built_is_committed_unverified(env, monkeypatch, name, verdict,
                                                                                 replayed):
    scen = scenario(name)
    text = env.text(scen.payload)
    _force_verdict(env, monkeypatch, verdict)
    with env.on() as o, env.pinned_request_id("cell-unbuildable-unverified"):
        home = env.home
        if replayed:
            on_call(env, o, scen.tool, text)
        with monkeypatch.context() as m:
            _break(m, "store_read")
            got = _answers(env, m)
            raw = on_call(env, o, scen.tool, text)
    assert got[-1].commit == "committed_unverified", got[-1]
    reply = json.loads(raw)
    assert "nothing was written" not in raw and "COMMITTED" in reply["error"], reply
    for phrase in CLASS_PHRASES[tool_writes().retry_class(scen.tool, scen.payload(env.ids))]:
        assert phrase in reply["error"].lower(), reply
    assert _times_written(env, home, scen) == 1 and len(ledger_rows(home, scen.tool)) == 1


@pytest.mark.parametrize("name", ["add_edge", "update_lesson"])
def test_a_committed_refusal_stays_as_it_was_when_its_rebuilds_raise(env, monkeypatch, caplog, name):
    """The reply was too large to store, so the replay is a committed refusal; the rebuilds it still owes raise."""
    scen = scenario(name)
    text = env.text(scen.payload)
    monkeypatch.setattr(env.lg, "LEDGER_REPLY_CAP_BYTES", 1)
    with env.on() as o, env.pinned_request_id("cell-refusal-rebuild"):
        home = env.home
        on_call(env, o, scen.tool, text)
        usual = on_call(env, o, scen.tool, text)
        written = store_rows(home)
        with monkeypatch.context() as m:
            exc = _break(m, "run_post_commit")
            got = _answers(env, m)
            caplog.clear()
            raw = on_call(env, o, scen.tool, text)
        assert store_rows(home) == written
    assert raw == usual and json.loads(raw)["reason"] == "replayed_unreproducible", raw
    assert got[-1].commit == "committed" and "nothing was written" not in raw, got[-1]
    assert [r for r in caplog.records if r.name == "engramd_owner" and r.exc_info and r.exc_info[1] is exc]


def test_control_a_call_that_wrote_nothing_is_answered_without_the_broken_calls(env, monkeypatch):
    _, tool, payload = NOOPS[0]
    text = env.text(payload)
    with env.on() as o:
        usual = on_call(env, o, tool, text)
        with monkeypatch.context() as m:
            for point in BREAKS:
                _break(m, point)
            assert on_call(env, o, tool, text) == usual


# --- the minimal ledger form holds only declared keys (#5437) ----------------------------------------------------

#: (scenario, an undeclared key). The second and third are names `minimal_form` treats specially for other tools.
UNDECLARED = [(s.name, "extra_note") for s in SCENARIOS] + [("add_edge", "edge"), ("add_edge", "old_status")]


@pytest.mark.parametrize("name,key", UNDECLARED, ids=[f"{n}-{k}" for n, k in UNDECLARED])
def test_an_undeclared_reply_key_rolls_the_write_back(env, monkeypatch, name, key):
    scen = scenario(name)
    text = env.text(scen.payload)
    with env.on() as o:
        home = env.home
        before, caches = store_rows(home), cache_bytes(home)
        with monkeypatch.context() as m:
            tw = tool_writes()
            real = tw.run_body

            def run_body(tool, payload_json, finish=None):
                reply = json.loads(real(tool, payload_json, finish))
                free = f"{PLANT}-free text"
                reply[key] = {"note": free} if key == "edge" else free  # `edge` is only special as a dict
                return json.dumps(reply)

            m.setattr(tw, "run_body", run_body)
            got = _answers(env, m)
            raw = on_call(env, o, scen.tool, text)
    assert got[-1].reason == f"{scen.tool}_write_failed" and got[-1].commit is None, got[-1]
    assert json.loads(raw)["status"] == "rejected" and PLANT not in raw, raw
    assert store_rows(home) == before and cache_bytes(home) == caches
    assert ledger_rows(home, scen.tool) == []


# --- the reply was lost and the call was sent again (#5437) ------------------------------------------------------

#: what no reply may say when the first send's outcome is not known.
NOT_WRITTEN = ("nothing was written", "nothing was committed", "nothing was changed", "wrote nothing", "rolled back")
_BODY_TEXT = json.dumps({"error": "engram_retype_edge failed and was rolled back: RuntimeError('x')"})


def _refusal(reason, detail):
    return {"status": "rejected", "reason": reason, "detail": detail, "remedy": "nothing was written, retry"}


def _resend_busy(env, o, tool, m):
    """The real `busy`: another writer holds the owner's write lock."""
    assert o._owner_lock.acquire(timeout=5)
    return o._owner_lock.release


def _resend_stopping(env, o, tool, m):
    """The real stopping refusal: the store handle is gone."""
    conn, o._owner_conn = o._owner_conn, None
    return lambda: setattr(o, "_owner_conn", conn)


def _resend_internal_error(env, o, tool, m):
    def raiser(*a, **k):
        raise RuntimeError("cell-internal")

    m.setitem(o._methods, tool, raiser)


def _forced(reason, detail):
    def arrange(env, o, tool, m):
        m.setitem(o._methods, tool, lambda *a, **k: _refusal(reason, detail))

    return arrange


#: name -> (arrange the owner before the resend, the reason, a part of the owner's detail that must survive)
RESEND_REFUSALS = {
    "busy": (_resend_busy, "busy", "write lock was not free"),
    "owner_stopping": (_resend_stopping, "_owner_stopping", "store handle is gone"),
    "internal_error": (_resend_internal_error, "internal_error", "cell-internal"),
    "lookup_busy": (_forced("busy", "the write ledger could not be read; this request wrote nothing"),
                    "busy", "could not be read"),
    "write_failed": (_forced("x_write_failed", "the write failed (OSError); the op was rolled back"),
                     "x_write_failed", "the write failed (OSError)"),
    "tool_body_rolled_back": (_forced("tool_body_rolled_back", _BODY_TEXT), "tool_body_rolled_back",
                              "RuntimeError('x')"),
}


LOST = ["timeout", "protocol"]  # the two answers after which the server sends again


def _lost_then(env, o, m, scen, arrange, lost="timeout"):
    """The first send runs and its answer is lost; `arrange` sets up what the resend meets."""
    real, sent, undo = env.ec.write, [], []

    def write(method, params, **kw):
        sent.append(params["request_id"])
        if len(sent) == 1:
            real(method, params, **kw)
            undo.append(arrange(env, o, scen.tool, m))
            return env.ec._unavailable(socket_path=str(o.socket_path), bound=1.0, detail="lost",
                                       request_id=kw.get("request_id"), reason=lost)
        try:
            return real(method, params, **kw)
        finally:
            if undo[0]:
                undo[0]()

    m.setattr(env.ec, "write", write)
    return sent


@pytest.mark.parametrize("case", sorted(RESEND_REFUSALS))
@pytest.mark.parametrize("name", UNBUILDABLE)
@pytest.mark.parametrize("lost", LOST)
def test_a_refused_resend_says_the_outcome_is_unknown(env, monkeypatch, name, case, lost):
    scen = scenario(name)
    arrange, reason, kept = RESEND_REFUSALS[case]
    text = env.text(scen.payload)
    with env.on() as o:
        home = env.home
        with monkeypatch.context() as m:
            sent = _lost_then(env, o, m, scen, arrange, lost)
            raw = env.call(scen.tool, text)
    assert len(sent) == 2 and sent[0] == sent[1], sent
    assert _times_written(env, home, scen) == 1 and len(ledger_rows(home, scen.tool)) == 1  # the first send committed
    reply = json.loads(raw)
    assert reply["status"] == "rejected" and reply["reason"].endswith(reason), reply
    assert kept in reply["detail"], reply
    assert "unknown" in reply["error"] and "may have committed" in reply["error"], reply
    assert "read the current state back before repeating" in reply["remedy"].lower(), reply
    assert not [p for p in NOT_WRITTEN if p in raw.lower()], raw


@pytest.mark.parametrize("reason", ["timeout", "protocol", "down"])
@pytest.mark.parametrize("lost", LOST)
def test_an_unavailable_resend_says_the_outcome_is_unknown_and_not_to_just_retry(env, monkeypatch, reason, lost):
    scen = scenario("add_special_moment")
    with env.on() as o:
        with monkeypatch.context() as m:
            answers = [env.ec._unavailable(socket_path=str(o.socket_path), bound=1.0, detail="lost",
                                           request_id="r", reason=r) for r in (lost, reason)]
            m.setattr(env.ec, "write", lambda *a, **k: answers.pop(0))
            raw = env.call(scen.tool, env.text(scen.payload))
    reply = json.loads(raw)
    assert reply["status"] == "unavailable" and reply["reason"] == reason and reply["detail"] == "lost", reply
    assert "unknown" in reply["error"] and "may have committed" in reply["error"], reply
    steps = " ".join(reply["agent_steps"]).lower()
    assert "read the current state back before repeating" in steps and "retry" not in steps, reply
    assert reply["human_steps"] and not [p for p in NOT_WRITTEN if p in raw.lower()], reply


def test_control_a_first_send_refusal_keeps_todays_text(env, monkeypatch):
    scen = scenario("add_edge")
    with env.on() as o:
        monkeypatch.setitem(o._methods, scen.tool, lambda *a, **k: _refusal("cell_refusal", "d; wrote nothing"))
        reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    assert reply == {
        "status": "rejected", "tool": scen.tool, "reason": "cell_refusal",
        "error": (f"[ENGRAM: the engramd owner REFUSED {scen.tool} (reason: cell_refusal); nothing was written and "
                  "the store was not written directly.]"),
        "detail": "d; wrote nothing", "remedy": "nothing was written, retry"}, reply


def test_control_a_committed_refusal_on_resend_keeps_todays_text(env, monkeypatch):
    scen = scenario("add_edge")

    def committed(env, o, tool, m):
        m.setitem(o._methods, tool, lambda *a, **k: {**_refusal("cell_refusal", "d"), "remedy": "read it",
                                             "commit": "committed"})

    with env.on() as o:
        with monkeypatch.context() as m:
            _lost_then(env, o, m, scen, committed)
            reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    assert "the write is already committed" in reply["error"] and reply["remedy"] == "read it", reply


# --- an answer after the send that does not say what was done (#5437) --------------------------------------------

#: `ok` answers that carry no reply string.
MALFORMED = {
    "no_result": None, "result_text": "done", "result_list": ["done"], "no_reply": {"banner": True},
    "reply_not_text": {"reply": {"status": "created"}}, "reply_null": {"reply": None},
}


def _assert_unknown(raw, reply):
    assert "unknown" in reply["error"] and "may have committed" in reply["error"], reply
    assert "read the current state back before repeating" in reply["remedy"].lower(), reply
    assert not [p for p in NOT_WRITTEN if p in raw.lower()], raw


@pytest.mark.parametrize("resend", [False, True], ids=["first_send", "resend"])
@pytest.mark.parametrize("shape", sorted(MALFORMED))
def test_an_ok_answer_with_no_reply_string_says_the_outcome_is_unknown(env, monkeypatch, shape, resend):
    scen = scenario("add_special_moment")
    text = env.text(scen.payload)

    def malformed(env, o, tool, m):
        handler = o._methods[tool]

        def answer(*a, **k):
            handler(*a, **k)  # the write is done (or replayed); only the answer is wrong
            return {"status": "ok", "result": MALFORMED[shape]}

        m.setitem(o._methods, tool, answer)

    with env.on() as o:
        home = env.home
        with monkeypatch.context() as m:
            if resend:
                sent = _lost_then(env, o, m, scen, malformed)
            else:
                malformed(env, o, scen.tool, m)
            raw = env.call(scen.tool, text)
    if resend:
        assert len(sent) == 2, sent
    assert _times_written(env, home, scen) == 1
    reply = json.loads(raw)
    assert (reply["status"], reply["tool"], reply["reason"]) == ("rejected", scen.tool, "owner_answer_malformed"), reply
    _assert_unknown(raw, reply)


@pytest.mark.parametrize("name", UNBUILDABLE)
def test_an_internal_error_after_the_commit_on_the_first_send_says_the_outcome_is_unknown(env, monkeypatch, name):
    scen = scenario(name)
    with env.on() as o:
        home = env.home
        handler = o._methods[scen.tool]

        def then_raise(*a, **k):
            handler(*a, **k)
            raise RuntimeError("cell-after-commit")

        with monkeypatch.context() as m:
            m.setitem(o._methods, scen.tool, then_raise)
            raw = on_call(env, o, scen.tool, env.text(scen.payload))
    assert _times_written(env, home, scen) == 1
    reply = json.loads(raw)
    assert reply["status"] == "rejected" and reply["reason"] == "internal_error", reply
    assert "cell-after-commit" in reply["detail"], reply
    _assert_unknown(raw, reply)


def test_a_client_answer_of_no_known_type_after_a_send_says_the_outcome_is_unknown(env, monkeypatch):
    scen = scenario("add_edge")
    with env.on():
        with monkeypatch.context() as m:
            m.setattr(env.ec, "write", lambda *a, **k: object())
            raw = env.call(scen.tool, env.text(scen.payload))
    reply = json.loads(raw)
    assert reply["status"] == "rejected" and reply["reason"] == "owner_answer_unusable", reply
    _assert_unknown(raw, reply)


@pytest.mark.parametrize("answer", ["unusable", "internal_error"])
def test_control_the_same_answers_to_the_ping_say_nothing_was_written(env, monkeypatch, answer):
    """No write was sent, so today's text is true."""
    scen = scenario("add_edge")
    with env.on():
        got = object() if answer == "unusable" else env.ec.Rejected("internal_error", "d", "r", request_id="x")
        with monkeypatch.context() as m:
            m.setattr(env.ec, "read", lambda *a, **k: got)
            reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    assert "nothing was written" in reply["error"], reply


# --- a reply that renders but cannot be serialised (#5437) -------------------------------------------------------


@pytest.mark.parametrize("replayed", [False, True], ids=["fresh", "replayed"])
def test_a_rendered_reply_that_cannot_be_serialised_says_it_is_committed(env, monkeypatch, replayed):
    scen = scenario("add_special_moment")
    text = env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-unserialisable"):
        home = env.home
        if replayed:
            assert "error" not in json.loads(on_call(env, o, scen.tool, text))
        with monkeypatch.context() as m:
            m.setattr(tool_writes(), "render", lambda *a, **k: {"status": {f"{PLANT}-a set"}})
            got = _answers(env, m)
            raw = on_call(env, o, scen.tool, text)
    reply = json.loads(raw)
    assert reply["status"] == "rejected" and reply["reason"] == "committed_reply_unbuildable", reply
    assert got[-1].commit == "committed", got[-1]
    assert "already committed" in reply["error"] and "TypeError" in reply["detail"], reply
    assert PLANT not in raw and not [p for p in NOT_WRITTEN if p in raw.lower()], raw
    assert _times_written(env, home, scen) == 1 and len(ledger_rows(home, scen.tool)) == 1


# --- a text that SQLite cannot encode -----------------------------------------------------------------------

#: What a cut-off emoji leaves in JSON: a high surrogate with no low one.
CUT = "cut off \ud83d"

CUT_TEXTS = [
    ("update_task_note", "engram_update_task",
     lambda i: {"task_id": i["task"], "new_status": "active", "note": CUT}),
    ("retype_edge_reason", "engram_retype_edge",
     lambda i: {**scenario("retype_edge_confidence").payload(i), "reason": CUT}),
    ("register_exemplar_note", "engram_register_exemplar",
     lambda i: {**scenario("register_exemplar").payload(i), "note": CUT}),
    ("update_lesson_nudge", "engram_update_lesson",
     lambda i: {"node_id": i["lesson"], "updates": {"scaffolding_nudge": CUT}}),
    ("update_lesson_reason", "engram_update_lesson",
     lambda i: {**scenario("update_lesson").payload(i), "reason": CUT}),
    ("lesson_incident_note", "engram_lesson_register_incident",
     lambda i: {**scenario("lesson_register_incident").payload(i), "note": CUT}),
    ("update_person_relation", "engram_update_person",
     lambda i: {"node_id": i["person"], "updates": {"relation": CUT}, "reason": CUT}),
    ("special_moment_description", "engram_add_special_moment",
     lambda i: {**scenario("add_special_moment").payload(i), "description": CUT}),
    ("deactivate_goal_reason", "engram_deactivate_goal", lambda i: {"goal_id": i["goal"], "reason": CUT}),
    ("activate_goal_reason", "engram_activate_goal", lambda i: {"goal_id": i["goal_paused"], "reason": CUT}),
]


@pytest.mark.parametrize("name,tool,payload", CUT_TEXTS, ids=[c[0] for c in CUT_TEXTS])
def test_a_text_ending_in_a_lone_surrogate_is_written_as_with_the_key_off(env, name, tool, payload):
    text = env.text(payload)
    assert "\\ud83d" in text
    home = env.arm()
    env.set_flag(False)
    off = json.loads(env.call(tool, text))
    assert "error" not in off, off
    off_rows = store_rows(home)
    with env.on() as o:
        on = json.loads(on_call(env, o, tool, text))
        assert on.get("status") == off.get("status") and "error" not in on, (off, on)
        assert store_rows(env.home) == off_rows


# --- the post-commit lock -----------------------------------------------------------------------------------

#: The owner drops a reply composed after its request deadline (5 s), so every answer must come before it.
ANSWER_WITHIN_S = 4.5


def _timed(env, tool, payload) -> "tuple[dict, float]":
    started = time.monotonic()
    reply = json.loads(env.call(tool, env.text(payload)))
    return reply, time.monotonic() - started


def test_a_call_with_nothing_to_run_after_commit_does_not_wait_for_the_lock(env):
    with env.on() as o:
        with o._tool_post_commit_lock:
            reply, took = _timed(env, "engram_update_task", scenario("update_task_note").payload)
        assert reply.get("status") == "updated" and "post_commit" not in reply, reply
        assert took < 1.0, took


def test_a_held_post_commit_lock_skips_the_step_and_says_the_write_committed(env):
    with env.on() as o:
        before = cache_bytes(env.home)
        with o._tool_post_commit_lock:
            reply, took = _timed(env, "engram_add_edge", scenario("add_edge").payload)
        assert reply.get("status") not in (None, "unavailable", "rejected") and "error" not in reply, reply
        assert reply["post_commit"]["status"] == "skipped", reply
        assert "write committed" in reply["post_commit"]["detail"], reply
        assert reply["cache_rebuild"]["status"] == "skipped", reply
        assert took < ANSWER_WITHIN_S, took
        assert cache_bytes(env.home) == before
        assert query(env.home, "SELECT 1 FROM edges WHERE source_id=? AND relation='exemplifies'",
                     (env.ids["o6"],))


def test_a_lock_freed_in_time_still_runs_the_step(env):
    with env.on() as o:
        o._tool_post_commit_lock.acquire()
        timer = threading.Timer(0.3, o._tool_post_commit_lock.release)
        timer.start()
        try:
            reply, _ = _timed(env, "engram_add_edge", scenario("add_edge").payload)
        finally:
            timer.join()
        assert "post_commit" not in reply and reply["cache_rebuild"].get("status") != "skipped", reply


def test_a_held_enactment_state_lock_stalls_neither_that_call_nor_the_next(env):
    fcntl = pytest.importorskip("fcntl")
    with env.on() as o:
        state = env.home / "principle-trigger-state.json"
        state.write_text(json.dumps({env.ids["cornerstone"]: {"enactments": 3}}), encoding="utf-8")
        fd = os.open(str(state) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            first, took_first = _timed(env, "engram_register_exemplar", scenario("register_exemplar").payload)
            second, took_second = _timed(env, "engram_update_task", scenario("update_task_note").payload)
        finally:
            os.close(fd)
        assert first.get("status") == "created", first
        assert first["post_commit"]["status"] == "skipped", first
        assert "write committed" in first["post_commit"]["detail"], first
        assert "enactment" in first["post_commit"]["detail"], first
        assert second.get("status") == "updated", second
        assert took_first < ANSWER_WITHIN_S and took_second < 1.0, (took_first, took_second)
        assert json.loads(state.read_text())[env.ids["cornerstone"]]["enactments"] == 3


def test_the_rebuilds_of_a_committed_refusal_do_not_wait_forever(env, caplog):
    refused = {"status": "rejected", "reason": "replayed_unreproducible", "detail": "d", "commit": "committed"}
    with env.on() as o:
        tw = tool_writes()
        done: list = []
        with o._tool_post_commit_lock:
            worker = threading.Thread(target=lambda: done.append(o._tool_write_finish(
                tw, env.lg.Entry("engram_add_edge", "rid", "d"), "{}", dict(refused))), daemon=True)
            worker.start()
            worker.join(ANSWER_WITHIN_S)
            assert done and not worker.is_alive()
        assert done[0]["commit"] == "committed" and done[0]["reason"] == refused["reason"], done
        assert "did not run" in caplog.text


# --- the read-back compares ---------------------------------------------------------------------------------


class ChangedAfterCommit:
    """The owner connection; after its first COMMIT another writer runs `sql` on the store."""

    def __init__(self, real, home, sql, args):
        self._real, self._home, self._sql, self._args, self.changed = real, home, sql, args, False

    def commit(self):
        self._real.commit()
        if not self.changed:
            self.changed = True
            other = sqlite3.connect(str(self._home / "knowledge.db"))
            try:
                assert other.execute(self._sql, self._args).rowcount == 1
                other.commit()
            finally:
                other.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("name,sql,key", [
    ("update_task_note", "UPDATE nodes SET metadata = '{}' WHERE id = ?", "task"),
    ("add_edge", "DELETE FROM edges WHERE source_id = ? AND relation = 'exemplifies'", "o6"),
])
def test_a_store_that_differs_after_the_commit_is_not_durable(env, name, sql, key):
    scen = scenario(name)
    with env.on() as o:
        proxy = ChangedAfterCommit(o._owner_conn, env.home, sql, (env.ids[key],))
        o._owner_conn = proxy
        try:
            reply = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
        finally:
            o._owner_conn = proxy._real
        assert proxy.changed
        assert reply.get("status") == VERDICTS["not_durable"], reply
        assert [r["verdict"] for r in ledger_rows(env.home, scen.tool)] == ["not_durable"]
