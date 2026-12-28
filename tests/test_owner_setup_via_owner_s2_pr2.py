"""Contract cells for #2652 S-2 PR2 (#5092, #5097): the SERVER side of one-time setup moving into the
owner, behind `engramd.setup_via_owner` (default OFF). Written BEFORE the implementation.

Contract: S-2 design note v1 on #2652 D7 to D9, with the rulings of 12-11: `ensure_setup` is a WRITE-class
op (Ariadne, 55632: the note's word "read-class" was wrong); the restore-state work (count > 0 and the
embedder available -> flag `regeneration-pending` then the UNCHANGED regeneration thread; count > 0 and no
embedder -> `embedder-unavailable`; count 0 -> clear) stays on the server's own connection, after both
locks are released; row 10 (#5095) stays direct. Cells 5, 6, 7, 8, 11 (replaced, a to d), 12; plus 21 (the op
is write class and registered), 22 (the typed answer), 23 (the capped error, owner and server side).

Seams the cells bind to (the build must offer exactly these):
  - the owner op `ensure_setup`, method table + `WRITE_METHODS` + kind "write"; handler `_handle_ensure_setup`;
  - the server asks it through `tools._owner_read.write(spec, "ensure_setup", {})` (module attribute, looked
    up at call time), so a cell can make that call fail in each way the helper's tags name;
  - the answer: `state` ("current" | "migrated" | "failed"), `user_version`, `owner_latest_schema_version`,
    `null_embeddings` (int; absent when the count itself failed), `error` (capped, no path) when failed;
  - `engram_core._get_db(setup_wait=...)` decides once per process.

Every cell here is RED on PR1's tip (no op, no branch) except 7, which pins what must NOT change.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402
import engramd_owner as eo  # noqa: E402
from tools import _owner_read  # noqa: E402

# These cells test the gate for real: opt out of the conftest default that stamps a behind store.
pytestmark = pytest.mark.owner_schema_gate_real

FLAG_KEY = "setup_via_owner"


def _write_config(home: Path, *, flag):
    cfg = {} if flag is None else {"engramd": {FLAG_KEY: flag}}
    (home / "config.json").write_text(json.dumps(cfg))


@pytest.fixture
def home(monkeypatch):
    d = tempfile.mkdtemp(prefix="s2b-")   # short path: the owner's AF_UNIX socket lives under it
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.delenv("ENGRAM_SKIP_PRE_MIGRATION_BACKUP", raising=False)
    try:
        yield Path(d)
    finally:
        os.chmod(d, 0o700)
        shutil.rmtree(d, ignore_errors=True)


def _real_store_at(home: Path, version: int, *, null_embeddings: bool = False) -> Path:
    """A REAL engram store (every table the ladder makes) with one node, `user_version` set to `version`.
    Leaves `sys.modules["engram_core"]` as a fresh module configured to `home` (the server side of a cell)."""
    core = fresh_module(engram_core)
    core._configure_paths(str(home))
    core._ensure_data_dir()
    core._get_db().close()
    db = home / "knowledge.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                     "VALUES ('ob_9001', 'observation', 'a node worth protecting', "
                     "'2026-12-01T00:00:00Z', 1, 'active')")
        # the node must have an embedding for the count to be 0: the plain INSERT above leaves it NULL
        conn.execute("UPDATE nodes SET embedding = NULL" if null_embeddings else "UPDATE nodes SET embedding = '[0.1]'")
        conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.commit()
    finally:
        conn.close()
    return db


def _core():
    return sys.modules["engram_core"]


def _user_version(db: Path) -> int:
    conn = sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _spec(home: Path) -> "_owner_read.OwnerReadSpec":
    return _owner_read.OwnerReadSpec(flag_key=FLAG_KEY, error_cls=RuntimeError, home=home, never_empty="")


_SETUP_VERBS = re.compile(r"(CREATE|ALTER|DROP|ANALYZE|REINDEX|VACUUM|INSERT|UPDATE|DELETE|REPLACE)\b", re.I)


def _is_setup_statement(sql: str) -> bool:
    """A statement a one-time setup issues: DDL, a write, ANALYZE, a `user_version` write. The restore-state
    writes (the table `embedding_restore_state`) are EXCLUDED BY NAME: they stay on the server (ruling 12-11)."""
    text = sql.lstrip()
    if "embedding_restore_state" in text.lower():
        return False
    if re.match(r"PRAGMA\s+user_version\s*=", text, re.I):
        return True
    return bool(_SETUP_VERBS.match(text))


def _normalize(sql: str) -> str:
    sql = re.sub(r"'[^']*'", "'?'", sql)
    return re.sub(r"\b\d+(\.\d+)?\b", "N", sql)


class _Trace:
    """Every statement the CALLING thread's own new connections issue (the owner's threads are not traced)."""

    def __init__(self, monkeypatch):
        self.statements: list[str] = []
        real_connect = sqlite3.connect
        main = threading.get_ident()
        statements = self.statements

        def connect(*a, **k):
            conn = real_connect(*a, **k)
            if threading.get_ident() == main:
                conn.set_trace_callback(statements.append)
            return conn
        monkeypatch.setattr(sqlite3, "connect", connect)

    @property
    def setup_statements(self):
        return [s for s in self.statements if _is_setup_statement(s)]


def _start_owner(home: Path):
    owner = eo.EngramdOwner(home, request_deadline=2.0)
    owner.start(install_signal_handlers=False)
    return owner


def _count_ensure_setup_calls(owner) -> list:
    calls: list = []
    real = owner._handle_ensure_setup

    def counting(params, deadline, *rest):
        calls.append(1)
        return real(params, deadline, *rest)
    owner._handle_ensure_setup = counting
    return calls


def _server_ready(home: Path, monkeypatch):
    """A server process's view: its engram_core configured to `home`, nothing set up in this process yet."""
    core = _core()
    core._db_setup_done_paths.clear()
    return core


# --- cell 21: the op is write class and registered -----------------------------------------------------

@requires_linux_owner
def test_21_ensure_setup_is_a_registered_write_class_op(home):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        assert "ensure_setup" in eo.WRITE_METHODS
        assert "ensure_setup" in owner._methods
        assert owner._method_kinds["ensure_setup"] == "write"
    finally:
        owner.stop()


# --- cell 22: the typed answer -----------------------------------------------------------------------

@requires_linux_owner
def test_22_the_answer_is_typed_current_or_migrated_and_carries_version_and_count(home):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest, null_embeddings=True)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        current = _owner_read.write(_spec(home), "ensure_setup", {})
        assert current["state"] == "current", current
        assert current["user_version"] == latest and current["owner_latest_schema_version"] == latest
        assert current["null_embeddings"] == 1                                # cell 11a: the answer carries the count
        assert not current.get("error")
        conn = sqlite3.connect(str(db))
        try:                                                                   # behind again, from outside
            conn.execute(f"PRAGMA user_version = {latest - 1}")
            conn.commit()
        finally:
            conn.close()
        migrated = _owner_read.write(_spec(home), "ensure_setup", {})
        assert migrated["state"] == "migrated" and migrated["user_version"] == latest, migrated
    finally:
        owner.stop()


# --- cell 23: the error is capped on both sides, never a path -------------------------------------------

@requires_linux_owner
def test_23_a_failing_rung_answers_failed_with_a_capped_error_and_the_server_raises_a_capped_message(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(f"PRAGMA user_version = {engram_core.RETRACT_BACKFILL_RUNG - 1}")
            conn.commit()
        finally:
            conn.close()
        core = _core()
        loud = f"injected fault at {home}/knowledge.db " + "x" * 3000

        def boom(*a, **k):
            raise sqlite3.DatabaseError(loud)
        monkeypatch.setattr(core, "_backfill_pre_machine_retract_markers", boom)
        answer = _owner_read.write(_spec(home), "ensure_setup", {})
        assert answer["state"] == "failed", answer
        assert answer["user_version"] == engram_core.RETRACT_BACKFILL_RUNG - 1
        err = answer["error"]
        assert isinstance(err, str) and len(err) <= 500 and str(home) not in err, err
        # the server side: `_get_db` raises, and its message is capped and carries no path either
        core._db_setup_done_paths.clear()
        with pytest.raises(RuntimeError) as ei:
            core._get_db()
        msg = str(ei.value)
        assert len(msg) <= 800 and str(home) not in msg, msg
    finally:
        owner.stop()


# --- cell 5: a server with a live owner runs no setup, asks exactly once ---------------------------------

@requires_linux_owner
def test_5_a_server_with_a_live_owner_issues_no_setup_statement_and_asks_once(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    owner = _start_owner(home)          # migrates, then binds
    calls = _count_ensure_setup_calls(owner)
    core = _server_ready(home, monkeypatch)
    trace = _Trace(monkeypatch)
    conn = core._get_db()
    conn.close()
    conn = core._get_db()               # a second call in the same process: decided ONCE
    conn.close()
    try:
        assert trace.setup_statements == [], trace.setup_statements
        assert len(calls) == 1, calls
    finally:
        owner.stop()


# --- cell 6: a hook with a live owner neither sets up nor asks ---------------------------------------------

@requires_linux_owner
def test_6_a_hook_class_caller_with_a_live_owner_neither_sets_up_nor_asks(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    calls = _count_ensure_setup_calls(owner)
    core = _server_ready(home, monkeypatch)
    trace = _Trace(monkeypatch)
    try:
        core._get_db(setup_wait=core.SETUP_WAIT_HOOK).close()
        assert trace.setup_statements == [], trace.setup_statements
        assert calls == []
    finally:
        owner.stop()


# --- cell 7: owner down: today's setup, statement for statement (pins; green on PR1's tip) ------------------

def test_7_owner_down_flag_on_the_setup_is_todays_statement_for_statement(tmp_path, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    traces = {}
    for name, flag in (("off", None), ("on_no_owner", True)):
        d = Path(tempfile.mkdtemp(prefix="s2b-"))
        try:
            monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
            _real_store_at(d, latest - 2)
            _write_config(d, flag=flag)
            core = _core()
            core._db_setup_done_paths.clear()
            trace = _Trace(monkeypatch)
            core._get_db().close()
            traces[name] = [_normalize(s) for s in trace.statements]
            monkeypatch.undo()
            monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        finally:
            os.chmod(d, 0o700)
            shutil.rmtree(d, ignore_errors=True)
    assert traces["off"], "the flag-off run issued no statement: the trace is broken"
    assert traces["on_no_owner"] == traces["off"]


# --- cell 8: an owner that is up but failing: no setup here; proceed only on a current store -------------

_FAILURES = [
    ("rejected", "refused", "nothing committed"),
    ("timeout", "timeout", "indeterminate"),
    ("busy", "busy", "indeterminate"),
    ("malformed", None, "indeterminate"),
]


def _failing_write(reason, commit):
    def write(spec, method, params, request_id=None):
        exc = RuntimeError(f"the engramd owner {method} failed ({reason}): injected")
        exc.owner_reason, exc.owner_commit = reason, commit
        raise exc
    return write


@requires_linux_owner
@pytest.mark.parametrize("name,reason,commit", _FAILURES)
def test_8_owner_up_but_failing_runs_no_setup_and_proceeds_only_on_a_current_store(home, monkeypatch, name, reason, commit):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)                      # current: the owner's start has nothing to migrate
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        core = _server_ready(home, monkeypatch)
        monkeypatch.setattr(_owner_read, "write", _failing_write(reason, commit))
        trace = _Trace(monkeypatch)
        core._get_db().close()                         # current store: proceeds
        assert trace.setup_statements == [], trace.setup_statements
        # a behind store: the server must NOT migrate beside a live owner; it raises naming the owner's answer
        conn = sqlite3.connect(str(home / "knowledge.db"))
        try:
            conn.execute(f"PRAGMA user_version = {latest - 1}")
            conn.commit()
        finally:
            conn.close()
        core._db_setup_done_paths.clear()
        trace2 = _Trace(monkeypatch)
        with pytest.raises(RuntimeError) as ei:
            core._get_db()
        assert "ensure_setup" in str(ei.value) or "owner" in str(ei.value), str(ei.value)
        assert trace2.setup_statements == [], trace2.setup_statements
        assert _user_version(home / "knowledge.db") == latest - 1
    finally:
        owner.stop()


# --- cell 8b: the failing-owner version read is `mode=ro` and NOT `immutable` (security read, Zephyr 55457 (a)) ----

@requires_linux_owner
def test_8b_the_failing_owner_version_read_is_mode_ro_and_never_immutable(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        core = _server_ready(home, monkeypatch)
        monkeypatch.setattr(_owner_read, "write", _failing_write("timeout", "indeterminate"))
        uris = []
        real_connect = sqlite3.connect
        main = threading.get_ident()

        def connect(target, *a, **k):
            if threading.get_ident() == main and k.get("uri") and "mode=ro" in str(target):
                uris.append(str(target))
            return real_connect(target, *a, **k)
        monkeypatch.setattr(sqlite3, "connect", connect)
        core._get_db().close()
        assert uris, "the failing-owner path read no version through a mode=ro connection"
        assert all("mode=ro" in u and "immutable" not in u for u in uris), uris
    finally:
        owner.stop()


# --- cell 8c: the owner dies between the ping and the ask: that is DOWN, today's setup ------------------------

@requires_linux_owner
def test_8c_an_owner_that_dies_between_the_ping_and_the_ask_is_down_not_failing(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    owner = _start_owner(home)                                  # migrates at start; the store is current now
    try:
        core = _server_ready(home, monkeypatch)
        conn = sqlite3.connect(str(home / "knowledge.db"))
        try:
            conn.execute(f"PRAGMA user_version = {latest - 1}")  # behind again, so a direct setup is observable
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setattr(_owner_read, "write", _failing_write("down", None))
        core._get_db().close()
        assert _user_version(home / "knowledge.db") == latest   # the server's own (direct) setup ran
    finally:
        owner.stop()


# --- cell 11e: the owner's count failed (no `null_embeddings`): the same detection-failed flag as today ------------

@requires_linux_owner
def test_11e_a_missing_count_writes_the_detection_failed_flag_and_starts_no_thread(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest, null_embeddings=True)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    real = owner._handle_ensure_setup

    def no_count(params, deadline, *rest):
        out = dict(real(params, deadline, *rest))
        out.pop("null_embeddings", None)
        out["null_embeddings_error"] = "CountBroke"
        return out
    owner._handle_ensure_setup = no_count
    try:
        core = _server_ready(home, monkeypatch)
        sets, threads = [], []
        real_set = core._set_embedding_restore_flag
        monkeypatch.setattr(core, "_set_embedding_restore_flag",
                            lambda conn, **k: (sets.append((k.get("cause"), k.get("null_count"))), real_set(conn, **k))[1])
        monkeypatch.setattr(core, "_run_embedding_restore_regeneration", lambda p: threads.append(p))
        monkeypatch.setattr(core._embedder, "is_available", lambda: True)
        core._get_db().close()
        assert sets == [("detection-failed: CountBroke", -1)], sets
        assert threads == []
    finally:
        owner.stop()


# --- cell 21b: the op takes no parameters ---------------------------------------------------------------------

@requires_linux_owner
def test_21b_ensure_setup_refuses_any_parameter_by_name(home):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        with pytest.raises(RuntimeError) as ei:
            _owner_read.write(_spec(home), "ensure_setup", {"force": True})
        assert "force" in str(ei.value) and "invalid_params" in str(ei.value), str(ei.value)
    finally:
        owner.stop()


# --- cell 11 (replaced, b to d): the restore-state work stays on the server, unchanged ------------------------

def _regen_source_hash(core) -> str:
    tree = ast.parse(Path(core.__file__).read_text())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_run_embedding_restore_regeneration":
            return hashlib.sha256(ast.get_source_segment(Path(core.__file__).read_text(), node).encode()).hexdigest()[:16]
    raise AssertionError("_run_embedding_restore_regeneration not found")


@requires_linux_owner
@pytest.mark.parametrize("null_embeddings,embedder,cause,thread", [
    (True, True, "regeneration-pending", True),
    (True, False, "embedder-unavailable", False),
    (False, True, None, False),                      # count 0: the flag is cleared, no thread
])
def test_11_the_server_starts_the_unchanged_thread_iff_count_positive_and_embedder_available(
        home, monkeypatch, null_embeddings, embedder, cause, thread):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1, null_embeddings=null_embeddings)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    try:
        core = _server_ready(home, monkeypatch)
        # (c) the owner route does not change the thread's code. #5474 changed it (it now waits for another's lease).
        assert _regen_source_hash(core) == "4580e77c0410d457"
        sets, clears, threads = [], [], []
        real_set, real_clear = core._set_embedding_restore_flag, core._clear_embedding_restore_flag
        monkeypatch.setattr(core, "_set_embedding_restore_flag",
                            lambda conn, **k: (sets.append(k.get("cause")), real_set(conn, **k))[1])
        monkeypatch.setattr(core, "_clear_embedding_restore_flag",
                            lambda conn, **k: (clears.append(1), real_clear(conn, **k))[1])
        monkeypatch.setattr(core, "_run_embedding_restore_regeneration", lambda p: threads.append(p))
        monkeypatch.setattr(core._embedder, "is_available", lambda: embedder)
        core._get_db().close()
        for t in threading.enumerate():
            if t.name == "engram-embedding-restore-regen":
                t.join(timeout=5)
        if cause is None:
            assert sets == [] and clears == [1]
        else:
            assert sets == [cause] and clears == []                    # (b) the cause matches today's, per branch
        assert bool(threads) is thread
    finally:
        owner.stop()


@requires_linux_owner
def test_11d_the_restore_end_state_equals_todays_on_the_same_fixture(monkeypatch):
    """(d) flag OFF (the direct setup) and flag ON with a live owner leave the same `embedding_restore_state` row."""
    latest = engram_core.LATEST_SCHEMA_VERSION
    states = {}
    for name, flag in (("direct", None), ("via_owner", True)):
        d = Path(tempfile.mkdtemp(prefix="s2b-"))
        owner = None
        try:
            monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
            _real_store_at(d, latest - 1, null_embeddings=True)
            _write_config(d, flag=flag)
            if flag:
                owner = _start_owner(d)
            core = _core()
            core._db_setup_done_paths.clear()
            monkeypatch.setattr(core._embedder, "is_available", lambda: False)
            core._get_db().close()
            conn = sqlite3.connect(str(d / "knowledge.db"))
            try:
                row = conn.execute("SELECT not_fully_restored, null_count, cause FROM embedding_restore_state").fetchone()
            finally:
                conn.close()
            states[name] = row
        finally:
            if owner is not None:
                owner.stop()
            os.chmod(d, 0o700)
            shutil.rmtree(d, ignore_errors=True)
    assert states["direct"] is not None and states["direct"] == states["via_owner"], states


# --- cell 12: version skew: an older owner beside a newer server --------------------------------------------

@requires_linux_owner
def test_12_an_owner_older_than_the_server_is_never_migrated_beside_raise_restart_the_owner(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    real = owner._handle_ensure_setup

    def older(params, deadline, *rest):
        out = dict(real(params, deadline, *rest))
        out["user_version"] = latest - 1
        out["owner_latest_schema_version"] = latest - 1     # the owner's code knows one rung fewer
        return out
    owner._handle_ensure_setup = older
    try:
        core = _server_ready(home, monkeypatch)
        trace = _Trace(monkeypatch)
        with pytest.raises(RuntimeError) as ei:
            core._get_db()
        assert "restart the owner" in str(ei.value), str(ei.value)
        assert trace.setup_statements == [], trace.setup_statements
    finally:
        owner.stop()


# --- cell 13c: flag OFF: the server's setup does not even look for the owner -------------------------------------

@requires_linux_owner
def test_13c_flag_off_the_server_never_calls_ensure_setup(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=None)
    asked = []
    monkeypatch.setattr(_owner_read, "write", lambda *a, **k: asked.append(a))
    core = _server_ready(home, monkeypatch)
    core._get_db().close()
    assert asked == []


# --- cells 8d, 8e, 12b, 12c, 11f, 13d, 23b: each branch of the decision varied ALONE (own mutants, 12-12) -------------
# The cells above reach `_decide_setup_beside_owner` through a real owner, where one neighbouring check often refuses
# for the same fixture (a failed answer with a low version also trips the older-owner test). These call the decision
# directly, one condition at a time, so each branch has a cell that only it can satisfy.

def _answer(**over):
    latest = engram_core.LATEST_SCHEMA_VERSION
    base = {"state": "current", "user_version": latest, "owner_latest_schema_version": latest, "null_embeddings": 0}
    base.update(over)
    return base


def _decide_with(home, monkeypatch, *, classify, answer=None, version=None):
    """A real store at `version` (default current), the classifier forced to `classify`, `ensure_setup` answering `answer`."""
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest if version is None else version)
    _write_config(home, flag=True)
    core = _core()
    monkeypatch.setattr(core, "_classify_owner_for_setup", lambda *_a, **_k: classify)
    asked = []

    def write(spec, method, params, request_id=None):
        asked.append(method)
        return answer
    monkeypatch.setattr(_owner_read, "write", write)
    return core, asked


def test_23b_a_failed_answer_is_refused_even_when_both_versions_are_current(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    core, _ = _decide_with(home, monkeypatch, classify="live",
                           answer=_answer(state="failed", error="a step after the last rung failed"))
    with pytest.raises(core.OwnerSetupRefused) as ei:
        core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
    assert "a step after the last rung failed" in str(ei.value) and latest >= 1


def test_12b_an_owner_whose_code_is_older_is_refused_even_though_the_store_is_current(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    core, _ = _decide_with(home, monkeypatch, classify="live", answer=_answer(owner_latest_schema_version=latest - 1))
    with pytest.raises(core.OwnerSetupRefused) as ei:
        core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
    assert "restart the owner" in str(ei.value)


def test_12c_a_store_below_the_servers_version_is_refused_even_when_the_owners_code_is_current(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    core, _ = _decide_with(home, monkeypatch, classify="live", answer=_answer(user_version=latest - 1))
    with pytest.raises(core.OwnerSetupRefused):
        core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)


def test_8d_a_ping_that_does_not_succeed_runs_no_setup_and_proceeds_only_on_a_current_store(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    core, asked = _decide_with(home, monkeypatch, classify="failing", answer=_answer())
    assert core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER) == ("current", None)
    assert asked == []                       # a failing owner is not asked, and this process does not set up
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        conn.execute(f"PRAGMA user_version = {latest - 1}")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(core.OwnerSetupRefused):
        core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER)
    assert _user_version(home / "knowledge.db") == latest - 1


@pytest.mark.parametrize("bad", [
    {"state": "weird"},
    {"state": None},
    {"user_version": True},
    {"owner_latest_schema_version": True},
    {"user_version": "7"},
])
def test_8e_a_malformed_answer_is_never_taken_as_an_answer(home, monkeypatch, bad):
    core, _ = _decide_with(home, monkeypatch, classify="live", answer=_answer(**bad))
    # the store is current, so a malformed answer proceeds as "no usable answer": never ("answered", ...)
    assert core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER) == ("current", None)


def test_11f_a_fresh_regeneration_lease_means_no_second_thread_and_no_restore_write(home, monkeypatch):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    core = _core()
    applied = []
    monkeypatch.setattr(core, "_fresh_regeneration_lease_held", lambda conn: True)
    monkeypatch.setattr(core, "_apply_embedding_restore_state", lambda conn, n: applied.append(n) or True)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    try:
        assert core._restore_state_from_owner_answer(conn, _answer(null_embeddings=5)) is False
    finally:
        conn.close()
    assert applied == []


def test_13d_flag_on_but_the_store_is_not_this_homes_own_counts_as_off(home, monkeypatch, tmp_path):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    _write_config(home, flag=True)
    core = _core()
    assert core._setup_via_owner_flag_on() is True                   # control: this home's own store
    other = tmp_path / "elsewhere.db"
    other.write_bytes(b"")
    monkeypatch.setattr(core, "DB_PATH", other)
    assert core._setup_via_owner_flag_on() is False


# --- cell 6b: a hook call beside a live owner does not mark the path done, so a later server call still asks ---------

@requires_linux_owner
def test_6b_a_hook_call_leaves_the_path_undecided_and_the_next_server_call_asks_once(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    owner = _start_owner(home)
    calls = _count_ensure_setup_calls(owner)
    core = _server_ready(home, monkeypatch)
    try:
        core._get_db(setup_wait=core.SETUP_WAIT_HOOK).close()
        core._get_db(setup_wait=core.SETUP_WAIT_HOOK).close()
        assert calls == []                      # hooks never ask
        core._get_db().close()                  # the first server-class call decides
        core._get_db().close()                  # and it is decided once
        assert len(calls) == 1, calls
    finally:
        owner.stop()


# --- cells 24a to 24d: the handler's own guards, each called directly (own mutants, 12-12) -----------------------------
# `ensure_setup` takes the owner's write lock and re-checks, under it, what every other write re-checks: a stopping owner,
# a displaced store, an open transaction. A guard dropped must fail a cell that only that guard can satisfy.

def _quiet_owner(home: Path):
    """A started owner on a current store, to call `_handle_ensure_setup` on directly (no socket)."""
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    _write_config(home, flag=True)
    return _start_owner(home)


def _ask(owner):
    import time
    return owner._handle_ensure_setup({}, time.monotonic() + 5.0)


def test_24a_a_stopping_owner_or_a_displaced_flag_answers_a_typed_rejection_and_runs_no_setup(home, monkeypatch):
    owner = _quiet_owner(home)
    try:
        ran = []
        monkeypatch.setattr(owner, "_setup_run_on_owner_conn", lambda: ran.append(1) or {})
        owner._displaced = True
        rej = _ask(owner)
        assert rej["status"] == "rejected" and rej["reason"] == "ensure_setup_owner_stopping", rej
        owner._displaced = False
        real_conn, owner._owner_conn = owner._owner_conn, None
        try:
            rej = _ask(owner)
        finally:
            owner._owner_conn = real_conn
        assert rej["status"] == "rejected" and rej["reason"] == "ensure_setup_owner_stopping", rej
        assert ran == []
    finally:
        owner.stop()


def test_24b_a_confirmed_displacement_is_refused_before_any_setup_and_marks_the_owner_displaced(home, monkeypatch):
    owner = _quiet_owner(home)
    try:
        ran = []
        monkeypatch.setattr(owner, "_setup_run_on_owner_conn", lambda: ran.append(1) or {})

        def displaced(path):
            raise eo.engram_walguard.SubstrateDisplaced({"reason": "shm_displaced"}, "restart the owner")  # the handler's own class: other cells reload the module
        monkeypatch.setattr(eo.engram_walguard, "assert_not_displaced", displaced)
        rej = _ask(owner)
        assert rej["status"] == "rejected" and rej["reason"] == "substrate_displaced", rej
        assert owner._displaced is True and ran == []
    finally:
        owner.stop()


def test_24c_an_open_transaction_on_the_owner_connection_is_refused_and_no_setup_runs(home, monkeypatch):
    owner = _quiet_owner(home)
    try:
        ran = []
        monkeypatch.setattr(owner, "_setup_run_on_owner_conn", lambda: ran.append(1) or {})
        owner._owner_conn.execute("BEGIN IMMEDIATE")
        try:
            rej = _ask(owner)
        finally:
            owner._owner_conn.rollback()
        assert rej["status"] == "rejected" and rej["reason"] == "ensure_setup_txn_open", rej
        assert ran == []
    finally:
        owner.stop()


def test_24d_a_run_that_leaves_no_readable_version_answers_failed_with_a_minus_one_version(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    owner = _quiet_owner(home)
    try:
        run = {"outcome": {}, "required": latest, "before": latest, "found": None, "lock_error": None, "raised": None}
        monkeypatch.setattr(owner, "_setup_run_on_owner_conn", lambda: dict(run))

        class _Unreadable:
            in_transaction = False

            def execute(self, *a, **k):
                raise sqlite3.OperationalError("injected: the version is not readable")
        real_conn, owner._owner_conn = owner._owner_conn, _Unreadable()
        try:
            answer = _ask(owner)
        finally:
            owner._owner_conn = real_conn
        assert answer["state"] == "failed" and answer["user_version"] == -1, answer
    finally:
        owner.stop()


def test_24e_a_setup_that_raises_after_a_write_leaves_the_owner_connection_transaction_free(home, monkeypatch):
    """Reviewer-fairy finding 1 (12-12): a raise after DML left `in_transaction` True, and every later write (this op
    included) then answered `*_txn_open` until the owner restarted. `_owner_write` rolls back on any exit; so must this."""
    owner = _quiet_owner(home)
    try:
        core = _core()

        def write_then_raise(conn, outcome=None, via_owner_conn=False):
            conn.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                         "VALUES ('ob_9002', 'observation', 'half a setup', '2026-12-01T00:00:00Z', 1, 'active')")
            raise sqlite3.DatabaseError("injected: the setup died after a write")
        monkeypatch.setattr(core, "_run_db_one_time_setup", write_then_raise)
        answer = _ask(owner)
        assert answer["state"] == "failed", answer
        assert owner._owner_conn.in_transaction is False
        # the next ask reaches the setup again (not `ensure_setup_txn_open`), and the half write is gone
        again = _ask(owner)
        assert again.get("reason") != "ensure_setup_txn_open", again
        assert owner._owner_conn.execute("SELECT COUNT(*) FROM nodes WHERE id = 'ob_9002'").fetchone()[0] == 0
    finally:
        owner.stop()


# --- cells 25 and 8f: the two suggestions of Zephyr's security read (12-12) ---------------------------------------

@pytest.mark.parametrize("text,gone,kept", [
    ("failed at {home}/My Docs/secret: boom", "Docs", "boom"),
    ("gone: /var/My Dir/db/x.db (locked)", "Dir", "(locked)"),
    ("read /a/b because /c ok", "/a", "ok"),
    ("C:\\Users\\My Docs\\x\\y bad", "Docs", "bad"),
])
def test_25_a_path_with_a_space_in_a_middle_segment_leaves_no_tail_in_the_capped_message(text, gone, kept, tmp_path):
    home = str(tmp_path / "h")
    out = engram_core.capped_for_agent(text.format(home=home), home, 500)
    assert gone not in out and "secret" not in out and "/" not in out.replace("<home>", "").replace("<path>", ""), out
    assert kept in out, out


def _dir_listing(home: Path):
    return sorted((str(p.relative_to(home)), p.stat().st_size) for p in home.rglob("*") if p.is_file())


def test_8f_with_a_live_connection_on_the_store_the_version_probe_changes_no_file(home, monkeypatch):
    """Zephyr's read (12-12): the property that matters beside a LIVE owner. A connection holds the WAL open, as the owner
    does, so `-wal` and `-shm` exist already; the `mode=ro` probe must leave the directory exactly as it found it."""
    core, _ = _decide_with(home, monkeypatch, classify="failing", answer=_answer())
    holder = sqlite3.connect(str(home / "knowledge.db"))
    try:
        holder.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                       "VALUES ('ob_9003', 'observation', 'keeps the wal open', '2026-12-01T00:00:00Z', 1, 'active')")
        holder.commit()
        before = _dir_listing(home)
        assert any(name.endswith("-wal") for name, _ in before) and any(name.endswith("-shm") for name, _ in before), before
        assert core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER) == ("current", None)
        assert _dir_listing(home) == before
    finally:
        holder.close()


def test_8g_with_no_other_connection_the_version_probe_leaves_the_store_file_byte_identical(home, monkeypatch):
    """The bound, measured 12-12: with NO other connection a `mode=ro` open of a WAL database may create a zero-length `-wal`
    and a fixed-size `-shm` (any SQLite reader does). The store file itself is never touched and nothing else appears."""
    import hashlib
    core, _ = _decide_with(home, monkeypatch, classify="failing", answer=_answer())

    def digest():
        return hashlib.sha256((home / "knowledge.db").read_bytes()).hexdigest()
    names_before = {n for n, _ in _dir_listing(home)}
    digest_before = digest()
    assert core._decide_setup_beside_owner(core.SETUP_WAIT_SERVER) == ("current", None)
    assert digest() == digest_before
    new = {n for n, _ in _dir_listing(home)} - names_before
    assert new <= {"knowledge.db-wal", "knowledge.db-shm"}, new


# --- cells 13e, 26, 26b, 27, 28, 29: Luria's survivors (M5, M23/24/27, M16/26, M20) and the slowness she measured ------

@requires_linux_owner
def test_13e_flag_off_beside_a_live_owner_the_server_does_todays_setup_and_never_asks(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)
    _write_config(home, flag=None)
    owner = _start_owner(home)          # flag OFF: the owner's start migrates nothing, so the store starts current
    calls = _count_ensure_setup_calls(owner)
    try:
        conn = sqlite3.connect(str(home / "knowledge.db"))
        try:
            conn.execute(f"PRAGMA user_version = {latest - 1}")      # behind again, so a direct setup is observable
            conn.commit()
        finally:
            conn.close()
        core = _server_ready(home, monkeypatch)
        trace = _Trace(monkeypatch)
        core._get_db().close()
        assert calls == []
        assert trace.setup_statements != []                          # today's setup ran in THIS process
        assert _user_version(home / "knowledge.db") == latest
    finally:
        owner.stop()


def _fake_client(ping):
    import types

    class Ok:
        def __init__(self):
            # like the real owner's ping: it names the store it serves (#5297: setup routing checks it)
            self.result = {"store_path": str(sys.modules["engram_core"].DB_PATH)}

    class Unavailable:
        def __init__(self, reason):
            self.reason = reason
    ns = types.SimpleNamespace(Ok=Ok, Unavailable=Unavailable, socket_path_for_home=lambda h: "sock")
    ns.read = lambda *a, **k: ping(ns)
    return ns


def _raiser(exc):
    def ping(ns):
        raise exc
    return ping


@pytest.mark.parametrize("name,ping,expect", [
    ("ok", lambda ns: ns.Ok(), "live"),
    ("down", lambda ns: ns.Unavailable("down"), "down"),
    ("timeout", lambda ns: ns.Unavailable("timeout"), "failing"),
    ("busy", lambda ns: ns.Unavailable("busy"), "failing"),
    ("no-reason", lambda ns: ns.Unavailable(None), "failing"),
    ("some other answer", lambda ns: object(), "failing"),
    ("the client raises", _raiser(RuntimeError("injected")), "failing"),
    ("the client exits", _raiser(SystemExit(3)), "failing"),
])
def test_26_each_ping_answer_maps_to_exactly_one_owner_state(home, monkeypatch, name, ping, expect):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    _write_config(home, flag=True)
    core = _core()
    monkeypatch.setattr(_owner_read, "import_runtime", lambda module: _fake_client(ping))
    assert core._classify_owner_for_setup() == expect


def test_26b_a_client_that_cannot_be_loaded_is_a_failing_owner(home, monkeypatch):
    _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    core = _core()

    def cannot_load(module):
        raise ImportError("injected")
    monkeypatch.setattr(_owner_read, "import_runtime", cannot_load)
    assert core._classify_owner_for_setup() == "failing"


@pytest.mark.parametrize("state,hook,route,asks", [
    ("live", False, "answered", ["ensure_setup"]),
    ("live", True, "skip", []),
    ("down", False, "direct", []),
    ("down", True, "direct", []),
    ("failing", False, "current", []),
    ("failing", True, "current", []),
])
def test_26c_the_route_for_each_owner_state_and_caller_class(home, monkeypatch, state, hook, route, asks):
    core, asked = _decide_with(home, monkeypatch, classify=state, answer=_answer())
    wait = core.SETUP_WAIT_HOOK if hook else core.SETUP_WAIT_SERVER
    got, answer = core._decide_setup_beside_owner(wait)
    assert got == route
    assert (answer is not None) == (route == "answered")
    assert asked == asks


def _failed_answer(owner, monkeypatch, **run_over):
    latest = engram_core.LATEST_SCHEMA_VERSION
    run = {"outcome": {}, "required": latest, "before": latest - 1, "found": latest - 1, "lock_error": None,
           "raised": None}
    run.update(run_over)
    monkeypatch.setattr(owner, "_setup_run_on_owner_conn", lambda: dict(run))
    return _ask(owner)


def test_28_the_failed_answers_error_names_what_went_wrong_in_each_branch(home, monkeypatch):
    owner = _quiet_owner(home)
    try:
        core = _core()
        raised = _failed_answer(owner, monkeypatch, raised=ValueError("boom detail"), found=None)
        assert raised["state"] == "failed"
        assert raised["error"] == "the one-time setup raised ValueError: boom detail", raised
        locked = _failed_answer(owner, monkeypatch, lock_error=core.DbSetupLockError("held"), found=None)
        assert locked["error"] == "setup lock not obtained (DbSetupLockError), so the one-time setup did not run", locked
        backup = _failed_answer(owner, monkeypatch, outcome={"backup": "failed: disk full", "failed_rung": None})
        assert backup["error"].startswith("pre-migration backup failed: ") and backup["error"].endswith("(no rung ran)"), backup
        assert "disk full" in backup["error"] and backup["backup"].startswith("failed")
        rung = _failed_answer(owner, monkeypatch, outcome={"failed_rung": 3, "error": "rung three broke", "backup": "ok"})
        assert rung["error"].startswith("migration rung 3 (") and rung["error"].endswith("raised: rung three broke"), rung
        assert rung["failed_rung"] == 3
        neither = _failed_answer(owner, monkeypatch, outcome={"backup": "ok"})
        assert neither["error"] == "no rung reported an error", neither
    finally:
        owner.stop()


def test_28b_a_run_that_leaves_no_readable_version_says_so_in_the_error(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    owner = _quiet_owner(home)
    try:
        run = {"outcome": {}, "required": latest, "before": latest, "found": None, "lock_error": None, "raised": None}
        monkeypatch.setattr(owner, "_setup_run_on_owner_conn", lambda: dict(run))

        class _Unreadable:
            in_transaction = False

            def execute(self, *a, **k):
                raise sqlite3.OperationalError("injected")
        real_conn, owner._owner_conn = owner._owner_conn, _Unreadable()
        try:
            answer = _ask(owner)
        finally:
            owner._owner_conn = real_conn
        assert answer["error"] == "the store's schema version could not be read after the setup", answer
    finally:
        owner.stop()


def test_27_the_owners_count_error_class_is_sanitized_before_it_becomes_a_flag_value(home, monkeypatch):
    db = _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    core = _core()
    seen = []
    monkeypatch.setattr(core, "_record_restore_detection_failed", lambda conn, name: seen.append(name))
    conn = sqlite3.connect(str(db))
    try:
        core._restore_state_from_owner_answer(conn, _answer(null_embeddings=None,
                                                             null_embeddings_error="Sq lite!\n<x>Error_Y" + "z" * 200))
    finally:
        conn.close()
    assert seen == [("SqlitexError_Y" + "z" * 200)[:80]], seen
    assert len(seen[0]) == 80 and all(ch.isalnum() or ch == "_" for ch in seen[0])


def test_29_capping_a_long_run_of_slash_space_pairs_is_linear(tmp_path):
    import time
    text = "/ " * 16000
    started = time.perf_counter()
    out = engram_core.capped_for_agent(text, str(tmp_path), 500)
    elapsed = time.perf_counter() - started
    assert len(out) <= 500
    assert elapsed < 0.5, f"{elapsed:.2f} s: the path pattern is not linear (the quadratic one took about 4 s here)"
