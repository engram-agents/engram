"""#5183: the server's cached tool-timing connection is closed at test teardown.

`server._get_timing_conn()` caches ONE module-global sqlite connection (`_timing_conn`, keyed by
`_timing_conn_path`) and closes it only when a later call resolves a different path. Right in
production; in the suite a test's `tool_timing.db` connection (and its -wal/-shm descriptors) then
outlives the test that opened it on its own tmp_path.

The fix is in tests/conftest.py: `_close_server_timing_conn(nodeid, *, lock_wait_s=2.0)` plus the
autouse fixture `_close_server_timing_conn_after_test` that calls it after every test. Contract of
the helper (written before the implementation; these cells were red on the base):

  C1  a cached connection is closed, BOTH globals are cleared, status "closed", and (Linux) no fd
      resolves under the test's tmp_path afterwards
  C2  "absent" when the server module is not imported (the helper never imports it), "none" when it
      is imported but nothing is cached
  C3  a close() that raises: the helper does not raise, status is "closed", both globals cleared
  C4  the lock is held by another thread: "lock_busy" within the bound (never hangs), the connection
      is NOT closed, one stderr line names the nodeid, one UserWarning is emitted
  C5  after a close, `_get_timing_conn()` hands back a working connection again
  C6  wiring, end to end: an ordered pair. pytest runs a file's tests in definition order, so
      `test_c6a_leaves_conn_open` runs first and deliberately leaves its connection open; then
      `test_c6b_next_test_finds_it_closed` proves the autouse fixture closed it between the tests.
  C7  the busy-lock warning is raised OUTSIDE any try: under warnings-as-errors it propagates
      (UserWarning), with the connection still set and the lock free afterwards
  C8  "none" never takes the lock: another thread holds it, nothing is cached, the helper returns
      "none" at once with no warning
  C9  a module with no `_timing_conn_lock` attribute is handled lock-free (closed, no AttributeError)
  C10 re-check under the lock: a connection cleared by another thread between the pre-check and the
      lock yields "none" (not "closed"), and the lock is released exactly once
  C11 the fixture closes AFTER the test body, not before: the fixture's generator is driven by hand
      (setup half, then teardown half). After the setup half the connection is still set and
      usable; after the teardown half both globals are None. The C6 pair alone cannot tell "closed
      after test A" from "closed before test B", so a fixture that calls the helper before its yield
      survives every other cell; it would still miss a guard that scans at the leaking test's own
      teardown, and the last test of a run.

Every lock this file takes is taken with a timeout and asserted, so a helper that never releases the
lock turns the cells red instead of hanging the file. C1 also checks, from a DIFFERENT thread, that
the lock is free after a close (a same-thread check would pass on a lock that was never released if
it were reentrant).

The fd checks read /proc/self/fd, so they run on Linux only; elsewhere the cells assert the globals
only (each says so in its docstring).
"""

from __future__ import annotations

import os
import contextlib
import sys
import threading
import time
import types
import warnings
from pathlib import Path

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import (  # noqa: E402
    _close_server_timing_conn,
    _close_server_timing_conn_after_test,
    _close_timing_conn_of,
)

_SRC_ENGRAM = str(Path(__file__).resolve().parent.parent / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)

import server  # noqa: E402,F401  (make sure it is imported; each cell re-reads sys.modules)

_HAS_PROC_FD = os.path.isdir("/proc/self/fd")

# Where C6a left its tmp_path for C6b (module-level on purpose: the pair crosses two tests).
_C6_PATH: dict = {}


def _srv():
    """The server module currently in sys.modules (other tests may swap it)."""
    return sys.modules["server"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Reroute core.DATA_DIR to tmp_path, as the existing timing tests do; restore after."""
    srv = _srv()
    core = srv.core
    before = core.DATA_DIR
    core._configure_paths(tmp_path)
    try:
        yield tmp_path
    finally:
        core._configure_paths(before)


@contextlib.contextmanager
def _locked(srv, timeout=3.0):
    """Take the server's timing lock with a bound; fail (not hang) when it cannot be taken."""
    got = srv._timing_conn_lock.acquire(timeout=timeout)
    assert got, f"server._timing_conn_lock not acquirable within {timeout}s (leaked by the helper?)"
    try:
        yield
    finally:
        srv._timing_conn_lock.release()


def _lock_free_from_other_thread(srv, timeout=1.0) -> bool:
    """True when a DIFFERENT thread can take (and release) the lock within `timeout`."""
    res = []

    def _try():
        ok = srv._timing_conn_lock.acquire(timeout=timeout)
        res.append(ok)
        if ok:
            srv._timing_conn_lock.release()

    th = threading.Thread(target=_try, daemon=True)
    th.start()
    th.join(timeout + 3)
    return bool(res and res[0])


def _hold_lock(srv, held, release, holder_exc=None, wait=30):
    """Holder-thread body: take the lock (bounded), signal `held`, wait for `release`."""
    got = False
    try:
        got = srv._timing_conn_lock.acquire(timeout=5)
        if got:
            held.set()
            release.wait(wait)
    except BaseException as e:  # pragma: no cover
        if holder_exc is not None:
            holder_exc.append(e)
    finally:
        if got:
            srv._timing_conn_lock.release()


def _open_and_write(srv):
    """Open the cached timing connection on core.DATA_DIR and write one row (WAL files exist)."""
    with _locked(srv):
        conn = srv._get_timing_conn()
        conn.execute(
            "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) "
            "VALUES ('2026-01-01T00:00:00', 'x', 1, 'ok', 0)")
        conn.commit()
    return conn


def _fds_under(root) -> list:
    base = os.path.realpath(str(root)).rstrip(os.sep) + os.sep
    out = []
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(os.path.join("/proc/self/fd", name))
        except OSError:
            continue
        if target.endswith(" (deleted)"):
            target = target[: -len(" (deleted)")]
        if target.startswith(base):
            out.append(target)
    return sorted(out)


def test_c1_closed_path_closes_conn_and_clears_both_globals(home):
    """C1. Linux: also no fd under tmp_path. Elsewhere: the globals only."""
    srv = _srv()
    _open_and_write(srv)
    assert srv._timing_conn is not None and srv._timing_conn_path is not None
    if _HAS_PROC_FD:
        assert _fds_under(home), "precondition: the open connection holds fds under tmp_path"
    assert _close_server_timing_conn("c1") == "closed"
    assert srv._timing_conn is None
    assert srv._timing_conn_path is None
    assert _lock_free_from_other_thread(srv), "the lock must be released after a close"
    if _HAS_PROC_FD:
        assert _fds_under(home) == []


def test_c2_absent_when_server_not_imported_and_never_imports(monkeypatch):
    srv = _srv()
    monkeypatch.delitem(sys.modules, "server")
    assert _close_server_timing_conn("c2-absent") == "absent"
    assert "server" not in sys.modules  # the helper did not import it
    monkeypatch.setitem(sys.modules, "server", srv)


def test_c2_none_when_nothing_is_cached(monkeypatch):
    srv = _srv()
    monkeypatch.setattr(srv, "_timing_conn", None)
    monkeypatch.setattr(srv, "_timing_conn_path", "/untouched/path")
    assert _close_server_timing_conn("c2-none") == "none"
    assert srv._timing_conn_path == "/untouched/path"  # nothing touched


def test_c3_close_raises_is_swallowed_and_globals_still_cleared(monkeypatch):
    srv = _srv()

    class _Boom:
        def close(self):
            raise RuntimeError("close failed")

    monkeypatch.setattr(srv, "_timing_conn", _Boom())
    monkeypatch.setattr(srv, "_timing_conn_path", "/some/path")
    assert _close_server_timing_conn("c3") == "closed"  # did not raise
    assert srv._timing_conn is None
    assert srv._timing_conn_path is None


def test_c4_lock_busy_never_hangs_and_does_not_close(monkeypatch, capsys):
    srv = _srv()

    class _Fake:
        closed = False

        def close(self):
            _Fake.closed = True

    fake = _Fake()
    monkeypatch.setattr(srv, "_timing_conn", fake)
    monkeypatch.setattr(srv, "_timing_conn_path", "/some/path")
    held, release = threading.Event(), threading.Event()

    t = threading.Thread(target=_hold_lock, args=(srv, held, release), daemon=True)
    t.start()
    assert held.wait(5)
    out = {}

    def _call():
        # Its own thread, so a helper that blocks forever (a plain acquire()) cannot hang
        # the suite: the test joins with a timeout and fails on it.
        t0 = time.monotonic()
        with warnings.catch_warnings(record=True) as rec:
            warnings.simplefilter("always")
            out["status"] = _close_server_timing_conn("tests/x.py::c4-node", lock_wait_s=0.2)
        out["elapsed"] = time.monotonic() - t0
        out["rec"] = rec

    caller = threading.Thread(target=_call, daemon=True)
    try:
        caller.start()
        caller.join(2.0)
        assert not caller.is_alive(), "helper did not return within 2.0 s (blocking acquire?)"
    finally:
        release.set()  # also frees a blocked caller, so no thread outlives the test
        caller.join(5)
        t.join(5)
    assert out["status"] == "lock_busy"
    assert out["elapsed"] < 2.0, out["elapsed"]
    assert srv._timing_conn is fake and srv._timing_conn_path == "/some/path"
    assert _Fake.closed is False
    assert len([w for w in out["rec"] if issubclass(w.category, UserWarning)]) == 1
    err = capsys.readouterr().err
    assert err.count("tests/x.py::c4-node") == 1 and "[conftest]" in err


def test_c7_warning_is_raised_outside_any_try_after_state_handling(monkeypatch):
    """C7. Under warnings-as-errors the busy-lock UserWarning must PROPAGATE out of the helper
    (it is emitted outside any try), and by then the state handling is done: the connection is
    still set (not closed) and the lock is released by its holder normally."""
    srv = _srv()

    class _Fake:
        closed = False

        def close(self):
            _Fake.closed = True

    fake = _Fake()
    monkeypatch.setattr(srv, "_timing_conn", fake)
    monkeypatch.setattr(srv, "_timing_conn_path", "/some/path")
    held, release = threading.Event(), threading.Event()
    holder_exc = []

    t = threading.Thread(
        target=_hold_lock, args=(srv, held, release, holder_exc, 5), daemon=True)
    t.start()
    assert held.wait(5)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with pytest.raises(UserWarning):
                _close_server_timing_conn("tests/x.py::c7-node", lock_wait_s=0.2)
    finally:
        release.set()
        t.join(5)
    assert not t.is_alive() and holder_exc == []
    assert srv._timing_conn is fake and srv._timing_conn_path == "/some/path"
    assert _Fake.closed is False
    assert _lock_free_from_other_thread(srv), "lock must be free after the holder exits"


def test_c8_none_does_not_take_the_lock(monkeypatch):
    srv = _srv()
    monkeypatch.setattr(srv, "_timing_conn", None)
    held, release = threading.Event(), threading.Event()
    t = threading.Thread(target=_hold_lock, args=(srv, held, release, None, 10), daemon=True)
    t.start()
    assert held.wait(5)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            t0 = time.monotonic()
            status = _close_server_timing_conn("c8", lock_wait_s=0.5)
            elapsed = time.monotonic() - t0
    finally:
        release.set()
        t.join(5)
    assert status == "none"
    assert elapsed < 0.25, elapsed


def test_c9_module_without_lock_attribute_is_handled_lock_free():
    calls = []

    class _Conn:
        def close(self):
            calls.append("close")

    mod = types.SimpleNamespace(_timing_conn=_Conn(), _timing_conn_path="x")
    assert not hasattr(mod, "_timing_conn_lock")
    assert _close_timing_conn_of(mod, "c9") == "closed"
    assert calls == ["close"]
    assert mod._timing_conn is None and mod._timing_conn_path is None


def test_c10_recheck_under_the_lock_returns_none_when_cleared_meanwhile():
    events = []

    class _Lock:
        def acquire(self, timeout=None):
            mod._timing_conn = None  # another thread clears it just before we get the lock
            events.append("acquire")
            return True

        def release(self):
            events.append("release")

    class _Conn:
        def close(self):  # pragma: no cover
            events.append("close")

    mod = types.SimpleNamespace(
        _timing_conn=_Conn(), _timing_conn_path="x", _timing_conn_lock=_Lock())
    assert _close_timing_conn_of(mod, "c10") == "none"
    assert events == ["acquire", "release"]


def test_c5_reopen_after_close_works(home):
    srv = _srv()
    _open_and_write(srv)
    assert _close_server_timing_conn("c5") == "closed"
    with _locked(srv):
        conn = srv._get_timing_conn()
        conn.execute("SELECT 1").fetchone()
    assert srv._timing_conn is conn
    # the autouse teardown closes this one; nothing to do here


def test_c6a_leaves_conn_open(tmp_path):
    """C6 part 1 (runs first: definition order). Deliberately does NOT close, and does NOT restore
    core.DATA_DIR before ending: the autouse fixture must do the closing."""
    srv = _srv()
    core = srv.core
    before = core.DATA_DIR
    core._configure_paths(tmp_path)
    try:
        _open_and_write(srv)
    finally:
        core._configure_paths(before)
    _C6_PATH["p"] = tmp_path
    assert srv._timing_conn is not None


def test_c6b_next_test_finds_it_closed():
    """C6 part 2. Needs C6a to have run just before (same file, definition order).
    Linux: no fd under C6a's tmp_path. Elsewhere: the global only."""
    assert "p" in _C6_PATH, "test_c6a_leaves_conn_open must run immediately before this test"
    assert _srv()._timing_conn is None
    if _HAS_PROC_FD:
        assert _fds_under(_C6_PATH["p"]) == []


def test_c11_fixture_closes_after_the_test_body_not_before(home):
    """C11. Drive the autouse fixture's generator by hand: nothing is closed by the setup half
    (the test body would still need the connection); the teardown half closes it."""
    fn = getattr(_close_server_timing_conn_after_test, "__wrapped__", None)
    if fn is None:
        fn = _close_server_timing_conn_after_test.__pytest_wrapped__.obj
    srv = _srv()
    _open_and_write(srv)
    assert srv._timing_conn is not None and srv._timing_conn_path is not None
    fake_request = types.SimpleNamespace(node=types.SimpleNamespace(nodeid="tests/x.py::c11-node"))
    gen = fn(fake_request)
    next(gen)  # the setup half: up to the yield
    assert srv._timing_conn is not None, "the setup half closed the connection (helper before yield?)"
    assert srv._timing_conn_path is not None
    with _locked(srv):
        assert srv._timing_conn.execute("select 1").fetchone() == (1,)
    try:
        next(gen)  # the teardown half
    except StopIteration:
        pass
    else:
        pytest.fail("the fixture yielded more than once")
    assert srv._timing_conn is None
    assert srv._timing_conn_path is None
