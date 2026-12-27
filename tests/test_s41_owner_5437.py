"""S-4.1 cells, part 3 (#5437): the owner itself, on the wire: parameters, transaction, faults and kills.

Written BEFORE the implementation. Only the envelope is asserted here (status, reason, the replay mark, the
verdict); the shape of `result` is the owner's own.
"""
from __future__ import annotations

import importlib
import json
import os
import signal
import sqlite3
import subprocess
import sys

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import (NOOPS, SCENARIOS, SRC, Env, cache_bytes, integrity_ok, ledger_rows, metadata, query,
                          scenario, store_rows, tool_writes, wire)

pytestmark = requires_linux_owner


@pytest.fixture(scope="module")
def env():
    e = Env()
    try:
        yield e
    finally:
        e.close()


def params(env, scen, rid, which="payload") -> dict:
    return {"payload_json": env.text(getattr(scen, which)), "request_id": rid}


def send(env, owner, scen, rid, which="payload") -> dict:
    return wire(owner, scen.tool, params(env, scen, rid, which), rid)


# --- parameter refusals -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["extra_key", "no_request_id", "empty_request_id", "long_request_id",
                                 "payload_not_str"])
@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_pin2_bad_params_are_refused_and_leave_no_row(env, scen, bad):
    """Params are exactly {payload_json, request_id}; anything else is `rejected` before the store is touched,
    and the same id with good params then runs."""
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
            p["payload_json"] = {"task_id": "x"}
        refused = wire(o, scen.tool, p, rid)
        assert refused["status"] == "rejected" and refused["reason"] != "unknown_operation", refused
        assert store_rows(home) == before and ledger_rows(home, scen.tool) == []
        assert send(env, o, scen, rid)["status"] == "ok"


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_0_a_replay_on_the_wire_is_marked_and_verdict_durable(env, scen):
    """The envelope keeps the ledger's convention: the fresh reply is durable, the replay is the same reply with
    `result.duplicate` True."""
    env.arm()
    with env.owner() as o:
        fresh = send(env, o, scen, "cell-wire")
        replay = send(env, o, scen, "cell-wire")
    assert fresh["status"] == "ok" and fresh["verdict"] == "durable", fresh
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay


def test_0d_the_same_id_on_two_ops_both_succeed(env):
    env.arm()
    a, b = scenario("update_task"), scenario("add_edge")
    with env.owner() as o:
        first, second = send(env, o, a, "cell-two"), send(env, o, b, "cell-two")
        home = env.home
    assert first["status"] == "ok" and second["status"] == "ok", (first, second)
    assert len(ledger_rows(home, a.tool)) == 1 and len(ledger_rows(home, b.tool)) == 1


# --- the transaction ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_the_write_lock_is_taken_before_the_first_read_and_commits_once(env, scen):
    """The owner opens `BEGIN IMMEDIATE` before the body's first read, and every write (the ledger row
    included) lands before its one COMMIT. Mutants: a deferred BEGIN at the first write; a body commit that
    really commits."""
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
    early = [s for s in sql[:begin] if " nodes" in s or " edges" in s]
    assert not early, early
    commit = next(n for n in range(begin, len(sql)) if sql[n].upper().startswith("COMMIT"))
    writes = [n for n, s in enumerate(sql)
              if s.split()[0].upper() in ("INSERT", "UPDATE", "DELETE", "REPLACE")
              and any(t in s for t in (" nodes", " edges", " edit_history"))
              or s.startswith("INSERT INTO owner_write_ledger")]
    assert writes and all(begin < n < commit for n in writes), [(n, sql[n][:60]) for n in writes] + [begin, commit]


class FaultConn:
    """The owner connection with a failure at the Nth statement of the op's transaction (BEGIN is 1; the COMMIT
    is counted too). NAMED EXEMPTION: the restamp SAVEPOINT of `use_reward` is not counted, because its own
    design absorbs a failure there as `restamp_error`."""

    def __init__(self, real, at=0, fail_commit=False):
        self._real, self._at, self._fail_commit = real, at, fail_commit
        self._n, self._armed, self._done, self._restamp = 0, False, False, False
        self.fired = None

    def _hit(self, what):
        if what.startswith("BEGIN"):
            self._armed = True
        if what == "SAVEPOINT engram_use_restamp":
            self._restamp = True
        if self._restamp:
            self._restamp = not what.startswith("RELEASE SAVEPOINT")
            return
        if not self._armed or self._done:
            return
        self._n += 1
        if (self._at and self._n == self._at) or (self._fail_commit and what == "COMMIT"):
            self.fired, self._done = what, True
            raise __import__("sqlite3").OperationalError("disk I/O error")

    def execute(self, sql, *args):
        self._hit(sql)
        return self._real.execute(sql, *args)

    def commit(self):
        self._hit("COMMIT")
        self._real.commit()
        self._done = True

    def __getattr__(self, name):
        return getattr(self._real, name)


def with_fault(owner, **kw) -> FaultConn:
    proxy = FaultConn(owner._owner_conn, **kw)
    owner._owner_conn = proxy
    return proxy


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_2_a_fault_at_each_statement_leaves_the_store_as_it_was(env, scen):
    """Cell 2: one transaction with rollback. For every statement of the op's transaction, a failure leaves the
    store, the cache files and the ledger as before and the reply is not `ok`."""
    env.arm()
    with env.owner() as o:
        home = env.home
        before, caches = store_rows(home), cache_bytes(home)
        for n in range(1, 200):
            proxy = with_fault(o, at=n)
            try:
                reply = send(env, o, scen, f"cell-fault-{n}")
            finally:
                o._owner_conn = proxy._real
            if proxy.fired is None:
                assert reply["status"] == "ok", reply  # the op has fewer than n statements: every one was faulted
                assert n > 3, f"only {n - 1} statements seen"
                return
            assert reply["status"] != "ok", (n, proxy.fired, reply)
            assert store_rows(home) == before, (n, proxy.fired)
            assert integrity_ok(home) and cache_bytes(home) == caches, (n, proxy.fired)
            assert ledger_rows(home, scen.tool) == [], (n, proxy.fired)
        raise AssertionError("the fault loop never ran out of statements")


@pytest.mark.parametrize("scen", SCENARIOS, ids=repr)
def test_a_failed_commit_leaves_the_cache_files_byte_identical(env, scen):
    """A commit that fails leaves store and caches as they were. NAMED MUTANT: the rebuild run before the
    commit (the lent connection's commit does nothing yet, so today's order inside the body would do that)."""
    env.arm()
    with env.owner() as o:
        home = env.home
        before, caches = store_rows(home), cache_bytes(home)
        proxy = with_fault(o, fail_commit=True)
        try:
            reply = send(env, o, scen, "cell-commit")
        finally:
            o._owner_conn = proxy._real
        assert reply["status"] != "ok" and proxy.fired == "COMMIT", (reply, proxy.fired)
        assert cache_bytes(home) == caches
        assert store_rows(home) == before and ledger_rows(home, scen.tool) == []


# --- killed owner processes ---------------------------------------------------------------------------------

_CHILD = """
import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import engram_core as core
import engramd_owner as eo
home, point = sys.argv[2], sys.argv[3]
die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
owner = eo.EngramdOwner(home)
owner.start(install_signal_handlers=False)
if point == "after_commit":
    eo.EngramdOwner._ledger_verdict = die
else:
    core._write_json_cache_atomic = die
print("ready", flush=True)
time.sleep(60)
"""


def killed_call(env, point, scen, rid):
    """Run the op in a child owner that kills itself at `point`."""
    child_env = dict(os.environ, ENGRAM_HOME=str(env.home))
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(SRC), str(env.home), point], env=child_env,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": env.ec.socket_path_for_home(env.home)})
        try:
            reply = send(env, target, scen, rid)
        except (ConnectionError, OSError):
            pass
        else:
            raise AssertionError(f"the child owner answered instead of dying at {point}: {reply}")
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)


@pytest.mark.parametrize("name", ["update_task_note", "add_special_moment", "add_edge"])
def test_a_owner_killed_after_commit_then_retried_applies_once(env, name):
    """Cell 0 (a) in a real owner process: killed after COMMIT, before any verdict; the retry with the same id
    reports committed-but-unverified and does not write again."""
    scen = scenario(name)
    home = env.arm()
    before = store_rows(home)
    killed_call(env, "after_commit", scen, "cell-kill")
    applied = store_rows(home)
    assert applied != before, "the write did not commit before the kill"
    with env.owner() as o:
        reply = send(env, o, scen, "cell-kill")
    assert store_rows(home) == applied
    assert len(ledger_rows(home, scen.tool)) == 1
    assert reply.get("commit") == "committed_unverified", reply


@pytest.mark.parametrize("name", ["add_edge", "register_exemplar", "lesson_register_incident", "remove_edge",
                                  "retype_edge_rebuild", "update_lesson"])
def test_owner_killed_between_commit_and_rebuild_then_replayed(env, name):
    """Kill after the commit and before the cache is written, then replay: the write is there once and the
    caches hold it. NAMED MUTANT: a replay that returns the stored reply and skips the rebuild."""
    scen = scenario(name)
    home = env.arm()
    # what the caches must hold afterwards, taken from the direct path on another copy
    env.set_flag(False)
    env.call(scen.tool, env.text(scen.payload))
    want_store = store_rows(home)
    want = {k: json.loads(v) for k, v in cache_bytes(home).items() if v and k != "principle-trigger-state.json"}
    home = env.arm()
    stale = cache_bytes(home)
    assert want != {k: json.loads(v) for k, v in stale.items() if v and k != "principle-trigger-state.json"}, \
        "this write does not change any cache, so the cell could not see a skipped rebuild"
    killed_call(env, "before_rebuild", scen, "cell-kill-rebuild")
    assert store_rows(home) == want_store, "the kill did not come after the commit"
    assert cache_bytes(home) == stale
    with env.owner() as o:
        send(env, o, scen, "cell-kill-rebuild")
    assert store_rows(home) == want_store and len(ledger_rows(home, scen.tool)) == 1
    got = {k: json.loads(v) for k, v in cache_bytes(home).items() if v and k != "principle-trigger-state.json"}
    assert got == want


def test_the_edge_is_there_once(env):
    """CONTROL for the kill cells' instrument: an edge count read the same way they rely on."""
    home = env.arm()
    assert query(home, "SELECT COUNT(*) FROM edges WHERE source_id = ? AND target_id = ?",
                 (env.ids["o1"], env.ids["lesson"])) == [(1,)]
    assert "status_history" not in metadata(home, env.ids["task"])


# --- foreign keys: ON for the body, as on the direct path; OFF again on the owner's connection afterwards ---------


def _fk(conn) -> int:
    return conn.execute("PRAGMA foreign_keys").fetchone()[0]


def _orphan_edge(env):
    """A body that inserts an edge whose source is no node: refused only with foreign keys ON."""
    def body(payload_json, finish):
        conn = env.core._get_db()
        conn.execute("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'about', ?)",
                     ("no-such-node", env.ids["o6"], "2026-01-01T00:00:00+00:00"))
        conn.commit()
        return finish(json.dumps({"status": "created"}))

    return body


def test_control_the_direct_path_runs_a_write_with_foreign_keys_on(env):
    env.arm()
    conn = env.core._get_db()
    try:
        assert _fk(conn) == 1
    finally:
        conn.close()


def test_a_tool_write_runs_with_foreign_keys_on(env, monkeypatch):
    """Mutant: the owner not switching foreign keys on before the transaction."""
    monkeypatch.setattr(tool_writes(), "engram_add_edge", _orphan_edge(env))
    env.arm()
    with env.owner() as o:
        home = env.home
        before = store_rows(home)
        reply = wire(o, "engram_add_edge", {"payload_json": "{}", "request_id": "cell-orphan"}, "cell-orphan")
    assert reply["status"] != "ok", reply
    assert store_rows(home) == before and ledger_rows(home, "engram_add_edge") == []


@pytest.mark.parametrize("exit_path", ["success", "replayed_id", "nothing_written", "guard_refusal",
                                       "guard_refusal_swallowed", "body_rollback", "body_raises"])
def test_foreign_keys_are_off_again_after_every_exit(env, monkeypatch, exit_path):
    """Read from the connection that did the write. Mutant: the owner not switching foreign keys off again."""
    tw = tool_writes()
    scen = scenario("retype_edge_confidence" if exit_path == "body_rollback" else "add_edge")
    ran = []

    def planted(payload_json, finish):
        ran.append(True)
        conn = env.core._get_db()
        if exit_path == "body_raises":
            raise RuntimeError("cell-boom")
        try:
            conn.execute("DROP TABLE nodes")
        except sqlite3.Error:
            if exit_path == "guard_refusal":
                raise
        return finish(json.dumps({"status": "answered"}))

    if exit_path in ("guard_refusal", "guard_refusal_swallowed", "body_raises"):
        monkeypatch.setattr(tw, "engram_add_edge", planted)
    elif exit_path == "body_rollback":
        def boom(*a, **k):
            ran.append(True)
            raise RuntimeError("cell-boom")

        monkeypatch.setattr(importlib.import_module("engram_revision"),
                            "_cascade_recompute_confidence_transitive", boom)
    env.arm()
    text = env.text(next(n[2] for n in NOOPS if n[0] == "add_edge_exists")
                    if exit_path == "nothing_written" else scen.payload)
    p = {"payload_json": text, "request_id": "cell-fk"}
    with env.owner() as o:
        home, conn = env.home, o._owner_conn
        assert _fk(conn) == 0
        before = store_rows(home)
        reply = wire(o, scen.tool, p, "cell-fk")
        assert o._owner_conn is conn and _fk(conn) == 0, reply
        if exit_path == "replayed_id":
            reply = wire(o, scen.tool, p, "cell-fk")
            assert reply["result"]["duplicate"] is True and _fk(conn) == 0, reply

    # each exit was the one named
    if exit_path in ("success", "replayed_id"):
        assert reply["status"] == "ok" and len(ledger_rows(home, scen.tool)) == 1, reply
        return
    assert store_rows(home) == before and ledger_rows(home, scen.tool) == [], reply
    if exit_path == "nothing_written":
        assert reply["status"] == "ok", reply
    else:
        assert reply["status"] != "ok" and ran, reply
