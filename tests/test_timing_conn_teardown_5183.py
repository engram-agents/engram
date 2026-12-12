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

The fd checks read /proc/self/fd, so they run on Linux only; elsewhere the cells assert the globals
only (each says so in its docstring).
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import _close_server_timing_conn  # noqa: E402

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


def _open_and_write(srv):
    """Open the cached timing connection on core.DATA_DIR and write one row (WAL files exist)."""
    with srv._timing_conn_lock:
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

    def _holder():
        with srv._timing_conn_lock:
            held.set()
            release.wait(10)

    t = threading.Thread(target=_holder, daemon=True)
    t.start()
    assert held.wait(5)
    try:
        t0 = time.monotonic()
        with pytest.warns(UserWarning) as rec:
            status = _close_server_timing_conn("tests/x.py::c4-node", lock_wait_s=0.2)
        elapsed = time.monotonic() - t0
    finally:
        release.set()
        t.join(5)
    assert status == "lock_busy"
    assert elapsed < 1.0, elapsed
    assert srv._timing_conn is fake and srv._timing_conn_path == "/some/path"
    assert _Fake.closed is False
    assert len([w for w in rec if issubclass(w.category, UserWarning)]) == 1
    err = capsys.readouterr().err
    assert err.count("tests/x.py::c4-node") == 1 and "[conftest]" in err


def test_c5_reopen_after_close_works(home):
    srv = _srv()
    _open_and_write(srv)
    assert _close_server_timing_conn("c5") == "closed"
    with srv._timing_conn_lock:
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
