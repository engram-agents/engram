"""Contract cells for the engramd owner's durable write ledger (#5298, unit S-4.0 of #2652).

The cells come from the design note's cell zero (a)-(k), cell 1 (read-back before ack) and cell 2 (one
transaction with rollback), over every op that records into the ledger. Every store here is a fresh
temporary ENGRAM_HOME with its own owner process.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

_SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import engram_backup  # noqa: E402
import engram_core  # noqa: E402
import engram_snapshot_views  # noqa: E402
import engramd_client as ec  # noqa: E402
import engramd_ledger as lg  # noqa: E402
import engramd_owner as eo  # noqa: E402

import test_4651_a2_owner_op as pp  # noqa: E402
import test_engramd_fill_embeddings_3879 as fe  # noqa: E402
import test_engramd_use_reward_3822 as ur  # noqa: E402
from test_4651_a2_owner_op import _pin_modules  # noqa: E402,F401  (autouse: the publish op's module pinning)
from _s41_harness import EXPECTED as TOOL_WRITE_NAMES  # the fourteen tool writes (#5437), by name
from _s42_harness import EXPECTED as FOCUS_WRITE_NAMES  # the six focus writes (#5449), by name

from _copied_store import copied_store  # noqa: E402,F401

pytestmark = [requires_linux_owner, pytest.mark.usefixtures("copied_store")]

TABLE = "owner_write_ledger"
RECORDING = ("use_reward", "fill_embeddings", "publish_prepared_embeddings",
             "cascade_unblock_start", "cascade_unblock_end")
FILE_OPS = ("cascade_unblock_start", "cascade_unblock_end")
STORE_OPS = tuple(op for op in RECORDING if op not in FILE_OPS)


# --- harness ---------------------------------------------------------------------------------------


@pytest.fixture
def home():
    d = Path(tempfile.mkdtemp(prefix="wl-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _start(home):
    owner = eo.EngramdOwner(home)
    owner.start(install_signal_handlers=False)
    return owner


def send(owner_or_home, method, params, rid, timeout=8.0) -> dict:
    """The whole wire reply envelope (the client's `Ok` drops everything but `result`)."""
    path = owner_or_home.socket_path
    msg = {"contract_version": ec.CONTRACT_VERSION, "method": method, "params": params, "request_id": rid}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
        s.sendall((json.dumps(msg) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        s.close()
    if not data.endswith(b"\n"):
        raise ConnectionError("the owner closed without a reply")
    return json.loads(data.decode("utf-8"))


def _publish_store(home: Path) -> None:
    """`pp.make_store` builds a real vec0 store, which needs sqlite extension loading (absent on some Mac Pythons)."""
    probe = sqlite3.connect(":memory:")
    try:
        if not hasattr(probe, "enable_load_extension"):
            pytest.skip("this Python's sqlite3 has no enable_load_extension, so no vec0 store can be built")
    finally:
        probe.close()
    pp.make_store(home)


class Case:
    """One recording op: its store, its call, a different-payload call and its observable effect."""

    def __init__(self, op: str, home: Path) -> None:
        self.op = op
        self.home = home
        if op == "use_reward":
            ur.make_store(home)
        elif op == "fill_embeddings":
            fe.make_store(home)
        elif op == "publish_prepared_embeddings":
            _publish_store(home)
        else:
            ur.make_store(home)

    def prepare(self, owner) -> None:
        if self.op == "cascade_unblock_end":
            reply = send(owner, "cascade_unblock_start",
                         {"session_key": "s", "targets": ["n_mid"], "started_by": "explicit"}, "setup-run")
            assert reply["status"] == "ok", reply

    def params(self, rid: str, variant: bool = False) -> dict:
        if self.op == "use_reward":
            return {"node_ids": ["n_low"] if variant else ["n_mid"], "action": "mention", "request_id": rid}
        if self.op == "fill_embeddings":
            ids = ["e002"] if variant else ["e000", "e001"]
            return {"model": fe.MODEL, "items": [{"node_id": n, "vector": v} for n, v in fe.items_for(ids)]}
        if self.op == "publish_prepared_embeddings":
            return pp.make_params(self.home, ["p1"] if variant else ["p0"])
        if self.op == "cascade_unblock_start":
            return {"session_key": "s", "targets": ["n_low"] if variant else ["n_mid"], "started_by": "explicit"}
        return {"session_key": "t" if variant else "s"}

    def call(self, owner, rid: str, variant: bool = False) -> dict:
        return send(owner, self.op, self.params(rid, variant), rid)

    def effect(self):
        if self.op == "use_reward":
            return ur.three(self.home / "knowledge.db")
        if self.op == "fill_embeddings":
            return fe.embeddings(self.home / "knowledge.db")
        if self.op == "publish_prepared_embeddings":
            return pp.all_state(self.home, ("p0", "p1", "p2"))
        path = self.home / "unblock-runs.json"
        if not path.exists():
            return None
        return {k: v["targets"] for k, v in json.loads(path.read_text())["runs"].items()}


@pytest.fixture(params=RECORDING)
def case(request, home):
    c = Case(request.param, home)
    owner = _start(home)
    try:
        c.prepare(owner)
        c.owner = owner
        yield c
    finally:
        c.owner.stop()


def restart(c: Case) -> None:
    c.owner.stop()
    c.owner = _start(c.home)


def rows(home: Path, method: str | None = None) -> list:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        got = conn.execute(f"SELECT method, request_id, params_digest, reply, verdict, committed_at FROM {TABLE} "
                           "WHERE method <> ''").fetchall()
    finally:
        conn.close()
    out = [dict(zip(("method", "rid", "digest", "reply", "verdict", "committed_at"), r)) for r in got]
    for r in out:
        r["rid"] = r["rid"].decode("utf-8") if isinstance(r["rid"], bytes) else r["rid"]
    return [r for r in out if method is None or r["method"] == method]


def row_of(c: Case, rid: str) -> list:
    return [r for r in rows(c.home, c.op) if r["rid"] == rid]


def db_exec(home: Path, statement: str, args=()) -> None:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        conn.execute(statement, args)
        conn.commit()
    finally:
        conn.close()


def keys_at_any_depth(value) -> set:
    if isinstance(value, dict):
        return set(value) | set().union(*(keys_at_any_depth(v) for v in value.values()), set())
    if isinstance(value, list):
        return set().union(*(keys_at_any_depth(v) for v in value), set())
    return set()


def assert_reused(reply: dict, op: str) -> None:
    """Each op keeps the wire code it had: fill and publish carry the token in the detail, under `invalid_params`."""
    assert reply["status"] == "rejected", reply
    if op in ("fill_embeddings", "publish_prepared_embeddings"):
        assert reply["reason"] == "invalid_params" and reply["detail"].startswith("request_id_reused:"), reply
    else:
        assert reply["reason"] == ("use_reward_request_id_reused" if op == "use_reward" else "request_id_reused"), reply


class FaultConn:
    """The owner connection with a failure injected at the Nth statement of the op's transaction (BEGIN is 1;
    the COMMIT is the last one that can fail)."""

    def __init__(self, real, at: int = 0, fail_commit: bool = False) -> None:
        self._real, self._at, self._fail_commit = real, at, fail_commit
        self._n, self._armed, self._done = 0, False, False
        self.fired = None

    def _hit(self, what: str) -> None:
        if what.startswith("BEGIN"):
            self._armed = True
        if not self._armed or self._done:
            return
        self._n += 1
        if self._n == self._at or (self._fail_commit and what == "COMMIT"):
            self.fired, self._done = what, True
            raise sqlite3.OperationalError("disk I/O error")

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


def without_fault(owner) -> None:
    owner._owner_conn = owner._owner_conn._real


# --- the table ------------------------------------------------------------------------------------


def test_schema_rung_creates_one_table_keyed_method_and_request_id_and_setup_restores_it(home, monkeypatch):
    ur.make_store(home)
    db = home / "knowledge.db"
    conn = sqlite3.connect(str(db))
    try:
        cols = {r[1]: r[5] for r in conn.execute(f"PRAGMA table_info({TABLE})")}
        assert [c for c, pk in sorted(cols.items(), key=lambda kv: kv[1]) if pk] == ["method", "request_id"], cols
        assert set(cols) == {"method", "request_id", "params_digest", "reply", "verdict", "committed_at"}
        indexes = conn.execute(f"PRAGMA index_list({TABLE})").fetchall()
        assert [i[3] for i in indexes] == ["pk"], indexes
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE sql LIKE ? AND name <> ?",
                                (f"%{TABLE}%", TABLE)).fetchall()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == engram_core.LATEST_SCHEMA_VERSION == 12
        conn.execute(f"DROP TABLE {TABLE}")
        conn.commit()
        conn.row_factory = sqlite3.Row
        monkeypatch.setenv("ENGRAM_HOME", str(home))
        engram_core._run_db_one_time_setup(conn)
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (TABLE,)).fetchone()
    finally:
        conn.close()


def test_the_owners_durable_verdict_is_engram_cores():
    assert eo.LEDGER_DURABLE == engram_core.DURABILITY_DURABLE


def test_snapshot_views_name_the_ledger_table_as_excluded():
    assert TABLE in engram_snapshot_views.EXCLUDED_TABLES
    for name in ("OWN_ALLOWLIST", "OWN_DERIVED_READS", "SHARED_FULL_ALLOWLIST", "SHARED_FULL_DERIVED_READS"):
        assert not [p for p in getattr(engram_snapshot_views, name) if p[0] in engram_snapshot_views.EXCLUDED_TABLES]


# --- (a) kill after COMMIT, before the ack, in a real owner process ---------------------------------

_CHILD = """
import os, signal, sys, time
sys.path.insert(0, sys.argv[1])
import engramd_owner as eo
home, point = sys.argv[2], sys.argv[3]
die = lambda: os.kill(os.getpid(), signal.SIGKILL)
if point == "before_ack":
    real = eo.EngramdOwner._handle_use_reward
    def handle(self, *a, **k):
        real(self, *a, **k)
        die()
    eo.EngramdOwner._handle_use_reward = handle
elif point == "after_commit":
    real_rows = eo.EngramdOwner._use_reward_read_rows
    seen = []
    def read_rows(self, conn, ids):
        seen.append(1)
        if len(seen) == 2:
            die()
        return real_rows(self, conn, ids)
    eo.EngramdOwner._use_reward_read_rows = read_rows
else:
    real_store = getattr(eo.UnblockRunStore, point)
    def store_then_die(self, *a, **k):
        real_store(self, *a, **k)
        die()
    setattr(eo.UnblockRunStore, point, store_then_die)
owner = eo.EngramdOwner(home)
owner.start(install_signal_handlers=False)
print("ready", flush=True)
time.sleep(60)
"""


def killed_call(home: Path, point: str, method: str, params: dict, rid: str) -> None:
    env = dict(os.environ, ENGRAM_HOME=str(home))
    proc = subprocess.Popen([sys.executable, "-c", _CHILD, str(_SRC), str(home), point], env=env,
                            stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        target = type("T", (), {"socket_path": ec.socket_path_for_home(home)})
        with pytest.raises((ConnectionError, OSError)):
            send(target, method, params, rid)
        assert proc.wait(timeout=20) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=20)


@pytest.mark.parametrize("point", ["before_ack", "after_commit"])
def test_a_owner_killed_after_commit_then_retried_applies_once(home, point):
    c = Case("use_reward", home)
    before = c.effect()
    killed_call(home, point, c.op, c.params("k1"), "k1")
    applied = c.effect()
    assert applied["n_mid"] != before["n_mid"]
    owner = _start(home)
    try:
        reply = c.call(owner, "k1")
    finally:
        owner.stop()
    assert c.effect() == applied
    assert len(rows(home, "use_reward")) == 1
    if point == "before_ack":
        assert reply["status"] == "ok" and reply["result"]["duplicate"] is True, reply
        assert reply["result"]["updated"] == ["n_mid"] and reply["verdict"] == "durable"
    else:  # killed before any read-back verdict was recorded: never replayed as verified
        assert reply["status"] == "rejected" and reply["reason"] == "readback_mismatch", reply
        assert reply["commit"] == "committed_unverified" and reply["verdict"] == "indeterminate"


# --- replay, restart, (c) no side effect, (i) the strip --------------------------------------------


def test_replay_survives_an_owner_restart_and_answers_the_original_reply(case):
    fresh = case.call(case.owner, "r1")
    assert fresh["status"] == "ok", fresh
    after = case.effect()
    restart(case)
    replay = case.call(case.owner, "r1")
    assert replay["status"] == "ok" and replay["result"].pop("duplicate") is True, replay
    fresh["result"].pop("duplicate", None)
    assert json.dumps(replay) == json.dumps(fresh)
    assert case.effect() == after


def test_c_a_replay_has_no_side_effect(case):
    assert case.call(case.owner, "r1")["status"] == "ok"
    path = case.home / "unblock-runs.json"
    before_file = (path.stat().st_mtime_ns, path.read_bytes()) if path.exists() else None
    before_effect, before_rows = case.effect(), rows(case.home)
    statements: list = []
    case.owner._owner_conn.set_trace_callback(statements.append)
    changes = case.owner._owner_conn.total_changes
    assert case.call(case.owner, "r1")["result"]["duplicate"] is True
    assert case.owner._owner_conn.total_changes == changes
    writes = [s for s in statements
              if s.lstrip().split()[0].upper() in ("INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN", "SAVEPOINT")]
    assert not writes, writes
    assert case.effect() == before_effect and rows(case.home) == before_rows
    assert ((path.stat().st_mtime_ns, path.read_bytes()) if path.exists() else None) == before_file


def test_i_the_agent_payload_of_a_fresh_and_a_replayed_reply_is_equal_and_unmarked(case):
    fresh = case.call(case.owner, "r1")
    replay = case.call(case.owner, "r1")
    assert replay["result"]["duplicate"] is True
    seen = [json.dumps(lg.agent_payload(r)) for r in (fresh, replay)]
    assert seen[0] == seen[1]
    for r in (fresh, replay):
        assert not keys_at_any_depth(lg.agent_payload(r)) & {"duplicate", "replayed", "verdict"}


def test_i_the_strip_reaches_every_depth():
    envelope = {"status": "ok", "verdict": "durable", "replayed": True,
                "result": {"duplicate": True, "n": [{"replayed": True, "verdict": "x", "keep": 1}]}}
    assert lg.agent_payload(envelope) == {"status": "ok", "result": {"n": [{"keep": 1}]}}
    assert envelope["result"]["duplicate"] is True  # the owner envelope itself is left alone


# --- (b) a failed or refused first attempt records nothing -----------------------------------------


def test_b_after_a_failed_first_attempt_the_same_id_with_corrected_params_succeeds(case, monkeypatch):
    before = case.effect()
    if case.op in FILE_OPS:
        def broken(self, state, now):
            raise OSError("disk full")
        with monkeypatch.context() as m:
            m.setattr(eo.UnblockRunStore, "save", broken)
            first = case.call(case.owner, "b1")
    else:
        with_fault(case.owner, fail_commit=True)
        first = case.call(case.owner, "b1")
        without_fault(case.owner)
    assert first["status"] == "rejected", first
    assert case.effect() == before and not row_of(case, "b1")
    second = case.call(case.owner, "b1", variant=case.op != "cascade_unblock_end")
    assert second["status"] == "ok", second
    assert "duplicate" not in second["result"] or second["result"]["duplicate"] is False


def test_b_a_refused_first_attempt_leaves_no_row(case):
    bad = dict(case.params("b2"))
    bad["unexpected"] = 1
    first = send(case.owner, case.op, bad, "b2")
    assert first["status"] == "rejected", first
    assert not row_of(case, "b2")
    assert case.call(case.owner, "b2")["status"] == "ok"


# --- (d) ids are per op; one id with two payloads is refused ----------------------------------------


def test_d_the_same_id_with_other_params_is_refused_with_the_ops_own_code(case):
    assert case.call(case.owner, "d1")["status"] == "ok"
    after = case.effect()
    restart(case)
    reply = case.call(case.owner, "d1", variant=True)
    assert_reused(reply, case.op)
    assert case.effect() == after


def test_d_the_same_id_on_two_different_ops_both_succeed(home):
    ur.make_store(home)
    owner = _start(home)
    try:
        for op in ("use_reward", "cascade_unblock_start", "cascade_unblock_end"):
            c = Case.__new__(Case)
            c.op, c.home = op, home
            reply = c.call(owner, "same-id")
            assert reply["status"] == "ok" and not reply["result"].get("duplicate"), (op, reply)
    finally:
        owner.stop()
    assert sorted(r["method"] for r in rows(home)) == ["cascade_unblock_end", "cascade_unblock_start", "use_reward"]


def test_a_lone_surrogate_id_does_not_share_a_row_with_its_question_mark_twin(home):
    c = Case("use_reward", home)
    owner = _start(home)
    try:
        for rid in ("tw\ud800in", "tw?in"):
            reply = c.call(owner, rid)
            assert reply["status"] == "ok" and not reply["result"].get("duplicate"), (ascii(rid), reply)
    finally:
        owner.stop()
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        ids = conn.execute(f"SELECT request_id FROM {TABLE} WHERE method = 'use_reward'").fetchall()
    finally:
        conn.close()
    assert sorted(r[0] for r in ids) == sorted([b"tw\xed\xa0\x80in", b"tw?in"])


def test_the_row_holds_the_canonical_digest_of_the_params_without_the_id(home):
    c = Case("use_reward", home)
    owner = _start(home)
    try:
        c.call(owner, "dg")
    finally:
        owner.stop()
    canonical = json.dumps({"action": "mention", "node_ids": ["n_mid"]}, sort_keys=True, separators=(",", ":"))
    assert rows(home)[0]["digest"] == hashlib.sha256(canonical.encode()).hexdigest()


# --- (e) retention by age only, (g) the clock ------------------------------------------------------


def seed_rows(home: Path, n: int, committed_at: float, prefix: str = "seed") -> None:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        conn.executemany(
            f"INSERT INTO {TABLE} (method, request_id, params_digest, reply, verdict, committed_at)"
            " VALUES ('use_reward', ?, 'x', '{}', 'durable', ?)",
            [(f"{prefix}-{i}".encode(), committed_at) for i in range(n)])
        conn.commit()
    finally:
        conn.close()


def prune(owner) -> str:
    with owner._owner_lock:
        return owner._ledger_prune_locked()


def test_e_the_oldest_id_still_replays_after_far_more_ids_than_any_cap(home):
    c = Case("use_reward", home)
    owner = _start(home)
    try:
        assert c.call(owner, "oldest")["status"] == "ok"
        after = c.effect()
        seed_rows(home, 5000, time.time() + 1)
        assert c.call(owner, "newest", variant=True)["status"] == "ok"
        prune(owner)
        replay = c.call(owner, "oldest")
        assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
        assert c.effect()["n_mid"] == after["n_mid"]
        assert len(rows(home)) == 5002
    finally:
        owner.stop()


def test_e_prune_removes_only_rows_older_than_the_window(home):
    ur.make_store(home)
    owner = _start(home)
    try:
        day = 24 * 3600
        now = time.time()
        seed_rows(home, 1, now - 8 * day, "old")
        seed_rows(home, 1, now - 6 * day, "young")
        db_exec(home, f"INSERT INTO {TABLE} VALUES ('', ?, '', '{{\"hold_until\": 0}}', '', ?)", (b"prune", now - day))
        prune(owner)
        assert [r["rid"] for r in rows(home)] == ["young-0"]
    finally:
        owner.stop()


def test_g_a_forward_clock_jump_larger_than_the_window_prunes_nothing(home, caplog):
    c = Case("use_reward", home)
    owner = _start(home)
    try:
        day = 24 * 3600
        assert c.call(owner, "g1")["status"] == "ok"
        prune(owner)  # anchors the last-run time
        owner._ledger_now = lambda: time.time() + 30 * day
        assert prune(owner) == "refused"
        assert [r["rid"] for r in rows(home)] == ["g1"]
        owner._ledger_now = lambda: time.time() + 30 * day + 60
        prune(owner)  # the next run, soon after: still nothing lost
        assert [r["rid"] for r in rows(home)] == ["g1"]
        assert c.call(owner, "g1")["result"]["duplicate"] is True
        owner._ledger_now = lambda: time.time() + 36 * day
        prune(owner)
        assert [r["rid"] for r in rows(home)] == ["g1"], "a full window must pass after the jump"
        owner._ledger_now = lambda: time.time() + 38 * day
        prune(owner)
        assert rows(home) == []
    finally:
        owner.stop()


def test_g_a_backward_clock_jump_loses_nothing(home):
    c = Case("use_reward", home)
    owner = _start(home)
    try:
        assert c.call(owner, "g2")["status"] == "ok"
        prune(owner)
        owner._ledger_now = lambda: time.time() - 30 * 24 * 3600
        prune(owner)
        assert [r["rid"] for r in rows(home)] == ["g2"]
    finally:
        owner.stop()


def test_prune_never_runs_inside_an_ops_transaction(home):
    c = Case("use_reward", home)
    owner = _start(home)
    try:
        assert c.call(owner, "p0")["status"] == "ok"
        db_exec(home, f"UPDATE {TABLE} SET committed_at = committed_at - ?", (6 * 24 * 3600,))
        owner._ledger_prune_due = 0.0
        statements: list = []
        owner._owner_conn.set_trace_callback(statements.append)
        assert c.call(owner, "p1", variant=True)["status"] == "ok"
        heads = [" ".join(q.split()[:2]).upper() for q in statements]
        deletes = [i for i, head in enumerate(heads) if head.startswith("DELETE")]
        assert deletes, heads
        for i in deletes:
            opened = max(j for j in range(i) if heads[j].startswith("BEGIN"))
            closed = min(j for j in range(i, len(heads)) if heads[j].startswith("COMMIT"))
            assert not [q for q in statements[opened:closed] if "UPDATE NODES" in q.upper()], heads
    finally:
        owner.stop()


# --- (f) the reply cap ------------------------------------------------------------------------------


def test_f_a_reply_over_the_cap_replays_as_replayed_unreproducible_with_the_digest(home):
    c = Case("use_reward", home)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    ids = [f"big{i:03d}_" + "x" * 40 for i in range(400)]
    conn.executemany("INSERT INTO nodes (id, type, claim, created_at, metadata, is_current, memory_status)"
                     " VALUES (?, 'observation_factual', 'c', '2026-01-01T00:00:00', '{}', 1, 'active')",
                     [(i,) for i in ids])
    conn.commit()
    conn.close()
    params = {"node_ids": ids, "action": "mention", "request_id": "cap"}
    owner = _start(home)
    try:
        fresh = send(owner, c.op, params, "cap")
        assert fresh["status"] == "ok" and len(fresh["result"]["rows"]) == 400
        assert len(json.dumps(fresh["result"])) > lg.LEDGER_REPLY_CAP_BYTES == 16 * 1024
        after = c.effect()
        replay = send(owner, c.op, params, "cap")
        assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
        (row,) = rows(home)
        assert row["reply"] is None and replay["params_digest"] == row["digest"]
        assert replay["verdict"] == "durable" and replay["commit"] == "committed"
        assert c.effect() == after
    finally:
        owner.stop()


@pytest.mark.parametrize("over", (0, 1))
def test_f_a_reply_is_stored_at_exactly_the_cap_and_not_one_over_it(over):
    frame = len('{"k":""}')
    reply = {"k": "x" * (lg.LEDGER_REPLY_CAP_BYTES - frame + over)}
    assert len(json.dumps(reply, separators=(",", ":"))) == lg.LEDGER_REPLY_CAP_BYTES + over
    text = lg.encode_reply("use_reward", reply)
    assert (text is None) if over else (json.loads(text) == reply)


# --- (h) every write op is classified, and only recording ops may write the ledger -----------------


def test_h_every_write_method_is_classified_exactly_once():
    assert lg.RECORDING_OPS | set(lg.OFF_LEDGER_OPS) == eo.WRITE_METHODS
    assert not lg.RECORDING_OPS & set(lg.OFF_LEDGER_OPS)
    assert all(isinstance(reason, str) and reason for reason in lg.OFF_LEDGER_OPS.values())
    # the fourteen tool writes have their ledger cases in the test_s41_*_5437.py files
    assert lg.RECORDING_OPS == set(RECORDING) | TOOL_WRITE_NAMES | FOCUS_WRITE_NAMES | {"engram_ask", "engram_goal_tension", "engram_add_conjecture", "engram_contradict", "engram_add_axiom", "engram_add_definition", "engram_add_goal", "engram_derive", "engram_add_trust_signal", "engram_add_person", "engram_add_cornerstone", "engram_add_task", "engram_report_feeling", "engram_add_observation", "engram_add_lesson", "engram_set_recall_summaries"}, "a new recording op needs a case in this file"


def test_h_every_recording_ops_guard_admits_the_ledger_and_writes_one_row(case):
    reply = case.call(case.owner, "h1")
    assert reply["status"] == "ok", reply
    assert len(row_of(case, "h1")) == 1


def test_h_the_off_ledger_guards_deny_the_ledger_and_the_recording_guard_admits_only_the_exact_shapes():
    """"Shapes" here are actions, tables and columns. The authorizer cannot enforce statement shapes (it admits an
    UPDATE with no WHERE); the trace tests pin the statements."""
    insert = (sqlite3.SQLITE_INSERT, TABLE, None, "main", None)
    for allows in (eo._moment_cursor_allows, eo._finish_embedding_regen_allows):
        assert not allows(*insert)
        assert eo._UseRewardGuard(allows=allows).authorizer(*insert) == sqlite3.SQLITE_DENY
    guard = eo._UseRewardGuard(records=True)
    assert guard.authorizer(*insert) == sqlite3.SQLITE_OK
    for column in ("reply", "verdict"):
        assert guard.authorizer(sqlite3.SQLITE_UPDATE, TABLE, column, "main", None) == sqlite3.SQLITE_OK
    for denied in ((sqlite3.SQLITE_DELETE, TABLE, None, "main", None),
                   (sqlite3.SQLITE_UPDATE, TABLE, "committed_at", "main", None),
                   (sqlite3.SQLITE_UPDATE, TABLE, "params_digest", "main", None),
                   (sqlite3.SQLITE_INSERT, TABLE, None, "temp", None),
                   (sqlite3.SQLITE_INSERT, TABLE, None, "main", "some_trigger")):
        assert guard.authorizer(*denied) == sqlite3.SQLITE_DENY, denied


def test_h_the_off_ledger_ops_write_no_row(home):
    fe.make_store(home)
    owner = _start(home)
    try:
        send(owner, "finish_embedding_regen",
             {"processed": 0, "embedded": 0, "skipped": 0, "failed": 0, "embedder_available": True}, "o1")
        send(owner, "advance_moment_cursor", {"person_id": "nobody", "from_cursor": 0}, "o2")
        send(owner, "ensure_setup", {}, "o3")
    finally:
        owner.stop()
    assert rows(home) == []


# --- (j) remedies ------------------------------------------------------------------------------------

_ON_LEDGER_PREFIXES = ("_use_reward", "_fill", "_publish", "_unblock", "_ledger")
_OFF_LEDGER_PREFIXES = ("_advance", "_finish")


def _unverified_sites() -> list:
    tree = ast.parse((_SRC / "engramd_owner.py").read_text())
    sites = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_df_rejection" and node.args
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value == "readback_mismatch"):
                remedy = node.args[2]
                assert isinstance(remedy, ast.Constant), f"{fn.name}: the remedy must be a literal"
                sites.append((fn.name, node.lineno, remedy.value))
    return sites


def test_j_every_unverified_reply_site_has_the_remedy_its_ledger_class_needs():
    sites = _unverified_sites()
    assert len(sites) >= 10
    for fn, line, remedy in sites:
        if fn.startswith(_ON_LEDGER_PREFIXES):
            assert "SAME request_id" in remedy, (fn, line, remedy)
        elif fn.startswith(_OFF_LEDGER_PREFIXES):
            assert "do not blindly repeat" in remedy or "re-running" in remedy, (fn, line, remedy)
        else:
            raise AssertionError(f"{fn} at line {line}: an unverified reply in an unclassified function")


def test_j_no_agent_facing_failure_text_carries_request_id_wording():
    for verdict in (engram_core.DURABILITY_INDETERMINATE, engram_core.DURABILITY_NOT_DURABLE):
        reply = engram_core.durability_failure_response(verdict, {}, "node_id", "ob_1", "alpha#1")
        assert "request_id" not in json.dumps(reply) and "Do NOT" in reply["error"]


# --- (k) the minimal reply form fits --------------------------------------------------------------


def test_k_every_recording_op_has_a_minimal_form_and_a_typical_call_fits(case):
    assert case.op in lg.MINIMAL_FORMS
    assert case.call(case.owner, "k1")["status"] == "ok"
    (row,) = row_of(case, "k1")
    assert row["reply"] is not None and len(row["reply"].encode()) <= lg.LEDGER_REPLY_CAP_BYTES


# --- cell 1: read-back before ack -------------------------------------------------------------------


def assert_unverified(reply: dict, verdict: str) -> None:
    assert reply["status"] == "rejected", reply
    assert reply["reason"] == "readback_mismatch"
    assert reply["commit"] == "committed_unverified"
    assert reply["verdict"] == verdict, reply
    assert "COMMITTED but UNVERIFIED" in reply["detail"]
    assert "SAME request_id" in reply["remedy"]


def test_1_a_durable_write_says_so_in_the_envelope_and_in_the_row(case):
    started = time.time()
    reply = case.call(case.owner, "v1")
    assert reply["status"] == "ok" and reply["verdict"] == "durable", reply
    assert "verdict" not in reply["result"]
    (row,) = row_of(case, "v1")
    assert row["verdict"] == "durable" and started - 1 <= row["committed_at"] <= time.time() + 1


def test_1_a_fresh_connection_that_cannot_be_read_is_indeterminate_and_replays_so(case, monkeypatch):
    def broken():
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(case.owner, "_ledger_fresh_connection", broken)
    reply = case.call(case.owner, "v2")
    assert_unverified(reply, "indeterminate")
    after = case.effect()
    monkeypatch.undo()
    restart(case)
    replay = case.call(case.owner, "v2")
    assert_unverified(replay, "indeterminate")
    assert case.effect() == after and row_of(case, "v2")[0]["verdict"] == "indeterminate"


def test_1_two_views_that_disagree_are_indeterminate(case, monkeypatch):
    stale = case.home / "stale.db"
    src, dst = sqlite3.connect(str(case.home / "knowledge.db")), sqlite3.connect(str(stale))
    src.backup(dst)
    src.close()
    dst.close()
    monkeypatch.setattr(case.owner, "_ledger_fresh_connection", lambda: sqlite3.connect(str(stale)))
    assert_unverified(case.call(case.owner, "v3"), "indeterminate")


def test_1_a_write_neither_view_confirms_is_not_durable(case, monkeypatch):
    if case.op in FILE_OPS:
        monkeypatch.setattr(eo.UnblockRunStore, "save", lambda self, state, now: None)
    elif case.op == "use_reward":
        real, calls = case.owner._use_reward_read_rows, []

        def wrong(conn, ids):
            calls.append(1)
            got = real(conn, ids)
            return got if len(calls) == 1 else {k: {**v, "recall_turn": -1} for k, v in got.items()}
        monkeypatch.setattr(case.owner, "_use_reward_read_rows", wrong)
    elif case.op == "fill_embeddings":
        monkeypatch.setattr(case.owner, "_fill_embeddings_readback", lambda conn, ids: {i: "[9]" for i in ids})
    else:
        monkeypatch.setattr(case.owner, "_publish_prepared_readback",
                            lambda conn, ids, has_vec: {i: ("[9]", None) for i in ids})
    assert_unverified(case.call(case.owner, "v4"), "not_durable")
    monkeypatch.undo()
    assert_unverified(case.call(case.owner, "v4"), "not_durable")


def test_1_a_verdict_that_never_reached_the_row_replays_as_unverified(case, monkeypatch):
    monkeypatch.setattr(case.owner, "_ledger_settle", lambda *a, **k: None)
    assert case.call(case.owner, "v5")["status"] == "ok"
    after = case.effect()
    restart(case)
    assert_unverified(case.call(case.owner, "v5"), "indeterminate")
    assert case.effect() == after


NO_VERDICT = ("no read-back verdict was recorded for this write (the owner stopped, or could not store it, before "
              "recording one)")


def test_1_a_pending_replay_says_no_verdict_was_recorded_and_logs_it(case, monkeypatch, caplog):
    """A row still `pending` never had a verdict. The reply and a server log line say that, and neither reads as a
    read-back that ran and disagreed, or claims why none was recorded."""
    monkeypatch.setattr(case.owner, "_ledger_settle", lambda *a, **k: None)
    assert case.call(case.owner, "v6")["status"] == "ok"
    restart(case)
    caplog.clear()
    with caplog.at_level("WARNING", logger="engramd_owner"):
        replay = case.call(case.owner, "v6")
    assert_unverified(replay, "indeterminate")
    assert NO_VERDICT in replay["detail"], replay
    for wrong in ("differs", "does not confirm", "could not both", "before its read-back"):
        assert wrong not in replay["detail"], replay
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and NO_VERDICT in r.getMessage()]
    assert len(said) == 1 and case.op in said[0] and "v6" not in said[0], [r.getMessage() for r in caplog.records]


# --- the reply's commit field, the busy retries and the failed run-file write ------------------------


@pytest.mark.parametrize("stored,commit,verdict", [
    ("pending", "committed_unverified", "indeterminate"),
    ("not_durable", "committed_unverified", "not_durable"),
    ("indeterminate", "committed_unverified", "indeterminate"),
    ("durable", "committed", "durable"),
])
def test_f_replayed_unreproducible_says_whether_the_commit_was_verified(case, stored, commit, verdict):
    assert case.call(case.owner, "n1")["status"] == "ok"
    db_exec(case.home, f"UPDATE {TABLE} SET reply = NULL, verdict = ? WHERE method = ? AND request_id = ?",
            (stored, case.op, b"n1"))
    replay = case.call(case.owner, "n1")
    assert replay["status"] == "rejected" and replay["reason"] == "replayed_unreproducible", replay
    assert (replay["commit"], replay["verdict"]) == (commit, verdict), replay


class BusyOnce:
    """The owner connection, answering `database is locked` to the FIRST statement that `matches`."""

    def __init__(self, real, matches) -> None:
        self._real, self._matches = real, matches
        self.seen = 0

    def execute(self, sql, *args):
        if self._matches(sql, *args):
            self.seen += 1
            if self.seen == 1:
                raise sqlite3.OperationalError("database is locked")
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_a_busy_ledger_lookup_is_retried_and_gives_the_good_answer(case):
    assert case.call(case.owner, "q1")["status"] == "ok"
    after = case.effect()
    proxy = BusyOnce(case.owner._owner_conn, lambda sql, *a: sql == lg.LOOKUP_SQL)
    case.owner._owner_conn = proxy
    try:
        replay = case.call(case.owner, "q1")
    finally:
        without_fault(case.owner)
    assert proxy.seen == 2, proxy.seen
    assert replay["status"] == "ok" and replay["result"]["duplicate"] is True, replay
    assert case.effect() == after


def test_1_a_busy_verdict_update_is_retried_and_stored(case):
    # the unblock ops also run SETTLE_SQL inside their own transaction, with the verdict still pending
    proxy = BusyOnce(case.owner._owner_conn, lambda sql, *a: sql == lg.SETTLE_SQL and a[0][1] != lg.PENDING)
    case.owner._owner_conn = proxy
    try:
        assert case.call(case.owner, "q2")["status"] == "ok"
    finally:
        without_fault(case.owner)
    assert proxy.seen == 2, proxy.seen
    (row,) = row_of(case, "q2")
    assert row["verdict"] == "durable", row


@pytest.mark.parametrize("case", FILE_OPS, indirect=True)
def test_b_a_failed_run_file_write_rolls_the_ledger_transaction_back_itself(case, monkeypatch):
    """The op rolls back before it returns. The scaffold's `finally` would also roll a leftover back, so only the
    connection's state at the op's return shows whether the op did."""
    def broken(self, state, now):
        raise OSError("disk full")

    real, open_at_return = case.owner._unblock_execute, []

    def watched(conn, *args):
        reply = real(conn, *args)
        open_at_return.append(conn.in_transaction)
        return reply

    before = case.effect()
    monkeypatch.setattr(case.owner, "_unblock_execute", watched)
    with monkeypatch.context() as m:
        m.setattr(eo.UnblockRunStore, "save", broken)
        first = case.call(case.owner, "w1")
    assert first["status"] == "rejected" and first["reason"] == f"{case.op}_write_failed", first
    assert open_at_return == [False]
    assert case.effect() == before and not row_of(case, "w1")
    second = case.call(case.owner, "w2")
    assert second["status"] == "ok", second


# --- a real lock holder: the ledger reads stay inside the client deadline -----------------------------


def rollback_journal_store(home: Path) -> None:
    """In WAL (what setup sets) a writer never blocks a reader; in rollback-journal mode an EXCLUSIVE holder does."""
    ur.make_store(home)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    finally:
        conn.close()


def exclusive_holder(home: Path) -> sqlite3.Connection:
    holder = sqlite3.connect(str(home / "knowledge.db"), isolation_level=None, timeout=0, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    return holder


BUMP = {"node_ids": ["n_mid"], "action": "mention"}
LOOKUP_BUSY_REMEDY = "retry with the SAME request_id"


def timed_send(owner, rid: str) -> tuple:
    began = time.monotonic()
    reply = send(owner, "use_reward", dict(BUMP, request_id=rid), rid)
    return time.monotonic() - began, reply


def test_a_lookup_behind_an_exclusive_holder_answers_busy_inside_the_client_deadline(home):
    rollback_journal_store(home)
    owner = _start(home)
    try:
        assert timed_send(owner, "h1")[1]["status"] == "ok"
        holder = exclusive_holder(home)
        try:
            elapsed, reply = timed_send(owner, "h1")
        finally:
            holder.close()
        assert elapsed < ec.OWNER_WRITE_CLIENT_TIMEOUT, elapsed
        assert reply["status"] == "rejected" and reply["reason"] == "busy", reply
        assert "this request wrote nothing" in reply["detail"], reply
        assert LOOKUP_BUSY_REMEDY in reply["remedy"] and "either replays" in reply["remedy"], reply
        assert "nothing was written, so" not in reply["remedy"], reply
        assert timed_send(owner, "h1")[1]["result"]["duplicate"] is True
    finally:
        owner.stop()


def test_the_read_back_connection_waits_a_bounded_time_not_the_sqlite_default_five_seconds(home, monkeypatch):
    # The budget is pinned on the constants. The clock only has to tell a bounded read-back from one on sqlite's
    # default busy wait (5 s); its slack is for a loaded host, where the bounded one has measured over 2 s.
    assert (eo.LEDGER_READBACK_BUSY_SECONDS + lg.LEDGER_SETTLE_WAIT_SECONDS
            < ec.OWNER_WRITE_CLIENT_TIMEOUT - ec.OWNER_WRITE_REPLY_RESERVE)
    rollback_journal_store(home)
    owner = _start(home)
    holders = []
    try:
        real = owner._ledger_fresh_connection

        def held():
            holders.append(exclusive_holder(home))
            return real()

        monkeypatch.setattr(owner, "_ledger_fresh_connection", held)
        elapsed, reply = timed_send(owner, "h2")
        for holder in holders:
            holder.close()
        assert holders and elapsed < ec.OWNER_WRITE_CLIENT_TIMEOUT + 1.5, elapsed
        assert_unverified(reply, "indeterminate")
    finally:
        for holder in holders:
            holder.close()
        owner.stop()


# --- cell 2: one transaction ------------------------------------------------------------------------


def store_shape(home: Path) -> dict:
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        names = ("nodes", "edges", TABLE, "nodes_fts_data", "nodes_fts_docsize")
        return {n: conn.execute(f"SELECT * FROM {n} ORDER BY 1").fetchall() for n in names}
    finally:
        conn.close()


@pytest.mark.parametrize("op", RECORDING)
def test_2_a_fault_at_each_statement_leaves_the_store_as_it_was(op, tmp_path_factory):
    failed = 0
    for at in range(1, 80):
        d = Path(tempfile.mkdtemp(prefix="wl2-"))
        try:
            c = Case(op, d)
            owner = _start(d)
            try:
                c.prepare(owner)
                before, shape = c.effect(), store_shape(d)
                proxy = with_fault(owner, at=at)
                reply = c.call(owner, "f1")
                without_fault(owner)
                if proxy.fired is None:
                    assert reply["status"] == "ok", reply
                    break
                if reply["status"] == "ok":  # a best-effort inner step (restamp, vec mirror) absorbed it
                    assert row_of(c, "f1"), (at, proxy.fired, reply)
                    continue
                failed += 1
                after = store_shape(d)
                assert not row_of(c, "f1"), (at, proxy.fired, reply)
                if op in FILE_OPS and c.effect() != before:
                    # the run file is outside the store's transaction: the reply must say unverified, not "nothing"
                    assert_unverified(reply, "indeterminate")
                else:
                    assert c.effect() == before, (at, proxy.fired, reply)
                assert after == shape, (at, proxy.fired, reply)
            finally:
                owner.stop()
        finally:
            shutil.rmtree(d, ignore_errors=True)
    else:
        pytest.fail("the fault walk never reached the end of the op")
    assert failed >= 3, failed


# --- L8: the one recording op whose effect is outside the store's transaction ----------------------


@pytest.mark.parametrize("op,method", [("cascade_unblock_start", "start"), ("cascade_unblock_end", "end")])
def test_l8_a_crash_between_the_file_write_and_the_ledger_commit_reruns_on_retry(home, op, method):
    c = Case(op, home)
    if op == "cascade_unblock_end":
        owner = _start(home)
        c.prepare(owner)
        owner.stop()
    killed_call(home, method, op, c.params("x1"), "x1")
    assert c.effect() == ({"s": ["n_mid"]} if op == "cascade_unblock_start" else {})
    assert not row_of(c, "x1")
    owner = _start(home)
    try:
        reply = c.call(owner, "x1")
    finally:
        owner.stop()
    assert reply["status"] == "ok" and not reply["result"].get("duplicate"), reply
    if op == "cascade_unblock_start":
        assert reply["result"]["replaced"] == {"targets": ["n_mid"]}
    else:
        assert reply["result"]["ended"] is None
    assert len(row_of(c, "x1")) == 1


def test_l8_the_ledger_doc_names_unblock_as_the_effect_outside_the_transaction():
    doc = lg.__doc__
    for words in ("cascade_unblock", "outside the store", "re-runs", "replaced", "ended"):
        assert words in doc, words


# --- L10: the table is missing under a running owner ------------------------------------------------


def assert_ledger_unavailable(reply: dict) -> None:
    assert reply["status"] == "rejected" and reply["reason"] == "ledger_unavailable", reply
    assert "nothing was written" in reply["detail"]
    assert "swapped or restored" in reply["remedy"] and "restart the owner" in reply["remedy"]
    assert "commit" not in reply


def test_l10_a_dropped_table_is_a_determinate_refusal_and_nothing_is_written(case):
    before = case.effect()
    db_exec(case.home, f"DROP TABLE {TABLE}")
    assert_ledger_unavailable(case.call(case.owner, "u1"))
    assert case.effect() == before
    conn = sqlite3.connect(str(case.home / "knowledge.db"))
    try:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (TABLE,)).fetchone()
    finally:
        conn.close()


def test_l10_the_insert_alone_refuses_the_same_way_and_rolls_the_op_back(case, monkeypatch):
    before = case.effect()
    db_exec(case.home, f"DROP TABLE {TABLE}")
    monkeypatch.setattr(case.owner, "_ledger_lookup", lambda *a, **k: None)
    assert_ledger_unavailable(case.call(case.owner, "u2"))
    assert case.effect() == before
    assert not case.owner._owner_conn.in_transaction


# --- L12 ---------------------------------------------------------------------------------------------


def test_l12_the_in_memory_stores_are_gone(home):
    ur.make_store(home)
    owner = eo.EngramdOwner(home)
    for name in ("_use_reward_seen", "_fill_embeddings_seen", "_publish_prepared_seen", "_unblock_seen"):
        assert not hasattr(owner, name), name
    assert not hasattr(eo, "USE_REWARD_DEDUPE_CAP")


# --- the text dump carries the table, never its rows ---------------------------------------------------

_DECOY_ROWS_TABLE = TABLE + "_neighbour"
_DECOY_TEXT = f'INSERT INTO "{TABLE}" VALUES(\'a row of another table\');'
_LEDGER_RID = "rid-that-must-not-reach-the-dump"


def _store_with_a_ledger_row(home: Path) -> Path:
    ur.make_store(home)
    db = home / "knowledge.db"
    db_exec(home, lg.INSERT_SQL, ("use_reward", _LEDGER_RID, "d" * 64, '{"status":"ok"}', "durable", time.time()))
    db_exec(home, f"CREATE TABLE {_DECOY_ROWS_TABLE} (v TEXT)")
    db_exec(home, f"INSERT INTO {_DECOY_ROWS_TABLE} VALUES ('neighbour-row')")
    db_exec(home, "UPDATE nodes SET claim = ? WHERE id = 'n_mid'", (_DECOY_TEXT,))
    return db


def _table_rows(db: Path) -> dict:
    conn = sqlite3.connect(str(db))
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'nodes_fts%'"
            " AND name NOT LIKE 'vec_nodes%' AND name NOT LIKE 'sqlite_%'")]
        return {n: conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in names}
    finally:
        conn.close()


@pytest.fixture(params=["native", "stdlib-helper"])
def iterator_kind(request, monkeypatch):
    if request.param == "stdlib-helper":
        helper = engram_backup._load_stdlib_iterdump()
        monkeypatch.setattr(engram_backup, "_select_dump_iterator",
                            lambda conn: ((lambda: helper(conn)), "stdlib-helper"))
    elif not hasattr(sqlite3.Connection, "iterdump"):
        pytest.skip("this sqlite3 has no Connection.iterdump")
    return request.param


def test_the_text_dump_has_the_ledger_table_and_none_of_its_rows(home, tmp_path, iterator_kind):
    db = _store_with_a_ledger_row(home)
    before = _table_rows(db)
    assert before[TABLE] == 1
    out = tmp_path / "knowledge.sql"
    assert engram_backup.dump_stripped(str(db), str(out))["iterator_kind"] == iterator_kind
    text = out.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert any(ln.lstrip().startswith("CREATE TABLE") and f"{TABLE} (" in ln for ln in lines), "no CREATE TABLE"
    assert not [ln for ln in lines if ln.startswith((f'INSERT INTO "{TABLE}" ', f"INSERT INTO {TABLE} "))]
    assert _LEDGER_RID not in text
    assert _table_rows(db) == before, "the source store must be untouched"
    restored = tmp_path / "restored.db"
    conn = sqlite3.connect(str(restored))
    try:
        conn.executescript(text)
        assert conn.execute("SELECT claim FROM nodes WHERE id = 'n_mid'").fetchone()[0] == _DECOY_TEXT
        assert conn.execute(f"SELECT v FROM {_DECOY_ROWS_TABLE}").fetchall() == [("neighbour-row",)]
    finally:
        conn.close()
    assert _table_rows(restored) == {**before, TABLE: 0}


def test_verify_roundtrip_passes_on_a_store_with_ledger_rows(home):
    db = _store_with_a_ledger_row(home)
    engram_backup.verify_roundtrip(str(db))
    assert _table_rows(db)[TABLE] == 1


def test_the_dump_names_the_ledgers_own_table(home):
    assert engram_backup.ROWS_NOT_DUMPED_TABLES == (lg.LEDGER_TABLE,)


def test_a_store_without_the_ledger_table_still_dumps(home, tmp_path):
    ur.make_store(home)
    db_exec(home, f"DROP TABLE {TABLE}")
    out = tmp_path / "knowledge.sql"
    engram_backup.dump_stripped(str(home / "knowledge.db"), str(out))
    assert TABLE not in out.read_text(encoding="utf-8")
