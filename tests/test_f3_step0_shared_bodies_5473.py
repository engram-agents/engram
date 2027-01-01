"""Shared-body fixes in three create tools and in the incidents-cache rebuild (#5473, F3 step 0).

Contract:
  1. A refused `_add_task_impl` call returns its usual text, keeps nothing (no row, no id), and
     calls neither `rollback()` nor `commit()`. The goal's and the parent's rows are read inside the
     write transaction.
  2. An exception inside `_add_trust_signal_impl` reaches the caller as itself, on a direct and on a
     lent connection, and nothing of the write stays.
  3. `_add_lesson_impl` given one incident id twice creates one lesson with one `exemplifies` edge for
     it; refusal texts do not change, a repeated bad id included.
  4. `_rebuild_incidents_cache` names, for an incident of two current lessons, the lesson of the newest
     edge row: the last link made, unless an older edge was retyped (`engram_retype_edge` keeps its id).

The refusal texts below were captured by running the code as it was before the change.
"""

import atexit
import contextlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


TEST_DIR = tempfile.mkdtemp(prefix="engram_test_f3_step0_5473_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    os.environ["ENGRAM_NO_POLARITY"] = "1"
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    return server


def _core():
    return sys.modules["engram_core"]


def _connect():
    conn = sqlite3.connect(str(_core().DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _db_dump(conn=None):
    """Every ordinary table's rows, the id sequences included. With `conn`, as that connection sees it.

    Table by table, not `iterdump()`: the vector index is a virtual table whose module a plain
    connection has not loaded. Its shadow tables are ordinary tables and are read like the rest."""
    own = conn is None
    conn = conn or _connect()
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND sql NOT LIKE 'CREATE VIRTUAL%' ORDER BY name").fetchall()]
        dump = {n: sorted(repr(tuple(r)) for r in conn.execute(f'SELECT * FROM "{n}"').fetchall())
                for n in names}
    finally:
        if own:
            conn.close()
    assert dump["sequences"] and dump["nodes"]
    return dump


def _rows(sql, *args):
    conn = _connect()
    try:
        return [tuple(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


@contextlib.contextmanager
def _lent():
    """A lent write connection, as the owner's write handler builds it. Yields (lender's conn, lent)."""
    core = _core()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        lent = core.LentConnection.for_write(conn, row_factory=sqlite3.Row)
        with core.lend_connection(lambda: lent):
            yield conn, lent
    finally:
        conn.rollback()
        conn.close()


def _assert_write_lock_is_free():
    """Another connection can take the write lock. Raises 'database is locked' if a body kept it."""
    other = sqlite3.connect(str(_core().DB_PATH), timeout=0.2)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
    finally:
        other.close()


def _observation(server, n):
    r = json.loads(server.engram_add_observation(payload_json=json.dumps({
        "url": f"https://example.com/f3/{n}",
        "title": f"Source {n}",
        "quoted_text": f"The source states claim number {n}.",
        "interpretation": "Test interpretation.",
        "claim": f"Claim number {n}.",
        "quote_type": "attributed_analysis",
    })))
    return r["observation_id"]


def _goal(server, claim="A test goal."):
    r = json.loads(server.engram_add_goal(payload_json=json.dumps({"claim": claim, "motivation": "Test."})))
    return r["goal_id"]


def _lesson(server, incident_ids, claim="Read the output first."):
    return server._add_lesson_impl(
        claim=claim,
        incident_ids=incident_ids,
        scaffolding_nudge=f"nudge for: {claim}",
        logical_chain="The incidents show it.",
    )


def _lesson_id(server, incident_ids, claim):
    r = json.loads(_lesson(server, incident_ids, claim))
    assert r["status"] == "created", r
    return r["lesson_id"]


def _register(server, lesson_id, incident_id):
    r = json.loads(server.engram_lesson_register_incident(payload_json=json.dumps(
        {"lesson_id": lesson_id, "incident_id": incident_id})))
    assert "error" not in r, r


def _index():
    with open(_core().ERROR_INCIDENTS_PATH) as f:
        return json.load(f)


def _exemplifies(lesson_id):
    return [r[0] for r in _rows(
        "SELECT source_id FROM edges WHERE target_id = ? AND relation = 'exemplifies' ORDER BY id", lesson_id)]


# ── 1-3. Lesson: a repeated incident id ───────────────────────────────────


def test_01_repeated_incident_id_creates_one_edge():
    server = fresh_server()
    x = _observation(server, 1)
    r = json.loads(_lesson(server, f"{x},{x}"))
    assert r["status"] == "created", r
    assert r["incident_nodes"] == [x]
    assert _exemplifies(r["lesson_id"]) == [x]
    assert _rows("SELECT count(*) FROM nodes WHERE type = 'lesson'") == [(1,)]


def test_02a_repeated_missing_id_keeps_its_refusal_text():
    server = fresh_server()
    _observation(server, 1)
    before = _db_dump()
    r = _lesson(server, "ob_9999,ob_9999")
    assert r == '{"error": "Incident node(s) not found: ob_9999, ob_9999"}'
    assert _db_dump() == before


def test_02b_repeated_non_claim_bearing_id_keeps_its_refusal_text():
    server = fresh_server()
    g = _goal(server)
    before = _db_dump()
    r = _lesson(server, f"{g},{g}")
    assert r == json.dumps({"error": (
        f"Incident nodes must be claim-bearing. Cannot cite: {g} (type: goal), {g} (type: goal)."
    )})
    assert _db_dump() == before


def test_03_repeat_among_others_keeps_order_and_indexes_both():
    server = fresh_server()
    x, y = _observation(server, 1), _observation(server, 2)
    r = json.loads(_lesson(server, f"{x},{y},{x}"))
    assert r["status"] == "created", r
    assert r["incident_nodes"] == [x, y]
    assert _exemplifies(r["lesson_id"]) == [x, y]
    index = _index()
    assert index[x]["lesson_id"] == index[y]["lesson_id"] == r["lesson_id"]


# ── 4-6. Task ─────────────────────────────────────────────────────────────


REFUSALS = ["goal_missing", "goal_not_goal", "parent_missing", "parent_not_task", "goal_and_parent_bad",
            "good_goal_bad_parent"]


def _refusal_case(server, name):
    """(kwargs, the exact reply) for one refused task call."""
    ob = _observation(server, 1)
    goal = _goal(server)

    def text(message):
        return json.dumps({"error": message})

    return {
        "goal_missing": ({"goal_id": "gl_9999"}, text("Goal 'gl_9999' not found.")),
        "goal_not_goal": ({"goal_id": ob}, text(f"'{ob}' is not a goal node.")),
        "parent_missing": ({"parent_task_id": "tk_9999"},
                           text("Parent task 'tk_9999' not found or not a task.")),
        "parent_not_task": ({"parent_task_id": ob}, text(f"Parent task '{ob}' not found or not a task.")),
        "goal_and_parent_bad": ({"goal_id": "gl_9999", "parent_task_id": "tk_9999"},
                                text("Goal 'gl_9999' not found.")),
        "good_goal_bad_parent": ({"goal_id": goal, "parent_task_id": "tk_9999", "implements_ids": ob},
                                 text("Parent task 'tk_9999' not found or not a task.")),
    }[name]


@pytest.mark.parametrize("name", REFUSALS)
def test_04_task_refusal_keeps_nothing_on_a_direct_connection(name):
    server = fresh_server()
    kwargs, expected = _refusal_case(server, name)
    before = _db_dump()
    assert server._add_task_impl(description="Do the thing.", **kwargs) == expected
    _assert_write_lock_is_free()
    assert _db_dump() == before


@pytest.mark.parametrize("name", REFUSALS)
def test_05_task_refusal_on_a_lent_connection(name):
    server = fresh_server()
    kwargs, expected = _refusal_case(server, name)
    before = _db_dump()
    with _lent() as (_, lent):
        assert server._add_task_impl(description="Do the thing.", **kwargs) == expected
        assert lent.commit_count == 0
        assert lent.rollback_attempts == 0
    # the lender has aborted, which discards whatever the refused call staged
    assert _db_dump() == before


def _task(server, **kwargs):
    return json.loads(server._add_task_impl(description="Do the thing.", **kwargs))


def _task_edges(task_id):
    return _rows("SELECT target_id, relation FROM edges WHERE source_id = ? ORDER BY id", task_id)


def _scope(task_id):
    return json.loads(_rows("SELECT metadata FROM nodes WHERE id = ?", task_id)[0][0])["scope"]


def test_06a_task_with_current_goal_implements_and_parent():
    server = fresh_server()
    ob = _observation(server, 1)
    goal = _goal(server)
    parent = _task(server)["task_id"]
    assert _scope(parent) == "routine"
    r = _task(server, goal_id=goal, implements_ids=ob, parent_task_id=parent)
    assert list(r) == ["status", "task_id", "description", "scope", "task_status", "importance_base",
                       "serves_goal", "implements", "parent_task"]
    assert (r["serves_goal"], r["implements"], r["parent_task"]) == (goal, [ob], parent)
    assert _task_edges(r["task_id"]) == [(goal, "serves"), (ob, "about"), (parent, "subtask_of")]
    assert _scope(parent) == "milestone"


def test_06b_task_with_non_current_goal_and_parent_reports_and_links_neither():
    server = fresh_server()
    goal = _goal(server)
    parent = _task(server)["task_id"]
    conn = _connect()
    conn.execute("UPDATE nodes SET is_current = 0 WHERE id IN (?, ?)", (goal, parent))
    conn.commit()
    conn.close()
    r = _task(server, goal_id=goal, parent_task_id=parent)
    assert list(r) == ["status", "task_id", "description", "scope", "task_status", "importance_base",
                       "non_current_goal_id", "non_current_parent_task_id"]
    assert (r["non_current_goal_id"], r["non_current_parent_task_id"]) == (goal, parent)
    assert _task_edges(r["task_id"]) == []
    assert _scope(parent) == "routine"


def _before_the_id_is_taken(monkeypatch, sql, *args):
    """Make another connection run `sql` and commit just before the task body takes its id (and with it
    the write lock). Returns the list that records that it ran."""
    core = _core()
    real_next_id = core._next_id
    ran = []

    def next_id(conn, node_type):
        if node_type == "task" and not ran:
            other = sqlite3.connect(str(core.DB_PATH), timeout=1.0)
            try:
                other.execute(sql, args)
                other.commit()
            finally:
                other.close()
            ran.append(node_type)
        return real_next_id(conn, node_type)

    monkeypatch.setattr(core, "_next_id", next_id)
    return ran


def test_08b_parent_metadata_changed_by_another_connection_is_not_lost(monkeypatch):
    server = fresh_server()
    parent = _task(server)["task_id"]
    ran = _before_the_id_is_taken(
        monkeypatch, "UPDATE nodes SET metadata = json_set(metadata, '$.extra', 'kept') WHERE id = ?", parent)
    r = _task(server, parent_task_id=parent)
    assert ran and r["parent_task"] == parent, r
    meta = json.loads(_rows("SELECT metadata FROM nodes WHERE id = ?", parent)[0][0])
    assert meta == {"scope": "milestone", "extra": "kept"}


def test_08b_goal_made_non_current_by_another_connection_gets_no_edge(monkeypatch):
    server = fresh_server()
    goal = _goal(server)
    ran = _before_the_id_is_taken(monkeypatch, "UPDATE nodes SET is_current = 0 WHERE id = ?", goal)
    r = _task(server, goal_id=goal)
    assert ran and r["status"] == "created", r
    assert r.get("non_current_goal_id") == goal and "serves_goal" not in r, r
    assert _task_edges(r["task_id"]) == []


# ── 7-8. Trust signal ─────────────────────────────────────────────────────


class _Planted(Exception):
    pass


def _trust_args(server):
    pn = json.loads(server.engram_add_person(payload_json=json.dumps({"name": "Subject"})))
    ob = _observation(server, 1)
    return {"subject_pn": pn["person_id"], "source_obs_id": ob, "kind": "reliability",
            "polarity": 0.5, "weight": 0.5, "claim": "The subject was reliable."}


def _plant(monkeypatch):
    def boom(*args, **kwargs):
        raise _Planted("planted")

    monkeypatch.setattr(_core(), "_stamp_new_node", boom)


def test_07a_trust_signal_exception_on_a_direct_connection(monkeypatch):
    server = fresh_server()
    args = _trust_args(server)
    before = _db_dump()
    _plant(monkeypatch)
    with pytest.raises(_Planted) as info:
        server._add_trust_signal_impl(**args)
    # `info` still holds the traceback, and with it the body's frame and its connection
    _assert_write_lock_is_free()
    assert info.value.args == ("planted",)
    assert _db_dump() == before


def test_07b_trust_signal_exception_on_a_lent_connection(monkeypatch):
    server = fresh_server()
    args = _trust_args(server)
    before = _db_dump()
    _plant(monkeypatch)
    with _lent() as (conn, lent):
        with pytest.raises(_Planted):
            server._add_trust_signal_impl(**args)
        assert lent.commit_count == 0
        assert lent.rollback_attempts == 0
    # the lender has rolled its transaction back
    assert _db_dump() == before


def test_08_trust_signal_positive_control():
    server = fresh_server()
    args = _trust_args(server)
    r = json.loads(server._add_trust_signal_impl(**args))
    assert r["status"] == "created", r
    ts = r["trust_signal_id"]
    assert _rows("SELECT type, claim, status FROM nodes WHERE id = ?", ts) == [
        ("trust_signal", args["claim"], "active")]
    assert _rows("SELECT target_id, relation FROM edges WHERE source_id = ? ORDER BY id", ts) == [
        (args["subject_pn"], "about"), (args["source_obs_id"], "derives_from")]
    created = _rows("SELECT node_type FROM edit_history WHERE node_id = ? AND action = 'created'", ts)
    assert created == [("trust_signal",), ("trust_signal",)]


# ── 9. Incidents cache: the newest edge row wins ──────────────────────────
# That is the last link made, unless an older edge was retyped.


def _both_ways(server, incident_id, lesson_id):
    """index[incident] after the write, and after a plain rebuild."""
    assert _index()[incident_id]["lesson_id"] == lesson_id, "after the write"
    _core()._rebuild_incidents_cache()
    assert _index()[incident_id]["lesson_id"] == lesson_id, "after a plain rebuild"


def test_09a_second_lesson_on_one_incident_wins():
    server = fresh_server()
    x = _observation(server, 1)
    _lesson_id(server, x, "First lesson about the incident.")
    second = _lesson_id(server, x, "Second lesson, quite different wording.")
    _both_ways(server, x, second)


def test_09b_incident_registered_later_to_the_older_lesson_wins():
    server = fresh_server()
    x, y = _observation(server, 1), _observation(server, 2)
    older = _lesson_id(server, y, "Older lesson about another incident.")
    _lesson_id(server, x, "Newer lesson that names the incident.")
    _register(server, older, x)
    _both_ways(server, x, older)


def test_09c_edge_order_disagrees_with_lesson_id_order():
    """Linked third, first, second: the last link is neither the lowest nor the highest lesson id."""
    server = fresh_server()
    x = _observation(server, 1)
    lessons = [
        _lesson_id(server, _observation(server, n + 2), f"Lesson number {n}, about its own incident.")
        for n in range(3)
    ]
    for lesson_id in (lessons[2], lessons[0], lessons[1]):
        _register(server, lesson_id, x)
    _both_ways(server, x, lessons[1])


# ── 10. A failing cache write does not fail the lesson ────────────────────


@pytest.mark.parametrize("broken", ["_write_json_cache_atomic", "_rebuild_principle_triggers"])
def test_10_a_failing_index_write_or_rebuild_does_not_fail_the_lesson(monkeypatch, broken):
    server = fresh_server()
    x = _observation(server, 1)
    calls = []

    def boom(*args, **kwargs):
        calls.append(broken)
        raise _Planted("planted")

    monkeypatch.setattr(_core(), broken, boom)
    r = json.loads(_lesson(server, x))
    assert r["status"] == "created", r
    assert calls, "the planted failure was never reached"
    assert _exemplifies(r["lesson_id"]) == [x]
