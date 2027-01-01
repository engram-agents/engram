"""S-4.3 step 5 cells for `engram_report_feeling`, part 1 (#5473): today's behaviour, the registries and the owner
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
import subprocess
import threading

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (ABSENT, FIELD_CLASS_NAMES, cache_bytes, execute, integrity_ok, leaf_paths, ledger_rows,
                          path_matches, query, store_rows, tool_writes, wire)
from _s43_harness import (BLOCK_SHA, BLOCK_VECTOR, FEELING, FL_FACTS, FL_FACTS_KEY, FL_ID, FL_PAYLOADS,
                          FL_REASON_FACTS, FL_REFUSALS, FL_REPLY_CLASSES, FL_ROW_SQL, PLANT, REASON_TEXT, REGISTRY,
                          TASK, all_utility, edges_from, env, failure_block, fake_vector, fl_arm_marker, fl_block,
                          fl_edges, fl_facts, fl_full, fl_marker, fl_nodes, fl_params, fl_plain, fl_reply, fl_row,
                          fl_send, fl_vector_text, history, leftover_flag, params, reply_of, sha, tk_block, tk_plain,
                          vec_rows)
from test_s41_owner_5437 import with_fault
from test_s43_ask_owner_5473 import BODY_WRITES, INDEX_WRITES, VERBS, _indexed, index_rows
from test_s43_goal_tension_owner_5473 import _class_of

__all__ = ["env"]  # the module fixture, from the harness

PAYLOAD_IDS = [n for n, _ in FL_PAYLOADS]
REFUSAL_IDS = [r[0] for r in FL_REFUSALS]
TURN = 500  # far from the template's turn, so the importance anchor's turn can be seen
#: What the body writes: a creating body's statements without a reward.
FEELING_WRITES = BODY_WRITES - {("update", "nodes", "utility_score"), ("savepoint", "BEGIN", None)}


def _set_turn(env) -> None:
    path = env.home / "config.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    cfg.setdefault("memory", {})["current_turn"] = TURN
    path.write_text(json.dumps(cfg), encoding="utf-8")


def _nothing_written(env, before):
    """No node, edge, audit row, id sequence, utility or flag change, and no ledger row."""
    assert store_rows(env.home) == before and ledger_rows(env.home, FEELING) == []


def _direct(env, payload_json) -> str:
    return env.call(FEELING, payload_json)


# --- today's behaviour (controls, green on the base) ------------------------------------------------------------


@pytest.mark.parametrize("name,payload", FL_PAYLOADS, ids=PAYLOAD_IDS)
def test_control_every_payload_creates_one_node_as_today(env, monkeypatch, name, payload):
    """CONTROL. Today's reply to the byte, the stored row, the edges, the history row; no reward."""
    env.arm()
    env.set_flag(ABSENT)
    _set_turn(env)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(env.base))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cell-session")
    before = all_utility(env)
    p = payload(env.ids)
    text = _direct(env, json.dumps(p))
    [(node_id, _claim, _emb)] = fl_nodes(env)
    facts = {"nudge_source": "voluntary", "ctx_claude_md_sha": None, "ctx_skill_md_sha": None, "ctx_turn": TURN,
             "ctx_session_id": "cell-session", "ctx_had_prior_summary": None}
    assert text == json.dumps(fl_reply(p, node_id, env.ids, facts))
    assert query(env.home, FL_ROW_SQL, (node_id,)) == [fl_row(p, facts)]
    assert edges_from(env.home, node_id) == fl_edges(p, env.ids)
    assert history(env.home, node_id) == [("created", "feeling_report", {"confidence": None})]
    assert all_utility(env) == before


@pytest.mark.parametrize("name,payload,error", FL_REFUSALS, ids=REFUSAL_IDS)
def test_control_every_refusal_is_todays_and_takes_no_marker(env, name, payload, error):
    """CONTROL."""
    env.arm()
    env.set_flag(ABSENT)
    raw = fl_arm_marker(env)
    before = store_rows(env.home)
    assert _direct(env, env.text(payload)) == json.dumps(error(env.ids))
    assert store_rows(env.home) == before and fl_marker(env).read_bytes() == raw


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
            assert json.loads(_direct(env, env.text(fl_full)))["status"] == "created"
    assert seen == FEELING_WRITES, (sorted(seen - FEELING_WRITES, key=repr), sorted(FEELING_WRITES - seen, key=repr))


# --- registries -------------------------------------------------------------------------------------------------


def test_the_tool_is_in_the_create_registries(env):
    """Wrong builds: a server branch with the registry left alone; a retry class of `converges`; the wrong id key
    or search field; a post-commit part that the body does not have."""
    tw = tool_writes()
    assert FEELING in set(getattr(tw, REGISTRY))
    assert tw.CREATED_ID_KEYS[FEELING] == FL_ID
    assert tw.retry_class(FEELING, fl_full(env.ids)) == "appends"
    assert tw.READ_TOOLS[FEELING] == "engram_inspect"
    assert "using the reported_state text" in tw.search_step(FEELING), tw.search_step(FEELING)
    assert FEELING not in tw.POST_COMMIT_TOOLS
    assert env.lg.FACT_WRITE_OPS == {FEELING}


@requires_linux_owner
def test_the_tool_is_a_recording_write_method_with_a_minimal_form(env):
    """Wrong build: the op served without a ledger row (a lost ack then creates a second node)."""
    assert FEELING in env.eo.WRITE_METHODS, f"{FEELING} is not in the owner's WRITE_METHODS"
    assert FEELING in env.lg.RECORDING_OPS and FEELING in env.lg.MINIMAL_FORMS
    env.arm()
    with env.owner() as o:
        assert FEELING in o._methods and o._method_kinds.get(FEELING) == "write"


def test_each_reply_field_has_its_class_and_every_leaf_is_declared(env, monkeypatch):
    """Wrong builds: a free text stored as a scalar; a reply field with no class."""
    declared = tool_writes().REPLY_FIELDS[FEELING]
    assert set(declared.values()) <= set(FIELD_CLASS_NAMES), declared
    for path, cls in FL_REPLY_CLASSES.items():
        assert _class_of(declared, path) == cls, (path, _class_of(declared, path), cls)
    assert _class_of(declared, "embedding_failure.detail") not in (None, "scalar"), declared
    seen = []
    for fail in (0, -1):
        for _name, payload in FL_PAYLOADS:
            env.arm()
            env.set_flag(ABSENT)
            env.embedder(monkeypatch, fail=fail)
            reply = json.loads(_direct(env, env.text(payload)))
            assert ("embedding_failure" in reply) == bool(fail), reply
            seen.extend(path for path, _ in leaf_paths(reply))
    undeclared = sorted({p for p in seen if not any(path_matches(d, p) for d in declared)})
    assert not undeclared, undeclared


# --- the allow-list ---------------------------------------------------------------------------------------------


def test_the_op_is_admitted_to_write_only_what_its_body_writes(env):
    """Asked about every insert, delete and column update the schema allows, and the reward's savepoint. Wrong
    build: a wider list (the one with the reward)."""
    allows = env.eo._tool_write_allows(FEELING)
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
    assert admitted == FEELING_WRITES, (sorted(admitted - FEELING_WRITES, key=repr),
                                        sorted(FEELING_WRITES - admitted, key=repr))
    for code in (sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_CREATE_TABLE,
                 sqlite3.SQLITE_ATTACH):
        assert not allows(code, "nodes", None, "main", None), code


def test_the_index_tables_are_admitted_exactly_as_measured(env):
    allows = env.eo._tool_write_allows(FEELING)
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
@pytest.mark.parametrize("statement", ["UPDATE nodes SET claim = 'changed'", "UPDATE nodes SET utility_score = 1",
                                       "DELETE FROM nodes", "DELETE FROM owner_write_ledger"])
def test_a_planted_body_is_refused_at_the_statement(env, monkeypatch, statement):
    """Wrong build: the op run with no authorizer, or with a wide one."""
    ran, raised = [], []

    def planted(payload_json, finish, server_facts=None):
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
    monkeypatch.setattr(tool_writes(), FEELING, planted, raising=False)
    with env.owner() as o:
        answer = fl_send(env, o, fl_plain(env.ids), "cell-guard")
    assert ran and raised and answer["status"] != "ok", (ran, raised, answer)
    _nothing_written(env, before)
    assert index_rows(env) == indexes


# --- on the wire ------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,payload", FL_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_good_call_stores_the_row_of_the_block_and_the_edges(env, name, payload):
    """Wrong builds: a NULL embedding; a field of the block read in the owner; the durability skip missing (a read on
    a fresh connection cannot see the uncommitted row)."""
    env.arm()
    _set_turn(env)
    before = all_utility(env)
    with env.owner() as o:
        p = payload(env.ids)
        answer = fl_send(env, o, p, "cell-good")
    reply = reply_of(answer)
    [(node_id, _claim, stored)] = fl_nodes(env)
    expected = fl_reply(p, node_id, env.ids, FL_FACTS)
    assert reply == expected and list(reply) == list(expected)
    assert list(reply["context_fingerprint"]) == list(expected["context_fingerprint"])
    assert answer["verdict"] == "durable", answer
    assert json.loads(stored) == fake_vector(fl_vector_text(p))
    assert query(env.home, FL_ROW_SQL, (node_id,)) == [fl_row(p, FL_FACTS)]
    assert query(env.home, "SELECT recall_turn FROM nodes WHERE id = ?", (node_id,)) == [(TURN,)]
    assert edges_from(env.home, node_id) == fl_edges(p, env.ids)
    assert history(env.home, node_id) == [("created", "feeling_report", {"confidence": None})]
    assert all_utility(env) == before
    mirror = vec_rows(env, node_id)
    assert mirror is None or len(mirror) == 1, mirror


@requires_linux_owner
def test_the_claim_of_a_created_feeling_report_is_held_by_the_read_back(env, monkeypatch):
    """Green because the read-back of a created feeling report holds its claim text: after the commit, one writer
    changes the claim before the read-back, and the verdict is no longer `durable`. Wrong build: the claim of a
    created row of this kind is not part of what the read-back compares (only its type and the other columns)."""
    env.arm()
    _set_turn(env)
    tw = tool_writes()
    real, calls = tw.create_snapshot, []

    def snapshot(conn, ids, new_ids):
        calls.append(1)
        if len(calls) == 2:  # the first read is the owner's, inside the transaction; the second is after the commit
            other = sqlite3.connect(str(env.home / "knowledge.db"))
            other.execute("UPDATE nodes SET claim = 'PLANT-changed claim' WHERE id = ?", (new_ids[0],))
            other.commit()
            other.close()
        return real(conn, ids, new_ids)

    monkeypatch.setattr(tw, "create_snapshot", snapshot)
    with env.owner() as o:
        answer = fl_send(env, o, fl_plain(env.ids), "cell-claim-readback")
    assert answer["status"] == "ok", answer
    assert answer["verdict"] != "durable", answer


@requires_linux_owner
def test_an_unknown_payload_field_is_refused_on_the_wire(env):
    """Wrong builds: the closed field set checked in the server only; the block taken from the payload."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        for key in ("node_id", FL_FACTS_KEY):
            reply = reply_of(fl_send(env, o, {**fl_plain(env.ids), key: "x"}, "cell-field"))
            assert "Unknown fields" in reply["error"], reply
    _nothing_written(env, before)


@requires_linux_owner
@pytest.mark.parametrize("name,payload,error", FL_REFUSALS, ids=REFUSAL_IDS)
def test_a_refusal_on_the_wire_is_todays_and_leaves_nothing(env, name, payload, error):
    """No node, no used id, no ledger row. Wrong build: the request id recorded before the body answers."""
    env.arm()
    leftover_flag(env.home)
    before = store_rows(env.home)
    with env.owner() as o:
        answer = fl_send(env, o, payload(env.ids), "cell-refused")
        assert answer["status"] == "ok" and answer["result"]["verdict"] is None, answer
        assert answer["result"]["reply"] == json.dumps(error(env.ids)), answer
        _nothing_written(env, before)
        assert reply_of(fl_send(env, o, fl_full(env.ids), "cell-refused"))["status"] == "created"


@requires_linux_owner
def test_the_owner_reads_no_marker_no_environment_and_no_git(env, monkeypatch):
    """F1, inside the owner. Wrong build: the body reads its own process."""
    env.arm()
    raw = fl_arm_marker(env)

    def trap(*a, **k):
        raise AssertionError("the owner read its own process")

    for name in ("harness_session_id", "_git_sha_for_file", "_take_feeling_nudge"):
        monkeypatch.setattr(env.core, name, trap)
    with env.owner() as o:
        reply = reply_of(fl_send(env, o, fl_plain(env.ids), "cell-own"))
    assert reply["status"] == "created" and reply["nudge_source"] == FL_FACTS["nudge_source"], reply
    assert fl_marker(env).read_bytes() == raw


@requires_linux_owner
def test_the_body_calls_nothing_outside_the_lent_connection(env, monkeypatch):
    """While the body runs under the owner's lock: no store connection of its own, no socket, no embedder call, no
    subprocess, no file opened under the home except config.json. Wrong build: today's `verify_write_durability`
    left in the body."""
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
        monkeypatch.setattr(subprocess, "run", guard("subprocess.run", subprocess.run))
        monkeypatch.setattr(builtins, "open", open_guard(builtins.open))
        monkeypatch.setattr(io, "open", open_guard(io.open))
        try:
            answer = fl_send(env, o, fl_full(env.ids), "cell-sweep")
        finally:
            monkeypatch.undo()
    assert answer["status"] == "ok", answer
    assert ran == [FEELING], ran
    assert violations == [], violations


@requires_linux_owner
def test_an_embedder_failure_is_echoed_on_replay_and_never_stored(env):
    env.arm()
    payload, block = fl_full(env.ids), failure_block()
    with env.owner() as o:
        fresh = reply_of(fl_send(env, o, payload, "cell-down", block=block))
        replay = reply_of(fl_send(env, o, payload, "cell-down", block=block))
    assert "embedder down" in fresh["embedding_failure"]["message"] and replay == fresh, (fresh, replay)
    assert f"{PLANT}-embedder" not in repr(ledger_rows(env.home, FEELING))
    [(_node, _claim, stored)] = fl_nodes(env)
    assert stored is None


@requires_linux_owner
def test_a_vector_of_the_claim_with_its_hedge_is_refused_by_name(env):
    """Wrong build: the server embeds the claim as stored."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        payload = fl_plain(env.ids)
        text = "I reported feeling: " + payload["reported_state"]
        answer = fl_send(env, o, payload, "cell-text",
                         block=fl_block(env, payload, **{BLOCK_VECTOR: fake_vector(text), BLOCK_SHA: sha(text)}))
        assert answer["status"] == "rejected" and answer["reason"] == REASON_TEXT, answer
        _nothing_written(env, before)
        assert fl_send(env, o, payload, "cell-text")["status"] == "ok"


# --- the block (F8, F9, F16) ------------------------------------------------------------------------------------


def _without_key(key):
    return lambda: {k: v for k, v in FL_FACTS.items() if k != key}


BAD_BLOCKS = [(f"lost_{key}", _without_key(key)) for key in FL_FACTS] + [
    ("extra_key", lambda: fl_facts(SENTINEL="SENTINEL")),
    ("not_a_dict", lambda: ["SENTINEL"]),
    ("null", lambda: None),
    ("source_own", lambda: fl_facts(nudge_source="SENTINEL")),
    ("source_null", lambda: fl_facts(nudge_source=None)),
    ("source_list", lambda: fl_facts(nudge_source=["voluntary"])),
    ("sha_short", lambda: fl_facts(ctx_claude_md_sha="abc123")),
    ("sha_not_hex", lambda: fl_facts(ctx_claude_md_sha="g" * 40)),
    ("sha_41", lambda: fl_facts(ctx_skill_md_sha="a" * 41)),
    ("sha_newline", lambda: fl_facts(ctx_skill_md_sha="a" * 40 + "\n")),
    ("sha_number", lambda: fl_facts(ctx_claude_md_sha=5)),
    ("sha_word", lambda: fl_facts(ctx_skill_md_sha="SENTINEL")),
    ("turn_bool", lambda: fl_facts(ctx_turn=True)),
    ("turn_negative", lambda: fl_facts(ctx_turn=-1)),
    ("turn_float", lambda: fl_facts(ctx_turn=3.0)),
    ("turn_text", lambda: fl_facts(ctx_turn="3")),
    ("session_number", lambda: fl_facts(ctx_session_id=5)),
    ("session_long", lambda: fl_facts(ctx_session_id="S" * 257)),
    ("session_newline", lambda: fl_facts(ctx_session_id="SENTINEL\n")),
    ("session_nul", lambda: fl_facts(ctx_session_id="SENTINEL\x00")),
    ("session_c1", lambda: fl_facts(ctx_session_id="SENTINEL\x85")),
    ("prior_zero", lambda: fl_facts(ctx_had_prior_summary=0)),
    ("prior_one", lambda: fl_facts(ctx_had_prior_summary=1)),
    ("prior_text", lambda: fl_facts(ctx_had_prior_summary="SENTINEL")),
]


@requires_linux_owner
@pytest.mark.parametrize("bad", [b for _, b in BAD_BLOCKS], ids=[n for n, _ in BAD_BLOCKS])
def test_f9_a_block_that_is_not_the_closed_one_is_refused(env, bad):
    """No node, no used id, nothing of the block echoed. Wrong builds: a missing key read as null; an extra key
    ignored; a type taken by truth."""
    env.arm()
    before = store_rows(env.home)
    payload = fl_plain(env.ids)
    with env.owner() as o:
        sent = {**fl_params(env, payload, "cell-block"), FL_FACTS_KEY: bad()}
        answer = wire(o, FEELING, sent, "cell-block")
        assert answer["status"] == "rejected" and answer["reason"] == FL_REASON_FACTS, answer
        assert "SENTINEL" not in json.dumps(answer) and "SSSS" not in json.dumps(answer), answer
        _nothing_written(env, before)
        assert fl_send(env, o, payload, "cell-block")["status"] == "ok"


@requires_linux_owner
def test_f9_no_block_at_all_is_refused_by_name(env):
    env.arm()
    before = store_rows(env.home)
    payload = fl_plain(env.ids)
    with env.owner() as o:
        sent = fl_params(env, payload, "cell-none")
        del sent[FL_FACTS_KEY]
        answer = wire(o, FEELING, sent, "cell-none")
    assert answer["status"] == "rejected" and answer["reason"] == FL_REASON_FACTS, answer
    assert FL_FACTS_KEY in answer["detail"], answer
    _nothing_written(env, before)


EDGE_BLOCKS = [
    fl_facts(nudge_source="voluntary", ctx_claude_md_sha=None, ctx_skill_md_sha=None, ctx_turn=None,
             ctx_session_id=None, ctx_had_prior_summary=None),
    fl_facts(nudge_source="post_compact", ctx_claude_md_sha="f" * 64, ctx_turn=0, ctx_session_id="é" * 256,
             ctx_had_prior_summary=False),
    fl_facts(nudge_source="dream_review", ctx_session_id=""),
]


@requires_linux_owner
@pytest.mark.parametrize("facts", EDGE_BLOCKS, ids=["all_null", "limits", "dream_review"])
def test_f9_control_the_values_at_the_edge_of_the_block_are_taken(env, facts):
    """Wrong build: a check narrower than the values the server can read."""
    env.arm()
    payload = fl_plain(env.ids)
    with env.owner() as o:
        reply = reply_of(fl_send(env, o, payload, "cell-edge", facts=facts))
    [(node_id, _claim, _emb)] = fl_nodes(env)
    assert reply == fl_reply(payload, node_id, env.ids, facts), reply
    assert query(env.home, FL_ROW_SQL, (node_id,)) == [fl_row(payload, facts)]


@requires_linux_owner
@pytest.mark.parametrize("change", [{"nudge_source": "voluntary"}, {"ctx_claude_md_sha": "b" * 40},
                                    {"ctx_session_id": "another"}, {"ctx_had_prior_summary": False}],
                         ids=["source", "sha", "session", "prior"])
def test_f8_the_same_id_with_another_block_is_a_reused_id(env, change):
    """Wrong build: the block left out of the digest (the second call is answered as the first, with values that
    were never stored)."""
    env.arm()
    payload = fl_plain(env.ids)
    with env.owner() as o:
        assert fl_send(env, o, payload, "cell-reused")["status"] == "ok"
        after = store_rows(env.home)
        answer = fl_send(env, o, payload, "cell-reused", facts=fl_facts(**change))
        assert answer["status"] == "rejected" and answer["reason"] == "request_id_reused", answer
        assert fl_send(env, o, payload, "cell-reused")["result"]["duplicate"] is True
    assert len(fl_nodes(env)) == 1 and store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("tool", [TASK, "engram_update_task"])
def test_f16_the_block_for_another_tool_is_refused_by_name(env, tool):
    """Wrong build: the extra parameter taken, or ignored, for a tool that has none."""
    env.arm()
    before = store_rows(env.home)
    with env.owner() as o:
        if tool == TASK:
            sent = params(json.dumps(tk_plain(env.ids)), tk_block(env, tk_plain(env.ids)), "cell-other")
        else:
            sent = {"payload_json": json.dumps({"task_id": env.ids["task"], "new_status": "active"}),
                    "request_id": "cell-other"}
        answer = wire(o, tool, {**sent, FL_FACTS_KEY: fl_facts(ctx_session_id="SENTINEL")}, "cell-other")
    assert answer["status"] == "rejected" and answer["reason"] == FL_REASON_FACTS, answer
    assert tool in answer["detail"] and FL_FACTS_KEY in answer["detail"], answer
    assert "SENTINEL" not in json.dumps(answer), answer
    assert store_rows(env.home) == before and ledger_rows(env.home, tool) == []


# --- replay and the row (F10, F11) ------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,payload", FL_PAYLOADS, ids=PAYLOAD_IDS)
def test_a_replay_creates_nothing_and_gives_the_first_answer(env, name, payload):
    env.arm()
    p = payload(env.ids)
    with env.owner() as o:
        fresh = fl_send(env, o, p, "cell-replay")
        after = store_rows(env.home)
        replay = fl_send(env, o, p, "cell-replay")
    assert fresh["status"] == "ok" and fresh.get("verdict") == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    [(node_id, _claim, _emb)] = fl_nodes(env)
    assert replay["result"]["reply"] == fresh["result"]["reply"] == json.dumps(
        fl_reply(p, node_id, env.ids, FL_FACTS))
    assert store_rows(env.home) == after and len(ledger_rows(env.home, FEELING)) == 1


@requires_linux_owner
def test_f10_no_text_of_the_call_or_the_session_id_is_in_the_ledger_row(env):
    """Wrong builds: the whole reply or the params stored; the fingerprint or an id list of the call declared
    `scalar`."""
    env.arm()
    payload = {"reported_state": "SENTINEL-state", "trigger": "SENTINEL-trigger", "categorical_tag": "SENTINEL-tag",
               "context_ids": f"SENTINEL-gone,{env.ids['o0']},SENTINEL-gone"}
    facts = fl_facts(ctx_session_id="SENTINEL-session")
    with env.owner() as o:
        fresh = reply_of(fl_send(env, o, payload, "cell-text-row", facts=facts))
        replay = reply_of(fl_send(env, o, payload, "cell-text-row", facts=facts))
    assert fresh["status"] == "created" and replay == fresh, (fresh, replay)
    assert fresh["context_fingerprint"]["ctx_session_id"] == "SENTINEL-session", fresh
    [row] = ledger_rows(env.home, FEELING)
    assert "SENTINEL" not in repr(row), row
    for value in (facts["ctx_claude_md_sha"], facts["nudge_source"]):
        assert value not in repr(row), (value, row)
    [stored] = [json.loads(v) for v in row.values() if isinstance(v, str) and '"form"' in v]
    assert stored["result"]["form"]["context_nodes"] == [env.ids["o0"]], stored


@requires_linux_owner
def test_f11_a_replay_after_a_linked_node_changed_gives_the_first_list(env):
    """Wrong build: the list made from a new look at the store."""
    env.arm()
    payload = fl_full(env.ids)
    with env.owner() as o:
        fresh = fl_send(env, o, payload, "cell-superseded")
        execute(env.home, "UPDATE nodes SET is_current = 0, status = 'superseded' WHERE id = ?", (env.ids["o0"],))
        execute(env.home, "DELETE FROM edges WHERE target_id = ?", (env.ids["o1"],))
        replay = fl_send(env, o, payload, "cell-superseded")
    assert replay["result"]["duplicate"] is True and replay["result"]["reply"] == fresh["result"]["reply"], replay
    assert reply_of(fresh)["context_nodes"] == [env.ids["o0"], env.ids["o1"]], fresh


# --- the stored form is checked on write and on read ------------------------------------------------------------

BAD_FORMS = [
    ("status_unknown", lambda f: f.update(status="SENTINEL")),
    ("id_number", lambda f: f.update(feeling_id=5)),
    ("id_empty", lambda f: f.update(feeling_id="")),
    ("id_lost", lambda f: f.pop("feeling_id")),
    ("no_confidence_false", lambda f: f.update(no_confidence=False)),
    ("no_confidence_one", lambda f: f.update(no_confidence=1)),
    ("nodes_text", lambda f: f.update(context_nodes="SENTINEL")),
    ("nodes_number", lambda f: f.update(context_nodes=[5])),
    ("nodes_not_of_the_call", lambda f: f.update(context_nodes=["SENTINEL"])),
    ("nodes_twice", lambda f: f.update(context_nodes=f["context_nodes"] * 2)),
    ("claim_lost", lambda f: f.pop("claim")),
    ("source_lost", lambda f: f.pop("nudge_source")),
    ("tag_lost", lambda f: f.pop("categorical_tag")),
    ("intensity_lost", lambda f: f.pop("intensity_hint")),
    ("nodes_lost", lambda f: f.pop("context_nodes")),
    ("fingerprint_lost", lambda f: f.pop("context_fingerprint")),
    ("key_added", lambda f: f.update(description=None)),
    ("scalar_added", lambda f: f.update(SENTINEL="SENTINEL")),
    ("undeclared_key", lambda f: f.update(a_key_no_reply_has="SENTINEL")),
    ("echo_given_keys", lambda f: f.update(context_fingerprint={"a_key_no_reply_has": "SENTINEL"})),
    ("failure_null", lambda f: f.update(embedding_failure=None)),
]


def _rewrite_form(env, change) -> None:
    [row] = ledger_rows(env.home, FEELING)
    [column] = [c for c, v in row.items() if isinstance(v, str) and '"form"' in v]
    stored = json.loads(row[column])
    change(stored["result"]["form"])
    execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?",
            (json.dumps(stored, separators=(",", ":")), FEELING))


@requires_linux_owner
@pytest.mark.parametrize("change", [c for _, c in BAD_FORMS], ids=[n for n, _ in BAD_FORMS])
def test_a_replay_of_a_damaged_row_is_refused_in_words(env, change):
    """Wrong builds: the stored values given to the agent as they are; a lost key left out without a word."""
    env.arm()
    payload = fl_full(env.ids)
    with env.owner() as o:
        assert reply_of(fl_send(env, o, payload, "cell-damaged"))["status"] == "created"
        _rewrite_form(env, change)
        after = store_rows(env.home)
        replay = fl_send(env, o, payload, "cell-damaged")
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert replay["commit"] == "committed" and "SENTINEL" not in json.dumps(replay), replay
    assert len(fl_nodes(env)) == 1 and store_rows(env.home) == after


@requires_linux_owner
@pytest.mark.parametrize("change", [lambda f: f.update(a_key_no_reply_has="SENTINEL"),
                                    lambda f: f.pop("revive_result"),
                                    lambda f: f.pop("status"), lambda f: f.update(status="SENTINEL"),
                                    lambda f: f.update(status="embedded"),
                                    lambda f: f.update(revive_result="SENTINEL"),
                                    lambda f: f.update(revive_result="recovered"),
                                    lambda f: f.update(revive_result=["SENTINEL"])],
                         ids=["undeclared_key", "lost_key", "lost_status", "status_word", "status_embedded",
                              "revive_word", "revive_recovered", "revive_list"])
def test_a_replay_of_a_damaged_failure_block_is_refused_in_words(env, change):
    """Wrong build: only the top level of the stored form checked."""
    env.arm()
    payload, block = fl_full(env.ids), failure_block()
    with env.owner() as o:
        assert reply_of(fl_send(env, o, payload, "cell-failure", block=block))["status"] == "created"
        _rewrite_form(env, lambda form: change(form["embedding_failure"]))
        replay = fl_send(env, o, payload, "cell-failure", block=block)
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert "SENTINEL" not in json.dumps(replay), replay


@requires_linux_owner
def test_control_a_replay_of_the_row_rewritten_unchanged_gives_the_first_answer(env):
    """CONTROL for the cell above."""
    env.arm()
    payload = fl_full(env.ids)
    with env.owner() as o:
        fresh = fl_send(env, o, payload, "cell-damaged")
        _rewrite_form(env, lambda form: None)
        replay = fl_send(env, o, payload, "cell-damaged")
    assert replay["status"] == "ok" and replay["result"]["reply"] == fresh["result"]["reply"], replay


@requires_linux_owner
@pytest.mark.parametrize("change", [{"status": "other"}, {"feeling_id": ""}, {"no_confidence": False},
                                    {"context_nodes": ["SENTINEL"]}, {"extra": "SENTINEL"}],
                         ids=["status", "id", "no_confidence", "nodes", "extra_key"])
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
        answer = fl_send(env, o, fl_full(env.ids), "cell-write-bad")
    assert answer["status"] != "ok", answer
    _nothing_written(env, before)


# --- one transaction --------------------------------------------------------------------------------------------

#: a fault here may be absorbed: it costs the vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_a_fault_at_each_statement_leaves_no_partial_write(env):
    """Wrong builds: a body whose first half commits on its own; a failed edge insert swallowed."""
    payload = fl_full(env.ids)
    for n in range(1, 300):
        env.arm()
        before = store_rows(env.home)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = fl_send(env, o, payload, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
        if proxy.fired is None:
            assert answer["status"] == "ok", answer
            assert n > 8, f"only {n - 1} statements seen"
            return
        if answer["status"] != "ok":
            assert store_rows(env.home) == before, (n, proxy.fired)
            assert ledger_rows(env.home, FEELING) == [] and integrity_ok(env.home), (n, proxy.fired)
            continue
        assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
        [(node_id, _claim, _stored)] = fl_nodes(env)
        assert edges_from(env.home, node_id) == fl_edges(payload, env.ids), (n, proxy.fired)
        assert len(history(env.home, node_id)) == 1, (n, proxy.fired)
        assert len(ledger_rows(env.home, FEELING)) == 1, (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_a_failed_commit_leaves_the_store_as_it_was(env):
    env.arm()
    before, caches = store_rows(env.home), cache_bytes(env.home)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = fl_send(env, o, fl_full(env.ids), "cell-commit")
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    _nothing_written(env, before)
    assert cache_bytes(env.home) == caches
