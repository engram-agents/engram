"""S-4.3 cells for `engram_add_axiom`, `engram_add_definition` and `engram_add_goal`, part 1 (#5473): today's
behaviour, the registries and the owner itself, on the wire. One body of cells, parametrised over the three tools.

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
                          path_matches, query, store_rows, tool_writes, wire)
from _s43_harness import (AXIOM, BASIC_FULL, BASIC_PAYLOADS, BASIC_PLAIN, BASIC_REFUSALS, BASIC_ROW_SQL, BASIC_TOOLS,
                          BLOCK_SHA, BLOCK_VECTOR, DEFINITION, GOAL, ID_KEYS, ID_PREFIXES, PLANT, REASON_TEXT,
                          REGISTRY, SEARCH_FIELDS, basic_block, basic_context, basic_edges, basic_reply, basic_row,
                          basic_send, basic_text, block_reward, cj_keywords, cj_summary, edges_from, env,
                          failure_block, fake_vector, leftover_flag, nodes_of, params, reply_of, sha, utility,
                          vec_rows)
from test_s41_owner_5437 import with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import _class_of

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [f"{t}-{n}" for t, n, _ in BASIC_PAYLOADS]
REFUSAL_IDS = [f"{r[0]}-{r[1]}" for r in BASIC_REFUSALS]
TURN = 500  # far from the template's turn, so the importance anchor's turn can be seen


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _row(env, node_id) -> tuple:
    [row] = query(env.home, BASIC_ROW_SQL, (node_id,))
    return row


def _cited_utility(env) -> dict:
    return {key: utility(env.home, env.ids[key]) for key in ("o0", "o1", "o2")}


def _nothing_written(env, tool, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, tool) == []


# --- today's behaviour (controls, green on the base) ------------------------------------------------------------


@pytest.mark.parametrize("tool,name,payload", BASIC_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_node_as_today(env, tool, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the context edges, one reward per cited node that
    exists, the importance anchor at the current turn, no cache write. The hand-written text rule of the harness is
    checked against the product's own."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    before, caches = _cited_utility(env), cache_bytes(env.home)
    p = payload(env.ids)
    text = env.call(tool, json.dumps(p))
    [(node_id, _claim, _emb)] = nodes_of(env, tool)
    assert node_id.startswith(ID_PREFIXES[tool])
    assert text == json.dumps(basic_reply(tool, p, node_id))
    assert _row(env, node_id) == basic_row(tool, p)
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == basic_edges(p, env.ids)
    after = _cited_utility(env)
    assert {k for k in after if after[k] > before[k]} == {k for k in after if env.ids[k] in basic_context(p)}
    assert cache_bytes(env.home) == caches
    conn = env.core._get_db()
    try:
        assert env.core._embedding_text_for_node(conn, node_id) == basic_text(tool, p)
    finally:
        conn.close()


@pytest.mark.parametrize("tool,name,payload,error", BASIC_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_writes_nothing(env, tool, name, payload, error):
    env.arm()
    env.set_flag(ABSENT)
    before, caches = store_rows(env.home), cache_bytes(env.home)
    assert env.call(tool, env.text(payload)) == json.dumps({"error": error(env.ids)})
    assert store_rows(env.home) == before and cache_bytes(env.home) == caches


@pytest.mark.parametrize("tool", BASIC_TOOLS)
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
            assert json.loads(env.call(tool, env.text(BASIC_FULL[tool])))["status"] == "created"
    assert seen == BODY_WRITES, (sorted(seen - BODY_WRITES, key=repr), sorted(BODY_WRITES - seen, key=repr))


# --- registries -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_the_tool_is_in_the_create_registries(env, tool):
    """Wrong builds: a server branch with the registry left alone; a retry class of `converges`; the read tool of
    a create left out; the wrong id key or search field."""
    tw = tool_writes()
    assert tool in set(getattr(tw, REGISTRY))
    assert tw.CREATED_ID_KEYS[tool] == ID_KEYS[tool]
    assert tw.retry_class(tool, BASIC_FULL[tool](env.ids)) == "appends"
    assert tw.READ_TOOLS[tool] == "engram_inspect"
    assert f"using the {SEARCH_FIELDS[tool]} text" in tw.search_step(tool), tw.search_step(tool)
    assert tool not in tw.POST_COMMIT_TOOLS


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_the_tool_is_a_recording_write_method_with_a_minimal_form(env, tool):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert tool in env.eo.WRITE_METHODS, f"{tool} is not in the owner's WRITE_METHODS"
    assert tool in env.lg.RECORDING_OPS and tool in env.lg.MINIMAL_FORMS
    env.arm()
    with env.owner() as o:
        assert tool in o._methods and o._method_kinds.get(tool) == "write"


@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_each_reply_field_has_its_class_and_every_leaf_is_declared(env, monkeypatch, tool):
    """Wrong builds: a free text stored as a scalar; a reply field with no class; `basis` added to the reply."""
    declared = tool_writes().REPLY_FIELDS[tool]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    wanted = [("status", "scalar"), (ID_KEYS[tool], "scalar"), ("context_nodes", "echo")]
    wanted += [(k, "echo") for k in {AXIOM: ("claim",), DEFINITION: ("term", "definition", "recall_summary_overrun"),
                                     GOAL: ("claim", "motivation")}[tool]]
    if tool == AXIOM:
        wanted.append(("confidence", "scalar"))
        assert _class_of(declared, "basis") is None, declared
    for path, cls in wanted:
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared
    seen = []
    for fail in (0, -1):
        for name_tool, _name, payload in BASIC_PAYLOADS:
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


@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_the_op_is_admitted_to_write_only_what_its_body_writes(env, tool):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    builds: `goal_tension`'s list reused (the reward denied); a wider list."""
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
    assert admitted == BODY_WRITES, (sorted(admitted - BODY_WRITES, key=repr),
                                     sorted(BODY_WRITES - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code


@pytest.mark.parametrize("tool", BASIC_TOOLS)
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
@pytest.mark.parametrize("tool", BASIC_TOOLS)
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
        answer = basic_send(env, o, tool, BASIC_PLAIN[tool](env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, tool, before)
    assert index_rows(env) == indexes


# --- on the wire ------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool,name,payload", BASIC_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_good_vector_is_stored_with_its_row_edges_and_mirror(env, tool, name, payload):
    """Wrong builds: a NULL embedding on the owner path; another row, anchor or turn; the durability skip missing
    (a read on a fresh connection cannot see the uncommitted row, and the call is then not `created`)."""
    env.arm()
    _set_turn(env)
    with env.owner() as o:
        p = payload(env.ids)
        answer = basic_send(env, o, tool, p, "cell-good")
    reply = reply_of(answer)
    [(node_id, _claim, stored)] = nodes_of(env, tool)
    assert reply == basic_reply(tool, p, node_id) and list(reply) == list(basic_reply(tool, p, node_id))
    assert answer["verdict"] == "durable", answer
    assert json.loads(stored) == fake_vector(basic_text(tool, p))
    assert _row(env, node_id) == basic_row(tool, p)
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == basic_edges(p, env.ids)
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_an_unknown_payload_field_is_refused_on_the_wire(env, tool):
    """The body re-checks the closed field set. Wrong build: the check left to the server wrapper only."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        reply = reply_of(basic_send(env, o, tool, {**BASIC_PLAIN[tool](env.ids), "node_id": "x"}, "cell-field"))
    assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, tool, before)


@requires_linux_owner
@pytest.mark.parametrize("tool,name,payload,error", BASIC_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, tool, name, payload, error):
    """Wrong builds: the checks reordered or restated outside the body; the request id recorded before the body
    answers."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = basic_send(env, o, tool, payload(env.ids), "cell-refused")
        assert reply_of(answer) == {"error": error(env.ids)}, answer
        _nothing_written(env, tool, before)
        assert reply_of(basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-refused"))["status"] == "created"


def _raw_keywords(p) -> str:
    return " ".join(str(k) for k in p["recall_keywords"] if k)


#: (tool, name, the text a server with one wrong rule would have embedded for the full payload).
WRONG_TEXTS = [
    (AXIOM, "claim_stripped", lambda p: p["claim"].strip()),
    (AXIOM, "basis_joined", lambda p: p["claim"] + "\n\n" + p["basis"]),
    (GOAL, "claim_stripped", lambda p: p["claim"].strip()),
    (GOAL, "motivation_joined", lambda p: p["claim"] + "\n\n" + p["motivation"]),
    (DEFINITION, "term_left_out", lambda p: p["definition"] + "\n" + cj_summary(p) + " " + " ".join(cj_keywords(p))),
    (DEFINITION, "joined_text_only", lambda p: f"{p['term']}: {p['definition']}"),
    (DEFINITION, "summary_not_stripped",
     lambda p: f"{p['term']}: {p['definition']}\n{p['recall_summary']} " + " ".join(cj_keywords(p))),
    (DEFINITION, "keywords_as_typed",
     lambda p: f"{p['term']}: {p['definition']}\n{cj_summary(p)} " + _raw_keywords(p)),
]


@requires_linux_owner
@pytest.mark.parametrize("tool,kind,wrong", WRONG_TEXTS, ids=[f"{t}-{k}" for t, k, _ in WRONG_TEXTS])
def test_a_vector_of_another_text_is_refused_by_name_and_rolled_back(env, tool, kind, wrong):
    """Wrong builds: the term left out of the joined text; the summary or keywords as typed; the owner trusting the
    hash it was sent."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        payload = BASIC_FULL[tool](env.ids)
        text = wrong(payload)
        assert text != basic_text(tool, payload)
        answer = basic_send(env, o, tool, payload, "cell-text",
                            block=basic_block(env, tool, payload, **{BLOCK_VECTOR: fake_vector(text),
                                                                     BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, tool, before)
        assert basic_send(env, o, tool, payload, "cell-text")["status"] == "ok"


# --- one transaction --------------------------------------------------------------------------------------------

#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_a_fault_at_each_statement_leaves_no_partial_write(env, tool):
    """Wrong builds: a body whose first half commits on its own; the reward's failure swallowed."""
    payload = BASIC_FULL[tool](env.ids)
    for n in range(1, 300):
        env.arm()
        before, cited = store_rows(env.home), _cited_utility(env)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = basic_send(env, o, tool, payload, f"cell-fault-{n}")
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
        [(node_id, _claim, _stored)] = nodes_of(env, tool)
        assert edges_from(env.home, node_id) == basic_edges(payload, env.ids), (n, proxy.fired)
        assert len(ledger_rows(env.home, tool)) == 1, (n, proxy.fired)
        now = _cited_utility(env)
        assert now["o0"] > cited["o0"] and now["o1"] > cited["o1"], (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_a_failed_reward_rolls_the_whole_write_back_and_the_same_id_then_succeeds(env, tool):
    """Wrong builds: the reward run after the commit; its error swallowed."""
    env.arm()
    block_reward(env.home, env.ids["o1"])
    before = store_rows(env.home)
    with env.owner() as o:
        answer = basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-reward")
        assert answer["status"] != "ok" and answer.get("reason") != "unknown_operation", answer
        _nothing_written(env, tool, before)
        execute(env.home, "DROP TRIGGER cell_block_reward")
        assert reply_of(basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-reward"))["status"] == "created"


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_a_failed_commit_leaves_the_store_as_it_was(env, tool):
    """Wrong build: anything committed before the one COMMIT."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, tool, before)


# --- replay and what the row holds ------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_a_replay_creates_nothing_rewards_once_and_gives_the_first_answer(env, tool):
    """Wrong builds: a replay that re-inserts or rewards again; a reward per occurrence."""
    env.arm()
    before = _cited_utility(env)
    with env.owner() as o:
        fresh = basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-replay")
        after, rewarded = store_rows(env.home), _cited_utility(env)
        replay = basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert reply_of(replay) == reply_of(fresh)
    assert len(nodes_of(env, tool)) == 1
    assert rewarded["o0"] > before["o0"] and rewarded["o1"] > before["o1"] and rewarded["o2"] == before["o2"]
    assert before["o0"] == before["o1"] and rewarded["o0"] == rewarded["o1"], (before, rewarded)
    assert _cited_utility(env) == rewarded and store_rows(env.home) == after
    assert len(ledger_rows(env.home, tool)) == 1


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_no_free_text_of_the_call_is_in_the_ledger_row(env, tool):
    """Term, definition, claim, basis, motivation, context ids, summary and keywords. Wrong builds: the whole reply
    or the params stored; `motivation` stored; `basis` added to the reply."""
    env.arm()
    context = f"{env.ids['o0']},SENTINEL-context"
    payload = {
        AXIOM: {"claim": "SENTINEL-claim", "basis": "SENTINEL-basis", "context_ids": context},
        DEFINITION: {"term": "SENTINEL-term", "definition": "SENTINEL-definition", "context_ids": context,
                     "recall_summary": "SENTINEL-summary" + "s" * 140, "recall_keywords": ["SENTINEL-keyword"]},
        GOAL: {"claim": "SENTINEL-claim", "motivation": "SENTINEL-motivation", "context_ids": context},
    }[tool]
    with env.owner() as o:
        fresh = reply_of(basic_send(env, o, tool, payload, "cell-text-row"))
        replay = reply_of(basic_send(env, o, tool, payload, "cell-text-row"))
    rows = ledger_rows(env.home, tool)
    assert len(rows) == 1 and "SENTINEL" not in repr(rows), rows
    assert replay == fresh and fresh["context_nodes"] == [env.ids["o0"], "SENTINEL-context"], fresh
    assert "SENTINEL-basis" not in json.dumps(fresh), fresh


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
def test_an_embedder_failure_is_echoed_on_replay_and_never_stored(env, tool):
    """Wrong builds: the failure dropped on the owner path or on replay; its detail stored with the row."""
    env.arm()
    payload, block = BASIC_FULL[tool](env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(basic_send(env, o, tool, payload, "cell-down", block=block))
        replay = reply_of(basic_send(env, o, tool, payload, "cell-down", block=block))
    assert "embedder down" in fresh["embedding_failure"]["message"] and replay == fresh, (fresh, replay)
    assert PLANT not in repr(ledger_rows(env.home, tool))
    [(_node, _claim, stored)] = nodes_of(env, tool)
    assert stored is None


# --- the body inside the owner's lock ---------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("tool", BASIC_TOOLS)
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
            answer = basic_send(env, o, tool, BASIC_FULL[tool](env.ids), "cell-sweep")
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok", answer
    assert ran == [tool], ran
    assert violations == [], violations
