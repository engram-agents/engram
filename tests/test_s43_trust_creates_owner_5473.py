"""S-4.3 step 2 cells for `engram_add_trust_signal` and `engram_add_person`, part 1 (#5473): today's behaviour, the
registries and the owner itself, on the wire. One body of cells, parametrised over the two tools.

Written BEFORE the implementation. The payloads and every expectation are written by hand in `_s43_harness`. Each
docstring names the wrong build the cell is there to catch.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import random
import re
import socket
import sqlite3
import sys
import threading
import time

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FIELD_CLASS_NAMES, cache_bytes, execute, integrity_ok, leaf_paths, ledger_rows,
                          path_matches, query, store_rows, tool_writes, wire)
from _s43_harness import (BLOCK_SHA, BLOCK_VECTOR, PLANT, REASON_TEXT, REGISTRY, ROLE_WARNING, S2_BODIES, S2_EDGES, S2_FULL,
                          S2_HISTORY, S2_ID_KEYS, S2_ID_PREFIXES, S2_MARKED, S2_PAYLOADS, S2_PLAIN, S2_REFUSALS,
                          S2_REPLY, S2_REPLY_CLASSES, S2_REWARDED, S2_ROW, S2_ROW_SQL, S2_SEARCH_FIELDS, S2_TEXT,
                          S2_WRONG_TEXTS, STEP2_TOOLS, block_reward, edges_from, env, failure_block, fake_vector,
                          history, leftover_flag, params, reply_of, s2_block, s2_nodes, s2_send, sha, utility,
                          vec_rows, tier_refusal)
from test_s41_owner_5437 import with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import _class_of

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [f"{t}-{n}" for t, n, _ in S2_PAYLOADS]
REFUSAL_IDS = [f"{r[0]}-{r[1]}" for r in S2_REFUSALS]
TURN = 500  # far from the template's turn, so the importance anchor's turn can be seen

#: A trust signal cites nothing for reward: no utility update and no reward savepoint.
_REWARD_WRITES = {("update", "nodes", "utility_score"), ("savepoint", "BEGIN", None)}
WRITES = {tool: BODY_WRITES for tool in STEP2_TOOLS}
WRITES["engram_add_trust_signal"] = BODY_WRITES - _REWARD_WRITES


@pytest.fixture(autouse=True)
def _self_id(env):
    """The template's self-anchor, for the refusal that names it."""
    env.ids.setdefault("self", query(env.template, "SELECT id FROM nodes WHERE type = 'person' AND "
                                     "json_extract(metadata, '$.is_self') = 1")[0][0])


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _row(env, tool, node_id) -> tuple:
    [row] = query(env.home, S2_ROW_SQL[tool], (node_id,))
    return row


def _cited_utility(env) -> dict:
    return {env.ids[key]: utility(env.home, env.ids[key]) for key in ("o0", "o1", "o2")}


def _rewarded(before: dict, after: dict) -> set:
    return {node_id for node_id in after if after[node_id] > before[node_id]}


def _nothing_written(env, tool, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, tool) == []


# --- today's behaviour (controls, green on the base) ------------------------------------------------------------


@pytest.mark.parametrize("tool,name,payload", S2_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_node_as_today(env, tool, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the edges, the history rows, the rewards, the importance
    anchor at the current turn, no cache write. The hand-written text rule of the harness is checked against the
    product's own."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    before, caches = _cited_utility(env), cache_bytes(env.home)
    p = payload(env.ids)
    text = env.call(tool, json.dumps(p))
    [(node_id, _claim, _emb)] = s2_nodes(env, tool)
    assert node_id.startswith(S2_ID_PREFIXES[tool])
    assert text == json.dumps(S2_REPLY[tool](p, node_id, env.ids))
    assert _row(env, tool, node_id) == S2_ROW[tool](p)
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == S2_EDGES[tool](p, env.ids)
    assert history(env.home, node_id) == S2_HISTORY[tool](p, env.ids)
    assert _rewarded(before, _cited_utility(env)) == S2_REWARDED[tool](p, env.ids)
    assert cache_bytes(env.home) == caches
    conn = env.core._get_db()
    try:
        assert env.core._embedding_text_for_node(conn, node_id) == S2_TEXT[tool](p)
    finally:
        conn.close()


@pytest.mark.parametrize("tool,name,payload,error,_e", S2_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, tool, name, payload, error, _e):
    """CONTROL (the refusals that are new in this step are red on the base)."""
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    assert env.call(tool, env.text(payload)) == json.dumps(error(env.ids))
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_control_the_hand_list_is_what_the_direct_path_writes(env, monkeypatch, tool):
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
            assert json.loads(env.call(tool, env.text(S2_FULL[tool])))["status"] == "created"
    assert seen == WRITES[tool], (sorted(seen - WRITES[tool], key=repr), sorted(WRITES[tool] - seen, key=repr))


# --- registries -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_tool_is_in_the_create_registries(env, tool):
    """Wrong builds: a server branch with the registry left alone; a retry class of `converges`; the read tool of
    a create left out; the wrong id key or search field."""
    tw = tool_writes()
    assert tool in set(getattr(tw, REGISTRY))
    assert tw.CREATED_ID_KEYS[tool] == S2_ID_KEYS[tool]
    assert tw.retry_class(tool, S2_FULL[tool](env.ids)) == "appends"
    assert tw.READ_TOOLS[tool] == "engram_inspect"
    assert f"using the {S2_SEARCH_FIELDS[tool]} text" in tw.search_step(tool), tw.search_step(tool)
    assert tool not in tw.POST_COMMIT_TOOLS


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_tool_is_a_recording_write_method_with_a_minimal_form(env, tool):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert tool in env.eo.WRITE_METHODS, f"{tool} is not in the owner's WRITE_METHODS"
    assert tool in env.lg.RECORDING_OPS and tool in env.lg.MINIMAL_FORMS
    env.arm()
    with env.owner() as o:
        assert tool in o._methods and o._method_kinds.get(tool) == "write"


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_each_reply_field_has_its_class_and_every_leaf_is_declared(env, monkeypatch, tool):
    """Wrong builds: a free text stored as a scalar; a reply field with no class."""
    declared = tool_writes().REPLY_FIELDS[tool]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in S2_REPLY_CLASSES[tool].items():
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared
    seen = []
    for fail in (0, -1):
        for name_tool, _name, payload in S2_PAYLOADS:
            if name_tool != tool:
                continue
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=fail)
            reply = json.loads(env.call(tool, env.text(payload)))
            assert ("embedding_failure" in reply) == bool(fail), reply
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


# --- the allow-list ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_op_is_admitted_to_write_only_what_its_body_writes(env, tool):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    builds: the reward admitted to a tool that rewards nothing; the reward denied to one that does; a wider list."""
    allows = env.eo._tool_write_allows(tool)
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
    assert admitted == WRITES[tool], (sorted(admitted - WRITES[tool], key=repr),
                                      sorted(WRITES[tool] - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code


@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_index_tables_are_admitted_exactly_as_measured(env, tool):
    """Wrong builds: a table family admitted by name; no index write admitted."""
    allows = env.eo._tool_write_allows(tool)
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
                                       "DELETE FROM nodes", "DELETE FROM owner_write_ledger"])
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_a_planted_body_is_refused_at_the_statement(env, monkeypatch, tool, statement):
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
    monkeypatch.setattr(tool_writes(), tool, planted, raising=False)
    with env.owner() as o:
        answer = s2_send(env, o, tool, S2_PLAIN[tool](env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, tool, before)
    assert index_rows(env) == indexes


# --- on the wire ------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool,name,payload", S2_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_good_vector_is_stored_with_its_row_edges_history_and_mirror(env, tool, name, payload):
    """Wrong builds: a NULL embedding on the owner path; another row, edge, history row, anchor or turn; the
    durability skip missing (a read on a fresh connection cannot see the uncommitted row, and the call is then not
    `created`)."""
    env.arm()
    _set_turn(env)
    with env.owner() as o:
        p = payload(env.ids)
        answer = s2_send(env, o, tool, p, "cell-good")
    reply = reply_of(answer)
    [(node_id, _claim, stored)] = s2_nodes(env, tool)
    expected = S2_REPLY[tool](p, node_id, env.ids)
    assert reply == expected and list(reply) == list(expected)
    assert answer["verdict"] == "durable", answer
    assert json.loads(stored) == fake_vector(S2_TEXT[tool](p))
    assert _row(env, tool, node_id) == S2_ROW[tool](p)
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == S2_EDGES[tool](p, env.ids)
    assert history(env.home, node_id) == S2_HISTORY[tool](p, env.ids)
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_an_unknown_payload_field_is_refused_on_the_wire(env, tool):
    """The body re-checks the closed field set. Wrong build: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(s2_send(env, o, tool, {**S2_PLAIN[tool](env.ids), "node_id": "x"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, tool, before)


@requires_linux_owner
@pytest.mark.parametrize("tool,name,payload,error,_e", S2_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, tool, name, payload, error, _e):
    """Wrong builds: a check left to the server wrapper only; the checks reordered or restated outside the body; the
    request id recorded before the body answers; an id used by a refusal."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = s2_send(env, o, tool, payload(env.ids), "cell-refused")
        assert answer["status"] == "ok", answer
        assert answer["result"]["reply"] == json.dumps(error(env.ids)), answer
        _nothing_written(env, tool, before)
        assert reply_of(s2_send(env, o, tool, S2_FULL[tool](env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
@pytest.mark.parametrize("tool,kind,wrong", S2_WRONG_TEXTS, ids=[f"{t}-{k}" for t, k, _ in S2_WRONG_TEXTS])
def test_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, tool, kind, wrong):
    """Wrong builds: the server's text rule differs from the row's; the owner trusting the hash it was sent."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = S2_FULL[tool](env.ids)
        text = wrong(payload)
        assert text != S2_TEXT[tool](payload)
        answer = s2_send(env, o, tool, payload, "cell-text",
                         block=s2_block(env, tool, payload, **{BLOCK_VECTOR: fake_vector(text),
                                                               BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, tool, before)
        assert s2_send(env, o, tool, payload, "cell-text")["status"] == "ok"


# --- one transaction --------------------------------------------------------------------------------------------

#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_a_fault_at_each_statement_leaves_no_partial_write(env, tool):
    """Wrong builds: a body whose first half commits on its own; the reward's failure swallowed."""
    payload = S2_FULL[tool](env.ids)
    for n in range(1, 300):
        env.arm()
        before, cited = store_rows(env.home), _cited_utility(env)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = s2_send(env, o, tool, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 5, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, tool) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = s2_nodes(env, tool)
        assert edges_from(env.home, node_id) == S2_EDGES[tool](payload, env.ids), (n, proxy.fired)
        assert len(history(env.home, node_id)) == len(S2_HISTORY[tool](payload, env.ids)), (n, proxy.fired)
        assert len(ledger_rows(env.home, tool)) == 1, (n, proxy.fired)
        assert _rewarded(cited, _cited_utility(env)) == S2_REWARDED[tool](payload, env.ids), (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_a_failed_commit_leaves_the_store_as_it_was(env, tool):
    """Wrong build: anything committed before the one COMMIT."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = s2_send(env, o, tool, S2_FULL[tool](env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, tool, before)


# --- replay and what the row holds ------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_a_replay_creates_nothing_rewards_once_and_gives_the_first_answer(env, tool):
    """Wrong builds: a replay that re-inserts or rewards again."""
    env.arm()
    before = _cited_utility(env)
    payload = S2_FULL[tool](env.ids)
    with env.owner() as o:
        fresh = s2_send(env, o, tool, payload, "cell-replay")
        after, rewarded = store_rows(env.home), _cited_utility(env)
        replay = s2_send(env, o, tool, payload, "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert len(s2_nodes(env, tool)) == 1
    assert _rewarded(before, rewarded) == S2_REWARDED[tool](payload, env.ids)
    assert _cited_utility(env) == rewarded and store_rows(env.home) == after
    assert len(ledger_rows(env.home, tool)) == 1


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_no_free_text_of_the_call_is_in_the_ledger_row(env, tool):
    """A different marker in every text field the caller can type. Wrong builds: the whole reply or the params
    stored; one text field declared `scalar`."""
    env.arm()
    payload = S2_MARKED[tool](env.ids)
    with env.owner() as o:
        fresh = reply_of(s2_send(env, o, tool, payload, "cell-text-row"))
        replay = reply_of(s2_send(env, o, tool, payload, "cell-text-row"))
    assert fresh["status"] == "created" and replay == fresh, (fresh, replay)
    rows = ledger_rows(env.home, tool)
    assert len(rows) == 1 and "SENTINEL" not in repr(rows), rows


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_an_embedder_failure_is_echoed_on_replay_and_never_stored(env, tool):
    """Wrong builds: the failure dropped on the owner path or on replay; its detail stored with the row."""
    env.arm()
    payload, block = S2_FULL[tool](env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(s2_send(env, o, tool, payload, "cell-down", block=block))
        replay = reply_of(s2_send(env, o, tool, payload, "cell-down", block=block))
    assert "embedder down" in fresh["embedding_failure"]["message"] and replay == fresh, (fresh, replay)
    assert f"{PLANT}-embedder" not in repr(ledger_rows(env.home, tool))
    [(_node, _claim, stored)] = s2_nodes(env, tool)
    assert stored is None


# --- the body inside the owner's lock ---------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool", STEP2_TOOLS)
def test_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch, tool):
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
            answer = s2_send(env, o, tool, S2_FULL[tool](env.ids), "cell-sweep")
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok", answer
    assert ran == [tool], ran
    assert violations == [], violations


# --- the trust signal's own cells -------------------------------------------------------------------------------

TS = "engram_add_trust_signal"


def _rows(env) -> dict:
    """`store_rows` with the random id of a cascade event blanked."""
    return {table: sorted(re.sub(r"cev_[0-9a-f]+", "<CEV>", row) for row in rows)
            for table, rows in store_rows(env.home).items()}


def _both_paths(env, mp, prepare, payload, check):
    """`prepare` a fresh arm, then file the signal directly (flag OFF) and straight to the owner; `check` each. The
    direct path embeds with the same fake that makes the owner call's vector block."""
    stores = []
    for on in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(mp)
        prepare()
        if on:
            with env.owner() as o:
                reply = reply_of(s2_send(env, o, TS, payload, "cell-t"))
        else:
            reply = json.loads(env.call(TS, json.dumps(payload)))
        check(reply)
        stores.append(_rows(env))
    assert stores[0] == stores[1]


def _markers(env, node_id) -> list:
    return query(env.home, "SELECT root_node, root_op FROM cascade_markers WHERE node_id = ?", (node_id,))


def _state(env, node_id) -> tuple:
    [row] = query(env.home, "SELECT status, is_current FROM nodes WHERE id = ?", (node_id,))
    return row


def _supersede(env, old, new) -> None:
    reply = json.loads(env.call("engram_supersede", json.dumps(
        {"old_node_id": env.ids[old], "new_node_id": env.ids[new], "supersede_reason": "a cell"})))
    assert "error" not in reply, reply


def _derivation_on(env, key) -> str:
    """A derivation that cites the observation: the working control, since a supersede DOES mark it."""
    reply = json.loads(env.call("engram_derive", json.dumps(
        {"claim": "A control derivation.", "supporting_ids": [env.ids[key], env.ids["o1"]],
         "logical_chain": "Both fixture claims hold.", "reasoning_type": "deductive_modus_ponens"})))
    assert "derivation_id" in reply, reply
    return reply["derivation_id"]


@requires_linux_owner
def test_t2_a_retracted_observation_is_refused_alike_and_uses_no_id(env):
    """Wrong build: the retracted check lost, or made outside the body."""
    stores = []
    payload = S2_PLAIN[TS](env.ids)
    wanted = json.dumps({"error": (f"source_obs_id '{env.ids['o0']}' has been retracted. A current (non-retracted) "
                                   "observation is required at filing time.")})
    for on in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        execute(env.home, "UPDATE nodes SET status = 'retracted' WHERE id = ?", (env.ids["o0"],))
        before = store_rows(env.home)
        if on:
            with env.owner() as o:
                assert s2_send(env, o, TS, payload, "cell-t2")["result"]["reply"] == wanted
        else:
            assert env.call(TS, json.dumps(payload)) == wanted
        _nothing_written(env, TS, before)
        stores.append(before)
    assert stores[0] == stores[1]


@requires_linux_owner
def test_t5a_a_person_no_longer_current_is_accepted_as_today(env, monkeypatch):
    """TODAY'S BEHAVIOUR, not a wish. Wrong build: an `is_current` check added on the person."""
    def check(reply):
        assert reply["status"] == "created", reply
        node_id = reply["trust_signal_id"]
        assert (env.ids["person"], "about") in edges_from(env.home, node_id)

    _both_paths(env, monkeypatch, lambda: execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (env.ids["person"],)),
                S2_PLAIN[TS](env.ids), check)


@requires_linux_owner
def test_t5b_an_observation_superseded_before_the_call_is_accepted_with_no_marker(env, monkeypatch):
    """TODAY'S BEHAVIOUR, not a wish: the signal cites a superseded observation and nothing marks it. The control is a
    derivation filed before the supersede, which that supersede does mark. Wrong builds: an `is_current` check added
    on the observation; a marker written at filing time."""
    control = []

    def check(reply):
        assert reply["status"] == "created", reply
        node_id = reply["trust_signal_id"]
        assert (env.ids["o0"], "derives_from") in edges_from(env.home, node_id)
        assert _markers(env, control[-1]) == [(env.ids["o0"], "supersede")]
        assert _markers(env, node_id) == [] and _state(env, node_id) == ("active", 1)
        assert history(env.home, node_id) == S2_HISTORY[TS](S2_PLAIN[TS](env.ids), env.ids)

    def prepare():
        control.append(_derivation_on(env, "o0"))
        _supersede(env, "o0", "o2")
        [(current,)] = query(env.home, "SELECT is_current FROM nodes WHERE id = ?", (env.ids["o0"],))
        assert current == 0, "the supersede did not happen"

    _both_paths(env, monkeypatch, prepare, S2_PLAIN[TS](env.ids), check)


@requires_linux_owner
def test_t5c_an_observation_superseded_afterwards_writes_no_marker_on_the_signal(env, monkeypatch):
    """TODAY'S BEHAVIOUR: a trust signal is not claim-bearing, so the cascade walk skips it (issue 3929 owns the
    question of that contract). The control is a derivation on the same observation, marked by the same supersede.
    Wrong build: a marker on the signal from the owner path only."""
    stores = []
    for on in (False, True):
        env.arm()
        env.set_flag(ABSENT)
        env.embedder(monkeypatch)
        control = _derivation_on(env, "o0")
        payload = S2_PLAIN[TS](env.ids)
        if on:
            with env.owner() as o:
                reply = reply_of(s2_send(env, o, TS, payload, "cell-t5c"))
        else:
            reply = json.loads(env.call(TS, json.dumps(payload)))
        node_id = reply["trust_signal_id"]
        _supersede(env, "o0", "o2")
        assert _markers(env, control) == [(env.ids["o0"], "supersede")]
        assert _markers(env, node_id) == [] and _state(env, node_id) == ("active", 1)
        stores.append(_rows(env))
    assert stores[0] == stores[1]


@requires_linux_owner
@pytest.mark.parametrize("claim", [["a claim"], {"a": "claim"}, 2 ** 70], ids=["list", "dict", "int_past_64_bits"])
def test_a_claim_the_store_cannot_hold_creates_no_node_on_either_path(env, claim):
    """Today the direct path raises when the row is bound; the owner answers with a failed write. Wrong build: the
    claim text made from any value with `str`, which would store it."""
    payload = {**S2_PLAIN[TS](env.ids), "claim": claim}
    env.arm()
    env.set_flag(ABSENT)
    before = store_rows(env.home)
    with pytest.raises((sqlite3.Error, OverflowError)):
        env.call(TS, json.dumps(payload))
    assert store_rows(env.home) == before
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        answer = s2_send(env, o, TS, payload, "cell-odd", block={"skipped": True})
    assert answer["status"] == "rejected" and answer["reason"] != "unknown_operation", answer
    _nothing_written(env, TS, before)


#: Floats whose text SQLite itself changed in 3.52 (15 digits before, 17 since), written as SQLite 3.45 gives them.
_FLOAT_TEXT_BEFORE_3_52 = [
    (1e15, "1.0e+15"), (1e16, "1.0e+16"), (0.1 + 0.2, "0.3"), (1 / 3, "0.333333333333333"),
    (5e-324, "4.94065645841247e-324")]


@pytest.mark.parametrize("value, text", _FLOAT_TEXT_BEFORE_3_52, ids=[text for _, text in _FLOAT_TEXT_BEFORE_3_52])
def test_a_float_claim_keeps_the_15_digit_text_on_every_sqlite(env, value, text):
    """The text is made here, not by SQLite, so it does not move with the SQLite version. Wrong build: `repr` of the
    float, or the text of the SQLite that happens to run."""
    env.arm()
    assert sys.modules["engram_trust"]._trust_claim(value) == text


def test_a_short_float_claim_is_the_text_sqlite_would_store(env):
    """For a number whose text is the same in every SQLite version, the helper gives SQLite's own text.
    Wrong build: `str` or `repr` of the float (1e20 is "1e+20" there and "1.0e+20" in SQLite)."""
    env.arm()
    helper = sys.modules["engram_trust"]._trust_claim
    rng = random.Random(5473)
    values = [2.5, 100.0, -3.0, 1e20, 1e-7, -1.5e300]
    values += [round(rng.uniform(-1000, 1000), rng.randint(0, 6)) or 1.5 for _ in range(1000)]
    conn = sqlite3.connect(":memory:")
    try:
        different = [(v, helper(v), conn.execute("SELECT CAST(? AS TEXT)", (v,)).fetchone()[0]) for v in values]
    finally:
        conn.close()
    different = [row for row in different if row[1] != row[2]]
    assert different == [], different[:5]


# --- the person's own cells --------------------------------------------------------------------------------------

PN = "engram_add_person"


def _clear_self(env) -> None:
    """No self-anchor in this arm."""
    execute(env.home, "UPDATE nodes SET metadata = json_remove(metadata, '$.is_self') WHERE type = 'person'")


def _selves(env) -> list:
    return query(env.home, "SELECT id FROM nodes WHERE type = 'person' AND json_extract(metadata, '$.is_self') = 1")


def _file(env, on: bool, payload: dict, rid: str) -> str:
    """The raw reply of one call: directly (flag OFF), or straight to an owner."""
    if not on:
        return env.call(PN, json.dumps(payload))
    with env.owner() as o:
        answer = s2_send(env, o, PN, payload, rid)
    assert answer["status"] == "ok", answer
    return answer["result"]["reply"]


@requires_linux_owner
def test_a_failed_reward_rolls_the_whole_write_back_and_the_same_id_then_succeeds(env):
    """Wrong builds: the reward run after the commit; its error swallowed."""
    env.arm()
    block_reward(env.home, env.ids["o1"])
    before = store_rows(env.home)
    with env.owner() as o:
        answer = s2_send(env, o, PN, S2_FULL[PN](env.ids), "cell-reward")
        assert answer["status"] != "ok" and answer.get("reason") != "unknown_operation", answer
        _nothing_written(env, PN, before)
        execute(env.home, "DROP TRIGGER cell_block_reward")
        assert reply_of(s2_send(env, o, PN, S2_FULL[PN](env.ids), "cell-reward"))["status"] == "created"


@requires_linux_owner
def test_p1_two_self_calls_at_once_make_one_node(env):
    """Another process holds the write lock while both calls arrive, so a check made before the owner's transaction
    sees no self-anchor for either. Wrong builds: the self check in the server only; the self check outside the
    transaction."""
    env.arm()
    _clear_self(env)
    payloads = [{"name": "Self one", "is_self": True}, {"name": "Self two", "is_self": True}]
    answers = []
    with env.owner() as o:
        blocks = [s2_block(env, PN, p) for p in payloads]
        holder = sqlite3.connect(str(env.home / "knowledge.db"), isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            threads = [threading.Thread(target=lambda p=p, b=b, n=n: answers.append(
                s2_send(env, o, PN, p, f"cell-p1-{n}", block=b))) for n, (p, b) in enumerate(zip(payloads, blocks))]
            for thread in threads:
                thread.start()
            deadline = time.monotonic() + 0.4
            while sum(m == PN for m, _ in o.seen) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.2)
            holder.execute("ROLLBACK")
        finally:
            holder.close()
        for thread in threads:
            thread.join(10)
    assert [a["status"] for a in answers] == ["ok", "ok"], answers
    replies = sorted((reply_of(a) for a in answers), key=lambda r: "error" in r)
    assert replies[0]["status"] == "created", replies
    assert replies[1].get("existing_self_id") == replies[0]["person_id"], replies
    assert _selves(env) == [(replies[0]["person_id"],)]


@requires_linux_owner
@pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
def test_p3_a_self_anchor_takes_no_tier_at_or_above_the_threshold(env, on):
    """`is_self` with no tier is allowed (metadata `is_self`, column `unknown`); with `self`, or another tier at or
    above the threshold, refused. Wrong builds: the tier gate skipped for a self-anchor, or left to the server."""
    env.arm()
    env.set_flag(ABSENT)
    _clear_self(env)
    before = store_rows(env.home)
    for tier in ("self", "primary_user"):
        reply = _file(env, on, {"name": "Me", "is_self": True, "trust_tier": tier}, f"cell-p3-{tier}")
        assert reply == json.dumps({"error": tier_refusal(tier)})
    assert store_rows(env.home) == before and _selves(env) == []
    reply = json.loads(_file(env, on, {"name": "Me", "is_self": True, "trust_tier": ""}, "cell-p3-ok"))
    assert reply["status"] == "created", reply
    [(column, is_self)] = query(env.home, "SELECT trust_tier, json_extract(metadata, '$.is_self') FROM nodes "
                                          "WHERE id = ?", (reply["person_id"],))
    assert (column, is_self) == ("unknown", 1)


@requires_linux_owner
def test_p4_a_role_alone_is_the_relation_in_the_vector_text_and_warns_on_a_replay_too(env):
    """Wrong builds: the vector made from the name alone when only `role` is given; the warning lost on replay."""
    env.arm()
    payload = {"name": "  Ola ", "role": " helper "}
    with env.owner() as o:
        short = s2_block(env, PN, payload, **{BLOCK_VECTOR: fake_vector("Ola"), BLOCK_SHA: sha("Ola")})
        answer = s2_send(env, o, PN, payload, "cell-p4-short", block=short)
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        good = s2_block(env, PN, payload, **{BLOCK_VECTOR: fake_vector("Ola — helper"),
                                             BLOCK_SHA: sha("Ola — helper")})
        fresh = reply_of(s2_send(env, o, PN, payload, "cell-p4", block=good))
        replay = reply_of(s2_send(env, o, PN, payload, "cell-p4", block=good))
    assert fresh["deprecation_warning"] == ROLE_WARNING and replay == fresh, (fresh, replay)
    assert fresh["relation"] == "helper"


@requires_linux_owner
@pytest.mark.parametrize("on", [False, True], ids=["off", "on"])
def test_p5_a_refusal_uses_no_id(env, on):
    """The next person created after each kind of refusal gets the next number. Wrong build: a check made after
    `_next_id` whose refusal commits."""
    env.arm()
    env.set_flag(ABSENT)

    def last() -> int:
        return query(env.home, "SELECT last_num FROM sequences WHERE node_type = 'pn'")[0][0]

    start = last()
    for n, payload in enumerate(({"name": "x", "trust_tier": "our_side"}, {"name": "x", "trust_tier": "nobody"},
                                 {"name": "x", "trust_tier": 0}, {"name": "x", "is_self": True})):
        assert "error" in json.loads(_file(env, on, payload, f"cell-p5-{n}"))
        assert last() == start, payload
    reply = json.loads(_file(env, on, {"name": "x"}, "cell-p5-ok"))
    assert reply["person_id"] == f"pn_{start + 1:04d}", reply


@requires_linux_owner
def test_p6_aliases_as_a_list_and_as_text_give_one_reply_fresh_and_on_replay(env):
    """Wrong build: the replay echoing the aliases as the caller typed them."""
    env.arm()
    given = {"list": [" ann ", "", "bo"], "csv": " ann ,, bo "}
    replies = {}
    with env.owner() as o:
        for kind, aliases in given.items():
            payload = {"name": "Pat", "aliases": aliases}
            fresh = reply_of(s2_send(env, o, PN, payload, f"cell-p6-{kind}"))
            replay = reply_of(s2_send(env, o, PN, payload, f"cell-p6-{kind}"))
            assert replay == fresh, (fresh, replay)
            replies[kind] = fresh["aliases"]
    assert replies == {"list": ["ann", "bo"], "csv": ["ann", "bo"]}, replies
