"""#2652 ledger row 43 (part of #2652): the health exam's schema-version check reads through a typed
owner method, `user_version`, and not through a plain-path open pasted into SKILL.md.

Contract (each cell written before the change, red first, by assertion):

  The owner method `user_version` (kind `read`):
    O1  answers exactly `{"user_version": <int>}`, equal to the fixture's own `PRAGMA user_version` (set non-zero
        first, so 0 cannot pass by accident); one key; `type(...) is int`
    O2  takes no parameters: any key is refused by name (`invalid_params`), and nothing is read
    O3  it is NOT in NO_STORE_METHODS: a displaced store is refused (`substrate_displaced`) and the read never runs
    O4  kind `read` in `_method_kinds`; `ping`'s answer is unchanged
    O5  owner stopping -> `owner_stopping`
    O6  a non-integer result from the read is an error answer, never coerced
  `tools/store_read.py user-version`:
    S1  flag OFF: direct `mode=ro`, prints N, label direct-ro
    S2  flag ON + ping ok: ONE `user_version` owner call, the store never opened, the `read` template never used
    S3  flag ON + down: direct-ro (owner down)
    S4  flag ON + any other ping failure: refused, exit 3, the store never opened
    S5  an owner that predates the method (unknown_operation): refused, exit 3, the restart-owner remedy on stderr,
        never a direct open beside a live owner
    S6  a malformed owner answer (extra key, missing key, bool, str, None): refused, exit 3
    S7  the direct open is `mode=ro`: a write of `PRAGMA user_version` on it is refused by SQLite
    S8  `--help` and the module docstring name the fourth read
    S9  a REAL owner answers the tool end to end
  Contract version and docs:
    V1  CONTRACT_VERSION == "1.4", and an owner reports "1.4" in `ping`
    D1  SKILL.md Step 5 calls `store_read.py user-version` and holds no plain-path open
    D2  the ledger checker passes with row 43 gone (its connect line is gone) and the direct ceiling at 12
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _owner_platform import requires_linux_owner  # noqa: E402
from _owner_store import stamp_current_schema  # noqa: E402
from test_store_read_2652_unit02 import (  # noqa: E402,F401  (`home` is a fixture)
    REPO,
    SRC,
    TOOL,
    _unavailable,
    build_store,
    home,
    load_tool,
    run,
    set_flag,
    stderr_lines,
)

import engram_core  # noqa: E402
import engram_walguard  # noqa: E402
import engramd_client as ec  # noqa: E402
import engramd_owner as eo  # noqa: E402

SKILL = SRC / "skills" / "claude" / "engram-health-exam" / "SKILL.md"
LEDGER = REPO / "docs" / "internal" / "2652-migration-ledger.md"
CHECKER = REPO / "tools" / "check_2652_ledger.py"
VERSION = 7  # a non-zero fixture value that is not the latest schema either


# ------------------------------------------------------------------------------------------ owner fixtures

def _store(home: Path, version: int | None = None) -> Path:
    """A real-schema-stamped store (the owner refuses one below the latest schema version)."""
    db = build_store(home)
    stamp_current_schema(db, version)
    return db


def _direct_user_version(db: Path) -> int:
    con = sqlite3.connect(str(db))
    try:
        return con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def owner(home):
    _store(home)
    o = eo.EngramdOwner(home, request_deadline=2.0)
    o.start(install_signal_handlers=False)
    try:
        yield o
    finally:
        o.stop()


def _uv(owner, params=None, timeout=5.0):
    return ec.read("user_version", {} if params is None else params, timeout=timeout, socket_path=owner.socket_path)


class _SpyGate:
    """Stands in for the client-read gate: records ANY touch and never answers."""

    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError("the client-read gate was touched: %s" % name)


# ------------------------------------------------------------------------------------------ O1 .. O6

@requires_linux_owner
def test_o1_user_version_answers_exactly_one_int_equal_to_the_stores_own(owner, home):
    assert engram_core.LATEST_SCHEMA_VERSION != 0
    expected = _direct_user_version(owner.store_path)
    assert expected != 0, "the fixture must carry a non-zero user_version"
    result = _uv(owner)
    assert isinstance(result, ec.Ok), result
    assert result.result == {"user_version": expected}
    assert list(result.result) == ["user_version"]
    assert type(result.result["user_version"]) is int


@requires_linux_owner
@pytest.mark.parametrize("params", [{"x": 1}, {"user_version": 1}, {"x": 1, "y": 2}])
def test_o2_any_parameter_is_refused_by_name_and_nothing_is_read(owner, params):
    real = owner._client_read_gate
    spy = _SpyGate()
    owner._client_read_gate = spy
    try:
        result = _uv(owner, params)
    finally:
        owner._client_read_gate = real
    assert isinstance(result, ec.Rejected), result
    assert result.reason == "invalid_params", result
    for key in params:
        assert key in result.detail, (key, result.detail)
    assert spy.touched == [], spy.touched


@requires_linux_owner
def test_o3_a_displaced_store_is_refused_and_the_read_never_runs(owner, monkeypatch):
    def displaced(path):
        raise engram_walguard.SubstrateDisplaced({"reason": "test"}, "n/a")

    monkeypatch.setattr(engram_walguard, "assert_not_displaced", displaced)
    real = owner._client_read_gate
    spy = _SpyGate()
    owner._client_read_gate = spy
    try:
        result = _uv(owner)
    finally:
        owner._client_read_gate = real
    assert isinstance(result, ec.Rejected), result
    assert result.reason == "substrate_displaced", result
    assert spy.touched == [], spy.touched


@requires_linux_owner
def test_o4_kind_read_not_in_no_store_methods_and_ping_is_unchanged(owner):
    assert "user_version" in owner._methods
    assert owner._method_kinds.get("user_version") == "read"
    assert "user_version" not in eo.NO_STORE_METHODS
    assert eo.NO_STORE_METHODS == frozenset({"ping"})
    ping = ec.read("ping", {}, timeout=5.0, socket_path=owner.socket_path)
    assert isinstance(ping, ec.Ok), ping
    assert sorted(ping.result) == ["contract_version", "store_path"]


@requires_linux_owner
def test_o5_owner_stopping_is_answered_after_validation(owner):
    real = owner._client_read_gate
    owner._client_read_gate = None
    try:
        stopping = _uv(owner)
        invalid = _uv(owner, {"x": 1})
    finally:
        owner._client_read_gate = real
    assert isinstance(stopping, ec.Rejected), stopping
    assert stopping.reason == "owner_stopping", stopping
    assert isinstance(invalid, ec.Rejected) and invalid.reason == "invalid_params", invalid


@requires_linux_owner
@pytest.mark.parametrize("bad", ["3", True, None, 3.0, [3]])
def test_o6_a_non_integer_read_is_an_error_never_coerced(owner, bad):
    def fake_run_client_read(deadline, run, family=None):
        return None, bad

    handler = getattr(owner, "_handle_user_version", None)
    assert handler is not None, "the owner has no _handle_user_version"
    owner._run_client_read = fake_run_client_read
    try:
        wire = handler({}, time.monotonic() + 5.0)
    finally:
        del owner._run_client_read
    assert wire["status"] == "rejected", wire
    assert "result" not in wire, wire


# ------------------------------------------------------------------------------------------ store_read helpers

class OwnerScript:
    """Replaces `engramd_client.read`: a scripted answer per method, every call recorded."""

    def __init__(self, monkeypatch, answers):
        import engramd_client as client
        self.client = client
        self.answers = answers
        self.calls = []
        monkeypatch.setattr(client, "read", self._read)

    def _read(self, method, params, **kw):
        self.calls.append((method, params))
        answer = self.answers[method]
        return answer(self.client) if callable(answer) else answer


def _ok(result):
    return lambda c: c.Ok(result=result)


def _ping_ok():
    return _ok({"contract_version": "1.4", "store_path": "/x"})


def _store_with_version(home: Path, value: int = VERSION) -> Path:
    db = build_store(home)
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA user_version = %d" % value)
    con.commit()
    con.close()
    return db


# ------------------------------------------------------------------------------------------ S1 .. S9

def test_s1_flag_off_reads_direct_ro_and_prints_the_version(home, capsys):
    set_flag(home, False)  # #2652: the flag is ON when absent, so "flag off" is written out
    _store_with_version(home)
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 0, err
    assert out.strip() == str(VERSION)
    lines = stderr_lines(err)
    assert len(lines) == 1 and lines[0].startswith("store_read: path=direct-ro (flag off"), err
    assert len(opens) == 1 and "mode=ro" in opens[0], opens


def test_s2_flag_on_and_a_good_ping_makes_one_typed_owner_call_and_never_opens_the_store(home, capsys, monkeypatch):
    _store_with_version(home)
    set_flag(home)
    script = OwnerScript(monkeypatch, {"ping": _ping_ok(), "user_version": _ok({"user_version": 41})})
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 0, err
    assert out.strip() == "41", "the answer comes from the owner, not from the store"
    assert stderr_lines(err) == ["store_read: path=owner"], err
    assert [c[0] for c in script.calls] == ["ping", "user_version"], script.calls
    assert script.calls[1][1] == {}
    assert opens == [], "flag ON and a live owner: no direct open of the store"


def test_s3_flag_on_owner_down_reads_direct_ro(home, capsys):
    _store_with_version(home)
    set_flag(home)  # nothing is listening: the ping is Unavailable, reason `down`
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 0, err
    assert out.strip() == str(VERSION)
    assert stderr_lines(err) == ["store_read: path=direct-ro (owner down)"], err
    assert len(opens) == 1 and "mode=ro" in opens[0], opens


@pytest.mark.parametrize("reason", ["path_too_long", "timeout", "busy"])
def test_s4_an_unavailable_ping_that_is_not_down_is_refused_and_the_store_is_never_opened(
        home, capsys, monkeypatch, reason):
    _store_with_version(home)
    set_flag(home)
    OwnerScript(monkeypatch, {"ping": _unavailable(reason)})
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 3 and out == "", (rc, out)
    lines = stderr_lines(err)
    assert len(lines) == 1 and lines[0].startswith("store_read: refused (") and reason in lines[0], err
    assert opens == []


def test_s4_a_rejected_ping_is_refused_and_the_store_is_never_opened(home, capsys, monkeypatch):
    _store_with_version(home)
    set_flag(home)
    OwnerScript(monkeypatch, {"ping": lambda c: c.Rejected(reason="contract_version", detail="old", remedy="restart")})
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 3 and out == ""
    assert stderr_lines(err)[0].startswith("store_read: refused (") and "contract_version" in err
    assert opens == []


def test_s5_an_owner_that_predates_the_method_is_refused_with_the_restart_remedy_and_never_read_directly(
        home, capsys, monkeypatch):
    _store_with_version(home)
    set_flag(home)
    script = OwnerScript(monkeypatch, {
        "ping": _ping_ok(),
        "user_version": lambda c: c.Rejected(reason="unknown_operation", detail="no such operation: 'user_version'",
                                             remedy="check the method name"),
    })
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 3 and out == "", (rc, out)
    assert "the owner predates user_version; restart the owner" in err, err
    assert opens == [], "never a direct open beside a live owner"
    assert [c[0] for c in script.calls] == ["ping", "user_version"]


@pytest.mark.parametrize("answer", [
    pytest.param({"user_version": 3, "x": 1}, id="extra-key"),
    pytest.param({}, id="missing-key"),
    pytest.param({"user_version": True}, id="bool"),
    pytest.param({"user_version": "3"}, id="str"),
    pytest.param({"user_version": None}, id="none-value"),
    pytest.param(None, id="none-result"),
    pytest.param(3, id="bare-int"),
])
def test_s6_a_malformed_owner_answer_is_refused_exit_3_and_never_printed(home, capsys, monkeypatch, answer):
    _store_with_version(home)
    set_flag(home)
    OwnerScript(monkeypatch, {"ping": _ping_ok(), "user_version": _ok(answer)})
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 3 and out == "", (rc, out)
    assert stderr_lines(err)[-1].startswith("store_read: refused ("), err
    assert opens == []


def test_s7_the_direct_open_is_read_only_so_a_user_version_write_is_refused(home):
    db = _store_with_version(home)
    con = load_tool()._open_ro(db)
    try:
        con.isolation_level = None  # autocommit: no implicit BEGIN to blur the refusal
        with pytest.raises(sqlite3.OperationalError) as caught:
            con.execute("PRAGMA user_version = %d" % VERSION)
    finally:
        con.close()
    exc = caught.value
    name = getattr(exc, "sqlite_errorname", None)
    if name is not None:
        assert name == "SQLITE_READONLY", name
    else:
        assert str(exc) == "attempt to write a readonly database", str(exc)
    assert _direct_user_version(db) == VERSION


def test_s8_help_and_the_docstring_name_the_fourth_read():
    mod = load_tool()
    assert "user-version" in mod._parser().format_help()
    doc = mod.__doc__
    assert "user-version" in doc and "typed owner method" in doc
    assert "Four" in doc or "four" in doc


@requires_linux_owner
def test_s9_a_real_owner_answers_the_tool_end_to_end(home, capsys):
    _store(home)
    set_flag(home)
    o = eo.EngramdOwner(home, request_deadline=2.0)
    o.start(install_signal_handlers=False)
    try:
        expected = _direct_user_version(o.store_path)
        rc, out, err, opens = run(home, ["user-version"], capsys)
    finally:
        o.stop()
    assert rc == 0, err
    assert out.strip() == str(expected) and expected != 0
    assert stderr_lines(err) == ["store_read: path=owner"], err
    assert opens == []


# ------------------------------------------------------------------------------------------ V1, D1, D2

@requires_linux_owner
def test_v1_the_contract_version_is_1_4_and_an_owner_reports_it(owner):
    assert ec.CONTRACT_VERSION == "1.4"
    ping = ec.read("ping", {}, timeout=5.0, socket_path=owner.socket_path)
    assert isinstance(ping, ec.Ok) and ping.result["contract_version"] == "1.4", ping


def _step5(text: str) -> str:
    start = text.index("## Step 5 — DB schema and migration integrity")
    end = text.index("## Step 5.5")
    return text[start:end]


def test_d1_step_5_calls_the_typed_read_and_holds_no_plain_path_open():
    text = SKILL.read_text(encoding="utf-8")
    step = _step5(text)
    assert re.search(r"store_read\.py\"? user-version", step), step
    assert "sqlite3" not in step and "knowledge.db" not in step, "no plain-path open may remain in Step 5"
    assert "exit 3" in step and "not a pass" in step
    assert 'grep -n "user_version <' in step, "the code-side expected version stays"


def test_d2_row_43_leaves_the_direct_count_the_ceiling_is_12_and_the_checker_passes():
    """Row 43's channel is the SKILL.md connect line. The line is gone (the checker cannot cite an anchor that no
    longer exists), so the row is removed like former rows 1 and 42, the direct count and the ceiling both go from
    13 to 12, and the typed read is named on row 86 (the tool's own line)."""
    text = LEDGER.read_text(encoding="utf-8")
    assert not any(ln.startswith("| 43 |") for ln in text.splitlines()), "row 43 has no connect line left to cite"
    assert "waits on a design ruling" not in text
    row86 = next(ln for ln in text.splitlines() if ln.startswith("| 86 |"))
    assert "user-version" in row86 and "`user_version`" in row86 and "store_read_reads_via_owner" in row86
    # S-1 (#2652): row 40 moved to `other DB`, so the ceiling went 12 -> 11.
    assert "- **direct ceiling:** 11." in text
    assert "- **state:** owner 3 · direct 11 ·" in text
    done = subprocess.run([sys.executable, str(CHECKER)], capture_output=True, text=True, cwd=str(REPO), timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


# ------------------------------------------------------------------------------------------ O7 (deadline arming)

@requires_linux_owner
def test_o7_the_pragma_runs_with_the_request_deadline_armed_and_aborts_at_it(owner, monkeypatch):
    """As chain's cell: the read arms the progress handler on the CLIENT-READ connection against the execution
    deadline (request deadline minus the delivery reserve), and an already-expired deadline ends the read as the
    shared tail maps it (deadline_exceeded). The handler must not outlive its request."""
    armed = []
    real = eo._arm_read_deadline

    def spy(conn, deadline, *, n=eo.PROGRESS_HANDLER_INSTRUCTION_COUNT):
        armed.append((conn is owner._client_read_conn, deadline))
        return real(conn, deadline, n=n)

    monkeypatch.setattr(eo, "_arm_read_deadline", spy)
    before = time.monotonic()
    assert isinstance(_uv(owner), ec.Ok)
    assert armed and all(is_client for is_client, _ in armed), armed
    assert before < armed[0][1] <= before + owner.request_deadline, (before, armed)

    def expired(conn, deadline, *, n=eo.PROGRESS_HANDLER_INSTRUCTION_COUNT):
        return real(conn, time.monotonic() - 1.0, n=1)

    monkeypatch.setattr(eo, "_arm_read_deadline", expired)
    result = _uv(owner)
    assert isinstance(result, ec.Rejected), result
    assert result.reason == "deadline_exceeded", result
    monkeypatch.setattr(eo, "_arm_read_deadline", real)
    assert isinstance(_uv(owner), ec.Ok), "the expired handler must not outlive its request"


# ------------------------------------------------------------------------------------------ P1, P2 (the typed call's own failures)

@pytest.mark.parametrize("reason", ["down", "timeout", "busy", "path_too_long"])
def test_p1_a_good_ping_then_an_unavailable_user_version_call_is_refused_never_printed(home, capsys, monkeypatch, reason):
    _store_with_version(home)
    set_flag(home)
    OwnerScript(monkeypatch, {"ping": _ping_ok(), "user_version": _unavailable(reason)})
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 3 and out == "", (rc, out)
    assert stderr_lines(err)[-1].startswith("store_read: refused (") and reason in err, err
    assert opens == [], "never a direct open beside an owner that answered the ping"


@pytest.mark.parametrize("reason", ["owner_stopping", "invalid_params", "substrate_displaced"])
def test_p2_another_rejection_is_not_read_as_an_owner_that_predates_the_method(home, capsys, monkeypatch, reason):
    _store_with_version(home)
    set_flag(home)
    OwnerScript(monkeypatch, {"ping": _ping_ok(),
                              "user_version": lambda c: c.Rejected(reason=reason, detail="d", remedy="r")})
    rc, out, err, opens = run(home, ["user-version"], capsys)
    assert rc == 3 and out == "", (rc, out)
    assert "predates" not in err and reason in err, err
    assert opens == []


# ------------------------------------------------------------------------------------------ R2 (progress handler reset)

class _HandlerRecordingConnection:
    """A proxy over a real sqlite3.Connection that records every `set_progress_handler` call (the C type's methods
    cannot be monkeypatched) and delegates everything else. `raise_on_execute` makes `execute` fail."""

    def __init__(self, conn, raise_on_execute=None):
        self._real = conn
        self._raise = raise_on_execute
        self.handler_calls = []

    def set_progress_handler(self, handler, n):
        self.handler_calls.append((handler, n))
        return self._real.set_progress_handler(handler, n)

    def execute(self, *a, **kw):
        if self._raise is not None:
            raise self._raise
        return self._real.execute(*a, **kw)

    @property
    def armed(self):
        return self.handler_calls[-1][0] if self.handler_calls else None

    def __getattr__(self, name):
        return getattr(self._real, name)


def _proxy_gate(home, raise_on_execute=None):
    db = _store(home)
    conn = sqlite3.connect(str(db), check_same_thread=False)
    proxy = _HandlerRecordingConnection(conn, raise_on_execute)
    return conn, proxy, eo._ClientReadGate(proxy, home=home)


def test_r2_run_user_version_leaves_no_progress_handler_armed_after_it_returns(home):
    """`run_user_version` arms the request deadline and MUST clear it, or the next call inherits a deadline that
    has already passed. After a normal return the last `set_progress_handler` call installed no handler."""
    conn, proxy, gate = _proxy_gate(home)
    try:
        value = gate.run_user_version(deadline=time.monotonic() + 30.0)
        assert type(value) is int and value != 0
        assert proxy.handler_calls and proxy.handler_calls[0][0] is not None, "the read was never armed"
        assert proxy.armed is None, "a progress handler is still armed after run_user_version returned"
    finally:
        conn.close()


def test_r2_run_user_version_leaves_no_progress_handler_armed_after_it_raises(home):
    """The raising path: the read fails (a SQLite error) and the handler is still cleared by the `finally`."""
    conn, proxy, gate = _proxy_gate(home, raise_on_execute=sqlite3.OperationalError("database is locked"))
    try:
        with pytest.raises(sqlite3.OperationalError):
            gate.run_user_version(deadline=time.monotonic() + 30.0)
        assert proxy.handler_calls and proxy.handler_calls[0][0] is not None, "the read was never armed"
        assert proxy.armed is None, "a progress handler is still armed after run_user_version raised"
    finally:
        conn.close()
