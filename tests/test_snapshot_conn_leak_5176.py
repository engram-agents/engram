"""engram#5176 contract cells for the snapshot-test connection-leak check (written before it).

C1  A leak reports itself: an unclosed WAL connection with a write, held by a reference, makes
    the scan report it (count >= 1, naming the -wal/-shm targets).
C2  The scan cannot read zero by looking at nothing: without a per-process fd directory it raises
    (the fixture turns that into a loud skip); it never returns an empty list.
C3  Clean is zero: after the planted connection is closed the same scan reports 0.
C4  Scope: fds outside the root, and non-wal/shm fds inside it, are not counted.
    (The discriminating control, the helper's closer removed and the s4 cells erroring through
    this check, is a mutation of a helper in test_snapshot_stats_5100.py, reported in the PR.)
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
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(work),
         "-c", os.devnull, str(work / "test_inner.py")],
        capture_output=True, text=True, env=env, cwd=str(work))
    assert "2 passed, 1 error" in out.stdout, out.stdout + out.stderr
    assert "sqlite -wal/-shm fd(s) still open" in out.stdout
