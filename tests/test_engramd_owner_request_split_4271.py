"""Contract tests for the time split on the owner's failed and slow request lines (#4271).

The owner logs `request failed: route R, cause C, elapsed E ms of a D ms deadline`. It could not say
where the time went: a cold disk read and a busy Python thread looked the same. This adds, to that line
and to ONE new WARNING for a delivered request over 500 ms, a per-phase split and the worker thread's
own figures. The contract (tests written before the code):

  C1  the split follows `ms deadline` on every `request failed: route ...` line (also
      handler_error:<Class>) and sits BEFORE the `; N suppressed ...` tail; the new
      `request slow: route ...` line is for a delivered, not rejected, record-less request over
      SLOW_REQUEST_LOG_MS = 500 (exactly 500 is not slow); `snapshot` never gets a slow line, a FAILED
      snapshot still gets its split; the unexpected-exception and secondary-exception lines are unchanged.
  C2  the slow line is a WARNING on logger engramd_owner, never starts with `request failed` or with
      `[engramd] `, carries only the sanitized route, and has its OWN limiter (a flood of slow keys must
      not evict a failure key).
  C3  six columns that add up to the elapsed ms of the SAME line; `n/a` for "not measured", never `0`.
  C4  thread figures: deltas over the request from two getrusage(RUSAGE_THREAD) reads; without
      RUSAGE_THREAD, CPU from time.thread_time and `blocks n/a, switches n/a`.
  C5  marks sit in shared code only, on one per-request object held in a threading.local, cleared in the
      `finally` (worker threads are reused).
  C6  a failure inside the split code changes nothing on the wire and adds no record; the line prints with
      `; split n/a`. Below the threshold on success there is no string building, no log call, no
      limiter call.

Drives the REAL `_handle_connection` over a socketpair, with the fake clock advanced INSIDE the phase being
forced (no real sleeps). Linux kernel only (SO_PEERCRED).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from _owner_platform import requires_linux_kernel, requires_linux_owner
from _owner_store import seed_current_store

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import engramd_client as ec  # noqa: E402
import engramd_owner as eo  # noqa: E402

SENTINEL = "SENTINEL-SECRET-SQL-4271"
REQUEST_ID = "rid-SENTINEL-4271"

pytestmark = [requires_linux_owner, requires_linux_kernel]


# -- fixtures (the pattern of test_engramd_owner_failure_log_4271.py) -------------------------


@pytest.fixture
def owner():
    d = tempfile.mkdtemp(prefix="edo-")
    seed_current_store(d)
    o = eo.EngramdOwner(Path(d), request_deadline=5.0)
    o.start(install_signal_handlers=False)
    try:
        yield o
    finally:
        o.stop()
        shutil.rmtree(d, ignore_errors=True)


class _Clock:
    now = 1000.0


class _TimeView:
    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def monotonic():
        return _Clock.now


@pytest.fixture
def clock(monkeypatch):
    _Clock.now = 1000.0
    monkeypatch.setattr(eo, "time", _TimeView())
    return _Clock


class _Conn:
    def __init__(self, sock, send_error=None):
        self._sock = sock
        self._send_error = send_error

    def sendall(self, data):
        if self._send_error is not None:
            raise self._send_error
        return self._sock.sendall(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class _PhaseConn(_Conn):
    """Advances the fake clock inside the first recv (the read phase) and inside sendall (the send phase)."""

    def __init__(self, sock, send_error=None, recv_adv=0.0, send_adv=0.0):
        super().__init__(sock, send_error)
        self._recv_adv = recv_adv
        self._send_adv = send_adv
        self._recv_done = False

    def recv(self, n):
        if not self._recv_done:
            self._recv_done = True
            _Clock.now += self._recv_adv
        return self._sock.recv(n)

    def sendall(self, data):
        _Clock.now += self._send_adv
        return super().sendall(data)


def _req(method="ping", params=None, **extra) -> bytes:
    body = {"contract_version": ec.CONTRACT_VERSION, "method": method,
            "params": params if params is not None else {}, "request_id": None}
    body.update(extra)
    return (json.dumps(body) + "\n").encode()


def _drive(owner, request: bytes = b"", *, half_close=True, send_error=None, conn_factory=None):
    srv, cli = socket.socketpair()
    try:
        if request:
            cli.sendall(request)
        if half_close:
            cli.shutdown(socket.SHUT_WR)
        owner._handle_connection(conn_factory(srv) if conn_factory else _Conn(srv, send_error))
        cli.settimeout(2.0)
        data = b""
        while True:
            try:
                chunk = cli.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        return data
    finally:
        cli.close()
        srv.close()


@pytest.fixture
def warn_log(caplog):
    caplog.set_level(logging.WARNING, logger="engramd_owner")
    return caplog


def _owner_records(caplog):
    return [r for r in caplog.records if r.name == "engramd_owner"]


def _failures(caplog):
    return [r for r in _owner_records(caplog) if r.getMessage().startswith("request failed")]


def _slows(caplog):
    return [r for r in _owner_records(caplog) if r.getMessage().startswith("request slow")]


def _text(rec) -> str:
    return rec.getMessage() + " " + repr(rec.args) + " " + repr(rec.msg)


# -- reading a line back ---------------------------------------------------------------------

_COLUMN_NAMES = ("read", "before_lock", "lock_wait", "run", "after_lock", "send", "dispatch")


def _cols(msg: str) -> dict:
    """The printed columns as {name: int | None}; None is `n/a`."""
    m = re.search(r"; split ms: ([^;]*)", msg)
    assert m, msg
    out = {}
    for part in m.group(1).split(", "):
        name, value = part.strip().split(" ")
        assert name in _COLUMN_NAMES, (name, msg)
        out[name] = None if value == "n/a" else int(value)
    return out


def _elapsed(msg: str) -> int:
    m = re.search(r"elapsed (\d+) ms", msg)
    assert m, msg
    return int(m.group(1))


def _assert_sum(msg: str) -> None:
    """The printed numbers add up to the elapsed ms of the SAME line, within 1 ms per column."""
    nums = [v for v in _cols(msg).values() if v is not None]
    assert abs(sum(nums) - _elapsed(msg)) <= len(nums), (sum(nums), _elapsed(msg), msg)


# -- forcing a time into one phase -------------------------------------------------------------


class _FakeLock:
    """A lock whose acquire takes `wait` fake seconds (and may time out). Only the thread that built it
    pays the wait or sees the timeout; the owner's own background threads pass straight through."""

    def __init__(self, wait=0.0, ok=True, inner=None):
        self.wait, self.ok, self.inner = wait, ok, inner
        self._mine = threading.get_ident()

    def acquire(self, timeout=-1, *a, **k):
        if threading.get_ident() == self._mine:
            _Clock.now += self.wait
            if not self.ok:
                return False
        return self.inner.acquire(timeout=timeout) if self.inner is not None else True

    def release(self):
        if self.inner is not None:
            self.inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


def _script(owner, *, before=0.0, wait=0.0, run=0.0, after=0.0, ok=True):
    """A dispatch that spends fake time before the lock, waiting for it, under it, and after it,
    through the REAL shared `_run_client_read`."""
    def dispatch(request, deadline):
        _Clock.now += before

        def body(execution_deadline):
            _Clock.now += run
            return "done"

        failure, _ = owner._run_client_read(deadline, body, lock=_FakeLock(wait, ok), record_lockwait=False)
        _Clock.now += after
        return failure if failure is not None else {"status": "ok", "result": {}}

    owner._dispatch = dispatch


def _plain(owner, spend: float):
    """A dispatch with no lock marks that spends `spend` fake seconds."""
    def dispatch(request, deadline):
        _Clock.now += spend
        return {"status": "ok", "result": {}}

    owner._dispatch = dispatch


class _Guard:
    """The smallest guard `_owner_write` accepts: it allows every statement and holds no state."""

    allow_rollback = False
    allow_busy_pragma = False

    @staticmethod
    def authorizer(*a):
        return sqlite3.SQLITE_OK

    def reset(self):
        pass


# -- 1. one forced case per column ----------------------------------------------------------------


@pytest.mark.parametrize("column", ["read", "before_lock", "lock_wait", "run", "after_lock", "send"])
def test_1_each_column_reads_the_phase_that_took_the_time(owner, warn_log, clock, column):
    kw = {}
    conn_kw = {}
    if column == "read":
        conn_kw["recv_adv"] = 0.7
    elif column == "send":
        conn_kw["send_adv"] = 0.7
    else:
        kw[{"before_lock": "before", "lock_wait": "wait", "run": "run", "after_lock": "after"}[column]] = 0.7
    _script(owner, **kw)
    _drive(owner, _req("ping"), conn_factory=lambda srv: _PhaseConn(srv, **conn_kw))
    recs = _slows(warn_log)
    assert len(recs) == 1, [r.getMessage() for r in _owner_records(warn_log)]
    msg = recs[0].getMessage()
    cols = _cols(msg)
    assert set(cols) == {"read", "before_lock", "lock_wait", "run", "after_lock", "send"}, msg
    assert cols[column] == 700, msg
    assert [v for k, v in cols.items() if k != column and v >= 5] == [], msg
    assert _elapsed(msg) == 700


def test_1b_the_columns_print_in_the_documented_order_and_wording(owner, warn_log, clock):
    _script(owner, before=0.1, wait=0.2, run=0.3, after=0.4)
    _drive(owner, _req("ping"))
    msg = _slows(warn_log)[0].getMessage()
    assert msg.startswith(
        "request slow: route ping, elapsed 1000 ms; split ms: read 0, before_lock 100, lock_wait 200, "
        "run 300, after_lock 400, send 0; thread: cpu "), msg


# -- 2. the columns add up --------------------------------------------------------------------------


def test_2a_a_slow_read_that_fails_adds_up_and_puts_everything_in_read(owner, warn_log, clock):
    _drive(owner, b"{bad\n", conn_factory=lambda srv: _PhaseConn(srv, recv_adv=0.7123))
    msg = _failures(warn_log)[0].getMessage()
    assert "route <unparsed>" in msg and "cause malformed_request" in msg
    assert "; split ms: read 712, dispatch n/a, lock_wait n/a, run n/a, send n/a" in msg, msg
    _assert_sum(msg)


def test_2b_a_failed_send_adds_up(owner, warn_log, clock):
    _script(owner, before=0.1234, wait=0.0567, run=0.0891, after=0.0345)
    _drive(owner, _req("ping"),
           conn_factory=lambda srv: _PhaseConn(srv, send_error=BrokenPipeError(), recv_adv=0.0211, send_adv=0.3017))
    msg = _failures(warn_log)[0].getMessage()
    assert "cause send_failed:BrokenPipeError" in msg
    cols = _cols(msg)
    assert cols["send"] == 302 and cols["read"] == 21, msg
    _assert_sum(msg)


def test_2c_a_lock_timeout_prints_the_wait_run_is_na_and_the_sum_holds(owner, warn_log, clock):
    _script(owner, before=0.0611, wait=0.7, after=0.0222, ok=False)
    _drive(owner, _req("ping"))
    msg = _failures(warn_log)[0].getMessage()
    cols = _cols(msg)
    assert cols["lock_wait"] == 700 and cols["run"] is None, msg
    assert cols["before_lock"] == 61 and cols["after_lock"] == 22, msg
    assert "run n/a" in msg
    _assert_sum(msg)


def test_2d_a_write_through_owner_write_adds_up(owner, warn_log, clock, monkeypatch):
    monkeypatch.setattr(owner, "_owner_lock", _FakeLock(0.2013, inner=owner._owner_lock))

    def attempt(conn, guard):
        _Clock.now += 0.3047
        return {"status": "ok", "result": {}}

    def dispatch(request, deadline):
        _Clock.now += 0.1234
        reply = owner._owner_write("split_probe", deadline, _Guard, attempt)
        _Clock.now += 0.0511
        return reply

    owner._dispatch = dispatch
    _drive(owner, _req("ping"))
    msg = _slows(warn_log)[0].getMessage()
    cols = _cols(msg)
    assert (cols["before_lock"], cols["lock_wait"], cols["run"], cols["after_lock"]) == (123, 201, 305, 51), msg
    _assert_sum(msg)


def test_2e_an_owner_write_lock_timeout_prints_the_wait_and_run_na(owner, warn_log, clock, monkeypatch):
    monkeypatch.setattr(owner, "_owner_lock", _FakeLock(0.9, ok=False))

    def dispatch(request, deadline):
        _Clock.now += 0.05
        return owner._owner_write("split_probe", deadline, lambda: None, lambda c, g: {})

    owner._dispatch = dispatch
    _drive(owner, _req("ping"))
    msg = _failures(warn_log)[0].getMessage()
    cols = _cols(msg)
    assert cols["lock_wait"] == 900 and cols["run"] is None and cols["before_lock"] == 50, msg
    _assert_sum(msg)


# -- 3. a lazy import before the lock lands in before_lock --------------------------------------------


def test_3_confidence_by_type_slow_lazy_import_is_before_lock(owner, warn_log, clock, monkeypatch):
    real = eo._engram_core
    first = []

    def slow_core(home):
        if not first:  # the import before the lock; the read body calls it again, quickly
            first.append(True)
            _Clock.now += 0.7
        return real(home)

    monkeypatch.setattr(eo, "_engram_core", slow_core)
    # The seeded store has no `nodes` table, so the read itself is refused; the split is on that line.
    _drive(owner, _req("confidence_by_type", {"modes": ["all"]}))
    recs = _slows(warn_log) + _failures(warn_log)
    assert len(recs) == 1, [r.getMessage() for r in _owner_records(warn_log)]
    msg = recs[0].getMessage()
    assert "route confidence_by_type" in msg
    cols = _cols(msg)
    assert cols["before_lock"] == 700, msg
    assert all(v < 5 for k, v in cols.items() if k != "before_lock"), msg


# -- 4. a handler without lock marks ------------------------------------------------------------------


def test_4a_no_lock_marks_prints_one_dispatch_number_and_na_never_zero(owner, warn_log, clock):
    _plain(owner, 0.7)
    _drive(owner, _req("ping"))
    msg = _slows(warn_log)[0].getMessage()
    assert "; split ms: read 0, dispatch 700, lock_wait n/a, run n/a, send 0" in msg, msg
    assert "before_lock" not in msg and "after_lock" not in msg


def test_4b_a_request_that_never_reached_a_lock_prints_the_dispatch_form(owner, warn_log, clock):
    def dispatch(request, deadline):
        _Clock.now += 0.7
        # an already-passed deadline: `_run_client_read` refuses before it ever tries the lock
        failure, _ = owner._run_client_read(_Clock.now - 10.0, lambda d: None, lock=_FakeLock(),
                                            record_lockwait=False)
        return failure

    owner._dispatch = dispatch
    _drive(owner, _req("ping"))
    msg = _failures(warn_log)[0].getMessage()
    assert "; split ms: read 0, dispatch 700, lock_wait n/a, run n/a, send 0" in msg, msg


def test_4c_a_request_that_fails_before_dispatch_has_dispatch_and_send_na(owner, warn_log, clock):
    _drive(owner, b'{"method": "pi')  # partial line, then EOF: request_unread
    msg = _failures(warn_log)[0].getMessage()
    assert "cause request_unread" in msg
    assert "; split ms: read 0, dispatch n/a, lock_wait n/a, run n/a, send n/a" in msg, msg


# -- 5. a reused worker thread carries nothing over ------------------------------------------------------


def test_5_the_second_request_on_one_reused_thread_carries_nothing_of_the_first(owner, warn_log, clock, monkeypatch):
    def dispatch(request, deadline):
        if request.get("method") == "locked":
            _Clock.now += 0.1
            failure, _ = owner._run_client_read(
                deadline, lambda d: _adv(0.5), lock=_FakeLock(0.2), record_lockwait=False)
            assert failure is None
            return {"status": "ok", "result": {}}
        _Clock.now += 0.7
        return {"status": "ok", "result": {}}

    def _adv(seconds):
        _Clock.now += seconds

    owner._dispatch = dispatch
    srv1, cli1 = socket.socketpair()
    srv2, cli2 = socket.socketpair()
    pending = [_Conn(srv2)]
    monkeypatch.setattr(owner, "_next_connection", lambda: pending.pop(0) if pending else None)
    try:
        for cli, method in ((cli1, "locked"), (cli2, "plain")):
            cli.sendall(_req(method))
            cli.shutdown(socket.SHUT_WR)
        owner._worker(_Conn(srv1))  # one thread serves both: the real reuse loop
    finally:
        for s in (srv1, srv2, cli1, cli2):
            s.close()
    first, second = (r.getMessage() for r in _slows(warn_log))
    assert "route locked" in first and _cols(first)["lock_wait"] == 200 and _cols(first)["run"] == 500
    assert "route plain" in second
    assert _cols(second) == {"read": 0, "dispatch": 700, "lock_wait": None, "run": None, "send": 0}, second


def test_5b_the_marks_are_gone_when_the_request_ends(owner, warn_log, clock):
    _script(owner, before=0.1, wait=0.2, run=0.3)
    _drive(owner, _req("ping"))
    assert owner._req_local.marks is None
    # a record written outside any request must show nothing of the last one
    owner._log_request_failure("outside", "malformed_request", _Clock.now - 5.0, _Clock.now)
    msg = _failures(warn_log)[-1].getMessage()
    assert "route outside" in msg and "; split n/a" in msg and "split ms" not in msg, msg


def test_5c_the_marks_are_cleared_even_when_close_raises(owner, warn_log, clock):
    class _CloseRaises(_Conn):
        def close(self):
            self._sock.close()
            raise RuntimeError("close died")

    _script(owner, before=0.1, wait=0.2, run=0.3)
    with pytest.raises(RuntimeError, match="close died"):
        _drive(owner, _req("ping"), conn_factory=lambda srv: _CloseRaises(srv))
    assert owner._req_local.marks is None


@pytest.mark.parametrize("park_in", ["before_lock", "run"])
def test_5d_two_overlapping_requests_on_two_threads_keep_their_own_marks(owner, warn_log, clock, park_in):
    """C5: the marks are per thread. Request A (lock marks) parks inside its dispatch; request B (no lock
    marks) runs start to finish on another thread of the SAME owner; A resumes. With one shared marks slot,
    B's start replaces A's marks and B's end clears them, so A loses its lock columns or its whole split.
    The fake clock is shared, so B's 700 ms also passes for A, inside the phase A parked in."""
    parked, resume = threading.Event(), threading.Event()
    errors = []

    def dispatch(request, deadline):
        if request.get("method") == "plain_b":
            _Clock.now += 0.7
            return {"status": "ok", "result": {}}
        # request A: its fake lock is built here, on A's thread, so only A pays its wait
        lock = _FakeLock(0.2)

        def park():
            parked.set()
            if not resume.wait(10):
                errors.append("A was never resumed")

        def body(execution_deadline):
            _Clock.now += 0.3
            if park_in == "run":
                park()
            return "done"

        _Clock.now += 0.1
        if park_in == "before_lock":
            park()
        failure, _ = owner._run_client_read(deadline, body, lock=lock, record_lockwait=False)
        _Clock.now += 0.05
        return failure if failure is not None else {"status": "ok", "result": {}}

    owner._dispatch = dispatch

    def worker(method):
        try:
            _drive(owner, _req(method))
        except BaseException as exc:  # an exception in a worker thread must reach the test
            errors.append(f"{method}: {exc!r}")

    thread_a = threading.Thread(target=worker, args=("parked_a",), daemon=True)
    thread_b = threading.Thread(target=worker, args=("plain_b",), daemon=True)
    thread_a.start()
    try:
        assert parked.wait(10), "A never reached its park point"
        thread_b.start()
        thread_b.join(10)
        assert not thread_b.is_alive(), "B did not finish while A was parked"
    finally:
        resume.set()
    thread_a.join(10)
    assert not thread_a.is_alive(), "A did not finish after it was resumed"
    assert errors == []

    by_route = {r.getMessage().split("route ", 1)[1].split(",", 1)[0]: r.getMessage()
                for r in _slows(warn_log)}
    assert sorted(by_route) == ["parked_a", "plain_b"], [r.getMessage() for r in _owner_records(warn_log)]
    line_a, line_b = by_route["parked_a"], by_route["plain_b"]
    # A: B's 700 ms lands in the phase A parked in; every other phase is A's own
    expected_a = ({"read": 0, "before_lock": 800, "lock_wait": 200, "run": 300, "after_lock": 50, "send": 0}
                  if park_in == "before_lock" else
                  {"read": 0, "before_lock": 100, "lock_wait": 200, "run": 1000, "after_lock": 50, "send": 0})
    assert _cols(line_a) == expected_a, line_a
    assert _elapsed(line_a) == 1350
    _assert_sum(line_a)
    # B: the dispatch form, its own 700 ms, nothing of A's lock marks
    assert _cols(line_b) == {"read": 0, "dispatch": 700, "lock_wait": None, "run": None, "send": 0}, line_b
    assert "lock_wait n/a, run n/a" in line_b and "before_lock" not in line_b
    assert _elapsed(line_b) == 700
    _assert_sum(line_b)


# -- 6. the threshold --------------------------------------------------------------------------------


def test_6_fast_logs_nothing_500_logs_nothing_501_logs_one(owner, warn_log, clock, monkeypatch):
    assert eo.SLOW_REQUEST_LOG_MS == 500
    warn_log.set_level(logging.DEBUG, logger="engramd_owner")
    admitted = []
    real_admit = owner._slow_request_limiter.admit
    monkeypatch.setattr(owner._slow_request_limiter, "admit",
                        lambda *a, **k: (admitted.append(a), real_admit(*a, **k))[1])
    for spend in (0.0, 0.1, 0.5):
        _Clock.now = 1000.0
        _plain(owner, spend)
        _drive(owner, _req("ping"))
    assert _owner_records(warn_log) == []
    assert admitted == [], "below the threshold the limiter is not even called"
    _Clock.now = 1000.0
    _plain(owner, 0.501)
    _drive(owner, _req("ping"))
    assert len(_slows(warn_log)) == 1 and len(admitted) == 1
    assert _elapsed(_slows(warn_log)[0].getMessage()) == 501


# -- 7. snapshot --------------------------------------------------------------------------------------


def test_7a_a_slow_successful_snapshot_logs_nothing(owner, warn_log, clock):
    _plain(owner, 0.9)
    data = _drive(owner, _req("snapshot"))
    assert json.loads(data.decode())["status"] == "ok"
    assert _owner_records(warn_log) == []


def test_7b_a_failed_snapshot_still_gets_its_split(owner, warn_log, clock):
    _plain(owner, 0.9)
    _drive(owner, _req("snapshot"), send_error=BrokenPipeError())
    msg = _failures(warn_log)[0].getMessage()
    assert "route snapshot" in msg and "cause send_failed:BrokenPipeError" in msg
    assert "; split ms: read 0, dispatch 900, lock_wait n/a, run n/a, send 0" in msg, msg


# -- 8. the slow line's shape ----------------------------------------------------------------------------


def test_8_the_slow_line_is_a_warning_with_its_own_prefix(owner, warn_log, clock):
    _plain(owner, 0.7)
    _drive(owner, _req("ping"))
    recs = _owner_records(warn_log)
    assert len(recs) == 1
    rec = recs[0]
    msg = rec.getMessage()
    assert rec.levelno == logging.WARNING and rec.name == "engramd_owner"
    assert msg.startswith("request slow: route ping, elapsed 700 ms; split ms: ")
    assert not msg.startswith("request failed") and not msg.startswith("[engramd] ")
    assert not _failures(warn_log)


def test_8b_the_failure_line_keeps_its_text_and_args_up_to_the_deadline(owner, warn_log, clock):
    _plain(owner, 0.2)
    _drive(owner, _req("ping"), send_error=BrokenPipeError())
    rec = _failures(warn_log)[0]
    assert rec.getMessage().startswith(
        "request failed: route ping, cause send_failed:BrokenPipeError, elapsed 200 ms of a 5000 ms deadline; split ms: ")
    assert tuple(rec.args[:4]) == ("ping", "send_failed:BrokenPipeError", 200, 5000)


def test_8c_the_unexpected_and_secondary_exception_lines_are_unchanged(owner, warn_log):
    def boom(request, deadline):
        raise RuntimeError("boom")

    owner._dispatch = boom
    _drive(owner, _req("ping"))
    msgs = [r.getMessage() for r in _owner_records(warn_log)]
    assert msgs == ["unexpected exception in method ping (RuntimeError)"], msgs


def test_8d_a_handler_error_failure_line_carries_the_split(owner, warn_log):
    depth = 100000
    _drive(owner, b"[" * depth + b"]" * depth + b"\n")
    rec = _owner_records(warn_log)[0]
    msg = rec.getMessage()
    assert rec.levelno == logging.ERROR
    assert "cause handler_error:RecursionError" in msg and "ms deadline; split ms: read " in msg, msg
    assert "dispatch n/a, lock_wait n/a, run n/a, send n/a" in msg, msg


def _slow_reply(owner, reply, spend=0.7):
    """A dispatch that spends `spend` fake seconds and returns `reply`."""
    def dispatch(request, deadline):
        _Clock.now += spend
        return reply

    owner._dispatch = dispatch


def test_8e_a_slow_request_with_a_rejected_reply_gets_one_failure_line_and_no_slow_line(owner, warn_log, clock):
    _slow_reply(owner, {"status": "rejected", "reason": "busy", "detail": "d", "remedy": "r"})
    _drive(owner, _req("ping"))
    recs = _owner_records(warn_log)
    assert len(recs) == 1, [r.getMessage() for r in recs]
    assert not _slows(warn_log), "a request that already has a record gets no slow line"
    msg = _failures(warn_log)[0].getMessage()
    assert "route ping, cause rejected:busy, elapsed 700 ms of a 5000 ms deadline; split ms: " in msg, msg


def test_8f_control_the_same_slow_request_with_an_ok_reply_gets_one_slow_line_and_no_failure_line(owner, warn_log, clock):
    _slow_reply(owner, {"status": "ok", "result": {}})
    _drive(owner, _req("ping"))
    recs = _owner_records(warn_log)
    assert len(recs) == 1, [r.getMessage() for r in recs]
    assert len(_slows(warn_log)) == 1 and not _failures(warn_log)
    assert _elapsed(_slows(warn_log)[0].getMessage()) == 700


def test_8g_a_slow_request_whose_method_raises_gets_only_the_unexpected_exception_record(owner, warn_log, clock):
    def boom(request, deadline):
        _Clock.now += 0.7
        raise RuntimeError("boom")

    owner._dispatch = boom
    _drive(owner, _req("ping"))
    recs = _owner_records(warn_log)
    assert [r.getMessage() for r in recs] == ["unexpected exception in method ping (RuntimeError)"], \
        [r.getMessage() for r in recs]
    assert recs[0].levelno == logging.ERROR
    assert not _slows(warn_log) and not _failures(warn_log)


# -- 9. the slow limiter is its own -------------------------------------------------------------------------


def test_9_a_flood_of_slow_keys_does_not_evict_a_failure_key_or_its_count(owner, warn_log, clock):
    assert type(owner._slow_request_limiter) is eo._KeyedRateLimiter
    assert owner._slow_request_limiter is not owner._request_failure_limiter
    assert owner._slow_request_limiter.table is not owner._request_failure_limiter.table
    for _ in range(4):
        _drive(owner, b"{bad\n")
    key = ("<unparsed>", "malformed_request")
    assert key in owner._request_failure_log
    _plain(owner, 0.7)
    for i in range(eo.REQUEST_FAILURE_LOG_MAX_KEYS + 6):
        _Clock.now = 1000.0
        _drive(owner, _req(f"slowroute{i}"))
    assert len(_slows(warn_log)) == eo.REQUEST_FAILURE_LOG_MAX_KEYS + 6
    assert len(owner._slow_request_limiter.table) == eo.REQUEST_FAILURE_LOG_MAX_KEYS
    assert key in owner._request_failure_log and owner._request_failure_log[key][1] == 3
    _Clock.now = 1000.0 + eo.REQUEST_FAILURE_LOG_WINDOW + 1
    _drive(owner, b"{bad\n")
    assert _failures(warn_log)[-1].getMessage().endswith("; 3 suppressed in the previous window")


# -- 10. a failing split changes nothing on the wire -------------------------------------------------------------


def _boom(*a, **k):
    raise RuntimeError("split instrument died")


@pytest.mark.parametrize("what", ["clock", "usage", "getrusage"])
@pytest.mark.parametrize("kind", ["fast", "slow", "rejected"])
def test_10_a_raising_split_read_leaves_the_reply_bytes_identical(owner, warn_log, clock, monkeypatch, what, kind):
    if what == "getrusage" and not hasattr(eo.resource, "RUSAGE_THREAD"):
        pytest.skip("no RUSAGE_THREAD on this platform: the usage read goes through time.thread_time")
    real_dispatch = owner._dispatch

    def slow(request, deadline):
        _Clock.now += 0.7
        return real_dispatch(request, deadline)

    owner._dispatch = slow if kind == "slow" else real_dispatch
    request = _req("read", {"sql": 5, "args": []}) if kind == "rejected" else _req("ping")
    baseline = _drive(owner, request)
    assert baseline
    n_before = len(_owner_records(warn_log))
    assert n_before == (0 if kind == "fast" else 1)
    _Clock.now += eo.REQUEST_FAILURE_LOG_WINDOW + 1  # the limiter admits the same key again
    if what == "clock":
        monkeypatch.setattr(eo, "_split_clock", _boom)
    elif what == "usage":
        monkeypatch.setattr(eo, "_split_usage", _boom)
    else:
        monkeypatch.setattr(eo.resource, "getrusage", _boom)
    patched = _drive(owner, request)
    assert patched == baseline
    recs = _owner_records(warn_log)
    assert len(recs) == n_before + (0 if kind == "fast" else 1), [r.getMessage() for r in recs]
    if kind != "fast":
        last = recs[-1].getMessage()
        assert "; split n/a" in last, last
        assert last.startswith("request slow: " if kind == "slow" else "request failed: ")
        assert "suppressed" not in last.split("; split n/a")[0]


@pytest.mark.parametrize("k", [1, 2, 3, 4])
@pytest.mark.parametrize("path", ["read", "write"])
def test_10b_a_split_clock_that_dies_partway_leaves_the_reply_and_the_lock_alone(
        owner, warn_log, clock, monkeypatch, path, k):
    """`_RequestMarks` swallows every failure of its own clock reads. `lock_section_now` (write path) runs after
    the lock is taken and BEFORE the `try` whose `finally` releases it, so a leak from it would hold the lock
    for good. A read makes 3 split-clock calls, a write 4; k = 4 on the read path never dies (the control)."""
    lock = owner._client_read_lock if path == "read" else owner._owner_lock
    total = 3 if path == "read" else 4

    def dispatch(request, deadline):
        _Clock.now += 0.7
        if path == "read":
            failure, _ = owner._run_client_read(deadline, lambda execution_deadline: "done")
            return failure if failure is not None else {"status": "ok", "result": {}}
        return owner._owner_write("split_probe", deadline, _Guard,
                                  lambda conn, guard: {"status": "ok", "result": {}})

    owner._dispatch = dispatch
    real_clock = eo._split_clock
    seen = {"calls": 0, "raised": 0, "die_from": None}

    def counting_clock():
        seen["calls"] += 1
        if seen["die_from"] is not None and seen["calls"] >= seen["die_from"]:
            seen["raised"] += 1
            raise RuntimeError("split clock died")
        return real_clock()

    monkeypatch.setattr(eo, "_split_clock", counting_clock)

    baseline = _drive(owner, _req("ping"))
    assert json.loads(baseline)["status"] == "ok", baseline
    assert seen["calls"] == total and seen["raised"] == 0, seen
    assert len(_owner_records(warn_log)) == 1 and len(_slows(warn_log)) == 1
    assert "; split n/a" not in _slows(warn_log)[0].getMessage()

    _Clock.now += eo.REQUEST_FAILURE_LOG_WINDOW + 1  # the limiter admits the same key again
    seen.update(calls=0, raised=0, die_from=k)
    patched = _drive(owner, _req("ping"))

    got_lock = lock.acquire(timeout=0.5)
    if got_lock:
        lock.release()
    else:
        # release the leaked lock BEFORE failing, or the fixture's `owner.stop()` would hang on it
        lock.release()
        pytest.fail(f"the {path} lock is still held after a request whose split clock died from call {k}")
    # Where the lock section's own read died (write, k <= 2) no section was marked, so `lock_released` has
    # nothing to close and makes no read: that request makes one call fewer.
    expected_calls = total - 1 if (path == "write" and k <= 2) else total
    assert seen["calls"] == expected_calls, seen
    assert seen["raised"] == max(0, expected_calls - k + 1), seen
    assert patched == baseline
    recs = _owner_records(warn_log)
    assert len(recs) == 2 and len(_slows(warn_log)) == 2, [r.getMessage() for r in recs]
    last = _slows(warn_log)[-1].getMessage()
    if k <= total:
        assert "; split n/a" in last, last
    else:
        assert "; split n/a" not in last and "; split ms: " in last, last


# -- 11. the thread figures ---------------------------------------------------------------------------------------


def test_11a_without_rusage_thread_cpu_is_a_number_and_blocks_and_switches_are_na(owner, warn_log, monkeypatch):
    monkeypatch.delattr(eo.resource, "RUSAGE_THREAD", raising=False)
    ticks = [5.0, 5.25]

    class _TT(_TimeView):
        calls = 0

        def thread_time(self):
            _TT.calls += 1
            return ticks[min(_TT.calls - 1, len(ticks) - 1)]

        @staticmethod
        def monotonic():
            return time.monotonic()

    monkeypatch.setattr(eo, "time", _TT())
    _drive(owner, b"{bad\n")
    msg = _failures(warn_log)[0].getMessage()
    assert "; thread: cpu 250 ms, blocks n/a, switches n/a" in msg, msg


def test_11b_with_rusage_thread_the_figures_are_deltas_of_two_reads(owner, warn_log, monkeypatch):
    class _RU:
        def __init__(self, ut, st, blocks, vol, invol):
            self.ru_utime, self.ru_stime, self.ru_inblock = ut, st, blocks
            self.ru_nvcsw, self.ru_nivcsw = vol, invol

    reads = [_RU(1.0, 0.5, 10, 100, 5), _RU(1.03, 0.52, 17, 103, 7)]
    seen = []

    def fake_getrusage(who):
        seen.append(who)
        return reads[min(len(seen) - 1, len(reads) - 1)]

    monkeypatch.setattr(eo.resource, "RUSAGE_THREAD", 1, raising=False)
    monkeypatch.setattr(eo.resource, "getrusage", fake_getrusage)
    _drive(owner, b"{bad\n")
    msg = _failures(warn_log)[0].getMessage()
    assert "; thread: cpu 50 ms, blocks 7, switches 3 voluntary 2 involuntary" in msg, msg
    assert seen == [1, 1], "two reads of RUSAGE_THREAD, nothing else"


def test_11c_a_real_failure_line_prints_the_thread_part_after_the_columns(owner, warn_log):
    _drive(owner, b"{bad\n")
    msg = _failures(warn_log)[0].getMessage()
    assert re.search(r"; split ms: [^;]*; thread: cpu \d+ ms, blocks (\d+|n/a), switches (\d+ voluntary \d+ involuntary|n/a)$",
                     msg), msg


# -- 12. privacy ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("variant", ["slow_ping", "failed_read"])
def test_12_no_params_sql_or_request_id_reaches_any_record(owner, warn_log, clock, variant):
    sql = f"SELECT '{SENTINEL}' FROM nodes WHERE id = ?"
    params = {"sql": sql, "args": [SENTINEL], "note": SENTINEL}
    if variant == "slow_ping":
        _drive(owner, _req("ping", params, request_id=REQUEST_ID),
               conn_factory=lambda srv: _PhaseConn(srv, send_adv=0.7))
        assert len(_slows(warn_log)) == 1
    else:
        _drive(owner, _req("read", params, request_id=REQUEST_ID), send_error=BrokenPipeError())
        assert len(_failures(warn_log)) == 1
    for rec in warn_log.records:
        blob = _text(rec)
        assert SENTINEL not in blob and REQUEST_ID not in blob


# -- 13. rate limit and the tail -----------------------------------------------------------------------------------------


def test_13_a_slow_line_repeated_in_the_window_logs_once_and_the_next_carries_the_count_after_the_split(
        owner, warn_log, clock):
    for _ in range(3):
        _Clock.now = 1000.0
        _plain(owner, 0.7)
        _drive(owner, _req("ping"))
    assert len(_slows(warn_log)) == 1
    assert "suppressed" not in _slows(warn_log)[0].getMessage()
    _Clock.now = 1000.0 + eo.REQUEST_FAILURE_LOG_WINDOW + 1
    _plain(owner, 0.7)
    _drive(owner, _req("ping"))
    recs = _slows(warn_log)
    assert len(recs) == 2
    msg = recs[1].getMessage()
    assert msg.endswith("; 2 suppressed in the previous window"), msg
    assert msg.index("; split ms:") < msg.index("; thread:") < msg.index("; 2 suppressed")


def test_13b_the_failure_tail_still_comes_after_the_split(owner, warn_log, clock):
    for _ in range(3):
        _drive(owner, b"{bad\n")
    _Clock.now += eo.REQUEST_FAILURE_LOG_WINDOW + 1
    _drive(owner, b"{bad\n")
    msg = _failures(warn_log)[1].getMessage()
    assert msg.endswith("; 2 suppressed in the previous window"), msg
    assert msg.index("ms deadline; split") < msg.index("; 2 suppressed")


# -- 14. nested and repeated lock sections ----------------------------------------------------------------------------------


def test_14_a_nested_and_a_repeated_lock_section_still_sum_to_elapsed(owner, warn_log, clock):
    def dispatch(request, deadline):
        _Clock.now += 0.011  # before the first lock

        def inner_body(d):
            _Clock.now += 0.4
            return None

        def outer_body(d):
            _Clock.now += 0.2
            owner._run_client_read(deadline, inner_body, lock=_FakeLock(0.3), record_lockwait=False)  # nested
            _Clock.now += 0.05
            return None

        owner._run_client_read(deadline, outer_body, lock=_FakeLock(0.1), record_lockwait=False)
        _Clock.now += 0.06  # between the sections
        owner._run_client_read(deadline, lambda d: _bump(0.08), lock=_FakeLock(0.07), record_lockwait=False)
        _Clock.now += 0.09
        return {"status": "ok", "result": {}}

    def _bump(seconds):
        _Clock.now += seconds

    owner._dispatch = dispatch
    _drive(owner, _req("ping"))
    msg = _slows(warn_log)[0].getMessage()
    cols = _cols(msg)
    # lock_wait: the outer waits only (0.1 + 0.07); the nested wait is inside the outer's run.
    # run: outer 0.2 + 0.3 + 0.4 + 0.05, then 0.08. after_lock: 0.06 + 0.09.
    assert (cols["before_lock"], cols["lock_wait"], cols["run"], cols["after_lock"]) == (11, 170, 1030, 150), msg
    _assert_sum(msg)
