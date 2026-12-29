"""engram#5514, piece 1: a snapshot publish holds `_owner_lock` only while the store is read.

`EngramdOwner._publish_build` runs in three stages: prepare (destination checks and the event-log read),
read (under `_owner_lock`, on `_owner_conn`) and write (the view files). Each cell names, in its docstring,
the wrong build it catches. The order between two threads is set by Events, never by a sleep; the two cells
that have to use up a time limit sleep past it, and say so.

The owner here is never started: a connection to a fixture store is injected, and `_publish_build` is driven
directly or from a test thread. Blocks and faults are planted on functions that exist below the publish
functions (the file writer, the event-log read, the per-view extraction), not on the stage functions.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_snapshot_narrow as nr  # noqa: E402
import engram_snapshot_stats as sx  # noqa: E402
import engram_snapshot_views as views  # noqa: E402
import engramd_owner as eo  # noqa: E402
from test_snapshot_narrow_5100 import _insert, _make_store, _rows  # noqa: E402
from test_snapshot_publish_5100 import MY_GROUP, _mkdir  # noqa: E402
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: E402,F401

_REAL_WRITE_FILE = nr._write_file
_WAIT = 20.0  # the longest a cell waits for another thread; a wait that runs out fails the cell


class _Rig:
    pass


def _write_config(home, pub):
    import json
    block = {"enabled": True, "dir": pub, "reader_group": MY_GROUP, "view": "full", "interval_minutes": 15}
    (Path(home) / "config.json").write_text(json.dumps({"snapshot_publish": block}))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """Both views on: the shared full view (written first) and the own view."""
    r = _Rig()
    db, c = _make_store(tmp_path, name="home")
    c.close()
    r.db = db
    r.home = Path(db).parent
    r.pub = _mkdir(tmp_path)
    _write_config(r.home, r.pub)
    r.conn = track(sqlite3.connect(db, check_same_thread=False))
    r.conn.set_authorizer(eo._owner_internal_authorizer)
    r.owner = eo.EngramdOwner(r.home)
    r.owner._owner_conn = r.conn
    assert r.owner._publish_configure() is True
    r.shared = os.path.join(r.pub, "latest.db")
    r.own = str(r.home / "snapshots" / "own.db")
    r.threads, r.releases = [], []
    try:
        yield r
    finally:
        for ev in r.releases:
            ev.set()
        for th in r.threads:
            th.join(_WAIT)
        r.owner._publish_stop.set()


class _Gate:
    """A point a thread stops at: `entered` is set when it arrives, it goes on when `release` is set."""

    def __init__(self, rig):
        self.entered = threading.Event()
        self.release = threading.Event()
        rig.releases.append(self.release)

    def stop_here(self):
        self.entered.set()
        assert self.release.wait(_WAIT), "the gate was never released"


class _Build:
    """`_publish_build` on a thread of its own."""

    def __init__(self, rig, only=None):
        self.result = None
        self.error = None

        def run():
            try:
                self.result = rig.owner._publish_build(rig.owner._publish_cfg, only)
            except BaseException as exc:  # reported by done()
                self.error = exc

        self.thread = threading.Thread(target=run, daemon=True)
        rig.threads.append(self.thread)
        self.thread.start()

    def done(self):
        self.thread.join(_WAIT)
        assert not self.thread.is_alive(), "the build did not end"
        assert self.error is None, self.error
        return self.result


def _build(rig):
    return rig.owner._publish_build(rig.owner._publish_cfg)


def _which(path):
    """The view a staged file belongs to."""
    return "own" if os.path.basename(path).startswith(".own.db.") else "shared"


def _on_write(monkeypatch, hook):
    """`hook(which)` runs before each view's file is written."""

    def writer(path, data, *rest):
        hook(_which(path))
        return _REAL_WRITE_FILE(path, data, *rest)

    monkeypatch.setattr(nr, "_write_file", writer)


class _AllowAll:
    allow_rollback = False
    allow_busy_pragma = False

    def authorizer(self, *a):
        return sqlite3.SQLITE_OK

    def reset(self):
        pass


def _owner_write(owner, *statements):
    """A real write through the owner's write scaffold, committed."""

    def attempt(conn, guard):
        for sql, args in statements:
            conn.execute(sql, args)
        conn.commit()
        return {"status": "ok"}

    return owner._owner_write("probe", time.monotonic() + 1.0, _AllowAll, attempt)


def _claim_write(owner, text="written-after-the-read"):
    return _owner_write(owner, ("UPDATE nodes SET claim = ? WHERE id = ?", (text, "n001")))


def _claim_of(path, node="n001"):
    return {r["id"]: r["claim"] for r in _rows(path, "nodes")}[node]


def _claim_in_store(rig):
    c = track(sqlite3.connect(rig.db))
    return c.execute("SELECT claim FROM nodes WHERE id = 'n001'").fetchone()[0]


def _staged(rig):
    found = []
    for d in (rig.pub, str(rig.home / "snapshots")):
        if os.path.isdir(d):
            found += [n for n in os.listdir(d) if n.endswith(".publish-tmp")]
    return found


def _whole(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        c.close()


def _displacement_switch(monkeypatch):
    """The store is reported displaced once the returned Event is set."""
    on = threading.Event()

    def check(path):
        if on.is_set():
            raise eo.engram_walguard.SubstrateDisplaced({"reason": "test"}, "n/a")

    monkeypatch.setattr(eo.engram_walguard, "assert_not_displaced", check)
    return on


def _locks_free(owner):
    for lock in (owner._owner_lock, owner._publish_build_mutex):
        assert lock.acquire(blocking=False), "a lock was left held"
        lock.release()


class _Proxy:
    """The owner connection, with the authorizer in effect remembered."""

    def __init__(self, conn):
        self._c = conn
        self.effective = eo._owner_internal_authorizer

    def set_authorizer(self, cb):
        self._c.set_authorizer(cb)
        self.effective = cb

    def __getattr__(self, name):
        return getattr(self._c, name)


class _WatchedLock:
    """`_owner_lock` with a note taken at every acquire and release."""

    def __init__(self, real, on_acquire=None, on_release=None):
        self._real = real
        self._on_acquire = on_acquire or (lambda: None)
        self._on_release = on_release or (lambda: None)

    def acquire(self, *a, **kw):
        got = self._real.acquire(*a, **kw)
        if got:
            self._on_acquire()
        return got

    def release(self):
        self._on_release()
        self._real.release()

    def locked(self):
        return self._real.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# --- 1, 2, 3: what the lock is held over ------------------------------------------------------


@pytest.mark.parametrize("view", ["own", "shared"])
def test_c1_a_real_write_is_accepted_while_a_views_file_write_is_blocked(rig, monkeypatch, view):
    """Catches: a build that still holds `_owner_lock` over a view's file step (either view)."""
    gate = _Gate(rig)
    _on_write(monkeypatch, lambda which: gate.stop_here() if which == view else None)
    build = _Build(rig)
    assert gate.entered.wait(_WAIT)
    resp = _claim_write(rig.owner)
    assert resp == {"status": "ok"}, resp
    assert _claim_in_store(rig) == "written-after-the-read"
    gate.release.set()
    assert build.done() == ("published", True, True)


@pytest.mark.parametrize("gone", ["during_prepare", "as_the_lock_is_got"])
def test_c1b_the_owner_connection_is_read_under_the_lock_not_before_it(rig, monkeypatch, gone):
    """Catches: `_owner_conn` captured before the prepare stage, or between it and the lock, and used
    afterwards."""

    def shut():  # what a shutdown does while this build is on its way to the read
        rig.owner._owner_conn = None

    if gone == "during_prepare":
        real = sx.collect

        def collect(*a, **kw):
            shut()
            return real(*a, **kw)

        monkeypatch.setattr(sx, "collect", collect)
    else:
        rig.owner._owner_lock = _WatchedLock(rig.owner._owner_lock, on_acquire=shut)
    assert _build(rig) == ("no_conn", False, False)
    assert not os.path.lexists(rig.shared) and not os.path.lexists(rig.own)


def test_c2_a_real_write_is_accepted_while_the_event_log_read_is_blocked(rig, monkeypatch):
    """Catches: a build that takes the lock before `sx.collect` (the second index file is read under it)."""
    gate = _Gate(rig)
    real = sx.collect

    def collect(*a, **kw):
        gate.stop_here()
        return real(*a, **kw)

    monkeypatch.setattr(sx, "collect", collect)
    build = _Build(rig)
    assert gate.entered.wait(_WAIT)
    resp = _claim_write(rig.owner)
    assert resp == {"status": "ok"}, resp
    gate.release.set()
    assert build.done() == ("published", True, True)


def test_c3_control_a_write_is_busy_while_the_store_read_is_blocked(rig, monkeypatch):
    """Control (green before and after). Catches: a build that reads the owner connection without the lock."""
    gate = _Gate(rig)
    real = views._extract_full

    def extract(*a, **kw):
        gate.stop_here()
        return real(*a, **kw)

    monkeypatch.setattr(views, "_extract_full", extract)
    build = _Build(rig)
    assert gate.entered.wait(_WAIT)
    resp = _claim_write(rig.owner)
    assert resp["status"] == "rejected" and resp["reason"] == "busy", resp
    gate.release.set()
    assert build.done() == ("published", True, True)


@pytest.mark.parametrize("state", ["displaced", "no_connection"])
def test_c3b_a_displaced_or_unconnected_owner_prepares_nothing(rig, monkeypatch, state):
    """Catches: no early `no_conn` exit before the prepare stage (a displaced owner, whose builds never count as
    run, repeating the destination checks and the event-log read at every tick)."""
    calls = []
    real = sx.collect

    def collect(*a, **kw):
        calls.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(sx, "collect", collect)
    if state == "displaced":
        rig.owner._displaced = True
    else:
        rig.owner._owner_conn = None
    assert _build(rig) == ("no_conn", False, False)
    assert calls == []
    assert not (rig.home / "snapshots").exists()


# --- 4: two builds never overlap --------------------------------------------------------------


def test_c4_a_second_build_during_the_file_step_is_busy_at_once_and_writes_nothing(rig, monkeypatch):
    """Catches: no build mutex (a second build writes the same files at the same time), and a mutex that
    is waited for."""
    rig.owner._publish_lock_budget_s = 8.0
    gate = _Gate(rig)
    writes = []

    def hook(which):
        writes.append(which)
        if len(writes) == 1:
            gate.stop_here()

    _on_write(monkeypatch, hook)
    first = _Build(rig)
    assert gate.entered.wait(_WAIT)
    started = time.monotonic()
    second = _build(rig)
    took = time.monotonic() - started
    assert second == ("busy", False, False)
    assert took < 2.0, took
    assert writes == ["shared"]
    gate.release.set()
    assert first.done() == ("published", True, True)
    _locks_free(rig.owner)
    assert _build(rig) == ("published", True, True)


def test_c4b_a_second_build_during_the_prepare_stage_is_busy_and_prepares_nothing(rig, monkeypatch):
    """Catches: the build mutex taken after the prepare stage, so that two builds run the destination checks and
    the event-log read at the same time."""
    gate = _Gate(rig)
    real = sx.collect
    calls = []

    def collect(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            gate.stop_here()
        return real(*args, **kwargs)

    monkeypatch.setattr(sx, "collect", collect)
    first = _Build(rig)
    assert gate.entered.wait(_WAIT)
    assert _build(rig) == ("busy", False, False)
    assert len(calls) == 1
    gate.release.set()
    assert first.done() == ("published", True, True)
    _locks_free(rig.owner)


# --- 5, 6: stop and displacement before each view's file step ----------------------------------


def test_c5_a_stop_during_the_first_views_write_leaves_the_second_unwritten(rig, monkeypatch):
    """Catches: no stop check before each view's file step (the second view is written after stop)."""
    assert _build(rig) == ("published", True, True)
    own_before = Path(rig.own).read_bytes()
    assert _claim_write(rig.owner, "second") == {"status": "ok"}
    gate = _Gate(rig)
    _on_write(monkeypatch, lambda which: gate.stop_here() if which == "shared" else None)
    build = _Build(rig)
    assert gate.entered.wait(_WAIT)
    rig.owner._publish_stop.set()
    gate.release.set()
    assert build.done() == ("stopping", False, False)
    assert _whole(rig.shared) and _claim_of(rig.shared) == "second"  # the view already started is whole
    assert Path(rig.own).read_bytes() == own_before and _whole(rig.own)
    assert rig.owner._pub_build_failed == {"own"}
    assert _staged(rig) == []


@pytest.mark.parametrize("when", ["between_read_and_write", "between_the_views"])
def test_c6_displacement_found_before_a_file_step_stops_the_writes(rig, monkeypatch, caplog, when):
    """Catches: displacement checked only under the lock (data read from a displaced store is published),
    or only once before the first file."""
    assert _build(rig) == ("published", True, True)
    before = {p: Path(p).read_bytes() for p in (rig.shared, rig.own)}
    assert _claim_write(rig.owner, "second") == {"status": "ok"}
    displaced = _displacement_switch(monkeypatch)
    if when == "between_read_and_write":
        real = views._extract_own  # the last read of the build

        def extract(*a, **kw):
            data = real(*a, **kw)
            displaced.set()
            return data

        monkeypatch.setattr(views, "_extract_own", extract)
    else:
        _on_write(monkeypatch, lambda which: displaced.set() if which == "shared" else None)
    with caplog.at_level(logging.WARNING, logger="engramd_owner"):
        assert _build(rig) == ("displaced", False, False)
    assert rig.owner._displaced is True
    assert Path(rig.own).read_bytes() == before[rig.own]
    if when == "between_read_and_write":
        assert Path(rig.shared).read_bytes() == before[rig.shared]
        assert rig.owner._pub_build_failed == {"full", "own"}
    else:
        assert _claim_of(rig.shared) == "second"
        assert rig.owner._pub_build_failed == {"own"}
    assert any("substrate displaced" in r.getMessage() for r in caplog.records)
    assert _staged(rig) == []


def test_c6b_the_stop_flag_is_looked_at_before_displacement(rig, monkeypatch):
    """Catches: the two checks before a file step in the other order (a stopping owner marked displaced)."""
    displaced = _displacement_switch(monkeypatch)
    real = views._extract_own

    def extract(*a, **kw):
        data = real(*a, **kw)
        displaced.set()
        rig.owner._publish_stop.set()
        return data

    monkeypatch.setattr(views, "_extract_own", extract)
    assert _build(rig) == ("stopping", False, False)
    assert rig.owner._displaced is False
    assert not os.path.lexists(rig.shared) and not os.path.lexists(rig.own)


# --- 7: one read snapshot ----------------------------------------------------------------------


def test_c7_a_store_change_between_the_read_and_the_write_is_in_neither_view(rig, monkeypatch):
    """Catches: a view read again, or read late, in the write stage."""
    old = _claim_in_store(rig)
    gate = _Gate(rig)
    _on_write(monkeypatch, lambda which: gate.stop_here() if which == "shared" else None)
    build = _Build(rig)
    assert gate.entered.wait(_WAIT)
    assert _claim_write(rig.owner) == {"status": "ok"}
    gate.release.set()
    assert build.done() == ("published", True, True)
    assert _claim_of(rig.shared) == old
    assert _claim_of(rig.own) == old


# --- 8, 9: raises and the release -------------------------------------------------------------


@pytest.mark.parametrize("stage", ["prepare", "read", "write"])
def test_c8_a_raise_in_any_stage_fails_the_right_views_and_leaves_both_locks_free(rig, monkeypatch, stage):
    """Catches: a mutex or lock left held on an error path, a failed view recorded as fine, the authorizer
    not put back, and the lock held over the stage that raised or over the other view's file step."""
    proxy = _Proxy(rig.conn)
    rig.owner._owner_conn = proxy
    held = []  # was `_owner_lock` held at the points that must be outside it

    def note():
        held.append(rig.owner._owner_lock.locked())

    def boom(*a, **kw):
        if stage == "prepare":
            note()
        raise RuntimeError("boom")

    if stage == "prepare":
        monkeypatch.setattr(sx, "collect", boom)
        failed = {"full", "own"}
    elif stage == "read":
        monkeypatch.setattr(views, "_extract_own", boom)
        _on_write(monkeypatch, lambda which: note())
        failed = {"own"}
    else:
        def hook(which):
            note()
            if which == "own":
                raise OSError("disk hiccup")

        _on_write(monkeypatch, hook)
        failed = {"own"}
    assert _build(rig) == ("writer_failed" if stage == "write" else "build_error", True, False)
    assert rig.owner._pub_build_failed == failed
    assert held and not any(held), held
    assert proxy.effective is eo._owner_internal_authorizer
    assert rig.conn.in_transaction is False
    assert os.path.lexists(rig.shared) == ("full" not in failed)
    assert not os.path.lexists(rig.own)
    _locks_free(rig.owner)


@pytest.mark.parametrize("read", ["good", "raises"])
def test_c9_at_release_the_authorizer_is_restored_and_no_transaction_is_open(rig, monkeypatch, read):
    """Catches: the rollback or the restore moved after the release, or left to the views module alone, and a
    release that comes only after the files."""
    proxy = _Proxy(rig.conn)
    rig.owner._owner_conn = proxy
    events = []
    rig.owner._owner_lock = _WatchedLock(
        rig.owner._owner_lock,
        on_release=lambda: events.append(("release", proxy.effective, rig.conn.in_transaction)))
    _on_write(monkeypatch, lambda which: events.append(("write",)))
    # the views module cleans nothing up: the owner's own `finally` is all there is
    monkeypatch.setattr(nr.ReadSession, "__exit__", lambda self, *a: False)
    if read == "raises":
        def boom(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(views, "_extract_own", boom)
    _build(rig)
    assert events[0] == ("release", eo._owner_internal_authorizer, False), events
    assert [e[0] for e in events[1:]] == ["write"] * (2 if read == "good" else 1)


def test_c10_the_connection_closed_after_the_read_is_not_needed_by_the_file_steps(rig, monkeypatch, caplog):
    """Catches: anything after the release that touches the owner connection, and a release that comes only
    after the files. The connection is closed as the lock is let go."""

    class Watch(_Proxy):
        closed = False

        def __init__(self, conn):
            super().__init__(conn)
            self.touched_after_close = []

        def __getattr__(self, name):
            if self.closed:
                self.touched_after_close.append(name)
            return getattr(self._c, name)

        def set_authorizer(self, cb):
            if self.closed:
                self.touched_after_close.append("set_authorizer")
            super().set_authorizer(cb)

    watch = Watch(rig.conn)
    rig.owner._owner_conn = watch

    def close():
        rig.conn.close()
        watch.closed = True

    rig.owner._owner_lock = _WatchedLock(rig.owner._owner_lock, on_release=close)
    closed_at_write = []
    _on_write(monkeypatch, lambda which: closed_at_write.append(watch.closed))
    with caplog.at_level(logging.ERROR, logger="engramd_owner"):
        assert _build(rig) == ("published", True, True)
    assert closed_at_write == [True, True]
    assert _whole(rig.shared) and _whole(rig.own)
    assert watch.touched_after_close == []
    assert [r.getMessage() for r in caplog.records] == []


# --- 11, 12: shutdown when the publish thread does not end -------------------------------------


class _Exited(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _exit_line(owner, monkeypatch, capsys):
    """The stderr of `main()`'s last lines for an owner with this owner's shutdown flags."""

    class Fake:
        socket_path = "/nonexistent/sock"
        pid_path = "/nonexistent/pid"

        def __init__(self):
            self.__dict__.update({k: v for k, v in vars(owner).items()
                                  if k in ("_displaced", "_publish_stuck", "_publish_stuck_conns_closed")})
            self._stop_requested = threading.Event()

        def start(self, install_signal_handlers=True):
            pass

        def wait_forever(self):
            pass

    def spy(code):
        raise _Exited(code)

    capsys.readouterr()
    with monkeypatch.context() as m:
        m.setattr(eo, "EngramdOwner", Fake)
        m.setattr(eo.os, "_exit", spy)
        with pytest.raises(_Exited) as ei:
            eo._main([])
    assert ei.value.code == 0
    return capsys.readouterr().err


def _stuck_cleanup(rig):
    """Run `_cleanup` with the rig's build thread as a publish thread that will not end in time."""
    rig.owner._publish_join_timeout_s = 0.2
    rig.owner._publish_stuck_lock_wait_s = 0.3
    done = threading.Event()
    runner = threading.Thread(target=lambda: (rig.owner._cleanup(), done.set()), daemon=True)
    runner.start()
    assert done.wait(10), "_cleanup did not return"


def _other_connections(rig):
    """The other connections a shutdown handles: the client-read one and a tool-read lane's."""
    client = track(sqlite3.connect(rig.db, check_same_thread=False))
    lane = track(sqlite3.connect(rig.db, check_same_thread=False))
    rig.owner._client_read_conn = client
    rig.owner._light.conn = lane
    return client, lane


def _closed(conn):
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def test_c11_a_join_timeout_during_a_file_step_closes_the_connections(rig, monkeypatch, capsys, caplog):
    """Catches: connections still parked on `_publish_stuck` although the lock was free, the tool-read
    connections parked the same way, a maintenance lock given up, `_cleanup` taking the build mutex, and an
    exit line that says the connections were left open."""
    client, lane = _other_connections(rig)
    rig.owner._take_maint_lock()
    gate = _Gate(rig)
    _on_write(monkeypatch, lambda which: gate.stop_here() if which == "shared" else None)
    before = len(eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    build = _Build(rig)
    rig.owner._publish_thread = build.thread
    assert gate.entered.wait(_WAIT)
    try:
        _stuck_cleanup(rig)
        assert rig.owner._publish_stuck is True
        assert rig.owner._maint_lock_fd is not None
        assert rig.owner._owner_conn is None and rig.owner._client_read_conn is None
        assert len(eo._DISPLACED_CONNECTIONS_KEEPALIVE) == before
        assert _closed(rig.conn) and _closed(client) and _closed(lane)
        line = _exit_line(rig.owner, monkeypatch, capsys)
        assert "snapshot publish build was still running" in line
        assert "WITHOUT closing" not in line
        caplog.clear()  # the shutdown's own "thread still running" line is expected and not under test
        with caplog.at_level(logging.ERROR, logger="engramd_owner"):
            gate.release.set()
            assert build.done() == ("stopping", False, False)
        assert [r.getMessage() for r in caplog.records] == []
        assert _whole(rig.shared)
    finally:
        del eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]
        rig.owner._release_maint_lock()


def test_c11b_a_build_still_preparing_at_cleanup_never_touches_the_connection(rig, monkeypatch):
    """Catches: a build that gets the lock after `_cleanup` and reads anyway."""
    gate = _Gate(rig)
    real = sx.collect

    def collect(*a, **kw):
        gate.stop_here()
        return real(*a, **kw)

    monkeypatch.setattr(sx, "collect", collect)
    build = _Build(rig)
    rig.owner._publish_thread = build.thread
    assert gate.entered.wait(_WAIT)
    _stuck_cleanup(rig)
    assert _closed(rig.conn)
    gate.release.set()
    assert build.done() == ("stopping", False, False)
    assert not os.path.lexists(rig.shared) and not os.path.lexists(rig.own)


def test_c12_control_a_join_timeout_while_the_read_holds_the_lock_parks(rig, monkeypatch, capsys):
    """Control. Catches: a connection closed under a read that is still running."""
    client, lane = _other_connections(rig)
    gate = _Gate(rig)
    real = views._extract_full

    def extract(*a, **kw):
        gate.stop_here()
        return real(*a, **kw)

    monkeypatch.setattr(views, "_extract_full", extract)
    before = len(eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    build = _Build(rig)
    rig.owner._publish_thread = build.thread
    assert gate.entered.wait(_WAIT)
    try:
        _stuck_cleanup(rig)
        parked = eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]
        assert rig.conn in parked and client in parked and lane in parked
        assert not _closed(rig.conn) and not _closed(client) and not _closed(lane)
        assert "WITHOUT closing the store connections: a snapshot publish build" in _exit_line(
            rig.owner, monkeypatch, capsys)
    finally:
        gate.release.set()
        build.thread.join(_WAIT)
        del eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]


# --- 13, 14, 15: one `now`, one deadline, the order --------------------------------------------


def test_c13_a_row_written_after_now_gives_no_negative_age_in_either_view(rig, monkeypatch):
    """Catches: `now` taken under the lock or twice (one view, or the stats, measured from another time),
    and a row newer than `now` breaking the build or giving a negative age."""
    nows, stats_nows = [], []
    real_now, real_collect = nr._normalize_now, sx.collect

    def normalize(now):
        nows.append((rig.owner._owner_lock.locked(), real_now(now)))
        return nows[-1][1]

    future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime(nr._TS_FMT)
    gate = _Gate(rig)

    def collect(index_path, now, **kw):
        stats_nows.append(now)
        gate.stop_here()
        return real_collect(index_path, now, **kw)

    monkeypatch.setattr(nr, "_normalize_now", normalize)
    monkeypatch.setattr(sx, "collect", collect)
    build = _Build(rig)
    assert gate.entered.wait(_WAIT)
    resp = _owner_write(
        rig.owner,
        ("INSERT INTO nodes (id, type, claim, created_at, confidence, is_current, status) "
         "VALUES ('late', 'observation_factual', 'late', ?, 0.5, 1, 'active')", (future,)),
        ("INSERT INTO cascade_markers (node_id, cascade_event, root_node, root_op, status, created_at) "
         "VALUES ('late', 'ev_late', 'x', 'supersede', 'pending', ?)", (future,)),
        ("INSERT INTO edit_history (timestamp, turn, action, node_id, node_type, details) "
         "VALUES (?, 99, 'created', 'late', 'x', '{}')", (future,)),
        ("INSERT INTO diagnostic_history (timestamp, turn, checkpoint_mode, metrics) "
         "VALUES (?, 99, 'nap', '{}')", (future,)))
    assert resp == {"status": "ok"}, resp
    gate.release.set()
    assert build.done() == ("published", True, True)

    assert [held for held, _ in nows] == [False]
    now = nows[0][1]
    assert stats_nows == [now]
    built = now.strftime(nr._TS_FMT)
    assert built < future
    for path in (rig.shared, rig.own):
        assert _rows(path, "snapshot_meta")[0]["built_at"] == built
        assert "late" in {r["id"] for r in _rows(path, "nodes")}  # the row was read
        assert all(r["count"] >= 0 for r in _rows(path, "edit_counts"))
        assert all(r["day"] is None or r["day"] <= built[:10] for r in _rows(path, "edit_counts"))
        assert all(r["timestamp"] is None or r["timestamp"] <= built[:16] for r in _rows(path, "health_trend"))
    ages = _rows(rig.shared, "cascade_age_histogram")
    assert all(list(r.values())[1] >= 0 for r in ages), ages
    assert all(list(r.values())[1] >= 0 for r in _rows(rig.shared, "window_counts"))


def test_c14_the_build_deadline_counts_the_lock_wait(rig, monkeypatch, caplog):
    """Catches: a deadline that starts after the lock is got. The wait here is a real one, longer than the
    deadline."""
    rig.owner._publish_build_deadline_s = 0.5
    rig.owner._publish_lock_budget_s = _WAIT
    preparing = threading.Event()
    real = sx.collect

    def collect(*a, **kw):
        preparing.set()  # the deadline is running by now
        return real(*a, **kw)

    monkeypatch.setattr(sx, "collect", collect)
    rig.owner._owner_lock.acquire()
    with caplog.at_level(logging.WARNING, logger="engramd_owner"):
        try:
            build = _Build(rig)
            assert preparing.wait(_WAIT)
            time.sleep(0.8)
        finally:
            rig.owner._owner_lock.release()
        assert build.done() == ("build_error", True, False)
    msgs = [r.getMessage() for r in caplog.records]
    assert any("refused (build_error)" in m and "interrupted" in m for m in msgs), msgs
    assert not os.path.lexists(rig.shared) and not os.path.lexists(rig.own)


def test_c15_the_lock_is_taken_after_the_prepare_stage_and_free_before_the_first_file(rig, monkeypatch):
    """Catches: the lock taken before prepare has ended, or still held when the write stage starts."""
    events = []
    real = sx.collect

    def collect(*a, **kw):
        out = real(*a, **kw)
        events.append("prepared")
        return out

    monkeypatch.setattr(sx, "collect", collect)
    rig.owner._owner_lock = _WatchedLock(rig.owner._owner_lock, on_acquire=lambda: events.append("acquire"),
                                         on_release=lambda: events.append("release"))
    _on_write(monkeypatch, lambda which: events.append("write"))
    assert _build(rig) == ("published", True, True)
    assert events == ["prepared", "acquire", "release", "write", "write"]


def test_c15b_control_a_slow_prepare_does_not_use_up_the_lock_wait(rig, monkeypatch):
    """Control. Catches: the lock budget started before the prepare stage, so that a slow event-log read
    ends a build as `busy` although the lock was free. The sleep uses the budget up."""
    rig.owner._publish_lock_budget_s = 0.2
    real = sx.collect

    def collect(*a, **kw):
        time.sleep(0.4)
        return real(*a, **kw)

    monkeypatch.setattr(sx, "collect", collect)
    assert _build(rig) == ("published", True, True)


def test_c16_the_attempt_log_line_carries_the_time_the_lock_was_held(rig, monkeypatch, caplog):
    """Catches: no `lock_held_ms`, or one that counts the file steps. The sleep makes the file step long."""
    import re
    _on_write(monkeypatch, lambda which: time.sleep(0.75) if which == "shared" else None)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert rig.owner._publish_tick() == "published"
    found = [re.search(r"outcome published, duration_ms (\d+), lock_held_ms (\d+)", r.getMessage())
             for r in caplog.records]
    (match,) = [m for m in found if m]
    duration, held = int(match.group(1)), int(match.group(2))
    assert duration >= 750 and held <= duration - 700, (duration, held)
