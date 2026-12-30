"""S-4.2 cells, part 1 (#5449): the registries and the owner itself, on the wire.

Written BEFORE the implementation. The names asserted here are listed in `_s42_harness`.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FIELD_CLASS_NAMES, SRC, execute, integrity_ok, leaf_paths, ledger_rows, path_matches,
                          query, store_rows, tool_writes, wire)
from _s42_harness import (CONVERGES, EXPECTED, FLAG_KEY, LIST, NOOPS, REFUSED, SCENARIOS,
                          SETS, FocusEnv, focus_state, scenario)
from test_s41_owner_5437 import killed_call, params, send, with_fault


@pytest.fixture(scope="module")
def env():
    e = FocusEnv()
    try:
        yield e
    finally:
        e.close()


# --- the flag (control) ---------------------------------------------------------------------------------------


def test_control_the_focus_flag_is_off_by_default(tmp_path):
    """CONTROL. Mutant: adding the key to DEFAULT_ON."""
    import engramd_owner_flags as flags

    assert FLAG_KEY not in flags.DEFAULT_ON
    config = tmp_path / "config.json"
    assert flags.flag_on(FLAG_KEY, config) is False
    config.write_text("{not json")
    assert flags.flag_on(FLAG_KEY, config) is False


# --- the fixture (controls) -------------------------------------------------------------------------------------


def test_control_the_fixture_has_the_focus_state_the_scenarios_assume(env):
    i, state = env.ids, focus_state(env.arm())
    assert state["focused"] == sorted([i["o4"], i["o5"]]) and state["active"] == "gamma", state
    assert set(state["sets"]) == {"alpha", "beta", "gamma", "delta"}


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_control_every_scenario_writes_and_every_refusal_does_not(env, scen):
    """CONTROL (flag OFF): the payload succeeds and changes the store, `other` succeeds, `refused` answers an
    error and changes nothing."""
    for which in ("payload", "other", "refused"):
        home = env.arm()
        env.set_flag(ABSENT)
        before = store_rows(home)
        reply = json.loads(env.call(scen.tool, env.text(getattr(scen, which))))
        if which == "refused":
            assert "error" in reply, reply
            assert store_rows(home) == before
        else:
            assert "error" not in reply, (which, reply)
            assert store_rows(home) != before, which


# --- registries (generated) ---------------------------------------------------------------------------------


def test_the_focus_registry_names_exactly_the_six_tools():
    assert set(tool_writes().FOCUS_WRITES) == EXPECTED


def test_the_owner_write_methods_named_for_tools_are_the_two_registries(env):
    """Generated: an op added to the owner and not to a registry, or the reverse, fails. NOTE: the S-4.1 cell
    `test_the_registries_cover_the_recording_ops_of_this_unit` compares the same set with TOOL_WRITES alone, so
    it has to be widened in the same change that adds these ops."""
    tw = tool_writes()
    named = {m for m in env.eo.WRITE_METHODS if m.startswith("engram_")}
    assert named == set(tw.TOOL_WRITES) | set(tw.FOCUS_WRITES) | set(tw.CREATE_WRITES)


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_pin1_every_op_is_a_recording_write_method_with_a_minimal_form(env, tool):
    assert tool in env.eo.WRITE_METHODS, f"{tool} is not in the owner's WRITE_METHODS"
    assert tool in env.lg.RECORDING_OPS, f"{tool} is not a recording op"
    assert tool in env.lg.MINIMAL_FORMS, f"{tool} has no minimal reply form"
    env.arm()
    with env.owner() as o:
        assert tool in o._methods and o._method_kinds.get(tool) == "write"


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_b_the_retry_class_is_decided_from_the_payload(env, scen):
    """Failure-shape cell b and the issue's table. `swap_same_name` pads one name: the body strips, so the two
    names are equal. Mutants: one class per tool whatever the payload; comparing the names unstripped."""
    tw = tool_writes()
    assert scen.tool in tw.RETRY_CLASSES, scen.tool
    assert tw.retry_class(scen.tool, scen.payload(env.ids)) == scen.cls
    read_tool = tw.READ_TOOLS[scen.tool]
    assert read_tool in (LIST, SETS) and callable(getattr(env.srv, read_tool, None)), read_tool


@pytest.mark.parametrize("payload,cls", [
    ({"name": "a"}, REFUSED),
    ({"name": "a", "overwrite": False}, REFUSED),
    ({"name": "a", "overwrite": True}, CONVERGES),
])
def test_b_focus_save_has_two_classes(payload, cls):
    assert tool_writes().retry_class("engram_focus_save", payload) == cls


@pytest.mark.parametrize("payload,cls", [
    ({"save_as": "a"}, CONVERGES),
    ({"save_as": "a", "load": ""}, CONVERGES),
    ({"save_as": "a", "load": "a"}, CONVERGES),
    ({"save_as": " a", "load": "a "}, CONVERGES),
    ({"save_as": "a", "load": "b"}, REFUSED),
])
def test_b_focus_swap_has_two_classes(payload, cls):
    assert tool_writes().retry_class("engram_focus_swap", payload) == cls


@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_every_reply_field_has_one_declared_class(env, tool):
    """Every leaf of every success reply is covered by a declared class. Mutant: an undeclared field."""
    declared = tool_writes().REPLY_FIELDS[tool]
    assert declared and set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    undeclared = set()
    for name, t, payload in [(s.name, s.tool, s.payload) for s in SCENARIOS] + NOOPS:
        if t != tool:
            continue
        env.arm()
        env.set_flag(ABSENT)
        for path, _value in leaf_paths(json.loads(env.call(t, env.text(payload)))):
            if not any(path_matches(p, path) for p in declared):
                undeclared.add(path)
    assert not undeclared, sorted(undeclared)


# --- the wire -------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("bad", ["extra_key", "no_request_id", "empty_request_id", "long_request_id",
                                 "payload_not_str"])
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin2_bad_params_are_refused_and_leave_no_row(env, scen, bad):
    env.arm()
    with env.owner() as o:
        home, rid = env.home, "cell-bad"
        before = store_rows(home)
        p = params(env, scen, rid)
        if bad == "extra_key":
            p["caller"] = "someone"
        elif bad == "no_request_id":
            del p["request_id"]
        elif bad == "empty_request_id":
            p["request_id"] = ""
        elif bad == "long_request_id":
            p["request_id"] = "r" * 129
        else:
            p["payload_json"] = {"name": "x"}
        refused = wire(o, scen.tool, p, rid)
        assert refused["status"] == "rejected" and refused["reason"] != "unknown_operation", refused
        assert store_rows(home) == before and ledger_rows(home, scen.tool) == []
        assert send(env, o, scen, rid)["status"] == "ok"


@requires_linux_owner
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_0_a_replay_on_the_wire_is_marked_and_verdict_durable(env, scen):
    env.arm()
    with env.owner() as o:
        fresh = send(env, o, scen, "cell-wire")
        replay = send(env, o, scen, "cell-wire")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay


# --- the transaction ------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_the_write_lock_is_taken_before_the_first_read_and_commits_once(env, scen):
    """`BEGIN IMMEDIATE` before the body's first read; every write, the ledger row included, before the one
    COMMIT. Mutant: a body commit that really commits."""
    env.arm()
    seen: list = []
    with env.owner() as o:
        o._owner_conn.set_trace_callback(seen.append)
        reply = send(env, o, scen, "cell-trace")
        o._owner_conn.set_trace_callback(None)
    assert reply["status"] == "ok", reply
    sql = [" ".join(s.split()) for s in seen if not s.startswith("--")]
    begin = next((n for n, s in enumerate(sql) if s.upper().startswith("BEGIN IMMEDIATE")), None)
    assert begin is not None, sql
    assert not [s for s in sql[:begin] if " nodes" in s or " focus_" in s], sql[:begin]
    commit = next(n for n in range(begin, len(sql)) if sql[n].upper().startswith("COMMIT"))
    writes = [n for n, s in enumerate(sql)
              if s.split()[0].upper() in ("INSERT", "UPDATE", "DELETE", "REPLACE")
              and any(t in s for t in (" nodes", " focus_sets", " focus_state", " edit_history"))
              or s.startswith("INSERT INTO owner_write_ledger")]
    ledger = [n for n, s in enumerate(sql) if s.startswith("INSERT INTO owner_write_ledger")]
    assert ledger and all(begin < n < commit for n in writes), [(n, sql[n][:60]) for n in writes] + [begin, commit]


@requires_linux_owner
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_2_a_fault_at_each_statement_leaves_the_store_as_it_was(env, scen):
    """Cell 2. Mutant: a body whose first half commits on its own (focus_swap saves, then loads)."""
    env.arm()
    with env.owner() as o:
        home = env.home
        before = store_rows(home)
        for n in range(1, 300):
            proxy = with_fault(o, at=n)
            try:
                reply = send(env, o, scen, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
            if proxy.fired is None:
                assert reply["status"] == "ok", reply
                assert n > 3, f"only {n - 1} statements seen"
                return
            assert reply["status"] != "ok", (n, proxy.fired, reply)
            assert store_rows(home) == before, (n, proxy.fired)
            assert integrity_ok(home) and ledger_rows(home, scen.tool) == [], (n, proxy.fired)
        raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_2_a_failed_commit_leaves_the_store_as_it_was(env, scen):
    env.arm()
    with env.owner() as o:
        home = env.home
        before = store_rows(home)
        proxy = with_fault(o, fail_commit=True)
        try:
            reply = send(env, o, scen, "cell-commit")
        finally:
            o._owner_conn = proxy._real
        assert reply["status"] != "ok" and proxy.fired == "COMMIT", (reply, proxy.fired)
        assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


@requires_linux_owner
@pytest.mark.parametrize("name", ["focus_new", "save_new", "load_other", "swap_two", "swap_over_saved",
                                  "delete_active"])
def test_a_owner_killed_after_commit_then_retried_applies_once(env, name):
    """Cell 0 (a) in a real owner process. For `swap_two` a second run would save the LOADED set over the first
    save; for `load_other` it would count the load twice."""
    scen = scenario(name)
    home = env.arm()
    before = store_rows(home)
    killed_call(env, "after_commit", scen, "cell-kill")
    applied, state = store_rows(home), focus_state(home)
    assert applied != before, "the write did not commit before the kill"
    with env.owner() as o:
        reply = send(env, o, scen, "cell-kill")
    assert store_rows(home) == applied and focus_state(home) == state
    assert len(ledger_rows(home, scen.tool)) == 1
    assert reply.get("commit") == "committed_unverified", reply


# --- the cap is read from the owner's own home ---------------------------------------------------------------

_CHILD = """
import sys, time
sys.path.insert(0, sys.argv[1])
import engramd_owner as eo
owner = eo.EngramdOwner(sys.argv[2])
owner.start(install_signal_handlers=False)
print("ready", flush=True)
time.sleep(60)
"""


def _set_cap(home, cap):
    path = home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("focus", {})["focus_sets_cap"] = cap
    path.write_text(json.dumps(cfg), encoding="utf-8")


@requires_linux_owner
def test_the_owner_reads_the_focus_sets_cap_of_the_store_it_serves(env, tmp_path):
    """A child owner whose ENGRAM_HOME names ANOTHER home with a large cap still applies the served home's cap.
    Mutant: the cap read from the process's ENGRAM_HOME."""
    scen = scenario("save_new")
    home = env.arm()
    _set_cap(home, 1)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _set_cap(decoy, 999)
    before = store_rows(home)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(home)],
                            env=dict(os.environ, ENGRAM_HOME=str(decoy)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(home)})
        answer = send(env, target, scen, "cell-cap")
    finally:
        proc.kill()
        proc.wait(timeout=20)
    assert answer["status"] == "ok", answer
    assert "Focus-sets cap (1) reached" in json.loads(answer["result"]["reply"])["error"], answer
    assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


@requires_linux_owner
def test_the_owner_ignores_a_smaller_cap_in_another_home(env, tmp_path):
    """The reverse direction: served home cap=10, the process's ENGRAM_HOME cap=1. The save succeeds."""
    scen = scenario("save_new")
    home = env.arm()
    _set_cap(home, 10)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _set_cap(decoy, 1)
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(home)],
                            env=dict(os.environ, ENGRAM_HOME=str(decoy)), stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(home)})
        answer = send(env, target, scen, "cell-cap-reverse")
    finally:
        proc.kill()
        proc.wait(timeout=20)
    assert answer["status"] == "ok", answer
    assert json.loads(answer["result"]["reply"])["status"] == "ok", answer
    assert "epsilon" in focus_state(home)["sets"]


@requires_linux_owner
def test_a_malformed_config_gives_the_default_cap_on_both_paths(env):
    """Ten sets exist and config.json is unreadable: the default cap (10) refuses, with one text on both paths."""
    scen = scenario("save_new")
    replies = []
    for path in ("direct", "owner"):
        home = env.arm()
        for n in range(6):
            execute(home, "INSERT INTO focus_sets (name, node_ids, description, created_at, load_count) "
                          "VALUES (?, '[]', '', '2026-01-01T00:00:00+00:00', 0)", (f"extra{n}",))
        before = store_rows(home)
        if path == "direct":
            (home / "config.json").write_text("{not json")
            replies.append(json.loads(env.call(scen.tool, env.text(scen.payload))))
        else:
            with env.owner() as o:
                (home / "config.json").write_text("{not json")
                answer = send(env, o, scen, "cell-malformed")
            assert answer["status"] == "ok", answer
            replies.append(json.loads(answer["result"]["reply"]))
        assert store_rows(home) == before, path
    assert "Focus-sets cap (10) reached" in replies[0]["error"], replies[0]
    assert replies[1] == replies[0]


# --- which outcomes write ---------------------------------------------------------------------------------------

#: (name, tool, payload, writes, reply status)
OUTCOMES = [
    ("focus_new", "engram_focus", lambda i: {"node_ids": i["o6"], "reason": "r"}, True, "ok"),
    ("focus_all_missing", "engram_focus", lambda i: {"node_ids": "no-such-node", "reason": "r"}, False, "ok"),
    ("unfocus_one", "engram_unfocus", lambda i: {"node_ids": i["o4"]}, True, "ok"),
    ("unfocus_all_already", "engram_unfocus", lambda i: {"node_ids": i["o0"]}, False, "ok"),
    ("save_created", "engram_focus_save", lambda i: {"name": "epsilon"}, True, "ok"),
    ("save_overwritten", "engram_focus_save", lambda i: {"name": "alpha", "overwrite": True}, True, "ok"),
    ("save_exists", "engram_focus_save", lambda i: {"name": "alpha"}, False, "error"),
    ("load_ok", "engram_focus_load", lambda i: {"name": "alpha", "if_active": "overwrite"}, True, "ok"),
    ("load_already_active", "engram_focus_load", lambda i: {"name": "gamma"}, True, "already_active"),
    ("load_refused", "engram_focus_load", lambda i: {"name": "alpha"}, False, "error"),
    ("swap_no_load", "engram_focus_swap", lambda i: {"save_as": "epsilon"}, True, "ok"),
    ("swap_two", "engram_focus_swap", lambda i: {"save_as": "epsilon", "load": "alpha"}, True, "ok"),
    ("swap_same", "engram_focus_swap", lambda i: {"save_as": "epsilon", "load": "epsilon"}, True, "already_active"),
    ("swap_missing", "engram_focus_swap", lambda i: {"save_as": "epsilon", "load": "nope"}, False, "error"),
    ("delete_ok", "engram_focus_delete_set", lambda i: {"name": "beta"}, True, "ok"),
    ("delete_missing", "engram_focus_delete_set", lambda i: {"name": "nope"}, False, "error"),
]


@pytest.mark.parametrize("name,tool,payload,writes,status", OUTCOMES, ids=[row[0] for row in OUTCOMES])
def test_control_the_outcome_table_is_true_on_the_direct_path(env, name, tool, payload, writes, status):
    """CONTROL for the table: which calls write today, key OFF."""
    home = env.arm()
    env.set_flag(ABSENT)
    before = store_rows(home)
    reply = json.loads(env.call(tool, env.text(payload)))
    assert reply["status"] == status, reply
    assert (store_rows(home) != before) is writes


def _outcome(env, o, tool, payload_json):
    answer = wire(o, tool, {"payload_json": payload_json, "request_id": "cell-outcome"}, "cell-outcome")
    assert answer["status"] == "ok", answer
    return json.loads(answer["result"]["reply"])


@requires_linux_owner
@pytest.mark.parametrize("name,tool,payload,writes,status", OUTCOMES, ids=[row[0] for row in OUTCOMES])
def test_a_row_is_written_exactly_when_the_call_wrote(env, name, tool, payload, writes, status):
    """A committed outcome that wrote gets a row; a pure no-op or refusal gets none. Decided by what was
    written, not by the status word: `already_active` carries a row. Mutant: only `ok` counts as committed."""
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        reply = _outcome(env, o, tool, env.text(payload))
    assert reply["status"] == status, reply
    assert (store_rows(home) != before) is writes
    assert len(ledger_rows(home, tool)) == (1 if writes else 0)


@requires_linux_owner
def test_a_focus_of_missing_ids_that_clears_the_active_name_writes_a_row(env):
    """Nothing is added, but the diverged `active_set_name` is cleared: a write. Mutant: 'writes' decided from
    `focused` / `refreshed` being empty."""
    home = env.arm()
    execute(home, "UPDATE focus_state SET active_set_name = 'alpha' WHERE singleton_key = 1")
    with env.owner() as o:
        _outcome(env, o, "engram_focus", json.dumps({"node_ids": "no-such-node", "reason": "r"}))
    assert focus_state(home)["active"] is None
    assert len(ledger_rows(home, "engram_focus")) == 1


# --- faults at named statements ----------------------------------------------------------------------------------


class AtStatement:
    """The owner connection, failing at the first statement that holds `text`; with `after`, at the statement
    that follows the first one holding it."""

    def __init__(self, real, text, after=False):
        self._real, self._text, self._after = real, text, after
        self._seen, self.fired = False, None

    def execute(self, sql, *args):
        squashed = " ".join(sql.split())
        hit = self._text in squashed
        if self.fired is None and (self._seen if self._after else hit):
            self.fired = squashed
            raise sqlite3.OperationalError("disk I/O error")
        self._seen = self._seen or hit
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _faulted(env, o, scen_tool, payload_json, **kw):
    proxy = AtStatement(o._owner_conn, **kw)
    o._owner_conn = proxy
    try:
        answer = wire(o, scen_tool, {"payload_json": payload_json, "request_id": "cell-at"}, "cell-at")
    finally:
        o._owner_conn = proxy._real
    return proxy, answer


@requires_linux_owner
def test_a_fault_after_the_swap_save_half_writes_nothing(env):
    """Mutant: the save half committed on its own before the load half."""
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        proxy, answer = _faulted(env, o, "engram_focus_swap", env.text(scenario("swap_two").payload),
                                 text="INSERT INTO focus_sets", after=True)
    assert proxy.fired and answer["status"] != "ok", (proxy.fired, answer)
    assert store_rows(home) == before and ledger_rows(home, "engram_focus_swap") == []


@requires_linux_owner
def test_a_fault_on_a_missing_target_swap_writes_nothing(env):
    """The same fault with a missing load target. A build that checks the target before the save half never
    reaches the INSERT; then the call is the plain refusal. Either way nothing is written."""
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        proxy, answer = _faulted(env, o, "engram_focus_swap", json.dumps({"save_as": "epsilon", "load": "nope"}),
                                 text="INSERT INTO focus_sets", after=True)
    if proxy.fired:
        assert answer["status"] != "ok", answer
    else:
        assert "does not exist" in json.loads(answer["result"]["reply"])["error"], answer
    assert store_rows(home) == before and ledger_rows(home, "engram_focus_swap") == []


@requires_linux_owner
@pytest.mark.parametrize("text", ["INSERT INTO edit_history", "SET utility_score"])
@pytest.mark.parametrize("name", ["focus_new", "unfocus", "load_other", "swap_two"])
def test_a_failed_audit_or_utility_write_fails_the_whole_call(env, name, text):
    """`_log_edit` and the utility credit are best-effort on the direct path; under the owner write their
    failure rolls the call back. Mutant: the swallowing direct-path behaviour kept."""
    scen = scenario(name)
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        proxy, answer = _faulted(env, o, scen.tool, env.text(scen.payload), text=text)
    assert proxy.fired, "the call never reached the statement"
    assert answer["status"] != "ok", answer
    assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


# --- ids and digests ---------------------------------------------------------------------------------------------


@requires_linux_owner
def test_0d_the_same_id_on_two_focus_ops_both_succeed(env):
    home = env.arm()
    with env.owner() as o:
        first, second = (send(env, o, scenario(n), "cell-two") for n in ("focus_new", "delete_inactive"))
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    assert len(ledger_rows(home, "engram_focus")) == 1
    assert len(ledger_rows(home, "engram_focus_delete_set")) == 1


@requires_linux_owner
@pytest.mark.parametrize("tool,first,second", [
    ("engram_focus", lambda i: {"node_ids": f"{i['o6']},{i['o2']}", "reason": "r"},
     lambda i: {"node_ids": f"{i['o2']},{i['o6']}", "reason": "r"}),
    ("engram_focus", lambda i: {"node_ids": i["o6"], "reason": "r"},
     lambda i: {"node_ids": i["o6"], "reason": "r "}),
    ("engram_focus_save", lambda i: {"name": "epsilon"}, lambda i: {"name": "epsilon "}),
], ids=["id_order", "reason_space", "name_space"])
def test_d_any_difference_in_the_params_is_a_different_digest(env, tool, first, second):
    """Mutant: a digest over the normalised values (stripped names, sorted ids)."""
    home = env.arm()
    with env.owner() as o:
        ok = wire(o, tool, {"payload_json": env.text(first), "request_id": "cell-digest"}, "cell-digest")
        state = store_rows(home)
        reused = wire(o, tool, {"payload_json": env.text(second), "request_id": "cell-digest"}, "cell-digest")
    assert ok["status"] == "ok", ok
    assert reused["status"] == "rejected" and reused["reason"] == "request_id_reused", reused
    assert store_rows(home) == state and len(ledger_rows(home, tool)) == 1


# --- no path argument, and the authorizer ------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("key", ["home", "db_path"])
@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_no_op_takes_a_path_argument(env, tool, key):
    """An unknown field in the payload is refused by the body before any write."""
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        reply = _outcome(env, o, tool, json.dumps({key: "/tmp/elsewhere"}))
    assert "Unknown fields" in reply["error"], reply
    assert store_rows(home) == before and ledger_rows(home, tool) == []


@requires_linux_owner
@pytest.mark.parametrize("statement", [
    "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES ('a', 'b', 'about', 'c')",
    "DELETE FROM nodes",
    "DELETE FROM owner_write_ledger",
    "DROP TABLE focus_sets",
])
def test_the_authorizer_admits_only_what_a_focus_body_writes(env, monkeypatch, statement):
    """A planted `engram_focus` body (the body function is named for the tool, as in S-4.1)."""
    def planted(payload_json, finish):
        conn = env.core._get_db()
        conn.execute(statement)
        conn.commit()
        return finish(json.dumps({"status": "ok"}))

    monkeypatch.setattr(tool_writes(), "engram_focus", planted)
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        answer = wire(o, "engram_focus", {"payload_json": "{}", "request_id": "cell-guard"}, "cell-guard")
    assert answer["status"] != "ok" and answer["reason"] != "unknown_operation", answer
    assert store_rows(home) == before and ledger_rows(home, "engram_focus") == []


_NODE_FOCUS = {("update", "nodes", "focused_at"), ("update", "nodes", "focus_reason")}
_ACTIVE = {("update", "focus_state", "active_set_name")}
_EDITS = {("insert", "edit_history", None), ("update", "nodes", "utility_score")}
_STAMP = {("update", "nodes", "importance_score"), ("update", "nodes", "recall_turn"), ("savepoint", "BEGIN", None)}
_SAVED = {("insert", "focus_sets", None), ("update", "focus_sets", "node_ids"),
          ("update", "focus_sets", "description"), ("update", "focus_sets", "created_at")}
_LOADED = {("update", "focus_sets", "last_loaded_at"), ("update", "focus_sets", "load_count")}
#: What each body writes, by hand. ("savepoint", "BEGIN", None) is the restamp's own savepoint.
BODY_WRITES = {
    "engram_focus": _NODE_FOCUS | _ACTIVE | _EDITS | _STAMP,
    "engram_unfocus": _NODE_FOCUS | _ACTIVE | _EDITS,
    "engram_focus_save": _SAVED | _ACTIVE,
    "engram_focus_load": _NODE_FOCUS | _ACTIVE | _EDITS | _STAMP | _LOADED,
    "engram_focus_swap": _NODE_FOCUS | _ACTIVE | _EDITS | _STAMP | _SAVED | _LOADED,
    "engram_focus_delete_set": {("delete", "focus_sets", None)} | _ACTIVE,
}


@pytest.mark.parametrize("tool", sorted(EXPECTED))
def test_each_focus_op_is_admitted_to_write_only_what_its_own_body_writes(env, tool):
    """The owner's authorizer for each op, asked about every insert, delete and column update the store's schema
    allows. Mutant: any one row (or the function over the rows) widened or narrowed."""
    allows = env.eo._tool_write_allows(tool)
    env.arm()
    conn = env.core._get_db()  # it loads the vector extension, so the virtual tables can be described
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {}
        for table in tables:
            columns[table] = [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (table,))]
    finally:
        conn.close()
    assert {"nodes", "edges", "focus_sets", "focus_state", "edit_history"} <= set(tables)
    admitted = set()
    for table in tables:
        for verb, code in (("insert", sqlite3.SQLITE_INSERT), ("delete", sqlite3.SQLITE_DELETE)):
            if allows(code, table, None, "main", None):
                admitted.add((verb, table, None))
        admitted |= {("update", table, c) for c in columns[table]
                     if allows(sqlite3.SQLITE_UPDATE, table, c, "main", None)}
    if allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", env.eo.USE_REWARD_SAVEPOINT, None, None):
        admitted.add(("savepoint", "BEGIN", None))
    assert admitted == BODY_WRITES[tool]
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "focus_sets", None, "main", None), code
    assert not allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", "another", None, None)


@requires_linux_owner
def test_a_body_that_closes_the_lent_connection_keeps_the_write_and_the_owner(env, monkeypatch):
    """`close()` on the lent connection, before and after the body's writes. Mutant: a `close` that closes, or
    rolls back, the owner's connection."""
    real = tool_writes().engram_focus_delete_set

    def closing(payload_json, finish):
        env.core._get_db().close()
        raw = real(payload_json, finish)
        env.core._get_db().close()
        return raw

    monkeypatch.setattr(tool_writes(), "engram_focus_delete_set", closing)
    home = env.arm()
    with env.owner() as o:
        first = send(env, o, scenario("delete_inactive"), "cell-close-1")
        second = send(env, o, scenario("delete_active"), "cell-close-2")
    assert first["status"] == "ok" and first.get("verdict") == "durable", first
    assert second["status"] == "ok" and second.get("verdict") == "durable", second
    assert set(focus_state(home)["sets"]) == {"alpha", "delta"}


def test_control_the_template_has_no_ledger_row_for_a_focus_op(env):
    """CONTROL: the fixture's own focus calls were direct, so a row a cell sees comes from that cell."""
    home = env.arm()
    assert query(home, "SELECT COUNT(*) FROM owner_write_ledger WHERE method LIKE 'engram_%focus%'") == [(0,)]


# --- the read-back looks at what a focus write changes ----------------------------------------------------------

#: (scenario, statement that undoes part of its write before the fresh connection looks)
UNDONE = [
    ("focus_new", "UPDATE nodes SET focused_at = NULL, focus_reason = NULL WHERE id = :o6"),
    ("unfocus", "UPDATE nodes SET focused_at = '2026-01-01T00:00:00+00:00' WHERE id = :o4"),
    ("save_new", "DELETE FROM focus_sets WHERE name = 'epsilon'"),
    ("load_already_active", "UPDATE focus_sets SET load_count = load_count - 1 WHERE name = 'gamma'"),
    ("swap_two", "UPDATE focus_state SET active_set_name = 'gamma'"),
    ("delete_inactive", "INSERT INTO focus_sets (name, node_ids, created_at) VALUES ('beta', '[]', 'then')"),
    # A node neither the request nor the reply names: only the read of the whole focus list can see it.
    ("load_other", "UPDATE nodes SET focused_at = '2026-01-01T00:00:00+00:00' WHERE id = :o6"),
    # One column each: the members of an overwritten set, and the reason of a refreshed focus.
    ("save_overwrite", "UPDATE focus_sets SET node_ids = '[]' WHERE name = 'alpha'"),
    ("focus_refresh", "UPDATE nodes SET focus_reason = 'other' WHERE id = :o4"),
    # The other columns of a saved set that a save or a load writes.
    ("save_overwrite", "UPDATE focus_sets SET description = 'other' WHERE name = 'alpha'"),
    ("save_overwrite", "UPDATE focus_sets SET created_at = 'other' WHERE name = 'alpha'"),
    ("load_already_active", "UPDATE focus_sets SET last_loaded_at = 'other' WHERE name = 'gamma'"),
    # The reason of a focused node the call does not name.
    ("focus_new", "UPDATE nodes SET focus_reason = NULL WHERE id = :o5"),
    # The focus time of such a node, its reason untouched. Still focused, so only the value shows it.
    ("focus_new", "UPDATE nodes SET focused_at = '2026-01-01T00:00:00+00:00' WHERE id = :o5"),
]


def test_the_store_is_not_read_for_a_reply_with_no_set_name(env):
    """A reply with no active set name takes nothing from the store, though a set is active there. The render hides
    a stored value for such a reply anyway, so this pins only that nothing is read or stored for it."""
    env.arm()
    conn = env.core._get_db()
    try:
        assert tool_writes().store_values(conn, "engram_focus", {"active_set_name": True}) == {
            "active_set_name": "gamma"}
        assert tool_writes().store_values(conn, "engram_focus", {"active_set_name": False}) == {}
    finally:
        conn.close()


@requires_linux_owner
@pytest.mark.parametrize("name,statement", UNDONE, ids=[row[0] for row in UNDONE])
def test_a_focus_write_that_does_not_read_back_is_not_durable(env, monkeypatch, name, statement):
    """The fresh connection sees one piece of the write gone. Mutant: the read-back of the in-place-update tools,
    which compares node columns and edges, no focus column and no focus table."""
    scen = scenario(name)
    home = env.arm()
    real = env.eo.EngramdOwner._ledger_fresh_connection
    undone = []

    def tampered(self):
        if not undone:
            conn = sqlite3.connect(str(home / "knowledge.db"))
            try:
                conn.execute(statement, {k: v for k, v in env.ids.items() if f":{k}" in statement})
                conn.commit()
            finally:
                conn.close()
            undone.append(statement)
        return real(self)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", tampered)
    with env.owner() as o:
        reply = send(env, o, scen, "cell-readback")
    assert undone and reply["status"] == "ok" and reply["verdict"] == "indeterminate", (undone, reply)


@requires_linux_owner
@pytest.mark.parametrize("name", ["focus_new", "load_other", "swap_two"])
def test_a_failed_recall_restamp_fails_the_whole_call(env, name):
    """The restamp runs in its own savepoint, which the direct path lets fail quietly. Under the owner write it rolls
    the call back. Mutant: the owner path absorbing it too (the fault-at-each-statement cell skips the savepoint)."""
    scen = scenario(name)
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        proxy, answer = _faulted(env, o, scen.tool, env.text(scen.payload), text="SET importance_score")
    assert proxy.fired, "the call never restamped"
    assert answer["status"] != "ok", answer
    assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


# --- the stored id letters of focus and unfocus (#5473) -----------------------------------------------------------

LETTER_LISTS = {"engram_focus": ("focused", "refreshed", "missing"),
                "engram_unfocus": ("released", "already_unfocused", "missing")}
#: One id for each of a tool's three lists, in the call's order, and the letters the row then holds.
LETTER_CALLS = {
    "engram_focus": (lambda i: {"node_ids": f"{i['o6']},{i['o4']},no-such-node", "reason": "r"}, "frm"),
    "engram_unfocus": (lambda i: {"node_ids": f"{i['o4']},{i['o0']},no-such-node"}, "ram"),
}
#: A letter the other tool's table holds and this one does not.
OTHERS_LETTER = {"engram_focus": "a", "engram_unfocus": "f"}
#: (name, what the tool and its letters are changed into); `None`: the key is removed (a damaged row only).
BAD_FOCUS_LETTERS = [
    ("one_too_few", lambda tool, codes: codes[:-1]),
    ("one_too_many", lambda tool, codes: codes + "m"),
    ("unknown_letter", lambda tool, codes: "x" + codes[1:]),
    ("the_other_tools_letter", lambda tool, codes: OTHERS_LETTER[tool] + codes[1:]),
    ("a_list_of_the_letters", lambda tool, codes: list(codes)),
    ("a_number", lambda tool, codes: 5),
    ("null", lambda tool, codes: None),
    ("absent", None),
]


def _letter_call(env, o, tool):
    payload, _ = LETTER_CALLS[tool]
    return wire(o, tool, {"payload_json": env.text(payload), "request_id": "cell-letters"}, "cell-letters")


def _letter_row(env, tool):
    """(column, stored text) of the one ledger row of `tool` that holds the letters."""
    [row] = ledger_rows(env.home, tool)
    [(column, text)] = [(c, v) for c, v in row.items() if isinstance(v, str) and '"$ids"' in v]
    return column, text


def _damaged(text, tool, change):
    """The stored text with its letters changed, and the form it then holds."""
    stored = json.loads(text)
    form = stored["result"]["form"]
    if change is None:
        del form["$ids"]
    else:
        form["$ids"] = change(tool, form["$ids"])
    return json.dumps(stored, separators=(",", ":")), form


def _put_row(env, tool, column, text):
    execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?", (text, tool))


@requires_linux_owner
@pytest.mark.parametrize("change", [c for _, c in BAD_FOCUS_LETTERS], ids=[n for n, _ in BAD_FOCUS_LETTERS])
@pytest.mark.parametrize("tool", sorted(LETTER_CALLS))
def test_a_replay_of_a_focus_row_with_bad_letters_is_refused(env, tool, change):
    """Wrong build: ids paired with letters as far as both go, so ids silently leave a replayed reply."""
    env.arm()
    with env.owner() as o:
        fresh = _letter_call(env, o, tool)
        assert fresh["status"] == "ok", fresh
        column, held = _letter_row(env, tool)
        assert json.loads(held)["result"]["form"]["$ids"] == LETTER_CALLS[tool][1]
        _put_row(env, tool, column, _damaged(held, tool, change)[0])
        after = store_rows(env.home)
        replay = _letter_call(env, o, tool)
        assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
        assert replay["commit"] == "committed", replay
        said = json.dumps(replay)
        assert not any(key in said for key in LETTER_LISTS[tool]) and "no-such-node" not in said, said
        assert store_rows(env.home) == after
        _put_row(env, tool, column, held)
        restored = _letter_call(env, o, tool)
    assert restored["status"] == "ok" and restored["result"]["reply"] == fresh["result"]["reply"], restored


@requires_linux_owner
@pytest.mark.parametrize("change", [c for _, c in BAD_FOCUS_LETTERS], ids=[n for n, _ in BAD_FOCUS_LETTERS])
@pytest.mark.parametrize("tool", sorted(LETTER_CALLS))
def test_the_reader_refuses_bad_letters_with_a_value_error_that_names_only_the_tool(env, tool, change):
    """Wrong build: another error than the refusal, or one whose text holds an id or the stored letters."""
    env.arm()
    with env.owner() as o:
        assert _letter_call(env, o, tool)["status"] == "ok"
    _, held = _letter_row(env, tool)
    form = _damaged(held, tool, change)[1]
    params = LETTER_CALLS[tool][0](env.ids)
    with pytest.raises(ValueError) as refused:
        tool_writes().render(tool, form, params, [], {})
    said = str(refused.value)
    assert said.startswith(f"{tool}: the stored letters "), said
    rest = said.removeprefix(tool)  # "engram" itself holds the letters "ram"
    assert not any(i in rest for i in params["node_ids"].split(",")), said
    assert LETTER_CALLS[tool][1] not in rest and repr(form.get("$ids")) not in rest, said


LOST_KEYS = [(tool, lost) for tool, keys in sorted(LETTER_LISTS.items()) for lost in [*((k,) for k in keys), keys]]


@requires_linux_owner
@pytest.mark.parametrize("tool,lost", LOST_KEYS, ids=[f"{t}-{'-'.join(k)}" for t, k in LOST_KEYS])
def test_a_replay_of_a_focus_row_that_lost_an_id_list_is_refused(env, tool, lost):
    """Wrong build: the letters are whole, but a list whose key is gone from the row silently leaves the reply."""
    env.arm()
    with env.owner() as o:
        assert _letter_call(env, o, tool)["status"] == "ok"
        column, held = _letter_row(env, tool)
        stored = json.loads(held)
        for key in lost:
            del stored["result"]["form"][key]
        _put_row(env, tool, column, json.dumps(stored, separators=(",", ":")))
        after = store_rows(env.home)
        replay = _letter_call(env, o, tool)
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed", replay
    said = json.dumps(replay)
    assert not any(key in said for key in LETTER_LISTS[tool]) and "no-such-node" not in said, said
    assert store_rows(env.home) == after


EACH_LIST = [(tool, key) for tool, keys in sorted(LETTER_LISTS.items()) for key in keys]


@pytest.mark.parametrize("tool,lost", EACH_LIST)
def test_a_lost_list_is_refused_when_it_was_empty_too(tool, lost):
    """Wrong build: only a list with ids in it is missed, or one of the three may be left out. These tools always answer
    with all three lists."""
    letters = tool_writes()._ID_LISTS[tool]
    other = next(key for key in letters if key != lost)  # the one id stands here, so the lost list was empty
    form = {"status": "ok", **{key: None for key in letters if key != lost}, "$ids": letters[other]}
    with pytest.raises(ValueError) as refused:
        tool_writes().render(tool, form, {"node_ids": "ob_0001", "reason": "r"}, [], {})
    assert str(refused.value) == f"{tool}: the stored form lacks an id list"


@pytest.mark.parametrize("tool,key", EACH_LIST)
def test_lists_that_the_letters_would_not_rebuild_fail_the_write(tool, key):
    """Wrong build: the letters stored without a look at the lists they give, or at the first list only. Here the reply's
    order is not the call's."""
    params = {"node_ids": "ob_0001,ob_0002"}
    good = {**{k: [] for k in LETTER_LISTS[tool]}, key: ["ob_0001", "ob_0002"]}
    assert len(tool_writes().id_codes(tool, params, good)) == 2
    with pytest.raises(ValueError, match="not those of the call"):
        tool_writes().id_codes(tool, params, {**good, key: ["ob_0002", "ob_0001"]})


@requires_linux_owner
@pytest.mark.parametrize("tool", sorted(LETTER_CALLS))
def test_an_id_given_twice_is_written_and_replayed_as_first_answered(env, tool):
    """Wrong build: the letters counted against the distinct ids, so a valid call is refused."""
    payload, _ = LETTER_CALLS[tool]
    ids = payload(env.ids)["node_ids"].split(",")
    call = {**payload(env.ids), "node_ids": ",".join([ids[0], ids[0], ids[2], ids[2]])}
    message = {"payload_json": env.text(lambda i: call), "request_id": "cell-twice"}
    env.arm()
    with env.owner() as o:
        fresh = wire(o, tool, message, "cell-twice")
        assert fresh["status"] == "ok", fresh
        _, held = _letter_row(env, tool)
        after = store_rows(env.home)
        replay = wire(o, tool, message, "cell-twice")
    assert len(json.loads(held)["result"]["form"]["$ids"]) == 4
    assert replay["status"] == "ok" and replay["result"]["reply"] == fresh["result"]["reply"], (fresh, replay)
    assert store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("change", [c for n, c in BAD_FOCUS_LETTERS if c], ids=[n for n, c in BAD_FOCUS_LETTERS if c])
@pytest.mark.parametrize("tool", sorted(LETTER_CALLS))
def test_bad_focus_letters_are_never_stored(env, monkeypatch, tool, change):
    """Wrong build: the letters checked only on the way back. The write fails as a whole."""
    home = env.arm()
    before, state = store_rows(home), focus_state(home)
    bad = change(tool, LETTER_CALLS[tool][1])
    monkeypatch.setattr(tool_writes(), "id_codes", lambda *a, **k: bad)
    with env.owner() as o:
        answer = _letter_call(env, o, tool)
    assert answer["status"] != "ok", answer
    assert store_rows(home) == before and ledger_rows(home, tool) == []
    assert focus_state(home) == state


@requires_linux_owner
@pytest.mark.parametrize("scen", [s for s in SCENARIOS if s.tool not in LETTER_CALLS], ids=repr)
def test_a_replay_of_a_focus_tool_without_letters_gives_the_first_answer(env, scen):
    env.arm()
    with env.owner() as o:
        fresh = send(env, o, scen, "cell-no-letters")
        replay = send(env, o, scen, "cell-no-letters")
    assert fresh["status"] == "ok" and replay["status"] == "ok", (fresh, replay)
    assert replay["result"]["reply"] == fresh["result"]["reply"], replay


@requires_linux_owner
@pytest.mark.parametrize("tool,payload", [
    ("engram_focus", {"node_ids": "", "reason": "r"}),
    ("engram_focus", {"node_ids": " , ", "reason": "r"}),
    ("engram_unfocus", {"node_ids": ""}),
    ("engram_unfocus", {"node_ids": " , "}),
], ids=["focus_empty", "focus_commas", "unfocus_empty", "unfocus_commas"])
def test_a_call_with_no_ids_keeps_the_bodys_own_refusal(env, tool, payload):
    home = env.arm()
    before = store_rows(home)
    with env.owner() as o:
        reply = _outcome(env, o, tool, json.dumps(payload))
    assert reply == {"status": "error", "error": "No node IDs provided"}, reply
    assert store_rows(home) == before and ledger_rows(home, tool) == []
