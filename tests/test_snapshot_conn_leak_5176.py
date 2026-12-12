"""engram#5176 contract cells for the snapshot-test connection-leak check (written before it).

C1  A leak reports itself: an unclosed WAL connection with a write, held by a reference, makes
    the scan report it (count >= 1, naming the -wal/-shm targets).
C2  The scan cannot read zero by looking at nothing: without a per-process fd directory it raises;
    it never returns an empty list. The fixture then warns once per process and never skips.
C3  Clean is zero: after the planted connection is closed the same scan reports 0.
C4  Scope: fds outside the root, and non-wal/shm fds inside it, are not counted.
    (The discriminating control, the helper's closer removed and the s4 cells erroring through
    this check, is a mutation of a helper in test_snapshot_stats_5100.py, reported in the PR.)
C5  (C-f) The guard never calls gc.collect(): a connection held only by a reference cycle is
    still found at teardown.
C6  (C-b) A close() that raises errors the test at teardown even when the fd scan cannot run.
C7  (C-e) With no fd directory every test passes, none is skipped, and the default output holds
    the "check not run" warning exactly once.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import snapshot_conn_guard_5176 as guard  # noqa: E402


def _plant(root, name="x.db"):
    con = sqlite3.connect(str(Path(root) / name))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS t (a)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    return con


@pytest.mark.skipif(not os.path.isdir(guard.FD_DIR), reason="needs /proc/self/fd")
def test_c1_an_unclosed_wal_connection_is_reported_and_c3_clean_is_zero(tmp_path):
    con = _plant(tmp_path)
    try:
        leaked = guard.open_wal_shm_fds(tmp_path)
        assert len(leaked) >= 1  # the instrument sees the planted connection
        assert all(p.startswith(str(tmp_path.resolve())) for p in leaked)
        assert any(p.endswith("-wal") for p in leaked) and any(p.endswith("-shm") for p in leaked)
    finally:
        con.close()
    assert guard.open_wal_shm_fds(tmp_path) == []  # C3


@pytest.mark.skipif(not os.path.isdir(guard.FD_DIR), reason="needs /proc/self/fd")
def test_c1_a_deleted_directory_does_not_hide_the_leak(tmp_path):
    d = tmp_path / "gone"
    d.mkdir()
    con = _plant(d)
    try:
        for p in d.iterdir():
            p.unlink()
        d.rmdir()
        leaked = guard.open_wal_shm_fds(tmp_path)
        assert len(leaked) >= 1 and all(p.startswith(str(tmp_path.resolve())) for p in leaked)
    finally:
        con.close()
    assert guard.open_wal_shm_fds(tmp_path) == []


def test_c2_without_an_fd_directory_the_scan_raises_rather_than_reading_zero(tmp_path):
    with pytest.raises(guard.FdScanUnavailable, match="absent"):
        guard.open_wal_shm_fds(tmp_path, fd_dir=str(tmp_path / "no-such-proc-dir"))


@pytest.mark.skipif(not os.path.isdir(guard.FD_DIR), reason="needs /proc/self/fd")
def test_c4_the_scan_is_scoped_by_path_and_by_suffix(tmp_path):
    inside = tmp_path / "in"
    outside = tmp_path / "out"
    inside.mkdir()
    outside.mkdir()
    con = _plant(outside)
    plain = open(inside / "plain.txt", "w")
    try:
        assert guard.open_wal_shm_fds(inside) == []  # the WAL fds sit outside `inside`
        assert guard.open_wal_shm_fds(outside) != []
    finally:
        plain.close()
        con.close()


_INNER = """
import sqlite3
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: F401
KEEP = []


def _write(c):
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t (a)")
    c.execute("INSERT INTO t VALUES (1)")
    c.commit()
    KEEP.append(c)


def test_leaks(tmp_path):
    _write(sqlite3.connect(str(tmp_path / "x.db")))


def test_tracked_is_closed(tmp_path):
    _write(track(sqlite3.connect(str(tmp_path / "y.db"))))
"""


@pytest.mark.skipif(not os.path.isdir(guard.FD_DIR), reason="needs /proc/self/fd")
def test_the_guard_fixture_errors_a_test_that_leaks_and_passes_one_that_tracks(tmp_path):
    work = tmp_path / "inner"
    work.mkdir()
    (work / "test_inner.py").write_text(_INNER)
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent))
    env.pop("PYTEST_ADDOPTS", None)  # an exported value must not change the child invocation
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(work),
         "-c", os.devnull, str(work / "test_inner.py")],
        capture_output=True, text=True, env=env, cwd=str(work))
    assert "2 passed, 1 error" in out.stdout, out.stdout + out.stderr
    assert "sqlite -wal/-shm fd(s) still open" in out.stdout


def _run_child(tmp_path, source, extra_args=()):
    work = tmp_path / "inner"
    work.mkdir()
    (work / "test_inner.py").write_text(source)
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parent))
    env.pop("PYTEST_ADDOPTS", None)  # an exported value must not change the child invocation
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(work),
         "-c", os.devnull, *extra_args, str(work / "test_inner.py")],
        capture_output=True, text=True, env=env, cwd=str(work))


# The guard calls `open_wal_shm_fds(tmp_path)` through its module global, so a planted file makes
# the scan unavailable by wrapping that global with a fd directory that does not exist.
_NO_FD_DIR = """
import snapshot_conn_guard_5176 as guard
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: F401

_real = guard.open_wal_shm_fds
guard.open_wal_shm_fds = lambda root: _real(root, fd_dir="/no/such/fd/dir")
"""

_GC_CYCLE = """
import gc
import sqlite3
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: F401


class Holder:
    def __init__(self, con):
        self.me = self
        self.con = con


def teardown_module(module):
    gc.enable()


def test_cycle_leak(tmp_path):
    # Assumes pytest does not call gc.collect() between this body and fixture teardown (true for the
    # pytest in this venv). A pytest that collects per test would fail this cell with no guard defect.
    gc.disable()
    con = sqlite3.connect(str(tmp_path / "x.db"))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t (a)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    holder = Holder(con)
    del con, holder  # only the self-referencing cycle keeps the connection alive
"""


@pytest.mark.skipif(not os.path.isdir(guard.FD_DIR), reason="needs /proc/self/fd")
def test_c5_a_connection_held_only_by_a_reference_cycle_is_still_reported(tmp_path):
    out = _run_child(tmp_path, _GC_CYCLE)
    assert "1 passed, 1 error" in out.stdout, out.stdout + out.stderr
    assert "sqlite -wal/-shm fd(s) still open" in out.stdout


_CLOSE_RAISES = _NO_FD_DIR + """

class Bad:
    def close(self):
        raise OSError("close boom")


def test_close_raises(tmp_path):
    track(Bad())
"""


def test_c6_a_close_that_raises_errors_the_test_even_without_an_fd_directory(tmp_path):
    out = _run_child(tmp_path, _CLOSE_RAISES)
    assert "1 passed, 1 error" in out.stdout, out.stdout + out.stderr
    assert "closing tracked connections raised" in out.stdout
    assert "close boom" in out.stdout


_TWO_PASSING = _NO_FD_DIR + """

def test_one():
    pass


def test_two():
    pass


def test_three():
    pass
"""


def test_c7_without_an_fd_directory_tests_pass_unskipped_and_the_warning_shows_once(tmp_path):
    """C-e: with the scan unavailable, three tests pass, none is skipped, the warning shows once.

    Two bounds on "exactly once". (1) It is measured under pytest's default warning flags: the
    child runs `python -m pytest -q -p no:cacheprovider --rootdir <dir> -c /dev/null <file>`,
    with no `-rs`, no `-W` and no `--disable-warnings`. Under `--disable-warnings` or
    `-p no:warnings` the warning is not printed, and under `-W error` it becomes a failure;
    both directions are safe, but this cell says nothing about them. (2) The count is once per
    pytest process: under pytest-xdist it would be once per worker, not once per run.
    The child's environment drops `PYTEST_ADDOPTS`, so an exported value cannot change the
    invocation this cell measures.
    """
    out = _run_child(tmp_path, _TWO_PASSING)  # no -rs: the default output is what a reader sees
    assert "3 passed" in out.stdout, out.stdout + out.stderr
    assert "skipped" not in out.stdout and "error" not in out.stdout
    # `PytestWarning: ` anchors the count to the rendered warning (pytest also echoes the source
    # line that raised it); pytest groups identical messages, so the tally line counts emissions.
    assert out.stdout.count("PytestWarning: snapshot connection-leak check not run:") == 1, out.stdout
    assert "3 passed, 1 warning in" in out.stdout, out.stdout
    assert "warnings summary" in out.stdout
