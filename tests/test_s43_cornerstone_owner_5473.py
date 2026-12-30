"""S-4.3 step 3 cells for `engram_add_cornerstone`, part 1 (#5473): today's behaviour, the registries and the owner
itself, on the wire.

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
from _s43_harness import (BLOCK_SHA, BLOCK_VECTOR, CORNERSTONE, CS_ID, CS_PAYLOADS, CS_REFUSALS, CS_REPLY_CLASSES,
                          CS_ROW_SQL, CS_WRONG_TEXTS, PLANT, REASON_TEXT, REGISTRY, all_utility, cs_block, cs_edges,
                          cs_full, cs_lists, cs_marked, cs_nodes, cs_parents, cs_plain, cs_reply, cs_row, cs_send,
                          edges_from, edges_into, env, failure_block, fake_vector, history, leftover_flag,
                          mark_superseded, reply_of, sha, vec_rows)
from test_s41_owner_5437 import with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import _class_of

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [n for n, _ in CS_PAYLOADS]
REFUSAL_IDS = [r[0] for r in CS_REFUSALS]
TURN = 500  # far from the template's turn, so the importance anchor's turn can be seen


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _row(env, node_id) -> tuple:
    [row] = query(env.home, CS_ROW_SQL, (node_id,))
    return row


def _rewarded(before: dict, after: dict) -> set:
    return {node_id for node_id in after if after[node_id] > before[node_id]}


def _linked(env, payload) -> set:
    return set(cs_lists(payload, env.ids)[0])


def _nothing_written(env, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, CORNERSTONE) == []


def _edges_are(env, payload, node_id) -> None:
    assert (edges_from(env.home, node_id), edges_into(env.home, node_id)) == cs_edges(payload, env.ids)


# --- today's behaviour (controls, green on the base) ------------------------------------------------------------


@pytest.mark.parametrize("name,payload", CS_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_node_as_today(env, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the edges, the history row, the rewards, the importance
    anchor at the current turn, no cache write."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    before, caches = all_utility(env), cache_bytes(env.home)
    p = payload(env.ids)
    text = env.call(CORNERSTONE, json.dumps(p))
    [(node_id, _claim, _emb)] = cs_nodes(env)
    assert node_id.startswith("cs_")
    assert text == json.dumps(cs_reply(p, node_id, env.ids))
    assert _row(env, node_id) == cs_row(p)
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    _edges_are(env, p, node_id)
    assert history(env.home, node_id) == [("created", "cornerstone", {"confidence": None})]
    assert _rewarded(before, all_utility(env)) == _linked(env, p)
    assert cache_bytes(env.home) == caches
    conn = env.core._get_db()
    try:
        assert env.core._embedding_text_for_node(conn, node_id) == p["title"]
    finally:
        conn.close()


@pytest.mark.parametrize("name,payload,error,_e", CS_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, name, payload, error, _e):
    """CONTROL."""
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    assert env.call(CORNERSTONE, env.text(payload)) == json.dumps(error(env.ids))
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
            assert json.loads(env.call(CORNERSTONE, env.text(cs_full)))["status"] == "created"
    assert seen == BODY_WRITES, (sorted(seen - BODY_WRITES, key=repr), sorted(BODY_WRITES - seen, key=repr))


# --- registries -------------------------------------------------------------------------------------------------


def test_the_tool_is_in_the_create_registries(env):
    """Wrong builds: a server branch with the registry left alone; a retry class of `converges`; the read tool of
    a create left out; the wrong id key or search field."""
    tw = tool_writes()
    assert CORNERSTONE in set(getattr(tw, REGISTRY))
    assert tw.CREATED_ID_KEYS[CORNERSTONE] == CS_ID
    assert tw.retry_class(CORNERSTONE, cs_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[CORNERSTONE] == "engram_inspect"
    assert "using the title text" in tw.search_step(CORNERSTONE), tw.search_step(CORNERSTONE)
    assert CORNERSTONE not in tw.POST_COMMIT_TOOLS


@requires_linux_owner
def test_the_tool_is_a_recording_write_method_with_a_minimal_form(env):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert CORNERSTONE in env.eo.WRITE_METHODS, f"{CORNERSTONE} is not in the owner's WRITE_METHODS"
    assert CORNERSTONE in env.lg.RECORDING_OPS and CORNERSTONE in env.lg.MINIMAL_FORMS
    env.arm()
    with env.owner() as o:
        assert CORNERSTONE in o._methods and o._method_kinds.get(CORNERSTONE) == "write"


def test_each_reply_field_has_its_class_and_every_leaf_is_declared(env, monkeypatch):
    """Wrong builds: a free text stored as a scalar; a reply field with no class."""
    declared = tool_writes().REPLY_FIELDS[CORNERSTONE]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in CS_REPLY_CLASSES.items():
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared
    seen = []
    for fail in (0, -1):
        for _name, payload in CS_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=fail)
            reply = json.loads(env.call(CORNERSTONE, env.text(payload)))
            assert ("embedding_failure" in reply) == bool(fail), reply
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


# --- the allow-list ---------------------------------------------------------------------------------------------


def test_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    builds: the reward denied; a wider list."""
    allows = env.eo._tool_write_allows(CORNERSTONE)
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
    assert admitted == BODY_WRITES, (sorted(admitted - BODY_WRITES, key=repr),
                                     sorted(BODY_WRITES - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code


def test_the_index_tables_are_admitted_exactly_as_measured(env):
    """Wrong builds: a table family admitted by name; no index write admitted."""
    allows = env.eo._tool_write_allows(CORNERSTONE)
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
    monkeypatch.setattr(tool_writes(), CORNERSTONE, planted, raising=False)
    with env.owner() as o:
        answer = cs_send(env, o, cs_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


# --- on the wire ------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,payload", CS_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_good_vector_is_stored_with_its_row_edges_history_and_mirror(env, name, payload):
    """Wrong builds: a NULL embedding on the owner path; another row, edge, history row, anchor or turn; the
    durability skip missing (a read on a fresh connection cannot see the uncommitted row, and the call is then not
    `created`)."""
    env.arm()
    _set_turn(env)
    with env.owner() as o:
        p = payload(env.ids)
        answer = cs_send(env, o, p, "cell-good")
    reply = reply_of(answer)
    [(node_id, _claim, stored)] = cs_nodes(env)
    expected = cs_reply(p, node_id, env.ids)
    assert reply == expected and list(reply) == list(expected)
    assert answer["verdict"] == "durable", answer
    assert json.loads(stored) == fake_vector(p["title"])
    assert _row(env, node_id) == cs_row(p)
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    _edges_are(env, p, node_id)
    assert history(env.home, node_id) == [("created", "cornerstone", {"confidence": None})]
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


@requires_linux_owner
def test_an_unknown_payload_field_is_refused_on_the_wire(env):
    """The body re-checks the closed field set. Wrong build: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(cs_send(env, o, {**cs_plain(env.ids), "node_id": "x"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload,error,_e", CS_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, name, payload, error, _e):
    """C4. Wrong builds: a check left to the server wrapper only; the checks reordered or restated outside the body;
    the request id recorded before the body answers; an id used by a refusal."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = cs_send(env, o, payload(env.ids), "cell-refused")
        assert answer["status"] == "ok", answer
        assert answer["result"]["reply"] == json.dumps(error(env.ids)), answer
        _nothing_written(env, before)
        assert reply_of(cs_send(env, o, cs_full(env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
def test_c4_a_good_parent_given_twice_makes_one_edge(env):
    """Wrong build: the parents not deduplicated (the second insert then fails the write)."""
    env.arm()
    with env.owner() as o:
        reply = reply_of(cs_send(env, o, {**cs_plain(env.ids),
                                          "generalized_by": f"{env.ids['goal']},{env.ids['goal']}"}, "cell-twice"))
    [(node_id, _claim, _emb)] = cs_nodes(env)
    assert reply["generalized_by"] == [env.ids["goal"]], reply
    assert edges_into(env.home, node_id) == [(env.ids["goal"], "generalizes")]


@requires_linux_owner
@pytest.mark.parametrize("kind,wrong", CS_WRONG_TEXTS, ids=[k for k, _ in CS_WRONG_TEXTS])
def test_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, kind, wrong):
    """Wrong builds: the server's text rule differs from the row's; the owner trusting the hash it was sent."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = cs_full(env.ids)
        text = wrong(payload)
        assert text != payload["title"]
        answer = cs_send(env, o, payload, "cell-text",
                         block=cs_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, before)
        assert cs_send(env, o, payload, "cell-text")["status"] == "ok"


# --- one transaction --------------------------------------------------------------------------------------------

#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Wrong builds: a body whose first half commits on its own; a failed edge insert swallowed."""
    payload = cs_full(env.ids)
    for n in range(1, 300):
        env.arm()
        before, cited = store_rows(env.home), all_utility(env)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = cs_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 10, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, CORNERSTONE) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = cs_nodes(env)
        _edges_are(env, payload, node_id)
        assert len(history(env.home, node_id)) == 1, (n, proxy.fired)
        assert len(ledger_rows(env.home, CORNERSTONE)) == 1, (n, proxy.fired)
        assert _rewarded(cited, all_utility(env)) == _linked(env, payload), (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_a_failed_reward_rolls_the_whole_write_back_and_the_same_id_then_succeeds(env):
    """Wrong build: the failed reward swallowed, or the request id used up by the failure."""
    env.arm()
    execute(env.home, f"CREATE TRIGGER cell_block_reward BEFORE UPDATE OF utility_score ON nodes "
                      f"WHEN OLD.id = '{env.ids['o0']}' BEGIN SELECT RAISE(ABORT, '{PLANT}-reward'); END")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = cs_send(env, o, cs_full(env.ids), "cell-reward")
        assert answer["status"] != "ok", answer
        _nothing_written(env, before)
        execute(env.home, "DROP TRIGGER cell_block_reward")
        assert reply_of(cs_send(env, o, cs_full(env.ids), "cell-reward"))["status"] == "created"


@requires_linux_owner
def test_a_failed_commit_leaves_the_store_as_it_was(env):
    """Wrong build: anything committed before the one COMMIT."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = cs_send(env, o, cs_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)


# --- replay and what the row holds ------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,payload", CS_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_replay_creates_nothing_rewards_once_and_gives_the_first_answer(env, name, payload):
    """C1, C5, C6, C9 on a replay. Wrong builds: a replay that re-inserts or rewards again; lists rebuilt wrongly
    from the row."""
    env.arm()
    before = all_utility(env)
    p = payload(env.ids)
    with env.owner() as o:
        fresh = cs_send(env, o, p, "cell-replay")
        after, rewarded = store_rows(env.home), all_utility(env)
        replay = cs_send(env, o, p, "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    [(node_id, _claim, _emb)] = cs_nodes(env)
    assert replay["result"]["reply"] == fresh["result"]["reply"] == json.dumps(cs_reply(p, node_id, env.ids))
    assert _rewarded(before, rewarded) == _linked(env, p)
    assert all_utility(env) == rewarded and store_rows(env.home) == after
    assert len(ledger_rows(env.home, CORNERSTONE)) == 1


@requires_linux_owner
def test_c3_a_replay_gives_the_first_answer_after_the_named_nodes_changed(env):
    """A missing id comes to exist and a linked one (and a parent) is superseded between the call and the replay.
    Wrong build: the replay looks the ids up again."""
    env.arm()
    payload = {**cs_full(env.ids), "supporting_ids": f"{env.ids['o0']},cell-later,{env.ids['o1']},cell-later"}
    with env.owner() as o:
        fresh = cs_send(env, o, payload, "cell-c3")
        assert reply_of(fresh)["missing_supporting_ids"] == ["cell-later", "cell-later"], fresh
        execute(env.home, "INSERT INTO nodes (id, type, claim, created_at, status) VALUES "
                          "('cell-later', 'observation_factual', 'came later', '2026-01-01T00:00:00+00:00', 'active')")
        mark_superseded(env.home, env.ids["o0"], "cell-later")
        mark_superseded(env.home, env.ids["goal"], env.ids["goal_paused"])
        after = store_rows(env.home)
        replay = cs_send(env, o, payload, "cell-c3")
    assert replay["result"]["duplicate"] is True, replay
    assert replay["result"]["reply"] == fresh["result"]["reply"]
    assert store_rows(env.home) == after


@requires_linux_owner
def test_c2_no_free_text_of_the_call_is_in_the_ledger_row(env):
    """A marker in every text field the caller can type, and in a missing supporting id given twice. Wrong builds:
    the whole reply or the params stored; one text field or id list declared `scalar`."""
    env.arm()
    payload = cs_marked(env.ids)
    with env.owner() as o:
        fresh = reply_of(cs_send(env, o, payload, "cell-text-row"))
        replay = reply_of(cs_send(env, o, payload, "cell-text-row"))
    assert fresh["status"] == "created" and replay == fresh, (fresh, replay)
    assert fresh["missing_supporting_ids"] == ["SENTINEL-missing", "SENTINEL-missing"], fresh
    rows = ledger_rows(env.home, CORNERSTONE)
    assert len(rows) == 1 and "SENTINEL" not in repr(rows), rows
    # nor any id the caller typed: the parent and the supporting ids
    for key in ("o0", "o4", "goal"):
        assert env.ids[key] not in repr(rows), (key, rows)


@requires_linux_owner
def test_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    """Wrong builds: the failure dropped on the owner path or on replay; its detail stored with the row."""
    env.arm()
    payload, block = cs_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(cs_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(cs_send(env, o, payload, "cell-down", block=block))
    assert "embedder down" in fresh["embedding_failure"]["message"] and replay == fresh, (fresh, replay)
    assert f"{PLANT}-embedder" not in repr(ledger_rows(env.home, CORNERSTONE))
    [(_node, _claim, stored)] = cs_nodes(env)
    assert stored is None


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
            answer = cs_send(env, o, cs_full(env.ids), "cell-sweep")
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok", answer
    assert ran == [CORNERSTONE], ran
    assert violations == [], violations


# --- the stored letters are checked (security read on #5473, comment 8202147445) --------------------------------

LIST_KEYS = ("supporting_nodes", "missing_supporting_ids", "non_current_supporting_ids")
#: (name, what the stored letters are changed into)
BAD_LETTERS = [
    ("one_too_few", lambda codes: codes[:-1]),
    ("one_too_many", lambda codes: codes + "l"),
    ("unknown_letter", lambda codes: "x" + codes[1:]),
    ("a_letter_of_focus", lambda codes: "f" + codes[1:]),
    ("a_letter_of_unfocus", lambda codes: "a" + codes[1:]),
    ("a_list_of_the_letters", lambda codes: list(codes)),
    ("a_number", lambda codes: 5),
    ("null", lambda codes: None),
    ("absent", None),
]


def _rewrite_row(env, change) -> str:
    """Change the stored form of the one cornerstone row in the store. Returns the letters it held."""
    [row] = ledger_rows(env.home, CORNERSTONE)
    [column] = [c for c, v in row.items() if isinstance(v, str) and '"$ids"' in v]
    stored = json.loads(row[column])
    held = stored["result"]["form"]["$ids"]
    if change is None:
        del stored["result"]["form"]["$ids"]
    else:
        stored["result"]["form"]["$ids"] = change(held)
    execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?",
            (json.dumps(stored, separators=(",", ":")), CORNERSTONE))
    return held


@requires_linux_owner
@pytest.mark.parametrize("change", [c for _, c in BAD_LETTERS], ids=[n for n, _ in BAD_LETTERS])
def test_a_replay_of_a_row_with_bad_letters_is_refused_and_rebuilds_no_list(env, change):
    """Wrong build: ids paired with letters as far as both go, so ids silently leave a replayed reply."""
    env.arm()
    payload = cs_full(env.ids)
    with env.owner() as o:
        assert reply_of(cs_send(env, o, payload, "cell-letters"))["status"] == "created"
        assert _rewrite_row(env, change) == "lmndlmnmd"
        after = store_rows(env.home)
        replay = cs_send(env, o, payload, "cell-letters")
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed", replay
    said = json.dumps(replay)
    assert not any(key in said for key in LIST_KEYS), said
    assert not any(env.ids[key] in said for key in ("o0", "o1", "o4")) and "lmnd" not in said, said
    assert len(cs_nodes(env)) == 1 and store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("lost", [*((k,) for k in LIST_KEYS), LIST_KEYS], ids="-".join)
def test_a_replay_of_a_row_that_lost_an_id_list_is_refused(env, lost):
    """Wrong build: the letters are whole, but a list whose key is gone from the row silently leaves the reply."""
    env.arm()
    payload = cs_full(env.ids)
    with env.owner() as o:
        assert reply_of(cs_send(env, o, payload, "cell-letters"))["status"] == "created"
        [row] = ledger_rows(env.home, CORNERSTONE)
        [column] = [c for c, v in row.items() if isinstance(v, str) and '"$ids"' in v]
        stored = json.loads(row[column])
        for key in lost:
            del stored["result"]["form"][key]
        execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?",
                (json.dumps(stored, separators=(",", ":")), CORNERSTONE))
        after = store_rows(env.home)
        replay = cs_send(env, o, payload, "cell-letters")
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed", replay
    assert not any(key in json.dumps(replay) for key in LIST_KEYS), replay
    assert store_rows(env.home) == after


@pytest.mark.parametrize("lost", ["supporting_nodes", "missing_supporting_ids"])
def test_a_lost_list_is_refused_when_it_was_empty_too(lost):
    """Wrong build: only a list with ids in it is missed. The tool always answers with these two; the third is left
    out when it is empty, so its absence says nothing then."""
    codes = "m" if lost == "supporting_nodes" else "l"
    form = {"status": "created", **{key: None for key in LIST_KEYS[:2] if key != lost}, "$ids": codes}
    with pytest.raises(ValueError) as refused:
        tool_writes().render(CORNERSTONE, form, {"supporting_ids": "ob_0001"}, [], {})
    assert str(refused.value) == f"{CORNERSTONE}: the stored form lacks an id list"


@requires_linux_owner
def test_control_a_replay_of_the_row_rewritten_unchanged_gives_the_first_answer(env):
    """CONTROL for the cell above: the rewrite itself changes nothing."""
    env.arm()
    payload = cs_full(env.ids)
    with env.owner() as o:
        fresh = cs_send(env, o, payload, "cell-letters")
        _rewrite_row(env, lambda codes: codes)
        replay = cs_send(env, o, payload, "cell-letters")
    assert replay["status"] == "ok" and replay["result"]["reply"] == fresh["result"]["reply"], replay


@requires_linux_owner
@pytest.mark.parametrize("letters", ["lmndlmnmx", "lmndlmnmf", "lmndlmnma", "x", 5, ["l"], None],
                         ids=["unknown_letter", "a_letter_of_focus", "a_letter_of_unfocus", "only_unknown",
                              "a_number", "a_list", "null"])
def test_a_letter_outside_the_table_is_never_stored(env, monkeypatch, letters):
    """Wrong build: the letters checked only on the way back. The write fails as a whole."""
    env.arm()
    before = store_rows(env.home)
    monkeypatch.setattr(tool_writes(), "id_codes", lambda *a, **k: letters)
    with env.owner() as o:
        answer = cs_send(env, o, cs_full(env.ids), "cell-write-letters")
    assert answer["status"] != "ok", answer
    _nothing_written(env, before)


@requires_linux_owner
def test_letters_that_are_not_one_for_each_id_fail_the_write(env, monkeypatch):
    """Wrong build: the count checked only on the way back. Here the letter of the repeated id at the end is lost: the
    lists still come out right, only the count is wrong."""
    env.arm()
    before = store_rows(env.home)
    payload = {**cs_plain(env.ids), "supporting_ids": f"{env.ids['o0']},{env.ids['o0']}"}
    monkeypatch.setattr(tool_writes(), "_DROPPED", "")
    with env.owner() as o:
        answer = cs_send(env, o, payload, "cell-write-count")
    assert answer["status"] != "ok", answer
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("change", [
    lambda ids: {"supporting_nodes": [ids["o1"], ids["o0"]]},
    lambda ids: {"supporting_nodes": [ids["o0"], ids["o1"], ids["o2"]]},
    lambda ids: {"missing_supporting_ids": [f"{PLANT}-gone"]},
], ids=["another_order", "an_id_not_in_the_call", "one_missing_id_less"])
def test_a_reply_whose_lists_the_letters_cannot_rebuild_fails_the_write(env, monkeypatch, change):
    """Wrong build: the letters stored without a look at the lists that the body gave."""
    env.arm()
    before = store_rows(env.home)
    tw = tool_writes()
    body = tw.run_body

    def changed(tool, *args, **kwargs):
        return json.dumps({**json.loads(body(tool, *args, **kwargs)), **change(env.ids)})

    monkeypatch.setattr(tw, "run_body", changed)
    with env.owner() as o:
        answer = cs_send(env, o, cs_full(env.ids), "cell-lists")
    assert answer["status"] != "ok", answer
    _nothing_written(env, before)
