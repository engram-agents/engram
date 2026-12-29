"""engram#5100 slice 3: the owner's publish trigger and freshness (`EngramdOwner._publish_*`).

Contract (cells written before the implementation; each was seen red against dev 1d35ec20):

P1  Shared parser: the server's `_last_checkpoint_timestamp` and the owner's call the same function and
    return identical results on the same log (no header, nap only, sleep only, mixed, malformed, unreadable).
P2  Exclusivity: while a build holds `_owner_lock` (its store read blocked on an Event), a concurrent
    `_owner_write` op answers `busy` within its budget, not a hang.
P3  A TEMP table `nodes` on the owner connection makes the build raise; nothing is published.
P4  The owner-internal authorizer is back after a successful build and after a failing one (by identity);
    a failed restore leaves the build authorizer, never None.
P5  A build whose rollback was swallowed leaves the connection transaction-free: the next owner write is
    not refused `<op>_txn_open`.
P6  Displacement appearing under the lock: no build, `_displaced` set.
P7  Triggers: nap header, sleep header publish; an unchanged log does not; a malformed or missing log does
    not crash and does not publish.
P8  Interval on a fake clock: none before `interval_minutes`, one at it.
P9  Floor: a header inside the 5-minute gap after the last build waits for the gap's end and then publishes
    exactly once; 50 headers inside one gap still yield one. The gap runs from the END of the last build. The
    first attempt of the owner-start publish and of the interval publish is never delayed by it; a retry after
    any failed attempt waits for it, so a failing build is tried once per gap.
P10 `snapshot_meta` carries `interval_minutes` and `schema_version` 3 (2 before slice 5b); a direct `write_narrow` without it
    writes NULL.
P11 Disabled, `view: full` or malformed config: no thread, no file, the owner runs.
P12 Stop: after `_publish_stop` is set no build starts and the connection is never touched; the stop
    path's join of the publish thread cannot deadlock on `_owner_lock`; a join that times out parks the
    connections while the lock is held and closes them when it is free (engram#5514).
P13 The writer receives slice 1's staged path, never `latest.db`.
P14 Each attempt logs its outcome and build duration; the tick's docstring says the 95th-percentile
    duration is read after a day.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import engram_snapshot_narrow as nr  # noqa: E402
import engram_snapshot_publish as sp  # noqa: E402
import engramd_owner as eo  # noqa: E402
from _owner_platform import requires_supported_owner  # noqa: E402
from test_snapshot_narrow_5100 import _make_store, _rows  # noqa: E402
from test_snapshot_publish_5100 import MY_GROUP, _mkdir  # noqa: E402
from snapshot_conn_guard_5176 import snapshot_conn_guard, track  # noqa: E402,F401

GAP = 300.0
_REAL_WRITE_FILE = nr._write_file  # captured at import, before any fixture patches it

pytestmark = pytest.mark.owner_publish_thread_real  # these cells start the publish thread for real


class _Rig:
    pass


def _write_config(home, pub, **extra):
    import json
    # `own_view: false`: these cells are about the narrow publish thread alone; since slice 5 an
    # enabled block also publishes the seat's own view unless it says otherwise (cells for that:
    # tests/test_snapshot_views_5100.py)
    blk = {"enabled": True, "dir": pub, "reader_group": MY_GROUP, "view": "narrow",
           "interval_minutes": 15, "own_view": False}
    blk.update(extra)
    (Path(home) / "config.json").write_text(json.dumps({"snapshot_publish": blk}))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = _Rig()
    db, c = _make_store(tmp_path, name="home")
    c.close()
    r.home = Path(db).parent
    r.pub = _mkdir(tmp_path)
    _write_config(r.home, r.pub)
    r.conn = track(sqlite3.connect(db, check_same_thread=False))
    r.conn.set_authorizer(eo._owner_internal_authorizer)
    r.owner = eo.EngramdOwner(r.home)
    r.owner._owner_conn = r.conn
    r.t = [1000.0]
    r.owner._publish_clock = lambda: r.t[0]
    r.builds = []
    r.paths = []
    real = nr._write_file

    def counting(path, data):
        r.paths.append(path)
        r.builds.append(1)
        return real(path, data)

    monkeypatch.setattr(nr, "_write_file", counting)
    r.log = r.home / "session_log.md"
    r.n = 0

    def header(kind="nap"):
        r.n += 1
        ts = f"2026-12-10T{r.n // 3600:02d}:{(r.n // 60) % 60:02d}:{r.n % 60:02d}"
        line = (f"## Nap (turn {r.n}) — {ts}\n" if kind == "nap" else f"## Turn {r.n} — {ts}\n")
        with open(r.log, "a", encoding="utf-8") as fh:
            fh.write(line)

    r.header = header
    r.latest = os.path.join(r.pub, "latest.db")
    assert r.owner._publish_configure() is True
    try:
        yield r
    finally:
        r.owner._publish_stop.set()
        try:
            r.conn.close()
        except sqlite3.Error:
            pass


def _tick(r, dt=0.0):
    r.t[0] += dt
    return r.owner._publish_tick()


# --- P1 ---------------------------------------------------------------------------------------


def _fixtures(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    cases = {
        "none": "# log\nnothing here\n",
        "nap": "## Nap (turn 3) — 2026-12-01T10:00:00\n",
        "sleep": "## Turn 4 — 2026-12-02T11:00:00\n",
        "mixed": ("## Nap (turn 3) — 2026-12-01T10:00:00\n## Turn 4 — 2026-12-02T11:00:00\n"
                  "## Nap (turn 4) — 2026-12-03T12:00:00\n"),
        "malformed": "## Nap (turn x) — 2026-12-01T10:00:00\n## Turn — nope\n",
    }
    paths = {}
    for name, text in cases.items():
        p = d / f"{name}.md"
        p.write_text(text, encoding="utf-8")
        paths[name] = p
    paths["missing"] = d / "absent.md"
    paths["unreadable"] = d  # a directory
    return paths


def test_p1_server_and_owner_parse_one_log_identically(tmp_path):
    import server
    want = {"none": None, "nap": "2026-12-01T10:00:00", "sleep": "2026-12-02T11:00:00",
            "mixed": "2026-12-03T12:00:00", "malformed": None, "missing": None,
            "unreadable": None}
    for name, p in _fixtures(tmp_path).items():
        a = server._last_checkpoint_timestamp(p)
        b = eo._last_checkpoint_timestamp(p)
        assert a == b == want[name], name
    import engram_checkpoint_log as cl
    assert server._last_checkpoint_timestamp is cl.last_checkpoint_timestamp
    assert eo._last_checkpoint_timestamp is cl.last_checkpoint_timestamp
    assert server._CHECKPOINT_HEADER_RE is cl.CHECKPOINT_HEADER_RE


# --- P2 ---------------------------------------------------------------------------------------


class _Guard:
    allow_rollback = False
    allow_busy_pragma = False

    def authorizer(self, *a):
        return sqlite3.SQLITE_OK

    def reset(self):
        pass


def _probe(owner, budget=1.0):
    seen = []

    def attempt(conn, guard):
        seen.append(1)
        return {"status": "ok"}

    resp = owner._owner_write("probe", time.monotonic() + budget, _Guard, attempt)
    return resp, seen


def test_p2_a_concurrent_owner_write_is_busy_within_its_budget_during_a_build(rig, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real = nr._extract

    def blocked(*args):
        entered.set()
        assert release.wait(15)
        return real(*args)

    monkeypatch.setattr(nr, "_extract", blocked)  # the store read: the part that holds the lock (#5514)
    th = threading.Thread(target=lambda: _tick(rig), daemon=True)
    th.start()
    try:
        assert entered.wait(10)
        t0 = time.monotonic()
        resp, seen = _probe(rig.owner, budget=1.0)
        took = time.monotonic() - t0
        assert resp["status"] == "rejected" and resp["reason"] == "busy", resp
        assert seen == [] and took < 3.0
    finally:
        release.set()
        th.join(15)
    assert not th.is_alive()
    resp, seen = _probe(rig.owner)  # and the lock is free again afterwards
    assert resp == {"status": "ok"} and seen == [1]


# --- P3 / P4 / P5 -----------------------------------------------------------------------------


def test_p3_a_temp_table_shadowing_nodes_fails_the_build_and_publishes_nothing(rig):
    rig.conn.execute(
        "CREATE TEMP TABLE nodes (id TEXT, type TEXT, status TEXT, is_current INTEGER, "
        "confidence REAL, quote_type TEXT, evidence_id TEXT, embedding BLOB, recall_summary TEXT, "
        "recall_keywords TEXT, created_at TEXT, metadata TEXT)")
    out = _tick(rig)
    assert out != "published"
    assert not os.path.lexists(rig.latest)
    assert rig.conn.in_transaction is False


class _Proxy:
    """Wraps the owner connection; tracks the authorizer / progress handler in effect."""

    def __init__(self, conn, fail_restore=False):
        self._c = conn
        self.effective = eo._owner_internal_authorizer
        self.progress = []
        self.calls = []
        self.fail_restore = fail_restore

    def set_authorizer(self, cb):
        self.calls.append(cb)
        if self.fail_restore and cb is eo._owner_internal_authorizer:
            raise sqlite3.OperationalError("restore refused")
        self._c.set_authorizer(cb)
        self.effective = cb

    def set_progress_handler(self, cb, n):
        self.progress.append((cb, n))
        return self._c.set_progress_handler(cb, n)

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_p4_authorizer_is_restored_after_success_and_after_a_failing_build(rig, monkeypatch):
    rig.owner._owner_conn = prox = _Proxy(rig.conn)
    assert _tick(rig) == "published"
    assert prox.effective is eo._owner_internal_authorizer
    monkeypatch.setattr(nr, "_extract", lambda conn, now: (_ for _ in ()).throw(RuntimeError("boom")))
    rig.t[0] += 10 * 3600  # interval due again
    assert _tick(rig) != "published"
    assert prox.effective is eo._owner_internal_authorizer


def test_p4_a_failed_restore_leaves_the_build_authorizer_never_none(rig):
    rig.owner._owner_conn = prox = _Proxy(rig.conn, fail_restore=True)
    _tick(rig)
    assert prox.effective is not None
    assert prox.effective is nr._authorizer


def test_p5_a_swallowed_rollback_does_not_wedge_the_next_owner_write(rig, monkeypatch):
    monkeypatch.setattr(nr, "_rollback", lambda conn: None)
    monkeypatch.setattr(nr, "_extract", lambda conn, now: (_ for _ in ()).throw(RuntimeError("boom")))
    assert _tick(rig) != "published"
    resp, seen = _probe(rig.owner)
    assert resp == {"status": "ok"}, resp
    assert seen == [1]


def test_p5_the_build_deadline_aborts_a_slow_extraction_and_clears_the_handler(rig):
    rig.owner._owner_conn = prox = _Proxy(rig.conn)
    rig.owner._publish_build_deadline_s = 0.0
    assert _tick(rig) != "published"
    assert not os.path.lexists(rig.latest)
    assert prox.progress and prox.progress[0][0] is not None
    assert prox.progress[-1] == (None, 0)
    assert prox.effective is eo._owner_internal_authorizer


# --- P6 ---------------------------------------------------------------------------------------


def test_p6_displacement_under_the_lock_means_no_build_and_displaced_is_set(rig, monkeypatch):
    def displaced(path):
        raise eo.engram_walguard.SubstrateDisplaced({"reason": "test"}, "n/a")

    monkeypatch.setattr(eo.engram_walguard, "assert_not_displaced", displaced)
    out = _tick(rig)
    assert out == "displaced"
    assert rig.owner._displaced is True
    assert rig.builds == []
    assert not os.path.lexists(rig.latest)


def test_p6_a_connection_already_in_a_transaction_is_never_built_on(rig):
    rig.conn.execute("BEGIN")
    assert _tick(rig) == "txn_open"
    assert rig.builds == []
    assert rig.conn.in_transaction is True  # left alone
    rig.conn.rollback()


# --- P7 / P8 / P9 -----------------------------------------------------------------------------


def test_p7_nap_and_sleep_headers_publish_within_one_tick_unchanged_does_not(rig):
    assert _tick(rig) == "published"
    assert len(rig.builds) == 1
    assert _tick(rig, 400) == "idle"  # nothing new, past the gap
    rig.header("nap")
    assert _tick(rig, 60) == "published" and len(rig.builds) == 2
    assert _tick(rig, 400) == "idle" and len(rig.builds) == 2
    rig.header("sleep")
    assert _tick(rig, 60) == "published" and len(rig.builds) == 3


def test_p7_a_malformed_or_missing_log_does_not_crash_or_publish(rig):
    assert _tick(rig) == "published"
    assert _tick(rig, 100) == "idle"  # log missing
    rig.log.write_text("## Nap (turn x) — 2026-12-01T10:00:00\n## Turn — nope\n\x00\xff garbage\n")
    assert _tick(rig, 100) == "idle"
    os.unlink(rig.log)
    os.mkdir(rig.log)  # unreadable as a file
    assert _tick(rig, 100) == "idle"
    assert len(rig.builds) == 1


def test_p7_the_log_is_reparsed_only_when_size_or_mtime_changed(rig, monkeypatch):
    calls = []
    real = eo._last_checkpoint_timestamp
    monkeypatch.setattr(eo, "_last_checkpoint_timestamp", lambda p: (calls.append(1), real(p))[1])
    rig.header("nap")
    _tick(rig)
    n = len(calls)
    assert n >= 1
    _tick(rig, 400)
    _tick(rig, 400)
    assert len(calls) == n
    rig.header("nap")
    _tick(rig, 400)
    assert len(calls) == n + 1


def test_p8_interval_on_a_fake_clock(rig):
    assert _tick(rig) == "published"
    assert _tick(rig, 15 * 60 - 1 - 0) == "idle"  # 899 s after the publish
    assert _tick(rig, 1) == "published"  # 900 s: the interval
    assert len(rig.builds) == 2


def test_p9_a_header_inside_the_gap_publishes_once_at_the_gaps_end(rig):
    assert _tick(rig) == "published"
    rig.header("nap")
    assert _tick(rig, 60) == "deferred"
    assert _tick(rig, 100) == "deferred"
    assert _tick(rig, 139) == "deferred"  # 299 s after the publish
    assert len(rig.builds) == 1
    assert _tick(rig, 1) == "published"  # 300 s
    assert len(rig.builds) == 2
    assert _tick(rig, 400) == "idle" and len(rig.builds) == 2


def test_p9_fifty_headers_inside_one_gap_still_yield_exactly_one_publish(rig):
    assert _tick(rig) == "published"
    for _ in range(50):
        rig.header("nap")
        _tick(rig, 1)
    assert len(rig.builds) == 1
    assert _tick(rig, 300) == "published"
    assert len(rig.builds) == 2
    assert _tick(rig, 1) == "idle" and len(rig.builds) == 2


def _failing_writes(rig, monkeypatch):
    """Make every build fail at the file write; returns the list that records each attempt."""
    attempts = []

    def failing(path, data):
        attempts.append(rig.t[0])
        raise OSError("disk hiccup")

    monkeypatch.setattr(nr, "_write_file", failing)
    return attempts


def test_p9_a_failing_interval_build_is_tried_once_then_not_again_until_the_gap_has_passed(rig, monkeypatch):
    assert _tick(rig) == "published"  # t = 1000
    attempts = _failing_writes(rig, monkeypatch)
    assert _tick(rig, 900) not in ("published", "deferred", "idle")  # 1900: the interval is due, the build fails
    assert attempts == [1900.0]
    for dt in (60, 60, 60, 60):  # 1960 .. 2140: still inside the 300 s gap
        assert _tick(rig, dt) == "deferred"
    assert attempts == [1900.0]
    assert _tick(rig, 60) not in ("deferred", "idle")  # 2200: the gap has passed, one more try
    assert attempts == [1900.0, 2200.0]


def test_p9_a_failing_start_publish_is_retried_only_after_the_gap(rig, monkeypatch):
    attempts = _failing_writes(rig, monkeypatch)
    assert _tick(rig) not in ("deferred", "idle")
    assert _tick(rig, 60) == "deferred"
    assert _tick(rig, 239) == "deferred"
    assert _tick(rig, 1) not in ("deferred", "idle")
    assert attempts == [1000.0, 1300.0]


def test_p9_the_gap_runs_from_the_end_of_the_build_not_its_start(rig, monkeypatch):
    real = nr._write_file

    def slow(path, data):
        rig.t[0] += 40  # the build takes 40 s of the fake clock
        return real(path, data)

    monkeypatch.setattr(nr, "_write_file", slow)
    assert _tick(rig) == "published"  # starts at 1000, ends at 1040
    rig.header("nap")
    assert _tick(rig, 220) == "deferred"  # 1260: 220 s after the build's end at 1040
    assert _tick(rig, 79) == "deferred"  # 1339: 299 s after the end
    assert len(rig.builds) == 1
    assert _tick(rig, 1) == "published"  # 1340: 300 s after the end at 1040
    assert len(rig.builds) == 2


def test_p9_the_interval_runs_from_the_end_of_the_last_successful_build(rig, monkeypatch):
    real = nr._write_file

    def slow(path, data):
        rig.t[0] += 40
        return real(path, data)

    monkeypatch.setattr(nr, "_write_file", slow)
    assert _tick(rig) == "published"  # ends at 1040
    assert _tick(rig, 899 - 40) == "idle"  # 1899: 859 s after the end
    assert _tick(rig, 21) == "idle"  # 1920: 880 s after the end, but 920 s after the build's START
    assert _tick(rig, 20) == "published"  # 1940: 900 s after the end


def test_p9_an_interval_publish_after_a_success_is_never_gated_by_the_gap(rig):
    """The interval arm of the gate: no failed attempt since, so the gap opened at the start publish (1000, ending
    at 1300) must not hold back the interval publish that falls due at 1060."""
    rig.owner._publish_cfg = sp.PublishConfig(enabled=True, dir=rig.pub, reader_group=MY_GROUP,
                                              view="narrow", interval_minutes=1)
    assert _tick(rig) == "published"  # t = 1000
    assert _tick(rig, 60) == "published"  # t = 1060, inside the gap
    assert len(rig.builds) == 2


def test_p9_the_owner_start_publish_is_never_delayed_whatever_the_files_age(rig):
    shutil.copy(rig.home / "knowledge.db", rig.latest)  # a latest.db that is seconds old
    os.chmod(rig.latest, 0o640)
    now = time.time()
    os.utime(rig.latest, (now, now))
    assert _tick(rig) == "published"
    assert len(rig.builds) == 1
    assert {r["view"] for r in _rows(rig.latest, "snapshot_meta")} == {"narrow"}


# --- P9b: a retry rebuilds only the views that failed -----------------------------------------


def _two_views(rig, monkeypatch, fail):
    """Own view plus the shared narrow view, interval 60 min; every staged write into the `fail`
    view's directory ("shared" or "own") raises while `state['broken']` is true. Returns the state
    dict: writes per directory in `writes`, and the flag."""
    _write_config(rig.home, rig.pub, own_view=True, interval_minutes=60)
    assert rig.owner._publish_configure() is True
    own_dir = os.path.realpath(rig.home / "snapshots")
    shared_dir = os.path.realpath(rig.pub)
    state = {"broken": True, "writes": {"own": [], "shared": []}}
    real = _REAL_WRITE_FILE  # not the rig's two-argument counter, which the own view's writer cannot call

    def spy(path, data, *rest):
        which = "own" if os.path.realpath(os.path.dirname(path)) == own_dir else "shared"
        state["writes"][which].append(rig.t[0])
        if which == fail and state["broken"]:
            raise OSError("disk hiccup")
        return real(path, data, *rest)

    monkeypatch.setattr(nr, "_write_file", spy)
    state["own_path"] = os.path.join(own_dir, "own.db")
    return state


def _refusals(caplog, view):
    return [r for r in caplog.records if f"in the {view} view" in r.getMessage()]


def test_p9b_a_persistently_refused_shared_view_does_not_rebuild_own_db_at_each_retry(
        rig, monkeypatch, caplog):
    st = _two_views(rig, monkeypatch, fail="shared")
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert _tick(rig) not in ("published", "deferred", "idle")  # 1000: own written, shared refused
        ino = os.stat(st["own_path"])
        first = (ino.st_ino, ino.st_mtime_ns)
        for dt in (300, 300, 300):  # three retries at the floor: 1300, 1600, 1900
            assert _tick(rig, dt) not in ("published", "deferred", "idle")
        now = os.stat(st["own_path"])
    assert (now.st_ino, now.st_mtime_ns) == first
    assert st["writes"]["own"] == [1000.0]
    assert st["writes"]["shared"] == [1000.0, 1300.0, 1600.0, 1900.0]
    assert len(_refusals(caplog, "narrow")) == 4  # the failed view is named at every attempt
    assert _refusals(caplog, "own") == []


def test_p9b_a_persistently_refused_own_view_does_not_rebuild_the_shared_file_at_each_retry(
        rig, monkeypatch, caplog):
    st = _two_views(rig, monkeypatch, fail="own")
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert _tick(rig) not in ("published", "deferred", "idle")
        ino = os.stat(rig.latest)
        first = (ino.st_ino, ino.st_mtime_ns)
        for dt in (300, 300, 300):
            assert _tick(rig, dt) not in ("published", "deferred", "idle")
        now = os.stat(rig.latest)
    assert (now.st_ino, now.st_mtime_ns) == first
    assert st["writes"]["shared"] == [1000.0]
    assert st["writes"]["own"] == [1000.0, 1300.0, 1600.0, 1900.0]
    assert len(_refusals(caplog, "own")) == 4
    assert _refusals(caplog, "narrow") == []


def test_p9b_once_the_failed_view_heals_the_other_waits_for_its_own_interval(rig, monkeypatch):
    st = _two_views(rig, monkeypatch, fail="shared")
    assert _tick(rig) not in ("published", "deferred", "idle")  # 1000
    st["broken"] = False
    assert _tick(rig, 300) == "published"  # 1300: the retry builds the shared view only
    assert st["writes"]["own"] == [1000.0] and st["writes"]["shared"] == [1000.0, 1300.0]
    assert _tick(rig, 600) == "idle"  # nothing is retried any more
    assert st["writes"]["own"] == [1000.0]
    assert _tick(rig, 3000) == "published"  # 4900: past the interval, both views are built again
    assert len(st["writes"]["own"]) == 2 and len(st["writes"]["shared"]) == 3


def test_p9b_a_partial_failure_of_an_interval_or_header_publish_still_retries_only_the_failed_view(
        rig, monkeypatch):
    """The interval and the header are satisfied for the view that succeeded: they do not stay due and drag
    it into the retry."""
    st = _two_views(rig, monkeypatch, fail="shared")
    st["broken"] = False
    assert _tick(rig) == "published"  # 1000: both views
    st["broken"] = True
    assert _tick(rig, 3600) not in ("published", "deferred", "idle")  # 4600: the interval, shared refused
    assert _tick(rig, 300) not in ("published", "deferred", "idle")  # 4900: retry
    rig.header("nap")
    assert _tick(rig, 300) not in ("published", "deferred", "idle")  # 5200: header AND retry, both builds
    assert _tick(rig, 300) not in ("published", "deferred", "idle")  # 5500: retry only
    assert st["writes"]["own"] == [1000.0, 4600.0, 5200.0]
    assert st["writes"]["shared"] == [1000.0, 4600.0, 4900.0, 5200.0, 5500.0]


def test_p9b_when_both_views_fail_the_retry_builds_both(rig, monkeypatch):
    st = _two_views(rig, monkeypatch, fail="shared")
    real_spy = nr._write_file

    def both_fail(path, data, *rest):
        real_spy(path, data, *rest)  # records the write; the shared one raises
        raise OSError("disk hiccup")

    monkeypatch.setattr(nr, "_write_file", both_fail)
    assert _tick(rig) not in ("published", "deferred", "idle")
    assert _tick(rig, 300) not in ("published", "deferred", "idle")
    assert st["writes"]["own"] == [1000.0, 1300.0] and st["writes"]["shared"] == [1000.0, 1300.0]


def test_p9b_a_retry_that_covers_every_planned_view_is_a_full_build_and_moves_the_timers(
        rig, monkeypatch):
    """Both views fail at the start, then heal together: the retry names every planned view, so it is a
    full build. It satisfies the interval, which then fires at the interval after that build."""
    st = _two_views(rig, monkeypatch, fail="shared")
    spy = nr._write_file

    def both_fail(path, data, *rest):
        spy(path, data, *rest)  # records the write; the shared one raises while `broken`
        if st["broken"]:
            raise OSError("disk hiccup")

    monkeypatch.setattr(nr, "_write_file", both_fail)
    assert _tick(rig) not in ("published", "deferred", "idle")  # 1000: both refused
    st["broken"] = False
    assert _tick(rig, 300) == "published"  # 1300: the retry of both views
    assert _tick(rig, 600) == "idle"  # 1900: nothing is due
    assert _tick(rig, 3000) == "published"  # 4900: 3600 s after the build that healed both
    assert st["writes"]["own"] == [1000.0, 1300.0, 4900.0]
    assert st["writes"]["shared"] == [1000.0, 1300.0, 4900.0]


def test_5155_a_publish_plan_that_raises_still_fails_every_attempted_view_and_a_retry_follows(
        rig, monkeypatch):
    """The read of a publish plan (`read_publish`, the stage the owner calls under its lock) is documented never to
    raise for a view's failure; if it does, the views the build attempted are
    still recorded as failed, so the retry is scheduled and the start publish is not counted as
    done (without the record the failed set stays empty and the seat never publishes)."""
    import engram_snapshot_views as views
    calls = []

    def boom(prep, conn, restore_authorizer=None):
        calls.append(rig.t[0])
        raise RuntimeError("publish_plan blew up")

    with monkeypatch.context() as m:
        m.setattr(views, "read_publish", boom)
        assert _tick(rig) == "build_error"  # 1000: the start publish
        assert rig.owner._pub_failed_views == {"narrow"}
        assert _tick(rig, 60) == "deferred"  # inside the gap
        assert _tick(rig, 240) == "build_error"  # 1300: the retry
        assert calls == [1000.0, 1300.0]
    assert _tick(rig, 300) == "published"  # 1600: the real read is back, the retry heals
    assert rig.owner._pub_failed_views == set()


def test_p9b_retries_of_a_persistently_refused_view_do_not_slide_the_interval_of_the_other(
        rig, monkeypatch):
    """A retry of a subset never moves the interval: own is rebuilt at the interval measured from the last
    FULL build, however many retries of the refused shared view happen in between."""
    st = _two_views(rig, monkeypatch, fail="shared")
    assert _tick(rig) not in ("published", "deferred", "idle")  # 1000: own written, shared refused
    for _ in range(12):  # retries at 1300 .. 4600; the interval (3600 from 1000) falls due at 4600
        assert _tick(rig, 300) not in ("published", "deferred", "idle")
    assert st["writes"]["own"] == [1000.0, 4600.0]
    assert st["writes"]["shared"] == [1000.0] + [1000.0 + 300.0 * k for k in range(1, 13)]


# --- P10 --------------------------------------------------------------------------------------


def test_p10_snapshot_meta_carries_the_interval_and_schema_version_3(rig):
    assert _tick(rig) == "published"
    row = _rows(rig.latest, "snapshot_meta")[0]
    assert row["interval_minutes"] == 15
    assert row["schema_version"] == 3  # slice 5b added the stats tables (2 before)
    assert nr.SCHEMA_VERSION == 3
    assert nr.NARROW_SCHEMA["snapshot_meta"][-1] == ("interval_minutes", "INTEGER")


def test_p10_a_direct_write_narrow_without_the_interval_writes_null(rig, tmp_path):
    out = str(tmp_path / "direct.db")
    nr.write_narrow(track(sqlite3.connect(str(rig.home / "knowledge.db"))), out)
    assert _rows(out, "snapshot_meta")[0]["interval_minutes"] is None


def test_p10_publish_narrow_passes_the_configs_interval(rig):
    cfg45 = sp.PublishConfig(enabled=True, dir=rig.pub, reader_group=MY_GROUP, view="narrow",
                             interval_minutes=45)
    rig.owner._publish_cfg = cfg45
    rig.owner._publish_plan = dataclasses.replace(rig.owner._publish_plan, shared=cfg45)
    assert _tick(rig) == "published"
    assert _rows(rig.latest, "snapshot_meta")[0]["interval_minutes"] == 45


# --- P13 / P14 --------------------------------------------------------------------------------


def test_p13_the_writer_receives_the_staged_path_never_latest_db(rig):
    assert _tick(rig) == "published"
    (path,) = rig.paths
    assert os.path.dirname(path) == rig.pub
    assert os.path.basename(path) != "latest.db"
    assert re.fullmatch(r"\.latest\.db\..+\.publish-tmp", os.path.basename(path))
    assert os.path.lexists(rig.latest) and not os.path.lexists(path)


def test_p14_each_attempt_logs_its_outcome_and_duration(rig, caplog):
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        assert _tick(rig) == "published"
    msgs = [r.getMessage() for r in caplog.records]
    assert any(re.search(r"snapshot publish: outcome published, duration_ms \d+", m) for m in msgs), msgs


def test_p14_the_tick_docstring_names_the_95th_percentile_read():
    doc = " ".join(eo.EngramdOwner._publish_tick.__doc__.split())
    assert "95th-percentile" in doc and "build duration" in doc


# --- P12: stop --------------------------------------------------------------------------------


class _Spy:
    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError(f"the connection was touched: {name}")


def test_p12_after_the_stop_flag_no_build_starts_and_the_connection_is_never_touched(rig):
    spy = _Spy()
    rig.owner._owner_conn = spy
    rig.owner._publish_stop.set()
    out = _tick(rig)
    assert out != "published"
    assert spy.touched == []
    assert rig.builds == []


def test_p12_the_stop_flag_is_checked_under_the_lock_not_before_it(rig):
    """A tick that is already waiting for the lock when the flag is set must not build."""
    rig.owner._publish_lock_budget_s = 20.0
    spy = _Spy()
    rig.owner._owner_conn = spy
    rig.owner._owner_lock.acquire()
    res = []
    th = threading.Thread(target=lambda: res.append(_tick(rig)), daemon=True)
    th.start()
    time.sleep(0.3)
    rig.owner._publish_stop.set()
    rig.owner._owner_lock.release()
    th.join(10)
    assert not th.is_alive()
    assert res and res[0] != "published"
    assert spy.touched == [] and rig.builds == []


def test_p12_joining_the_publish_thread_cannot_deadlock_on_the_owner_lock(rig):
    """The publish thread waits for `_owner_lock`, which another thread holds; the join still ends."""
    rig.owner._publish_lock_budget_s = 60.0
    rig.owner._owner_lock.acquire()
    try:
        th = threading.Thread(target=rig.owner._publish_loop, daemon=True)
        rig.owner._publish_thread = th
        th.start()
        time.sleep(0.4)  # the thread is inside its tick, waiting for the lock
        assert th.is_alive()
        rig.owner._publish_stop.set()
        t0 = time.monotonic()
        assert rig.owner._stop_publish_thread() is True
        assert time.monotonic() - t0 < 5.0
        assert not th.is_alive()
    finally:
        rig.owner._owner_lock.release()


def test_p12_handle_signal_returns_while_another_thread_holds_the_lock_briefly(rig):
    rig.owner._publish_lock_budget_s = 60.0
    rig.owner._owner_lock.acquire()
    th = threading.Thread(target=rig.owner._publish_loop, daemon=True)
    rig.owner._publish_thread = th
    th.start()
    time.sleep(0.4)
    threading.Timer(0.5, rig.owner._owner_lock.release).start()
    done = threading.Event()
    sig = threading.Thread(target=lambda: (rig.owner._handle_signal(15, None), done.set()), daemon=True)
    t0 = time.monotonic()
    sig.start()
    assert done.wait(10), "the signal path did not return"
    assert time.monotonic() - t0 < 8.0
    assert not th.is_alive()
    assert rig.owner._owner_conn is None  # closed after the thread ended


def test_p12_a_join_that_times_out_with_the_lock_free_closes_the_connections(rig):
    stuck = threading.Event()
    th = threading.Thread(target=lambda: stuck.wait(30), daemon=True)
    th.start()
    rig.owner._publish_thread = th
    rig.owner._publish_join_timeout_s = 0.2
    before = len(eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    try:
        rig.owner.stop()
        assert rig.owner._publish_stuck is True  # the thread did not end
        assert rig.owner._owner_conn is None
        # no build holds the lock, so nothing can be reading: closed, not parked (engram#5514)
        assert eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:] == []
        with pytest.raises(sqlite3.ProgrammingError):
            rig.conn.execute("SELECT 1")
    finally:
        stuck.set()
        th.join(5)
        del eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]


# --- P11: start with real config --------------------------------------------------------------


@pytest.fixture
def started_home(monkeypatch):
    short = tempfile.mkdtemp(prefix="p5-", dir="/tmp")
    db, c = _make_store(Path(short), name="h")
    c.close()
    home = Path(db).parent
    owners = []
    try:
        yield home, owners
    finally:
        for o in owners:
            try:
                o.stop()
            except Exception:
                pass
        shutil.rmtree(short, ignore_errors=True)


def _wait_for(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


@requires_supported_owner
def test_p11_an_enabled_narrow_config_starts_one_daemon_thread_that_publishes_at_start(
        started_home, tmp_path):
    home, owners = started_home
    pub = _mkdir(tmp_path)
    _write_config(home, pub)
    o = eo.EngramdOwner(home)
    owners.append(o)
    o.start(install_signal_handlers=False)
    th = o._publish_thread
    assert th is not None and th.is_alive() and th.daemon
    assert _wait_for(lambda: os.path.lexists(os.path.join(pub, "latest.db")))
    o.stop()
    assert not th.is_alive()  # ended before the connections closed
    assert o._owner_conn is None


@requires_supported_owner
def test_p11_an_absent_block_starts_the_thread_and_publishes_only_the_own_view_at_start(
        started_home, tmp_path, monkeypatch):
    import engram_snapshot_views as views
    monkeypatch.setattr(views, "_fs_type", lambda p: "apfs" if sys.platform == "darwin" else "ext4")
    home, owners = started_home
    o = eo.EngramdOwner(home)
    owners.append(o)
    o.start(install_signal_handlers=False)
    th = o._publish_thread
    assert th is not None and th.is_alive() and th.daemon
    own = home / "snapshots" / "own.db"
    assert _wait_for(lambda: own.exists())
    assert [p.name for p in (home / "snapshots").iterdir() if p.name != ".gitignore"] == ["own.db"]
    o.stop()
    assert not th.is_alive()


@requires_supported_owner
def test_p11_view_full_starts_the_thread_and_publishes_the_full_view(started_home, tmp_path):
    home, owners = started_home
    pub = _mkdir(tmp_path)
    _write_config(home, pub, view="full")
    o = eo.EngramdOwner(home)
    owners.append(o)
    o.start(install_signal_handlers=False)
    assert o._publish_thread is not None and o._publish_thread.is_alive()
    latest = os.path.join(pub, "latest.db")
    assert _wait_for(lambda: os.path.lexists(latest))
    assert _rows(latest, "snapshot_meta")[0]["view"] == "full"
    assert not (home / "snapshots").exists()  # own_view: false in this config
    o.stop()


@requires_supported_owner
@pytest.mark.parametrize("cfg", ["disabled", "malformed"])
def test_p11_disabled_or_malformed_config_means_no_thread_no_file_owner_runs(
        started_home, tmp_path, cfg, caplog):
    # slice 5 moved two rows of the old cell: `view: full` now publishes the full view and an absent
    # block now publishes the seat's own view (cells in tests/test_snapshot_views_5100.py)
    import json
    home, owners = started_home
    pub = _mkdir(tmp_path)
    if cfg == "disabled":
        (home / "config.json").write_text(json.dumps({"snapshot_publish": {"enabled": False}}))
    elif cfg == "malformed":
        (home / "config.json").write_text(json.dumps({"snapshot_publish": {"enabled": "yes"}}))
    o = eo.EngramdOwner(home)
    owners.append(o)
    with caplog.at_level(logging.INFO, logger="engramd_owner"):
        o.start(install_signal_handlers=False)
    assert o._publish_thread is None
    assert not os.path.lexists(os.path.join(pub, "latest.db"))
    assert o._accept_thread is not None and o._accept_thread.is_alive()
    if cfg == "malformed":
        reasons = [r.getMessage() for r in caplog.records if "config_invalid" in r.getMessage()]
        assert len(reasons) == 1, reasons


# --- shutdown after a join timeout ------------------------------------------------------------


def _hold_lock_in_a_thread(owner):
    """A thread that takes `_owner_lock` and keeps it until released: a build that never ends."""
    taken, release = threading.Event(), threading.Event()

    def hold():
        with owner._owner_lock:
            taken.set()
            release.wait(60)

    th = threading.Thread(target=hold, daemon=True)
    th.start()
    assert taken.wait(5)
    return th, release


def test_p12_a_stuck_build_holding_the_lock_does_not_block_shutdown_and_the_connections_are_parked(rig):
    rig.owner._publish_join_timeout_s = 0.2
    rig.owner._publish_stuck_lock_wait_s = 0.3
    stuck = threading.Event()
    pub = threading.Thread(target=lambda: stuck.wait(60), daemon=True)
    pub.start()
    rig.owner._publish_thread = pub
    holder, release = _hold_lock_in_a_thread(rig.owner)
    before = len(eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    done = threading.Event()
    runner = threading.Thread(target=lambda: (rig.owner._cleanup(), done.set()), daemon=True)
    try:
        runner.start()
        returned = done.wait(10)  # a hang is a failed cell, not a stuck run
        assert returned, "_cleanup did not return while a stuck build held the lock"
        assert rig.owner._owner_conn is None
        assert rig.conn in eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]
        assert rig.conn.execute("SELECT 1").fetchone() == (1,)  # parked, not closed
    finally:
        release.set()
        stuck.set()
        runner.join(10)
        holder.join(10)
        del eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]


def test_p12_control_a_normal_stop_still_closes_the_connections(rig):
    before = len(eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    rig.owner.stop()
    assert rig.owner._owner_conn is None
    assert len(eo._DISPLACED_CONNECTIONS_KEEPALIVE) == before
    with pytest.raises(sqlite3.ProgrammingError):
        rig.conn.execute("SELECT 1")


# --- the owner's own authorizer restore (independent of write_narrow's) -----------------------


def _leaves_the_build_authorizer_installed(monkeypatch):
    """A publish_narrow that installs the narrow writer's authorizer, leaves it there and reports success."""
    def fake(cfg, conn, **kw):
        conn.set_authorizer(nr._authorizer)
        return sp.PublishResult(True, "published", "", None)

    monkeypatch.setattr(nr, "publish_narrow", fake)


def test_p4_the_owners_own_restore_puts_the_internal_authorizer_back(rig, monkeypatch):
    _leaves_the_build_authorizer_installed(monkeypatch)
    rig.owner._owner_conn = prox = _Proxy(rig.conn)
    assert rig.owner._publish_build(rig.owner._publish_cfg) == ("published", True, True)
    assert prox.effective is eo._owner_internal_authorizer


def test_p4_a_failing_owner_restore_is_logged_loudly_and_never_falls_back_to_none(rig, monkeypatch, caplog):
    _leaves_the_build_authorizer_installed(monkeypatch)
    rig.owner._owner_conn = prox = _Proxy(rig.conn, fail_restore=True)
    with caplog.at_level(logging.ERROR, logger="engramd_owner"):
        rig.owner._publish_build(rig.owner._publish_cfg)
    assert any("authorizer restore failed" in r.getMessage() and r.levelno >= logging.ERROR
               for r in caplog.records)
    assert None not in prox.calls
    assert prox.effective is nr._authorizer  # fail closed: the build authorizer stays


# --- main()'s exit after parking ----------------------------------------------------------------


class _Exited(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _run_main_tail(monkeypatch, *, displaced, stuck):
    """Drive `_main` with a fake owner whose start/wait return at once, and `os._exit` replaced by a spy."""

    class FakeOwner:
        socket_path = "/nonexistent/sock"
        pid_path = "/nonexistent/pid"

        def __init__(self):
            self._displaced = displaced
            self._publish_stuck = stuck
            self._stop_requested = threading.Event()

        def start(self, install_signal_handlers=True):
            pass

        def wait_forever(self):
            pass

    def spy(code):
        raise _Exited(code)

    monkeypatch.setattr(eo, "EngramdOwner", FakeOwner)
    monkeypatch.setattr(eo.os, "_exit", spy)
    try:
        return ("returned", eo._main([]))
    except _Exited as exc:
        return ("exit", exc.code)


def test_p12_a_stuck_publish_build_alone_skips_finalization_and_exits_0_naming_the_case(monkeypatch, capsys):
    assert _run_main_tail(monkeypatch, displaced=False, stuck=True) == ("exit", 0)
    err = capsys.readouterr().err
    assert "snapshot publish build was still running" in err and "displaced" not in err


def test_p12_a_displaced_owner_still_exits_with_exit_displaced(monkeypatch, capsys):
    assert _run_main_tail(monkeypatch, displaced=True, stuck=False) == ("exit", eo.EXIT_DISPLACED)
    assert "substrate was displaced" in capsys.readouterr().err


def test_p12_displaced_and_stuck_together_use_exit_displaced(monkeypatch, capsys):
    assert _run_main_tail(monkeypatch, displaced=True, stuck=True) == ("exit", eo.EXIT_DISPLACED)


def test_p12_neither_flag_returns_normally(monkeypatch):
    assert _run_main_tail(monkeypatch, displaced=False, stuck=False) == ("returned", 0)


def test_p12_a_store_displaced_while_a_build_is_stuck_is_still_marked_displaced(rig, monkeypatch, capsys):
    """No-lock park branch: the displacement check needs no connection and no lock, so it still runs, and
    `_main` then exits EXIT_DISPLACED (displaced wins over stuck)."""
    def displaced(path):
        raise eo.engram_walguard.SubstrateDisplaced({"reason": "test"}, "n/a")

    monkeypatch.setattr(eo.engram_walguard, "assert_not_displaced", displaced)
    rig.owner._publish_join_timeout_s = 0.2
    rig.owner._publish_stuck_lock_wait_s = 0.3
    stuck = threading.Event()
    pub = threading.Thread(target=lambda: stuck.wait(60), daemon=True)
    pub.start()
    rig.owner._publish_thread = pub
    holder, release = _hold_lock_in_a_thread(rig.owner)
    before = len(eo._DISPLACED_CONNECTIONS_KEEPALIVE)
    done = threading.Event()
    runner = threading.Thread(target=lambda: (rig.owner._cleanup(), done.set()), daemon=True)
    try:
        runner.start()
        assert done.wait(10), "_cleanup did not return"
        assert rig.owner._publish_stuck is True
        assert rig.owner._displaced is True
        assert "substrate displaced detected at shutdown" in capsys.readouterr().err
        assert rig.conn in eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]
        # the flags the owner now carries make main() take EXIT_DISPLACED, not the stuck-alone 0
        assert _run_main_tail(monkeypatch, displaced=rig.owner._displaced,
                              stuck=rig.owner._publish_stuck) == ("exit", eo.EXIT_DISPLACED)
    finally:
        release.set()
        stuck.set()
        runner.join(10)
        holder.join(10)
        del eo._DISPLACED_CONNECTIONS_KEEPALIVE[before:]
