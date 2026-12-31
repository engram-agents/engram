"""S-4.3 step 6 cells for `engram_add_lesson`, part 1 (#5473): today's behaviour, the registries and the owner itself,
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
                          path_matches, query, store_rows, tool_writes)
from _s43_harness import (BLOCK_SHA, BLOCK_VECTOR, LESSON, LS_ID, LS_PAYLOADS, LS_REFUSALS, LS_ROW_SQL,
                          LS_SIMILAR_KEYS, PLANT, REASON_TEXT, REGISTRY, all_utility, edges_from, edges_to, env,
                          failure_block, fake_vector, history, incident_index, leftover_flag, ls_block, ls_command,
                          ls_edges, ls_full, ls_incoming, ls_marked, ls_nodes, ls_plain, ls_reply, ls_row, ls_send,
                          ls_text, reply_of, sha, vec_rows)
from test_s41_owner_5437 import with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import _class_of

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [n for n, _ in LS_PAYLOADS]
REFUSAL_IDS = [r[0] for r in LS_REFUSALS]
TURN = 500
#: What the body writes: a creating body's statements without the reward.
LESSON_WRITES = {w for w in BODY_WRITES if w not in (("update", "nodes", "utility_score"),
                                                     ("savepoint", "BEGIN", None))}
POST = [["incidents"], ["triggers"]]


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _nothing_written(env, before):
    """No node, edge, audit row, id sequence or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, LESSON) == []


def _without_similar(text: str) -> dict:
    return {k: v for k, v in json.loads(text).items() if k not in LS_SIMILAR_KEYS}


# --- today's behaviour (controls, green on the base) ------------------------------------------------------------


@pytest.mark.parametrize("name,payload", LS_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_node_as_today(env, name, payload):
    """CONTROL. Today's reply, the stored row, the edges, the history row, no reward."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    before = all_utility(env)
    p = payload(env.ids)
    text = env.call(LESSON, json.dumps(p))
    [(node_id, _claim, _emb)] = ls_nodes(env)
    assert node_id.startswith("ls_")
    got, expected = _without_similar(text), ls_reply(p, node_id)
    assert got == expected and list(got) == list(expected)
    assert query(env.home, LS_ROW_SQL, (node_id,)) == [ls_row(p)]
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == ls_edges(p, env.ids)
    assert edges_to(env.home, node_id) == ls_incoming(p)
    assert history(env.home, node_id) == [("created", "lesson", {"confidence": None})]
    assert all_utility(env) == before


@pytest.mark.parametrize("name,payload,phrase,_e,prepare", LS_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, name, payload, phrase, _e, prepare):
    """CONTROL (L1). The text of each refusal and which of two comes first."""
    env.arm()
    env.set_flag(ABSENT)
    prepare(env.home, env.ids)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    reply = json.loads(env.call(LESSON, env.text(payload)))
    assert phrase in reply["error"] and "status" not in reply, reply
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


def test_control_the_hand_list_is_what_the_direct_path_writes(env, monkeypatch):
    """CONTROL for the allowlist cell, and the measurement of it."""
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
            m.setattr(env.srv._epistemic_mod, "_update_incident_index", lambda *a: None)
            assert json.loads(env.call(LESSON, env.text(ls_full)))["status"] == "created"
    assert seen == LESSON_WRITES, (sorted(seen - LESSON_WRITES, key=repr), sorted(LESSON_WRITES - seen, key=repr))


# --- registries -------------------------------------------------------------------------------------------------


def test_the_tool_is_in_the_create_registries(env):
    tw = tool_writes()
    assert LESSON in set(getattr(tw, REGISTRY))
    assert tw.CREATED_ID_KEYS[LESSON] == LS_ID
    assert tw.retry_class(LESSON, ls_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[LESSON] == "engram_inspect"
    assert "using the claim text" in tw.search_step(LESSON), tw.search_step(LESSON)
    assert LESSON in tw.POST_COMMIT_TOOLS


@requires_linux_owner
def test_the_tool_is_a_recording_write_method_with_a_minimal_form(env):
    """Wrong build: the op served without a ledger row."""
    assert LESSON in env.eo.WRITE_METHODS, f"{LESSON} is not in the owner's WRITE_METHODS"
    assert LESSON in env.lg.RECORDING_OPS and LESSON in env.lg.MINIMAL_FORMS and LESSON in env.lg.VECTOR_WRITE_OPS
    env.arm()
    with env.owner() as o:
        assert LESSON in o._methods and o._method_kinds.get(LESSON) == "write"


def test_each_reply_field_has_its_class_and_every_leaf_is_declared(env, monkeypatch):
    """Wrong builds: a free text stored as a scalar; a reply field with no class; the similar keys declared (they are
    the server's, never the owner's)."""
    declared = tool_writes().REPLY_FIELDS[LESSON]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    scalar = {"status", LS_ID, "reasoning_class", "importance_anchored", "embedding_failure"}
    echo = {"claim", "reasoning_type", "scaffolding_nudge", "prevention_type", "tripwire_priority", "incident_nodes",
            "context_nodes", "generalized_by", "unarmed_warning", "recall_summary_overrun"}
    for paths, cls in ((scalar, "scalar"), (echo, "echo")):
        for path in paths:
            assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared
    assert not set(declared) & set(LS_SIMILAR_KEYS), declared
    seen = []
    for fail in (0, -1):
        for _name, payload in LS_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=fail)
            reply = _without_similar(env.call(LESSON, env.text(payload)))
            assert ("embedding_failure" in reply) == bool(fail), reply
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


# --- the allow-list ---------------------------------------------------------------------------------------------


def test_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Wrong build: the list with the reward's utility update and savepoint."""
    allows = env.eo._tool_write_allows(LESSON)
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
    assert admitted == LESSON_WRITES, (sorted(admitted - LESSON_WRITES, key=repr),
                                       sorted(LESSON_WRITES - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code


def test_the_index_tables_are_admitted_exactly_as_measured(env):
    allows = env.eo._tool_write_allows(LESSON)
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
@pytest.mark.parametrize("statement", ["UPDATE nodes SET claim = 'changed'", "UPDATE nodes SET metadata = '{}'",
                                       "UPDATE nodes SET utility_score = 1", "DELETE FROM edges",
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
    monkeypatch.setattr(tool_writes(), LESSON, planted, raising=False)
    with env.owner() as o:
        answer = ls_send(env, o, ls_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


# --- on the wire ------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,payload", LS_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_good_vector_is_stored_with_its_row_edges_and_mirror(env, name, payload):
    """Wrong builds: the durability skip missing; the similar search run in the owner; another row or edge."""
    env.arm()
    _set_turn(env)
    before = all_utility(env)
    with env.owner() as o:
        p = payload(env.ids)
        answer = ls_send(env, o, p, "cell-good")
    reply = reply_of(answer)
    [(node_id, _claim, stored)] = ls_nodes(env)
    expected = ls_reply(p, node_id)
    assert reply == expected and list(reply) == list(expected)
    assert answer["verdict"] == "durable", answer
    assert json.loads(stored) == fake_vector(ls_text(p))
    assert query(env.home, LS_ROW_SQL, (node_id,)) == [ls_row(p)]
    assert edges_from(env.home, node_id) == ls_edges(p, env.ids)
    assert edges_to(env.home, node_id) == ls_incoming(p)
    assert history(env.home, node_id) == [("created", "lesson", {"confidence": None})]
    assert all_utility(env) == before
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


@requires_linux_owner
def test_an_unknown_payload_field_is_refused_on_the_wire(env):
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(ls_send(env, o, {**ls_plain(env.ids), "node_id": "x"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


def _spy_post(env, monkeypatch) -> list:
    tw, seen = tool_writes(), []
    real = tw.run_post_commit

    def spy(calls, *a, **k):
        seen.append([list(c) for c in calls])
        return real(calls, *a, **k)

    monkeypatch.setattr(tw, "run_post_commit", spy)
    return seen


@requires_linux_owner
@pytest.mark.parametrize("name,payload,phrase,_e,prepare", LS_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, monkeypatch, name, payload, phrase, _e, prepare):
    """L1. The same text as today, no node, no used id, no edge, no ledger row, no post-commit call, the cache files
    unchanged."""
    env.arm()
    env.set_flag(ABSENT)
    prepare(env.home, env.ids)
    off = env.call(LESSON, env.text(payload))
    before, caches = store_rows(env.home), cache_bytes(env.home)
    post = _spy_post(env, monkeypatch)
    with env.owner() as o:
        answer = ls_send(env, o, payload(env.ids), "cell-refused")
        assert answer["status"] == "ok", answer
        assert answer["result"]["reply"] == off and phrase in json.loads(off)["error"], answer
        _nothing_written(env, before)
        assert post == [] and cache_bytes(env.home) == caches, post
        assert reply_of(ls_send(env, o, ls_plain(env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
def test_l2_the_cycle_refusal_leaves_no_node(env, monkeypatch):
    """Wrong build: the owner commits after a returned error."""
    env.arm()
    before, caches = store_rows(env.home), cache_bytes(env.home)
    payload = ls_full(env.ids)
    with env.owner() as o:
        with monkeypatch.context() as m:
            m.setattr(env.core, "_generalizes_cycle_path", lambda conn, parent, child: [child, parent, child])
            reply = reply_of(ls_send(env, o, payload, "cell-cycle"))
        assert "would close a cycle" in reply["error"], reply
        _nothing_written(env, before)
        assert cache_bytes(env.home) == caches
        assert reply_of(ls_send(env, o, payload, "cell-cycle"))["status"] == "created"


# --- one transaction --------------------------------------------------------------------------------------------

#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Wrong builds: a body whose first half commits on its own; a failed edge insert swallowed."""
    for n in range(1, 300):
        env.arm()
        payload = ls_full(env.ids)
        before = store_rows(env.home)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = ls_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 10, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok" or "error" in json.loads(answer["result"]["reply"]):
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, LESSON) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = ls_nodes(env)
        assert edges_to(env.home, node_id) == ls_incoming(payload), (n, proxy.fired)
        assert len(history(env.home, node_id)) == 1, (n, proxy.fired)
        assert len(ledger_rows(env.home, LESSON)) == 1, (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_a_failed_commit_leaves_the_store_as_it_was(env):
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = ls_send(env, o, ls_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("wrong", [lambda p: p["claim"], lambda p: ls_text(p).strip()],
                         ids=["claim_alone", "text_stripped"])
def test_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, wrong):
    """Wrong build: the probe vector (of the claim alone) sent for a lesson with recall fields."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        payload = ls_full(env.ids)
        text = wrong(payload)
        assert text != ls_text(payload)
        answer = ls_send(env, o, payload, "cell-text",
                         block=ls_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, before)
        assert ls_send(env, o, payload, "cell-text")["status"] == "ok"


# --- the post-commit part, replay (L3, L10, L14) ----------------------------------------------------------------


@requires_linux_owner
def test_l3_an_owner_that_dies_before_the_rebuild_is_made_good_by_the_resend(env, monkeypatch):
    """Wrong build: `_update_incident_index` as the post-commit call, with the claim and nudge in it."""
    env.arm()
    payload = {**ls_marked(env.ids), "incident_ids": f"{env.ids['o0']},{env.ids['o3']}"}
    tw = tool_writes()
    with env.owner() as o:
        with monkeypatch.context() as m:
            m.setattr(tw, "run_post_commit", lambda calls, *a, **k: [])  # it dies here: nothing is rebuilt
            fresh = ls_send(env, o, payload, "cell-killed")
        assert env.ids["o3"] not in incident_index(env.home)
        post = _spy_post(env, monkeypatch)
        replay = ls_send(env, o, payload, "cell-killed")
    assert replay["result"]["duplicate"] is True, replay
    assert replay["result"]["reply"] == fresh["result"]["reply"]
    assert post == [POST], post
    [(node_id, _claim, _emb)] = ls_nodes(env)
    index = incident_index(env.home)
    assert index[env.ids["o0"]]["lesson_id"] == node_id and index[env.ids["o3"]]["lesson_id"] == node_id, index
    [row] = ledger_rows(env.home, LESSON)
    assert "SENTINEL" not in repr(row), row
    [stored] = [json.loads(v) for v in row.values() if isinstance(v, str) and '"form"' in v]
    assert stored["result"]["post"] == POST, stored


@requires_linux_owner
def test_l10_a_replay_after_a_parent_is_superseded_still_names_it(env):
    """Wrong build: `generalized_by` from a new look at the store."""
    env.arm()
    payload = ls_full(env.ids)
    with env.owner() as o:
        fresh = ls_send(env, o, payload, "cell-l10")
        execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id IN (?, ?)",
                (env.ids["cornerstone"], env.ids["lesson"]))
        after = store_rows(env.home)
        replay = ls_send(env, o, payload, "cell-l10")
    assert replay["result"]["duplicate"] is True, replay
    assert replay["result"]["reply"] == fresh["result"]["reply"]
    assert reply_of(replay)["generalized_by"] == [env.ids["cornerstone"], env.ids["lesson"]]
    assert store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("name,payload", LS_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_replay_creates_nothing_and_gives_the_first_answer(env, name, payload):
    env.arm()
    p = payload(env.ids)
    with env.owner() as o:
        fresh = ls_send(env, o, p, "cell-replay")
        after = store_rows(env.home)
        replay = ls_send(env, o, p, "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    [(node_id, _claim, _emb)] = ls_nodes(env)
    assert replay["result"]["reply"] == fresh["result"]["reply"] == json.dumps(ls_reply(p, node_id))
    assert store_rows(env.home) == after and len(ledger_rows(env.home, LESSON)) == 1


@requires_linux_owner
def test_l14_two_lessons_on_one_incident_at_once_both_exist_and_the_later_is_named(env):
    env.arm()
    answers = {}
    with env.owner() as o:
        def send(n):
            answers[n] = ls_send(env, o, {**ls_plain(env.ids), "claim": f"{PLANT}-lesson-claim number {n}"},
                                 f"cell-both-{n}")

        threads = [threading.Thread(target=send, args=(n,)) for n in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert [reply_of(answers[n])["status"] for n in (1, 2)] == ["created", "created"], answers
    assert len(ls_nodes(env)) == 2
    [(last,)] = query(env.home, "SELECT target_id FROM edges WHERE relation = 'exemplifies' AND source_id = ? "
                                "ORDER BY id DESC LIMIT 1", (env.ids["o0"],))
    assert incident_index(env.home)[env.ids["o0"]]["lesson_id"] == last


@requires_linux_owner
def test_l5_a_held_post_commit_turn_keeps_the_lesson_and_says_skipped(env):
    env.arm()
    with env.owner() as o:
        with o._tool_post_commit_lock:
            reply = reply_of(ls_send(env, o, ls_plain(env.ids), "cell-held"))
    assert reply["status"] == "created" and reply["post_commit"]["status"] == "skipped", reply
    assert "write committed" in reply["post_commit"]["detail"], reply
    assert len(ls_nodes(env)) == 1


@requires_linux_owner
@pytest.mark.parametrize("name", ["_rebuild_incidents_cache", "_rebuild_principle_triggers"])
def test_l5_a_failed_rebuild_never_costs_the_lesson(env, monkeypatch, name):
    """A lesson's reply has no rebuild slot, so a failed rebuild is not named in it. Wrong build: the failure taking
    the reply or the lesson with it."""
    env.arm()
    real = getattr(env.core, name)

    def fails(*a, **k):
        if env.core.in_owner_write():
            return real(*a, **k)
        raise RuntimeError(f"{PLANT}-rebuild")

    monkeypatch.setattr(env.core, name, fails)
    with env.owner() as o:
        reply = reply_of(ls_send(env, o, ls_plain(env.ids), "cell-failed"))
    assert reply["status"] == "created" and len(ls_nodes(env)) == 1, reply


# --- what the row holds, and a damaged row (L9) -----------------------------------------------------------------


@requires_linux_owner
def test_l9_no_text_of_the_call_is_in_the_ledger_row(env):
    """Wrong builds: the whole reply or the params stored; a text field or id list declared `scalar`."""
    env.arm()
    payload = ls_marked(env.ids)
    with env.owner() as o:
        fresh = reply_of(ls_send(env, o, payload, "cell-text-row"))
        replay = reply_of(ls_send(env, o, payload, "cell-text-row"))
    assert fresh["status"] == "created" and replay == fresh, (fresh, replay)
    assert fresh["context_nodes"] == ["SENTINEL-missing", env.ids["o5"]], fresh
    [row] = ledger_rows(env.home, LESSON)
    assert "SENTINEL" not in repr(row), row
    for key in ("o0", "o5"):
        assert env.ids[key] not in repr(row), (key, row)


@requires_linux_owner
def test_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    env.arm()
    payload, block = ls_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(ls_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(ls_send(env, o, payload, "cell-down", block=block))
    assert "embedder down" in fresh["embedding_failure"]["message"] and replay == fresh, (fresh, replay)
    assert f"{PLANT}-embedder" not in repr(ledger_rows(env.home, LESSON))
    [(_node, _claim, stored)] = ls_nodes(env)
    assert stored is None


BAD_FORMS = [
    ("status_unknown", lambda f: f.update(status="SENTINEL")),
    ("id_number", lambda f: f.update(lesson_id=5)),
    ("id_empty", lambda f: f.update(lesson_id="")),
    ("id_absent", lambda f: f.pop("lesson_id")),
    ("class_unknown", lambda f: f.update(reasoning_class="SENTINEL")),
    ("anchored_false", lambda f: f.update(importance_anchored=False)),
    ("anchored_number", lambda f: f.update(importance_anchored=1)),
    ("echo_holds_a_value", lambda f: f.update(claim="SENTINEL")),
    ("undeclared_key", lambda f: f.update(SENTINEL="SENTINEL")),
    ("rebuild_slot", lambda f: f.update({"$rebuild": 0})),
]

#: (name, payload, what is changed): the row says less, more or other than the call it is replayed for.
OTHER_KEYS = [
    ("claim_lost", ls_full, lambda f: f.pop("claim")),
    ("incidents_lost", ls_full, lambda f: f.pop("incident_nodes")),
    ("parents_lost", ls_full, lambda f: f.pop("generalized_by")),
    ("warning_lost", ls_command, lambda f: f.pop("unarmed_warning")),
    ("parents_added", ls_plain, lambda f: f.update(generalized_by=None)),
    ("warning_added", ls_plain, lambda f: f.update(unarmed_warning=None)),
    ("overrun_added", ls_plain, lambda f: f.update(recall_summary_overrun=None)),
]


def _rewrite_form(env, change) -> None:
    [row] = ledger_rows(env.home, LESSON)
    [column] = [c for c, v in row.items() if isinstance(v, str) and '"form"' in v]
    stored = json.loads(row[column])
    change(stored["result"]["form"])
    execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?",
            (json.dumps(stored, separators=(",", ":")), LESSON))


def _damaged_replay(env, payload, change) -> None:
    env.arm()
    with env.owner() as o:
        p = payload(env.ids)
        assert reply_of(ls_send(env, o, p, "cell-damaged"))["status"] == "created"
        _rewrite_form(env, change)
        after = store_rows(env.home)
        replay = ls_send(env, o, p, "cell-damaged")
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed" and "SENTINEL-" not in json.dumps(replay), replay
    assert len(ls_nodes(env)) == 1 and store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("change", [c for _, c in BAD_FORMS], ids=[n for n, _ in BAD_FORMS])
def test_a_replay_of_a_damaged_row_is_refused_in_words(env, change):
    _damaged_replay(env, ls_full, change)


@requires_linux_owner
@pytest.mark.parametrize("payload,change", [r[1:] for r in OTHER_KEYS], ids=[r[0] for r in OTHER_KEYS])
def test_a_replay_of_a_row_whose_keys_are_not_those_of_the_call_is_refused(env, payload, change):
    _damaged_replay(env, payload, change)


@requires_linux_owner
def test_control_a_replay_of_the_row_rewritten_unchanged_gives_the_first_answer(env):
    env.arm()
    payload = ls_full(env.ids)
    with env.owner() as o:
        fresh = ls_send(env, o, payload, "cell-damaged")
        _rewrite_form(env, lambda form: None)
        replay = ls_send(env, o, payload, "cell-damaged")
    assert replay["status"] == "ok" and replay["result"]["reply"] == fresh["result"]["reply"], replay


@requires_linux_owner
@pytest.mark.parametrize("change", [{"status": "other"}, {"reasoning_class": "other"}, {"importance_anchored": 1}],
                         ids=["status", "class", "anchored"])
def test_a_value_outside_the_known_ones_is_never_stored(env, monkeypatch, change):
    env.arm()
    before = store_rows(env.home)
    tw = tool_writes()
    body = tw.run_body

    def changed(tool, *args, **kwargs):
        return json.dumps({**json.loads(body(tool, *args, **kwargs)), **change})

    monkeypatch.setattr(tw, "run_body", changed)
    with env.owner() as o:
        answer = ls_send(env, o, ls_full(env.ids), "cell-write-bad")
    assert answer["status"] != "ok", answer
    _nothing_written(env, before)


# --- the body inside the owner's lock ---------------------------------------------------------------------------


@requires_linux_owner
def test_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch):
    """While the body runs under the owner's lock: no store connection of its own, no socket, no embedder call, no
    similar search, no cache write, no file opened under the home except config.json."""
    env.arm()
    home, tw = env.home, tool_writes()
    inside, violations, ran = threading.local(), [], []

    def guard(label, real):
        def call(*a, **k):
            if getattr(inside, "on", False):
                violations.append((label, repr(a[:1])))
            return real(*a, **k)
        return call

    def open_guard(real):
        def call(file, *a, **k):
            if (getattr(inside, "on", False) and str(file).startswith(str(home))
                    and not str(file).endswith("config.json")):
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
        for name in ("_similar_existing_matches", "_similarity_probe_vector"):
            monkeypatch.setattr(env.core, name, guard(name, getattr(env.core, name)))
        monkeypatch.setattr(builtins, "open", open_guard(builtins.open))
        monkeypatch.setattr(io, "open", open_guard(io.open))
        try:
            answer = ls_send(env, o, ls_full(env.ids), "cell-sweep")
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok", answer
    assert ran == [LESSON], ran
    assert violations == [], violations
