"""S-4.3 step 4 cells for `engram_add_task`, part 1 (#5473): today's behaviour, the registries and the owner itself,
on the wire.

Written BEFORE the implementation. The payloads and every expectation are written by hand in `_s43_harness`. Each
docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import socket
import sqlite3
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FIELD_CLASS_NAMES, cache_bytes, execute, integrity_ok, leaf_paths, ledger_rows,
                          metadata, path_matches, query, store_rows, tool_writes)
from _s43_harness import (BLOCK_SHA, BLOCK_VECTOR, PLANT, REASON_TEXT, REGISTRY, TASK, TK_ID, TK_PAYLOADS,
                          TK_REFUSALS, TK_REPLY_CLASSES, TK_ROW_SQL, all_utility, cached_principles, edges_from, env,
                          failure_block, fake_vector, history, leftover_flag, reply_of, sha, tk_block, tk_edges,
                          tk_full, tk_goal, tk_marked, tk_nodes, tk_parent, tk_plain, tk_post, tk_reply,
                          tk_rewarded, tk_row, tk_send, vec_rows)
from test_s41_owner_5437 import with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import _class_of
from test_self_context_id_5524 import _next_id

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [n for n, _ in TK_PAYLOADS]
REFUSAL_IDS = [r[0] for r in TK_REFUSALS]
TURN = 500  # far from the template's turn, so the importance anchor's turn can be seen
#: What the body writes: a creating body's statements, and the parent's metadata.
TASK_WRITES = BODY_WRITES | {("update", "nodes", "metadata")}


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _rewarded(before: dict, after: dict) -> set:
    return {node_id for node_id in after if after[node_id] > before[node_id]}


def _nothing_written(env, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, TASK) == []


def _parent_meta(env) -> str:
    return query(env.home, "SELECT metadata FROM nodes WHERE id = ?", (env.ids["task"],))[0][0]


# --- today's behaviour (controls, green on the base) ------------------------------------------------------------


@pytest.mark.parametrize("name,payload", TK_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_node_as_today(env, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the edges, the history row, the rewards, the parent."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    before = all_utility(env)
    p = payload(env.ids)
    text = env.call(TASK, json.dumps(p))
    [(node_id, _claim, _emb)] = tk_nodes(env)
    assert node_id.startswith("tk_")
    assert text == json.dumps(tk_reply(p, node_id, env.ids))
    assert query(env.home, TK_ROW_SQL, (node_id,)) == [tk_row(p)]
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == tk_edges(p, env.ids)
    assert history(env.home, node_id) == [("created", "task", {"confidence": None})]
    assert _rewarded(before, all_utility(env)) == tk_rewarded(p, env.ids)
    scope = "milestone" if p.get("parent_task_id") else "routine"
    assert metadata(env.home, env.ids["task"]) == {"scope": scope}


@pytest.mark.parametrize("name,payload,error,_e", TK_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, name, payload, error, _e):
    """CONTROL."""
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    assert env.call(TASK, env.text(payload)) == json.dumps(error(env.ids))
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


def test_control_the_hand_list_is_what_the_direct_path_writes(env, monkeypatch):
    """CONTROL for the allowlist cell, and the measurement of it: the authorizer records the direct path's own
    statements, over a good write that clears a flag, one that rewrites it and one with the embedder down."""
    seen: set = set()

    def record(action, arg1, arg2, db, trigger):
        if trigger is None:
            if action in VERBS and not _indexed(arg1):
                seen.add((VERBS[action], arg1, arg2 if action == sqlite3.SQLITE_UPDATE else None))
            elif action == sqlite3.SQLITE_SAVEPOINT and arg2 == "engram_use_restamp":
                seen.add(("savepoint", "BEGIN", None))
        return sqlite3.SQLITE_OK

    real = env.core._get_db

    def recording():
        conn = real()
        conn.set_authorizer(record)
        return conn

    for fail, all_embedded in ((0, True), (0, False), (-1, True)):
        env.arm()
        env.set_flag(ABSENT)
        leftover_flag(env.home, all_embedded=all_embedded)
        env.embedder(monkeypatch, fail=fail)
        with monkeypatch.context() as m:
            m.setattr(env.core, "_get_db", recording)
            # the post-commit part opens its own connections: it is not the body's
            m.setattr(env.core, "_rebuild_principle_triggers", lambda: None)
            m.setattr(env.core, "_reset_principle_enactments", lambda *a, **k: None)
            assert json.loads(env.call(TASK, env.text(tk_full)))["status"] == "created"
    assert seen == TASK_WRITES, (sorted(seen - TASK_WRITES, key=repr), sorted(TASK_WRITES - seen, key=repr))


# --- registries -------------------------------------------------------------------------------------------------


def test_the_tool_is_in_the_create_registries(env):
    """Wrong builds: a server branch with the registry left alone; a retry class of `converges`; the read tool of
    a create left out; the wrong id key or search field; no post-commit part."""
    tw = tool_writes()
    assert TASK in set(getattr(tw, REGISTRY))
    assert tw.CREATED_ID_KEYS[TASK] == TK_ID
    assert tw.retry_class(TASK, tk_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[TASK] == "engram_inspect"
    assert "using the description text" in tw.search_step(TASK), tw.search_step(TASK)
    assert TASK in tw.POST_COMMIT_TOOLS


@requires_linux_owner
def test_the_tool_is_a_recording_write_method_with_a_minimal_form(env):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert TASK in env.eo.WRITE_METHODS, f"{TASK} is not in the owner's WRITE_METHODS"
    assert TASK in env.lg.RECORDING_OPS and TASK in env.lg.MINIMAL_FORMS
    env.arm()
    with env.owner() as o:
        assert TASK in o._methods and o._method_kinds.get(TASK) == "write"


def test_each_reply_field_has_its_class_and_every_leaf_is_declared(env, monkeypatch):
    """Wrong builds: a free text stored as a scalar; a reply field with no class."""
    declared = tool_writes().REPLY_FIELDS[TASK]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in TK_REPLY_CLASSES.items():
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared
    seen = []
    for fail in (0, -1):
        for _name, payload in TK_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=fail)
            reply = json.loads(env.call(TASK, env.text(payload)))
            assert ("embedding_failure" in reply) == bool(fail), reply
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


# --- the allow-list ---------------------------------------------------------------------------------------------


def test_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    builds: the parent update or the reward denied; a wider list."""
    allows = env.eo._tool_write_allows(TASK)
    env.arm()
    conn = env.core._get_db()
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))]
                   for t in tables if not _indexed(t)}
    finally:
        conn.close()
    admitted = set()
    for table, cols in columns.items():
        for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
            if allows(code, table, None, "main", None):
                admitted.add((VERBS[code], table, None))
        admitted |= {("update", table, c) for c in cols if allows(sqlite3.SQLITE_UPDATE, table, c, "main", None)}
    if allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", env.eo.USE_REWARD_SAVEPOINT, None, None):
        admitted.add(("savepoint", "BEGIN", None))
    assert admitted == TASK_WRITES, (sorted(admitted - TASK_WRITES, key=repr),
                                     sorted(TASK_WRITES - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code


def test_the_index_tables_are_admitted_exactly_as_measured(env):
    """Wrong builds: a table family admitted by name; no index write admitted."""
    allows = env.eo._tool_write_allows(TASK)
    env.arm()
    if env.core._VEC_BACKEND_AVAILABLE:
        env.core._db_setup_done_paths.add(str((env.home / "knowledge.db").resolve()))
    conn = env.core._get_db()
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if _indexed(r[0])}
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))] for t in tables}
    finally:
        conn.close()
    admitted = set()
    for table, cols in columns.items():
        for trigger in (None, "nodes_fts_insert", "another_trigger"):
            for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
                if allows(code, table, None, "main", trigger):
                    admitted.add((VERBS[code], table, None, trigger))
            admitted |= {("update", table, c, trigger) for c in cols
                         if allows(sqlite3.SQLITE_UPDATE, table, c, "main", trigger)}
    expected = {w for w in INDEX_WRITES if w[1] in columns}
    assert admitted == expected, (sorted(admitted - expected, key=repr), sorted(expected - admitted, key=repr))


@requires_linux_owner
@pytest.mark.parametrize("statement", ["UPDATE nodes SET claim = 'changed'", "UPDATE nodes SET confidence = 0.2",
                                       "UPDATE nodes SET status = 'done'", "DELETE FROM nodes",
                                       "DELETE FROM owner_write_ledger"])
def test_a_planted_body_is_refused_at_the_statement(env, monkeypatch, statement):
    """Wrong build: the op run with no authorizer, or with a wide one."""
    ran, raised = [], []

    def planted(payload_json, finish):
        conn = env.core._get_db()
        ran.append(True)
        try:
            conn.execute(statement)
        except sqlite3.Error as exc:
            raised.append(str(exc))
            raise
        conn.commit()
        return finish(json.dumps({"status": "created"}))

    env.arm()
    before, indexes = store_rows(env.home), index_rows(env)
    monkeypatch.setattr(tool_writes(), TASK, planted, raising=False)
    with env.owner() as o:
        answer = tk_send(env, o, tk_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


# --- on the wire ------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,payload", TK_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_good_vector_is_stored_with_its_row_edges_history_and_mirror(env, name, payload):
    """Wrong builds: a NULL embedding on the owner path; another row, edge, history row, anchor or turn; the
    durability skip missing (a read on a fresh connection cannot see the uncommitted row)."""
    env.arm()
    _set_turn(env)
    before = all_utility(env)
    with env.owner() as o:
        p = payload(env.ids)
        answer = tk_send(env, o, p, "cell-good")
    reply = reply_of(answer)
    [(node_id, _claim, stored)] = tk_nodes(env)
    expected = tk_reply(p, node_id, env.ids)
    assert reply == expected and list(reply) == list(expected)
    assert answer["verdict"] == "durable", answer
    assert json.loads(stored) == fake_vector(p["description"])
    assert query(env.home, TK_ROW_SQL, (node_id,)) == [tk_row(p)]
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == tk_edges(p, env.ids)
    assert history(env.home, node_id) == [("created", "task", {"confidence": None})]
    assert _rewarded(before, all_utility(env)) == tk_rewarded(p, env.ids)
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


@requires_linux_owner
def test_an_unknown_payload_field_is_refused_on_the_wire(env):
    """The body re-checks the closed field set. Wrong build: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(tk_send(env, o, {**tk_plain(env.ids), "node_id": "x"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


def _spy_post(env, monkeypatch) -> list:
    """Every `run_post_commit` call's list."""
    tw, seen = tool_writes(), []
    real = tw.run_post_commit

    def spy(calls, *a, **k):
        seen.append([list(c) for c in calls])
        return real(calls, *a, **k)

    monkeypatch.setattr(tw, "run_post_commit", spy)
    return seen


@requires_linux_owner
@pytest.mark.parametrize("name,payload,error,_e", TK_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, monkeypatch, name, payload, error, _e):
    """K1, K2. No node, no used id, no edge, no reward, no ledger row, no post-commit call, the parent as before.
    Wrong builds: a rollback() put back in the body; the request id recorded before the body answers."""
    env.arm()
    leftover_flag(env.home)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    post = _spy_post(env, monkeypatch)
    with env.owner() as o:
        answer = tk_send(env, o, payload(env.ids), "cell-refused")
        assert answer["status"] == "ok", answer
        assert answer["result"]["reply"] == json.dumps(error(env.ids)), answer
        _nothing_written(env, before)
        assert post == [] and cache_bytes(env.home) == caches, post
        assert reply_of(tk_send(env, o, tk_full(env.ids), "cell-refused"))["status"] == "created"


# --- one transaction: the parent --------------------------------------------------------------------------------


@requires_linux_owner
def test_k3_the_parent_is_promoted_in_the_same_transaction_as_the_task(env, monkeypatch):
    """At the first look after the COMMIT the parent already has its scope, and no post-commit call is left to do it.
    Wrong build: the parent update run after the commit."""
    env.arm()
    execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?",
            (json.dumps({"scope": "routine", "note": "keep", "extra": [1]}), env.ids["task"]))
    seen = []
    real = env.eo.EngramdOwner._ledger_verdict

    def verdict(self, conn, entry, same, fresh):
        seen.append(metadata(env.home, env.ids["task"]))
        return real(self, conn, entry, same, fresh)

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_verdict", verdict)
    post = _spy_post(env, monkeypatch)
    with env.owner() as o:
        with o._tool_post_commit_lock:
            reply = reply_of(tk_send(env, o, tk_parent(env.ids), "cell-parent"))
    wanted = {"scope": "milestone", "note": "keep", "extra": [1]}
    assert seen == [wanted] and metadata(env.home, env.ids["task"]) == wanted, seen
    assert post in ([], [[]]) and "post_commit" not in reply, (post, reply)


@requires_linux_owner
def test_k3_a_call_that_fails_at_the_vector_step_leaves_the_parent_as_it_was(env):
    """Wrong build: the parent update committed on its own before the node is stamped."""
    env.arm()
    before, meta = store_rows(env.home), _parent_meta(env)
    with env.owner() as o:
        payload = tk_parent(env.ids)
        answer = tk_send(env, o, payload, "cell-vector",
                         block=tk_block(env, payload, **{BLOCK_VECTOR: fake_vector("other"), BLOCK_SHA: sha("other")}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, before)
        assert _parent_meta(env) == meta
        assert reply_of(tk_send(env, o, payload, "cell-vector"))["status"] == "created"


@requires_linux_owner
def test_k3_a_parent_that_is_already_a_milestone_keeps_its_bytes(env):
    env.arm()
    raw = '{"scope":   "milestone", "note": 1}'
    execute(env.home, "UPDATE nodes SET metadata = ? WHERE id = ?", (raw, env.ids["task"]))
    with env.owner() as o:
        assert reply_of(tk_send(env, o, tk_parent(env.ids), "cell-kept"))["status"] == "created"
    assert _parent_meta(env) == raw


# --- one transaction --------------------------------------------------------------------------------------------

#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Wrong builds: a body whose first half commits on its own; a failed edge insert swallowed."""
    payload = tk_full(env.ids)
    for n in range(1, 300):
        env.arm()
        before, cited, meta = store_rows(env.home), all_utility(env), _parent_meta(env)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = tk_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 10, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before and _parent_meta(env) == meta, (n, proxy.fired)
            assert ledger_rows(env.home, TASK) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = tk_nodes(env)
        assert edges_from(env.home, node_id) == tk_edges(payload, env.ids), (n, proxy.fired)
        assert len(history(env.home, node_id)) == 1, (n, proxy.fired)
        assert len(ledger_rows(env.home, TASK)) == 1, (n, proxy.fired)
        assert _rewarded(cited, all_utility(env)) == tk_rewarded(payload, env.ids), (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_a_failed_reward_rolls_the_whole_write_back_and_the_same_id_then_succeeds(env):
    """Wrong build: the failed reward swallowed, or the request id used up by the failure."""
    env.arm()
    execute(env.home, f"CREATE TRIGGER cell_block_reward BEFORE UPDATE OF utility_score ON nodes "
                      f"WHEN OLD.id = '{env.ids['o0']}' BEGIN SELECT RAISE(ABORT, '{PLANT}-reward'); END")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = tk_send(env, o, tk_full(env.ids), "cell-reward")
        assert answer["status"] != "ok", answer
        _nothing_written(env, before)
        execute(env.home, "DROP TRIGGER cell_block_reward")
        assert reply_of(tk_send(env, o, tk_full(env.ids), "cell-reward"))["status"] == "created"


@requires_linux_owner
def test_a_failed_commit_leaves_the_store_as_it_was(env):
    """Wrong build: anything committed before the one COMMIT."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = tk_send(env, o, tk_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("wrong", [lambda p: p["description"].strip(), lambda p: f"{p['description']}\n{p['scope']}"],
                         ids=["description_stripped", "scope_joined"])
def test_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, wrong):
    """Wrong builds: the server's text rule differs from the row's; the owner trusting the hash it was sent."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = tk_full(env.ids)
        text = wrong(payload)
        assert text != payload["description"]
        answer = tk_send(env, o, payload, "cell-text",
                         block=tk_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, before)
        assert tk_send(env, o, payload, "cell-text")["status"] == "ok"


# --- post-commit (K6, K7) ---------------------------------------------------------------------------------------


def _state(env):
    return env.home / "principle-trigger-state.json"


def _enacted(env) -> None:
    _state(env).write_text(json.dumps({env.ids["goal"]: {"enactments": 3}}), encoding="utf-8")


def _enactments(env) -> int:
    return json.loads(_state(env).read_text())[env.ids["goal"]]["enactments"]


@requires_linux_owner
def test_k6_a_current_goal_runs_the_rebuild_and_the_reset_once(env, monkeypatch):
    """Wrong builds: the tool left out of the post-commit set (the deferred calls never run)."""
    env.arm()
    _enacted(env)
    post = _spy_post(env, monkeypatch)
    with env.owner() as o:
        reply = reply_of(tk_send(env, o, tk_goal(env.ids), "cell-post"))
    assert post == [tk_post(tk_goal(env.ids))] and "post_commit" not in reply, (post, reply)
    assert _enactments(env) == 0
    assert env.ids["goal"] in cached_principles(env.home, reply[TK_ID])


@requires_linux_owner
@pytest.mark.parametrize("payload", [tk_plain, tk_parent], ids=["plain", "parent_only"])
def test_k6_a_task_without_a_goal_has_no_post_commit_call(env, monkeypatch, payload):
    env.arm()
    _enacted(env)
    post = _spy_post(env, monkeypatch)
    with env.owner() as o:
        assert reply_of(tk_send(env, o, payload(env.ids), "cell-no-post"))["status"] == "created"
    assert post in ([], [[]]) and _enactments(env) == 3, post


@requires_linux_owner
def test_k6_a_resend_creates_nothing_and_runs_the_reset_again(env, monkeypatch):
    """This is the ruling (issue 5473, question 4, as for register_exemplar): the resend gives the first answer,
    creates and rewards nothing, and the post-commit part, the enactment reset included, runs AGAIN. Wrong build: the
    replay skips it."""
    env.arm()
    _enacted(env)
    post = _spy_post(env, monkeypatch)
    with env.owner() as o:
        fresh = tk_send(env, o, tk_goal(env.ids), "cell-again")
        assert _enactments(env) == 0
        after, rewarded = store_rows(env.home), all_utility(env)
        _enacted(env)
        replay = tk_send(env, o, tk_goal(env.ids), "cell-again")
    assert replay["result"]["duplicate"] is True, replay
    assert replay["result"]["reply"] == fresh["result"]["reply"]
    assert store_rows(env.home) == after and all_utility(env) == rewarded and len(tk_nodes(env)) == 1
    assert post == [tk_post(tk_goal(env.ids))] * 2, post
    assert _enactments(env) == 0


@requires_linux_owner
def test_k7_a_held_state_lock_keeps_the_task_and_says_the_reset_was_skipped(env):
    fcntl = pytest.importorskip("fcntl")
    env.arm()
    _enacted(env)
    with env.owner() as o:
        fd = os.open(str(_state(env)) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            reply = reply_of(tk_send(env, o, tk_goal(env.ids), "cell-held"))
        finally:
            os.close(fd)
    assert reply["status"] == "created" and reply["post_commit"]["status"] == "skipped", reply
    assert "write committed" in reply["post_commit"]["detail"], reply
    assert "enactment" in reply["post_commit"]["detail"], reply
    assert _enactments(env) == 3 and len(tk_nodes(env)) == 1


# --- not current targets (K5) and replay (K8) -------------------------------------------------------------------


def _not_current(env, *keys) -> None:
    for key in keys:
        execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (env.ids[key],))


@requires_linux_owner
@pytest.mark.parametrize("keys", [("goal",), ("task",), ("goal", "task")], ids=["goal", "parent", "both"])
def test_k5_a_target_that_is_not_current_gets_no_edge_no_reward_no_update(env, monkeypatch, keys):
    """Wrong builds: a post-commit call for a goal with no edge; the parent promoted all the same."""
    env.arm()
    _not_current(env, *keys)
    _enacted(env)
    before, meta = all_utility(env), _parent_meta(env)
    post = _spy_post(env, monkeypatch)
    payload = {**tk_goal(env.ids), **tk_parent(env.ids)}
    with env.owner() as o:
        reply = reply_of(tk_send(env, o, payload, "cell-stale"))
    [(node_id, _claim, _emb)] = tk_nodes(env)
    goal_stale, parent_stale = "goal" in keys, "task" in keys
    assert ("non_current_goal_id" in reply) == goal_stale and ("serves_goal" in reply) != goal_stale, reply
    assert ("non_current_parent_task_id" in reply) == parent_stale and ("parent_task" in reply) != parent_stale, reply
    assert reply.get("non_current_goal_id") == (env.ids["goal"] if goal_stale else None), reply
    assert reply.get("non_current_parent_task_id") == (env.ids["task"] if parent_stale else None), reply
    edges = sorted(([] if goal_stale else [(env.ids["goal"], "serves")])
                   + ([] if parent_stale else [(env.ids["task"], "subtask_of")]))
    assert edges_from(env.home, node_id) == edges
    assert _rewarded(before, all_utility(env)) == (set() if goal_stale else {env.ids["goal"]})
    assert (_parent_meta(env) == meta) == parent_stale
    if goal_stale:
        assert post in ([], [[]]) and _enactments(env) == 3, post


@requires_linux_owner
@pytest.mark.parametrize("first_current", [True, False], ids=["superseded_later", "current_later"])
def test_k8_a_replay_gives_the_first_answer_after_the_targets_changed(env, first_current):
    """Which of the goal and parent keys is there is a fact of the first run. Wrong build: the keys decided by a new
    look at the store."""
    env.arm()
    if not first_current:
        _not_current(env, "goal", "task")
    payload = {**tk_goal(env.ids), **tk_parent(env.ids)}
    with env.owner() as o:
        fresh = tk_send(env, o, payload, "cell-k8")
        execute(env.home, "UPDATE nodes SET is_current = ? WHERE id IN (?, ?)",
                (0 if first_current else 1, env.ids["goal"], env.ids["task"]))
        after = store_rows(env.home)
        replay = tk_send(env, o, payload, "cell-k8")
    assert replay["result"]["duplicate"] is True, replay
    assert replay["result"]["reply"] == fresh["result"]["reply"]
    assert ("serves_goal" in reply_of(fresh)) == first_current
    assert store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("name,payload", TK_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_replay_creates_nothing_rewards_once_and_gives_the_first_answer(env, name, payload):
    """Wrong builds: a replay that re-inserts or rewards again; `implements` rebuilt another way than the body's."""
    env.arm()
    before = all_utility(env)
    p = payload(env.ids)
    with env.owner() as o:
        fresh = tk_send(env, o, p, "cell-replay")
        after, rewarded = store_rows(env.home), all_utility(env)
        replay = tk_send(env, o, p, "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    [(node_id, _claim, _emb)] = tk_nodes(env)
    assert replay["result"]["reply"] == fresh["result"]["reply"] == json.dumps(tk_reply(p, node_id, env.ids))
    assert _rewarded(before, rewarded) == tk_rewarded(p, env.ids)
    assert all_utility(env) == rewarded and store_rows(env.home) == after
    assert len(ledger_rows(env.home, TASK)) == 1


@requires_linux_owner
@pytest.mark.parametrize("others", [[], ["o0"]], ids=["alone", "among_others"])
def test_the_tasks_own_id_in_implements_ids_is_left_out_of_both_answers(env, others):
    """#5524: the body drops the new task's own id, and `implements` is rebuilt from the call. Wrong builds: a reply
    that lists the id; a call that names only that id refused, because the row has no `implements` key."""
    env.arm()
    own, good = _next_id(env, "task"), [env.ids[k] for k in others]
    payload = {**tk_plain(env.ids), "implements_ids": ",".join([own, *good, own])}
    with env.owner() as o:
        fresh = tk_send(env, o, payload, "cell-own-id")
        replay = tk_send(env, o, payload, "cell-own-id")
    assert fresh["status"] == replay["status"] == "ok", (fresh, replay)
    assert replay["result"]["duplicate"] is True and replay["result"]["reply"] == fresh["result"]["reply"], replay
    reply = reply_of(fresh)
    assert reply["task_id"] == own, reply  # or the cell guessed wrong and shows nothing
    assert reply.get("implements") == (good or None) and ("implements" in reply) == bool(good), reply
    assert own not in [target for target, *_ in query(
        env.home, "SELECT target_id FROM edges WHERE source_id = ?", (own,))]


# --- what the row holds -----------------------------------------------------------------------------------------


@requires_linux_owner
def test_k9_no_text_of_the_call_is_in_the_ledger_row(env):
    """A marker in the description and in a missing implemented id, given twice. The one id of the call in the row is
    the goal of the reset, stored as for the other tools with a reset. Wrong builds: the whole reply or the params
    stored; a text field or id list declared `scalar`."""
    env.arm()
    payload = tk_marked(env.ids)
    with env.owner() as o:
        fresh = reply_of(tk_send(env, o, payload, "cell-text-row"))
        replay = reply_of(tk_send(env, o, payload, "cell-text-row"))
    assert fresh["status"] == "created" and replay == fresh, (fresh, replay)
    assert fresh["description"] == "SENTINEL-desc"
    assert fresh["implements"] == ["SENTINEL-missing", env.ids["o0"], "SENTINEL-missing"], fresh
    [row] = ledger_rows(env.home, TASK)
    assert "SENTINEL" not in repr(row), row
    for key in ("o0", "task"):
        assert env.ids[key] not in repr(row), (key, row)
    assert repr(row).count(env.ids["goal"]) == 1, row
    [stored] = [json.loads(v) for v in row.values() if isinstance(v, str) and '"form"' in v]
    assert stored["result"]["post"] == tk_post(payload), stored


@requires_linux_owner
def test_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    """Wrong builds: the failure dropped on the owner path or on replay; its detail stored with the row."""
    env.arm()
    payload, block = tk_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(tk_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(tk_send(env, o, payload, "cell-down", block=block))
    assert "embedder down" in fresh["embedding_failure"]["message"] and replay == fresh, (fresh, replay)
    assert f"{PLANT}-embedder" not in repr(ledger_rows(env.home, TASK))
    [(_node, _claim, stored)] = tk_nodes(env)
    assert stored is None


# --- a damaged stored value is refused --------------------------------------------------------------------------

#: (name, what is changed in the stored form of a create with a goal and a parent)
BAD_FORMS = [
    ("scope_unknown", lambda f: f.update(scope="SENTINEL")),
    ("scope_number", lambda f: f.update(scope=5)),
    ("task_status_unknown", lambda f: f.update(task_status="SENTINEL")),
    ("status_unknown", lambda f: f.update(status="SENTINEL")),
    ("base_text", lambda f: f.update(importance_base="2.0")),
    ("base_bool", lambda f: f.update(importance_base=True)),
    ("base_another_number", lambda f: f.update(importance_base=2.5)),
    ("base_int", lambda f: f.update(importance_base=int(f["importance_base"]))),
    ("id_number", lambda f: f.update(task_id=5)),
    ("id_empty", lambda f: f.update(task_id="")),
    ("id_absent", lambda f: f.pop("task_id")),
    ("both_goal_keys", lambda f: f.update(non_current_goal_id=None)),
    ("both_parent_keys", lambda f: f.update(non_current_parent_task_id=None)),
    ("undeclared_key", lambda f: f.update(SENTINEL="SENTINEL")),
    ("rebuild_slot", lambda f: f.update({"$rebuild": 0})),  # a slot that other tools have
]


def _rewrite_form(env, change) -> None:
    [row] = ledger_rows(env.home, TASK)
    [column] = [c for c, v in row.items() if isinstance(v, str) and '"form"' in v]
    stored = json.loads(row[column])
    change(stored["result"]["form"])
    execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?",
            (json.dumps(stored, separators=(",", ":")), TASK))


@requires_linux_owner
@pytest.mark.parametrize("change", [c for _, c in BAD_FORMS], ids=[n for n, _ in BAD_FORMS])
def test_a_replay_of_a_damaged_row_is_refused_in_words(env, change):
    """Wrong build: the stored values given to the agent as they are."""
    env.arm()
    payload = {**tk_goal(env.ids), **tk_parent(env.ids)}
    with env.owner() as o:
        assert reply_of(tk_send(env, o, payload, "cell-damaged"))["status"] == "created"
        _rewrite_form(env, change)
        after = store_rows(env.home)
        replay = tk_send(env, o, payload, "cell-damaged")
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed" and "SENTINEL" not in json.dumps(replay), replay
    assert len(tk_nodes(env)) == 1 and store_rows(env.home) == after


#: (name, payload, what is changed): the row says less, more or other than the call it is replayed for.
OTHER_KEYS = [
    ("description_lost", tk_full, lambda f: f.pop("description")),
    ("goal_lost", tk_full, lambda f: f.pop("serves_goal")),
    ("implements_lost", tk_full, lambda f: f.pop("implements")),
    ("parent_lost", tk_full, lambda f: f.pop("parent_task")),
    ("scope_of_another_call", tk_full, lambda f: f.update(scope="routine")),
    ("goal_added", tk_plain, lambda f: f.update(serves_goal=None)),
    ("stale_goal_added", tk_plain, lambda f: f.update(non_current_goal_id=None)),
    ("implements_added", tk_plain, lambda f: f.update(implements=None)),
    ("parent_added", tk_plain, lambda f: f.update(parent_task=None)),
    ("stale_parent_added", tk_plain, lambda f: f.update(non_current_parent_task_id=None)),
]


@requires_linux_owner
@pytest.mark.parametrize("payload,change", [r[1:] for r in OTHER_KEYS], ids=[r[0] for r in OTHER_KEYS])
def test_a_replay_of_a_row_whose_keys_are_not_those_of_the_call_is_refused(env, payload, change):
    """Wrong build: a key the row has lost is left out of the reply without a word."""
    env.arm()
    with env.owner() as o:
        assert reply_of(tk_send(env, o, payload(env.ids), "cell-keys"))["status"] == "created"
        _rewrite_form(env, change)
        after = store_rows(env.home)
        replay = tk_send(env, o, payload(env.ids), "cell-keys")
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed", replay
    assert len(tk_nodes(env)) == 1 and store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("base", [tk_plain, tk_full], ids=["plain", "full"])
def test_control_a_replay_of_the_row_rewritten_unchanged_gives_the_first_answer(env, base):
    """CONTROL for the two cells above."""
    env.arm()
    payload = base(env.ids)
    with env.owner() as o:
        fresh = tk_send(env, o, payload, "cell-damaged")
        _rewrite_form(env, lambda form: None)
        replay = tk_send(env, o, payload, "cell-damaged")
    assert replay["status"] == "ok" and replay["result"]["reply"] == fresh["result"]["reply"], replay


@requires_linux_owner
@pytest.mark.parametrize("change", [{"scope": "sometime"}, {"task_status": "other"}, {"status": "other"},
                                    {"importance_base": "2.0"}, {"non_current_goal_id": "x"},
                                    {"non_current_parent_task_id": "x"}],
                         ids=["scope", "task_status", "status", "base", "both_goal_keys", "both_parent_keys"])
def test_a_value_outside_the_known_ones_is_never_stored(env, monkeypatch, change):
    """Wrong build: the stored values checked only on the way back. The write fails as a whole."""
    env.arm()
    before = store_rows(env.home)
    tw = tool_writes()
    body = tw.run_body

    def changed(tool, *args, **kwargs):
        return json.dumps({**json.loads(body(tool, *args, **kwargs)), **change})

    monkeypatch.setattr(tw, "run_body", changed)
    with env.owner() as o:
        answer = tk_send(env, o, {**tk_goal(env.ids), **tk_parent(env.ids)}, "cell-write-bad")
    assert answer["status"] != "ok", answer
    _nothing_written(env, before)


# --- the body inside the owner's lock ---------------------------------------------------------------------------


@requires_linux_owner
def test_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch):
    """While the body runs under the owner's lock: no store connection of its own, no socket, no embedder call, no
    cache write, no file opened under the home except config.json. Wrong build: today's `verify_write_durability`
    left in the body (it connects to the store)."""
    env.arm()
    home, tw = env.home, tool_writes()
    inside, violations, ran = threading.local(), [], []

    def active():
        return getattr(inside, "on", False)

    def guard(label, real):
        def call(*a, **k):
            if active():
                violations.append((label, repr(a[:1])))
            return real(*a, **k)
        return call

    def open_guard(real):
        def call(file, *a, **k):
            if active() and str(file).startswith(str(home)) and not str(file).endswith("config.json"):
                violations.append(("open", os.path.basename(str(file))))
            return real(file, *a, **k)
        return call

    real_run = tw.run_body

    def run_body(*a, **k):
        ran.append(a[0])
        inside.on = True
        try:
            return real_run(*a, **k)
        finally:
            inside.on = False

    fake = env.embedder(monkeypatch)
    monkeypatch.setattr(fake, "embed", guard("embed", fake.embed))
    monkeypatch.setattr(tw, "run_body", run_body)
    with env.owner() as o:
        monkeypatch.setattr(sqlite3, "connect", guard("sqlite3.connect", sqlite3.connect))
        monkeypatch.setattr(socket.socket, "connect", guard("socket.connect", socket.socket.connect))
        monkeypatch.setattr(env.core, "_write_json_cache_atomic",
                            guard("cache_write", env.core._write_json_cache_atomic))
        monkeypatch.setattr(builtins, "open", open_guard(builtins.open))
        monkeypatch.setattr(io, "open", open_guard(io.open))
        try:
            answer = tk_send(env, o, tk_full(env.ids), "cell-sweep")
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok", answer
    assert ran == [TASK], ran
    assert violations == [], violations
