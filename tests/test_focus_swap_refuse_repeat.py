"""Contract test: focus_swap refuses a repeat of a swap that already landed (#5449).

A second `focus_swap(save_as=A, load=B)` after the first landed would save B's
members under A and lose A's set.  It must write nothing and return an error
when all three hold: `load` is non-empty and differs from `save_as`; `load` is
already the active set; and a set named `save_as` already exists.
Written BEFORE the implementation (project convention "Contract-first tests").
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_focus_swap_repeat_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

REFUSAL = (
    "'b' is already the active set, so nothing was changed. If you are "
    "repeating a call, the first one landed. To save the current list over "
    "'a', use `engram_focus_save` with `overwrite`."
)

WRITE_VERBS = ("INSERT", "UPDATE", "DELETE", "REPLACE")


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def _ax(server, i):
    r = json.loads(server.engram_add_axiom(payload_json=json.dumps({
        "claim": f"Axiom {i} for the focus-swap repeat test.",
        "basis": f"focus swap repeat fixture axiom {i}.",
    })))
    return r["axiom_id"]


def _call(server, tool, **kw):
    return json.loads(getattr(server, tool)(payload_json=json.dumps(kw)))


def _focus(server, *ids):
    r = _call(server, "engram_focus", node_ids=",".join(ids), reason="repeat test")
    assert "error" not in r, r


def _unfocus(server, *ids):
    r = _call(server, "engram_unfocus", node_ids=",".join(ids))
    assert "error" not in r, r


def _rows(server, sql):
    conn = server._get_db()
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _snapshot(server):
    """Everything a swap can write: sets, active marker, nodes, edit history."""
    return {
        "sets": _rows(server, "SELECT * FROM focus_sets ORDER BY name"),
        "state": _rows(server, "SELECT * FROM focus_state"),
        "nodes": _rows(server, "SELECT * FROM nodes ORDER BY id"),
        "edits": _rows(server, "SELECT * FROM edit_history ORDER BY rowid"),
    }


def _members(server, name):
    rows = _rows(server, f"SELECT node_ids FROM focus_sets WHERE name = '{name}'")
    return json.loads(rows[0]["node_ids"]) if rows else None


def _active_name(server):
    return _rows(server, "SELECT active_set_name FROM focus_state")[0]["active_set_name"]


def _focused(server):
    return {r["id"] for r in _rows(
        server, "SELECT id FROM nodes WHERE focused_at IS NOT NULL")}


def _setup():
    """Saved set b={n2}, saved set a={n1}; a is active and focused."""
    server = fresh_server()
    n1, n2, n3 = _ax(server, 1), _ax(server, 2), _ax(server, 3)
    _focus(server, n2)
    assert _call(server, "engram_focus_save", name="b")["status"] == "ok"
    _unfocus(server, n2)
    _focus(server, n1)
    assert _call(server, "engram_focus_save", name="a")["status"] == "ok"
    assert _active_name(server) == "a"
    return server, n1, n2, n3


def _assert_swapped(server, r, n1, n2):
    assert r["status"] == "ok", r
    assert _members(server, "a") == [n1]
    assert _members(server, "b") == [n2]
    assert _active_name(server) == "b"
    assert _focused(server) == {n2}


def test_first_swap_still_works():
    server, n1, n2, _ = _setup()
    r = _call(server, "engram_focus_swap", save_as="a", load="b")
    _assert_swapped(server, r, n1, n2)


def test_repeat_is_refused_and_changes_nothing():
    server, n1, n2, _ = _setup()
    _assert_swapped(server, _call(server, "engram_focus_swap", save_as="a", load="b"), n1, n2)
    before = _snapshot(server)
    r = _call(server, "engram_focus_swap", save_as="a", load="b")
    assert r["status"] == "error", r
    assert r["error"] == REFUSAL
    assert _snapshot(server) == before
    assert _members(server, "a") == [n1]


def test_refusal_attempts_no_write(monkeypatch):
    """The check runs before the save half: no write is even issued."""
    server, *_ = _setup()
    _call(server, "engram_focus_swap", save_as="a", load="b")
    import engram_core
    real_get_db = engram_core._get_db
    statements = []

    def traced_get_db(*args, **kwargs):
        conn = real_get_db(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(engram_core, "_get_db", traced_get_db)
    r = _call(server, "engram_focus_swap", save_as="a", load="b")
    assert r["status"] == "error", r
    assert statements, "trace saw nothing, so this cell proves nothing"
    writes = [s for s in statements if s.lstrip().upper().startswith(WRITE_VERBS)]
    assert writes == []


def test_save_as_new_name_works_while_load_is_active():
    server, n1, n2, _ = _setup()
    _call(server, "engram_focus_swap", save_as="a", load="b")
    r = _call(server, "engram_focus_swap", save_as="c", load="b")
    assert r["status"] == "ok", r
    assert _members(server, "c") == [n2]
    assert _members(server, "a") == [n1]


def test_retry_after_first_call_did_not_land_does_the_work(monkeypatch):
    server, n1, n2, _ = _setup()
    import engram_core

    def boom(*args, **kwargs):
        raise RuntimeError("first call dies before commit")

    before = _snapshot(server)
    with monkeypatch.context() as m:
        m.setattr(engram_core, "_utility_reward", boom)
        with pytest.raises(RuntimeError, match="first call dies"):
            _call(server, "engram_focus_swap", save_as="a", load="b")
    assert _snapshot(server) == before

    r = _call(server, "engram_focus_swap", save_as="a", load="b")
    _assert_swapped(server, r, n1, n2)


def test_swap_from_unsaved_list_over_existing_set_still_works():
    """Active marker cleared (list changed): deliberately unguarded."""
    server, n1, n2, n3 = _setup()
    _focus(server, n3)
    assert _active_name(server) is None
    r = _call(server, "engram_focus_swap", save_as="a", load="b")
    assert r["status"] == "ok", r
    assert set(_members(server, "a")) == {n1, n3}


def test_ad_hoc_pin_of_loads_members_is_not_a_repeat():
    """Same nodes focused as b holds, but b is not the active set: proceed."""
    server, n1, n2, _ = _setup()
    _unfocus(server, n1)
    _focus(server, n2)
    assert _focused(server) == set(_members(server, "b"))
    assert _active_name(server) != "b"
    r = _call(server, "engram_focus_swap", save_as="a", load="b")
    assert r["status"] == "ok", r
    assert _members(server, "a") == [n2]
    assert _active_name(server) == "b"


def test_same_name_stays_a_no_op():
    server, n1, *_ = _setup()
    r = _call(server, "engram_focus_swap", save_as="a", load="a")
    assert r["status"] == "already_active", r
    assert _members(server, "a") == [n1]


def test_empty_load_still_saves():
    server, n1, _, n3 = _setup()
    _focus(server, n3)
    r = _call(server, "engram_focus_swap", save_as="a")
    assert r["status"] == "ok", r
    assert r["loaded"] is None
    assert set(_members(server, "a")) == {n1, n3}
    r = _call(server, "engram_focus_swap", save_as="a")
    assert r["status"] == "ok", r
