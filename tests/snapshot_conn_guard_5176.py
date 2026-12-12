"""engram#5176: close what the snapshot 5100 tests open, and report the leak at teardown.

Two parts, one module, used by the five `tests/test_snapshot_*_5100.py` files only:

* `track(conn)` registers a connection with the running test's closer. The helpers those files
  share call it, so a test that takes a connection from `_make_store`, `_index` or `_owner`
  closes it at teardown, including when the test failed.
* `snapshot_conn_guard`, an autouse fixture each of the five files imports, runs the closer and
  then scans this process's open file descriptors for `-wal` / `-shm` files under the test's
  `tmp_path`. A fd still held there is a leaked sqlite connection, and the test errors at
  teardown naming it.

Contract of the guard:

* C-a: a tracked connection is closed at teardown, even if the test failed.
* C-b: a `close()` that raises fails the test at teardown, on every platform, including one
  without `/proc/self/fd`.
* C-c: a -wal/-shm fd still open under the test's `tmp_path` after the closer ran fails the test
  at teardown.
* C-d: the scan never reports zero when it cannot look: with no fd directory it raises
  `FdScanUnavailable`.
* C-e: when the scan cannot run, the guard warns once per process with the reason (a
  `pytest.PytestWarning`, shown in pytest's default warnings summary); it never skips and never
  stays silent.
* C-f: the guard never calls `gc.collect()` (a collect would close a leaked connection and hide
  the leak).

Why the scan, and why it reads descriptors rather than connections: `engram_walguard` matches
held descriptors by path, so a connection a passed test left open (until the garbage collector
ran) made a later test's `tmp_path` collide with it and the product refuse, correctly, with
`displaced`. The test-isolation defect is the open descriptor, so the check looks at it.
The check never calls `gc.collect()`: collecting would hide the leak it exists to report.
"""

from __future__ import annotations

import os
import warnings

import pytest

FD_DIR = "/proc/self/fd"
_SUFFIXES = ("-wal", "-shm")
_DELETED = " (deleted)"


class FdScanUnavailable(RuntimeError):
    """The platform has no per-process fd directory: the scan cannot see anything."""


def open_wal_shm_fds(root, fd_dir=FD_DIR):
    """The `-wal` / `-shm` targets this process holds open under `root`, as sorted strings.

    Raises `FdScanUnavailable` when `fd_dir` is absent: an empty list must mean "looked and found
    none", never "could not look".
    """
    if not os.path.isdir(fd_dir):
        raise FdScanUnavailable(f"{fd_dir} is absent on this platform; the open-fd scan cannot run")
    base = os.path.realpath(str(root)).rstrip(os.sep) + os.sep
    found = []
    for name in os.listdir(fd_dir):
        try:
            target = os.readlink(os.path.join(fd_dir, name))
        except OSError:  # the fd closed between listdir and readlink, or is the listdir's own
            continue
        if target.endswith(_DELETED):
            target = target[: -len(_DELETED)]
        if target.startswith(base) and target.endswith(_SUFFIXES):
            found.append(target)
    return sorted(found)


class _Closer:
    def __init__(self):
        self._conns = []

    def add(self, conn):
        self._conns.append(conn)
        return conn

    def close_all(self):
        conns, self._conns = self._conns, []
        errors = []
        for conn in reversed(conns):
            try:
                conn.close()
            except Exception as exc:  # keep closing the rest; report after
                errors.append(f"{type(exc).__name__}: {exc}")
        return errors


_current = None
_warned_scan_unavailable = False


def track(conn):
    """Register `conn` with the running test's closer; returns it. Needs the guard fixture."""
    if _current is None:
        raise RuntimeError("track() called outside a test that has the snapshot_conn_guard fixture")
    return _current.add(conn)


@pytest.fixture(autouse=True)
def snapshot_conn_guard(tmp_path):
    """Close every tracked connection, then fail the test if a -wal/-shm fd under tmp_path is held."""
    global _current, _warned_scan_unavailable
    closer = _current = _Closer()
    try:
        yield closer
    finally:
        _current = None
        close_errors = closer.close_all()
    assert not close_errors, f"closing tracked connections raised: {close_errors}"
    try:
        leaked = open_wal_shm_fds(tmp_path)
    except FdScanUnavailable as exc:
        if not _warned_scan_unavailable:
            _warned_scan_unavailable = True
            warnings.warn(f"snapshot connection-leak check not run: {exc}", pytest.PytestWarning)
        return
    assert not leaked, (
        f"{len(leaked)} sqlite -wal/-shm fd(s) still open under this test's tmp_path after the "
        "closer ran (a leaked connection):\n  " + "\n  ".join(leaked))
