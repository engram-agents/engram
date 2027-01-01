"""S-4.2 cells, part 2 (#5449): what the agent sees from the server, `focus_via_owner` ON against OFF.

Written BEFORE the implementation. A flag-ON cell first asserts that the owner was asked, so it cannot pass on a
server that ignores the flag.
"""
from __future__ import annotations

import json

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FakeOwner, OpenSpy, all_keys, asked_owner, execute, leaf_paths, ledger_rows, normalised,
                          served, store_rows)
from _s41_harness import scenario as s41_scenario
from _s42_harness import (CONVERGES, LIST, NOOPS, PLANT, REFUSED, S41_FLAG_KEY, SCENARIOS,
                          SETS, FocusEnv, focus_state, scenario)

pytestmark = requires_linux_owner

WRITES = [(s.name, s.tool, s.payload) for s in SCENARIOS]


@pytest.fixture(scope="module")
def env():
    e = FocusEnv()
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


def off_run(env, tool, text):
    """(normalised reply, store rows) of one flag-OFF call on a fresh copy."""
    home = env.arm()
    env.set_flag(ABSENT)
    reply = env.call(tool, text)
    return normalised(reply, home), store_rows(home)


# --- controls: flag OFF and the two keys ----------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_control_flag_off_never_asks_the_owner(env, scen):
    """CONTROL. Key absent or false, an owner up: the owner is asked nothing, no ledger row."""
    replies = []
    for value in (ABSENT, False):
        home = env.arm()
        env.set_flag(value)
        with env.owner() as o:
            replies.append(normalised(env.call(scen.tool, env.text(scen.payload)), home))
            assert served(o) == [], served(o)
        assert ledger_rows(home, scen.tool) == []
    assert replies[0] == replies[1] and "error" not in json.loads(replies[0]), replies[0]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_control_the_updates_key_does_not_move_a_focus_tool(env, scen):
    """CONTROL. Mutant: the focus tools put behind `updates_via_owner`."""
    env.arm()
    env.set_flag(True, S41_FLAG_KEY)
    with env.owner() as o:
        reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
        assert served(o) == [], served(o)
    assert "error" not in reply, reply


def test_control_the_focus_key_does_not_move_an_s41_tool(env):
    """CONTROL. Mutant: one key moving both units."""
    scen = s41_scenario("update_task")
    env.arm()
    env.set_flag(True)
    with env.owner() as o:
        reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
        assert served(o) == [], served(o)
    assert "error" not in reply, reply


@pytest.mark.parametrize("name,tool,payload", WRITES + NOOPS, ids=[w[0] for w in WRITES + NOOPS])
def test_control_two_flag_off_copies_end_equal_under_the_normalisation(env, name, tool, payload):
    """CONTROL for cell 3a's instrument."""
    text = env.text(payload)
    assert off_run(env, tool, text) == off_run(env, tool, text)


@pytest.mark.parametrize("tool,payload", [
    ("engram_focus", {"node_ids": "x"}),
    ("engram_unfocus", {"node_ids": "x", "nope": 1}),
    ("engram_focus_save", {}),
    ("engram_focus_load", {"name": "a", "nope": 1}),
    ("engram_focus_swap", {"load": "a"}),
    ("engram_focus_delete_set", {}),
])
def test_control_a_wrapper_refusal_is_the_same_on_and_off(env, tool, payload):
    """CONTROL (green today, must stay green): the server wrapper's own field refusals."""
    text = json.dumps(payload)
    off = off_run(env, tool, text)
    with env.on():
        home = env.home
        before = store_rows(home)
        on = env.call(tool, text)
        assert normalised(on, home) == off[0] and "error" in json.loads(on)
        assert store_rows(home) == before


# --- 3a ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name,tool,payload", WRITES + NOOPS, ids=[w[0] for w in WRITES + NOOPS])
def test_3a_flag_off_and_flag_on_end_with_equal_stores_and_replies(env, name, tool, payload):
    text = env.text(payload)
    off_reply, off_store = off_run(env, tool, text)
    with env.on() as o:
        home = env.home
        on = on_call(env, o, tool, text)
    assert normalised(on, home) == off_reply
    assert store_rows(home) == off_store


@pytest.mark.parametrize("flag", [False, True], ids=["off", "on"])
def test_swap_with_a_missing_target_writes_nothing_and_answers_as_today(env, flag):
    """The body calls `rollback()`, which a lent connection refuses with an exception. On both key settings:
    today's reply, nothing written, no ledger row. Mutants: the exception escaping as an error of its own; the
    save half committed."""
    text = json.dumps({"save_as": "epsilon", "load": "nope"})
    expected = {"status": "error",
                "error": "Load target set 'nope' does not exist. No changes made."}
    home = env.arm()
    env.set_flag(flag)
    before = store_rows(home)
    with env.owner() as o:
        o.seen.clear()
        reply = json.loads(env.call("engram_focus_swap", text))
        if flag:
            asked_owner(o, "engram_focus_swap")
    assert reply == expected, reply
    assert store_rows(home) == before and ledger_rows(home, "engram_focus_swap") == []


def test_the_focus_sets_cap_refuses_the_same_on_and_off(env):
    """`focus.focus_sets_cap` from config.json: a new set past the cap is refused on both paths; `focus_swap`
    does not apply the cap today and still does not."""
    for tool, payload, refused in (("engram_focus_save", {"name": "epsilon"}, True),
                                   ("engram_focus_save", {"name": "alpha", "overwrite": True}, False),
                                   ("engram_focus_swap", {"save_as": "epsilon"}, False)):
        replies = []
        for flag in (False, True):
            home = env.arm()
            env.set_flag(flag)
            cfg = json.loads((home / "config.json").read_text())
            cfg["focus"] = {"focus_sets_cap": 1}
            (home / "config.json").write_text(json.dumps(cfg))
            with env.owner() as o:
                o.seen.clear()
                replies.append(json.loads(env.call(tool, json.dumps(payload))))
                if flag:
                    asked_owner(o, tool)
        assert replies[0] == replies[1], (tool, replies)
        assert ("error" in replies[0]) is refused, replies[0]


# --- request ids and replay -----------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_the_server_sends_exactly_payload_and_a_fresh_request_id(env, scen):
    """Mutant: an id derived from the payload."""
    text = env.text(scen.payload)
    ids = []
    for _ in range(2):
        with env.on() as o:
            on_call(env, o, scen.tool, text)
            sent = o.seen[-1][1]
        assert set(sent) == {"payload_json", "request_id"} and sent["payload_json"] == text, sent
        assert isinstance(sent["request_id"], str) and 0 < len(sent["request_id"].encode()) <= 128
        ids.append(sent["request_id"])
    assert ids[0] != ids[1]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_a_lost_ack_is_retried_with_the_same_id_and_writes_once(env, scen):
    """Mutant: a retry with a fresh id (`focus_swap` would save the loaded set over the first save)."""
    text = env.text(scen.payload)
    off_reply, off_store = off_run(env, scen.tool, text)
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
    assert normalised(reply, home) == off_reply
    assert store_rows(home) == off_store and len(ledger_rows(home, scen.tool)) == 1


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_0_a_replay_answers_the_same_reply_unmarked_and_changes_nothing(env, scen):
    text = env.text(scen.payload)
    with env.on() as o, env.pinned_request_id("cell-replay"):
        home = env.home
        fresh = on_call(env, o, scen.tool, text)
        store, rows = store_rows(home), ledger_rows(home, scen.tool)
        replay = on_call(env, o, scen.tool, text)
    assert len(rows) == 1, rows
    assert replay == fresh
    assert not all_keys(json.loads(replay)) & {"duplicate", "replayed", "verdict"}, replay
    assert store_rows(home) == store and ledger_rows(home, scen.tool) == rows


def test_a_replayed_swap_does_not_overwrite_the_saved_set(env):
    """The first run saves (o4, o5) as `epsilon` and loads `alpha`; then the focus list changes, which clears
    `active_set_name` (so the coming repeat refusal would not fire either). A second RUN would save the changed
    list over `epsilon`. The replay writes nothing and gives the ORIGINAL reply."""
    i, scen = env.ids, scenario("swap_two")
    text = env.text(scen.payload)
    with env.on() as o:
        home = env.home
        with env.pinned_request_id("cell-swap"):
            fresh = on_call(env, o, scen.tool, text)
        assert focus_state(home)["sets"]["epsilon"][0] == sorted([i["o4"], i["o5"]])
        on_call(env, o, "engram_focus", json.dumps({"node_ids": i["o6"], "reason": "change"}))
        state = focus_state(home)
        with env.pinned_request_id("cell-swap"):
            replay = on_call(env, o, scen.tool, text)
    assert replay == fresh and focus_state(home) == state


def test_control_a_second_swap_after_a_list_change_does_overwrite_the_saved_set(env):
    """CONTROL: the hazard the cell above guards against (two agent calls, key OFF). This case is left open by
    the ruling, so it holds with and without the repeat refusal."""
    i, scen = env.ids, scenario("swap_two")
    home = env.arm()
    env.set_flag(ABSENT)
    env.call(scen.tool, env.text(scen.payload))
    env.call("engram_focus", json.dumps({"node_ids": i["o6"], "reason": "change"}))
    env.call(scen.tool, env.text(scen.payload))
    assert focus_state(home)["sets"]["epsilon"][0] == sorted([i["o0"], i["o1"], i["o6"]])


@pytest.mark.parametrize("flag", [False, True], ids=["off", "on"])
def test_an_immediate_repeat_of_a_two_name_swap_is_refused(env, flag):
    """What makes the two-name swap refused-if-landed. Its failure text relies on this."""
    text = env.text(scenario("swap_two").payload)
    home = env.arm()
    env.set_flag(flag)
    with env.owner() as o:
        env.call("engram_focus_swap", text)
        store = store_rows(home)
        o.seen.clear()
        reply = json.loads(env.call("engram_focus_swap", text))
        if flag:
            asked_owner(o, "engram_focus_swap")
    assert "error" in reply, reply
    assert store_rows(home) == store


def test_a_replayed_load_does_not_count_the_load_again(env):
    """The replay arrives after another set was loaded: no count, no switch back."""
    scen = scenario("load_other")
    text = env.text(scen.payload)
    with env.on() as o:
        home = env.home
        with env.pinned_request_id("cell-load"):
            fresh = on_call(env, o, scen.tool, text)
        on_call(env, o, scen.tool, env.text(scen.other))
        state = focus_state(home)
        assert state["sets"]["alpha"][1] == 1 and state["active"] == "beta", state
        with env.pinned_request_id("cell-load"):
            replay = on_call(env, o, scen.tool, text)
    assert replay == fresh and focus_state(home) == state


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin2_the_ledger_row_holds_no_free_text(env, scen):
    """No `reason`, no `description`. Mutant: storing the whole reply (focus echoes `reason`)."""
    with env.on() as o:
        home = env.home
        on_call(env, o, scen.tool, env.text(scen.payload))
    rows = ledger_rows(home, scen.tool)
    assert len(rows) == 1, f"no ledger row for {scen.tool}"
    assert PLANT not in repr(rows[0]), rows[0]
    assert rows[0]["reply"] is not None and len(rows[0]["reply"]) <= env.lg.LEDGER_REPLY_CAP_BYTES


def test_pin2_a_focus_reply_carries_the_reason_fresh_and_replayed(env):
    """Rendered from the call's own params; the row holds no copy."""
    scen = scenario("focus_new")
    with env.on() as o, env.pinned_request_id("cell-reason"):
        fresh = on_call(env, o, scen.tool, env.text(scen.payload))
        replay = on_call(env, o, scen.tool, env.text(scen.payload))
        home = env.home
    assert json.loads(fresh)["reason"] == json.loads(replay)["reason"] == f"{PLANT}-reason"
    assert replay == fresh and PLANT not in repr(ledger_rows(home, scen.tool))


@pytest.mark.parametrize("tool,payload", [
    ("engram_focus_save", {"name": "zz-sentinel-new"}),
    ("engram_focus_load", {"name": "zz-sentinel-set", "if_active": "overwrite"}),
    ("engram_focus_swap", {"save_as": "zz-sentinel-new", "load": "zz-sentinel-set"}),
    ("engram_focus_delete_set", {"name": "zz-sentinel-set"}),
])
def test_pin2_a_set_name_the_caller_passed_stays_out_of_the_row(env, tool, payload):
    """The security read asks for reason, description AND name to be absent from every column."""
    with env.on() as o, env.pinned_request_id("cell-name"):
        home = env.home
        execute(home, "UPDATE focus_sets SET name = 'zz-sentinel-set' WHERE name = 'alpha'")
        fresh = on_call(env, o, tool, json.dumps(payload))
        replay = on_call(env, o, tool, json.dumps(payload))
    rows = ledger_rows(home, tool)
    assert len(rows) == 1 and "zz-sentinel" not in repr(rows), rows
    assert replay == fresh and "zz-sentinel" in fresh, (fresh, replay)


@pytest.mark.parametrize("tool", ["engram_focus", "engram_unfocus"])
def test_pin2_an_unknown_id_is_caller_text_and_stays_out_of_the_row(env, tool):
    """`missing` hands back whatever the caller sent as an id, so it is free text. It stays out of the row and
    the replay still answers with it. Mutant: storing `missing` as ids."""
    nid = env.ids["o4" if tool == "engram_unfocus" else "o6"]
    payload = {"node_ids": f"{nid},{PLANT} this is a sentence and not an id"}
    if tool == "engram_focus":
        payload["reason"] = f"{PLANT}-reason"
    with env.on() as o, env.pinned_request_id("cell-missing"):
        home = env.home
        fresh = on_call(env, o, tool, json.dumps(payload))
        replay = on_call(env, o, tool, json.dumps(payload))
    rows = ledger_rows(home, tool)
    assert len(rows) == 1 and PLANT not in repr(rows), rows
    assert replay == fresh and PLANT in json.dumps(json.loads(fresh)["missing"]), replay


def test_k_a_long_list_of_unknown_ids_still_replays(env):
    """Cell 0 (k): the reply is far over the ledger's reply cap; the replay is never `replayed_unreproducible`."""
    payload = {"node_ids": ",".join([env.ids["o6"]] + [f"no-such-{n}-{'x' * 40}" for n in range(400)]),
               "reason": "cap"}
    with env.on() as o, env.pinned_request_id("cell-long"):
        fresh = on_call(env, o, "engram_focus", json.dumps(payload))
        replay = on_call(env, o, "engram_focus", json.dumps(payload))
    assert len(fresh) > env.lg.LEDGER_REPLY_CAP_BYTES and replay == fresh, replay[:400]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin2_the_digest_is_over_the_params_without_the_id(env, scen):
    text = env.text(scen.payload)
    with env.on() as o:
        on_call(env, o, scen.tool, text)
        home = env.home
    assert [r["params_digest"] for r in ledger_rows(home, scen.tool)] == [env.lg.params_digest({"payload_json": text})]


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_d_the_same_id_with_other_params_is_request_id_reused(env, scen):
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
    """The body's own refusal: equal on both paths, nothing written, no row, and the SAME id with a good payload
    then runs. Mutant: 'insert the id, then write'."""
    off_reply, _ = off_run(env, scen.tool, env.text(scen.refused))
    assert "error" in json.loads(off_reply), off_reply
    with env.on() as o, env.pinned_request_id("cell-refused"):
        home = env.home
        store = store_rows(home)
        on = on_call(env, o, scen.tool, env.text(scen.refused))
        assert normalised(on, home) == off_reply
        assert store_rows(home) == store and ledger_rows(home, scen.tool) == []
        retry = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert "error" not in retry and retry.get("status") not in ("rejected", "unavailable"), retry
    assert len(ledger_rows(home, scen.tool)) == 1


# --- 3b, 4, 5 ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_3b_zero_direct_opens_on_a_fresh_call_and_a_replay(env, monkeypatch, scen):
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


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_4_owner_down_is_unavailable_and_nothing_is_read_or_written(env, monkeypatch, scen):
    """NAMED MUTANT 'fall back to direct when nothing is listening'."""
    home = env.arm()
    env.set_flag(True)
    store = store_rows(home)
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    opened = list(spy.records)
    assert reply.get("status") == "unavailable", reply
    for key in ("agent_steps", "human_steps"):
        assert reply.get(key) and all(isinstance(s, str) and s.strip() for s in reply[key]), (key, reply)
    assert opened == [], opened
    assert store_rows(home) == store
    human = " ".join(reply["human_steps"])
    assert "engramd.focus_via_owner" in reply["error"], reply["error"]
    assert "engramd.focus_via_owner" in human, human
    assert "updates_via_owner" not in reply["error"], reply["error"]
    assert "updates_via_owner" not in human, human


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_5_an_owner_that_refuses_is_rejected_with_its_reason(env, monkeypatch, scen):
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


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin5_an_owner_of_another_store_gets_no_op(env, fake, monkeypatch, scen):
    home = env.arm()
    env.set_flag(True)
    store = store_rows(home)
    owner = fake({"contract_version": env.ec.CONTRACT_VERSION,
                  "store_path": str(env.base / "elsewhere" / "knowledge.db")})
    spy = OpenSpy(env, monkeypatch)
    reply = json.loads(env.call(scen.tool, env.text(scen.payload)))
    opened = list(spy.records)
    assert reply.get("status") == "rejected", reply
    assert owner.methods() == ["ping"], owner.methods()
    assert opened == [] and store_rows(home) == store


# --- the committed-but-unverified shapes (failure shape a, d) --------------------------------------------------

#: per class: phrases the error must hold, and phrases of another class it must not hold.
PHRASES = {
    REFUSED: (("first write landed",), ("do not retry", "re-applying is safe", "second entry")),
    CONVERGES: (("re-applying is safe",), ("do not retry", "first write landed", "second entry")),
}
#: The ruled texts that differ from the plain class text, by scenario.
TWO_NAME_SWAP = (("first write landed", "before you change the focus list", "read it back first", SETS, LIST),
                 ("re-applying is safe", "second entry"))
#: `focus_save` with overwrite and `focus_load` with overwrite converge only if nothing changed in between.
READ_FIRST = (("read it back first",), ("do not retry", "first write landed", "second entry"))
#: Saving the current list again under the same name (swap, no load or same name): the ruling says nothing, so
#: either converging sentence is accepted.
EITHER = ("swap_no_load", "swap_same_name")


def _phrases(scen, ids):
    payload = scen.payload(ids)
    if scen.tool == "engram_focus_swap" and scen.cls == REFUSED:
        return TWO_NAME_SWAP
    if payload.get("overwrite") is True or payload.get("if_active") == "overwrite":
        return READ_FIRST
    return PHRASES[scen.cls]


#: the read tool each op's text names (focus_swap names both, above).
NAMED_READ = {"engram_focus": LIST, "engram_unfocus": LIST, "engram_focus_save": SETS, "engram_focus_load": LIST,
              "engram_focus_delete_set": SETS}
VERDICTS = {"indeterminate": "durability_indeterminate", "not_durable": "failed_not_durable"}


def _values(reply):
    return {v.strip() if isinstance(v, str) else v for _, v in leaf_paths(reply)}


@pytest.mark.parametrize("verdict", sorted(VERDICTS))
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_a_an_unverified_write_answers_with_the_failure_shape(env, monkeypatch, scen, verdict):
    """Status, subject, attempted values, durability, and the class's remedy with the op's read tool. Never a
    success reply. Mutants: the wrong class (only that cell goes red); the success reply passed through."""
    with env.on() as o:
        monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", lambda self, *a, **k: verdict)
        reply = json.loads(on_call(env, o, scen.tool, env.text(scen.payload)))
    assert reply.get("status") == VERDICTS[verdict], reply
    assert reply["durability"]["readback"] == verdict, reply
    values = _values({k: v for k, v in reply.items() if k not in ("error", "durability", "status")})
    for value in scen.subject(env.ids).values():
        assert value in values, (value, reply)
    for alternatives in scen.attempted:
        assert any(a in values for a in alternatives), (alternatives, reply)
    error = reply["error"].lower()
    wanted, unwanted = _phrases(scen, env.ids)
    if scen.name in EITHER:
        assert "re-applying is safe" in error or "read it back first" in error, reply["error"]
        wanted = ()
    for phrase in wanted:
        assert phrase.lower() in error, (phrase, reply["error"])
    for phrase in unwanted:
        assert phrase not in error, (phrase, reply["error"])
    if scen.tool in NAMED_READ:
        assert NAMED_READ[scen.tool] in reply["error"], reply["error"]
    assert "request_id" not in json.dumps(reply), reply
    assert " edge" not in error and " goal" not in error, "the remedy of an edge or goal tool"


# --- what the agent sees when the stored letters are wrong (#5473) -------------------------------------------------


@pytest.mark.parametrize("tool,payload,key", [
    ("engram_focus", lambda i: {"node_ids": f"{i['o6']},{i['o4']}", "reason": "r"}, "focused"),
    ("engram_unfocus", lambda i: {"node_ids": f"{i['o4']},{i['o0']}"}, "released"),
], ids=["focus", "unfocus"])
def test_a_replay_with_a_stored_letter_missing_tells_the_agent_the_write_is_committed(env, tool, payload, key):
    """Wrong build: a shortened list in a reply that reads as a success."""
    text = env.text(payload)
    with env.on() as o, env.pinned_request_id("cell-letters-server"):
        home = env.home
        assert json.loads(on_call(env, o, tool, text))["status"] == "ok"
        [row] = ledger_rows(home, tool)
        [(column, held)] = [(c, v) for c, v in row.items() if isinstance(v, str) and '"$ids"' in v]
        stored = json.loads(held)
        stored["result"]["form"]["$ids"] = stored["result"]["form"]["$ids"][:-1]
        execute(home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?", (json.dumps(stored), tool))
        store = store_rows(home)
        replay = on_call(env, o, tool, text)
    said = json.loads(replay)
    assert said["status"] == "rejected" and said["reason"] == "committed_reply_unbuildable", said
    assert "the write is already committed" in said["error"], said
    assert key not in replay, replay
    assert store_rows(home) == store
