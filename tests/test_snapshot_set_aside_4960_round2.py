"""#4960 round 2: the review of PR 4963 (blockers and suggestions).

Blocker A: once the worker has entered backoff, no retry of a still-failing head happens sooner
than the current backoff interval, whatever the failure reason does, until a job succeeds.
Blocker B: for a crash or exception at any point from just before the probe's commit to just after
the head is set aside, a restarted worker never commits the head's older snapshot after the
probe's commit.

Cells (the numbering continues tests/test_snapshot_set_aside_4960.py):
  20-23 backoff is never a fast spin; the first backoff wait is the base 30 s; a success resets it
  24-27 no crash point lets an older job commit after a newer one
  28    compaction keeps an open intent
  30-36 stale worker-state, seeding from an entry alone, discard order, cleared keys (worker and
        reader), the series cache, the discard command's fallback
"""

import contextlib
import io
import itertools
import json
import threading
from pathlib import Path

import pytest

from test_snapshot_set_aside_4960 import (  # noqa: F401  (rig and store are fixtures; this import also sets sys.path)
    DAY, FAIL_LOCK, FAIL_OTHER, K, OK, T0, _aside, _bl, _commit_sql, _git, _job, _need, _real_jobs,
    _rewrite_head_as_sleep, _run, _set_aside_once, _write_home_queue, _write_queue, rig, store, w,
)


# ── blocker A: backoff is never a fast spin ────────────────────────────────
def _into_backoff(rig, drains=K + 2):
    """Head turn 1 fails with FAIL_LOCK for ``drains`` drains, each at its scheduled time."""
    rig.add_job(1, 1, "head")
    rig.behaviour[1] = FAIL_LOCK
    for _ in range(drains):
        rig.drain()
        rig.advance_to_next_try()


# ── cell 20 (A1): the review's repro ────────────────────────────────────────
def test_c20_a1_a_new_reason_after_the_scheduled_try_never_drops_the_wait_to_the_floor(rig):
    _into_backoff(rig)
    before = float(_need("_backoff_secs"))
    assert before > 30.0 and w._next_try_at is not None, "rig: not backing off"
    assert rig.t[0] >= w._next_try_at, "rig: the clock is past the scheduled try"
    rig.behaviour[1] = FAIL_OTHER  # the head now fails with a NEW reason
    rig.drain()
    assert rig.of_type("set_aside") == []
    assert w._wait_timeout() >= before, (w._wait_timeout(), before)
    assert w._next_try_at > rig.t[0], "the schedule moved forward; it is not left in the past"
    assert float(w._backoff_secs) >= before, "a reason change never lowers the backoff"


def test_c20b_a_past_schedule_never_reads_as_the_one_second_floor(rig):
    _into_backoff(rig)
    interval = float(w._backoff_secs)
    w._next_try_at = rig.t[0] - 5.0  # nothing rescheduled it (a drain that never ran)
    assert w._wait_timeout(now=rig.t[0]) >= interval


def test_c20c_a_retired_failing_head_ends_its_schedule_so_the_next_job_is_not_held_for_an_hour(rig):
    _into_backoff(rig, drains=K + 6)
    assert float(w._backoff_secs) >= 480.0, "rig: not deep in backoff"
    rig.add_job(2, 1, "next")
    (rig.pending / "snapshot-1-1.db").unlink()  # the head's captured snapshot is gone: the worker retires it
    with contextlib.redirect_stderr(rig.log):
        w._drain_pending()
    assert [j["turn"] for j in w._pending_jobs()] == [2], "the retired head is gone, its follower waits"
    assert w._wait_timeout(now=rig.t[0]) == 30.0, "a new head is not held for the old head's backoff"


# ── cell 21 (A2): two reasons alternating ───────────────────────────────────
@pytest.mark.parametrize("backing_off_first", [False, True])
def test_c21_a2_alternating_reasons_set_nothing_aside_and_never_spin(rig, backing_off_first):
    rig.add_job(1, 1, "head")
    if backing_off_first:
        rig.behaviour[1] = FAIL_LOCK
        for _ in range(K + 2):
            rig.drain()
            rig.advance_to_next_try()
        floor = float(w._backoff_secs)
    else:
        floor = 30.0
    flip = itertools.cycle([FAIL_OTHER, FAIL_LOCK])
    rig.behaviour[1] = lambda: next(flip)
    # a job that WOULD commit follows the head: were the alternating failures counted as identical,
    # K of them would try it as the probe and set the head aside
    rig.add_job(2, 1, "next")
    mark = len(rig.times)
    for _ in range(3 * K):
        rig.drain()
        rig.t[0] += w._wait_timeout(now=rig.t[0])  # the worker sleeps exactly this long
    assert rig.of_type("set_aside") == []
    assert (rig.pending / "snapshot-1-1.db").exists()
    ts = [t for turn, t in rig.times[mark:] if turn == 1]
    assert len(ts) == 3 * K
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    assert min(gaps) >= floor, (min(gaps), floor)
    assert min(gaps) >= 30.0


# ── cell 22 (A3): the first backoff wait is 30 s ────────────────────────────
def test_c22_a3_the_first_backoff_wait_is_the_base_interval_then_it_doubles(rig):
    rig.add_job(1, 1, "head")
    rig.behaviour[1] = FAIL_LOCK
    for _ in range(K):
        rig.drain()
    assert w._next_try_at is not None, "rig: not backing off after K failures"
    assert w._next_try_at - rig.t[0] == 30.0
    assert w._wait_timeout(now=rig.t[0]) == 30.0
    rig.advance_to_next_try()
    rig.drain()
    assert w._next_try_at - rig.t[0] == 60.0


# ── cell 23 (A4): a success resets the schedule ─────────────────────────────
def test_c23_a4_a_success_resets_the_schedule_to_the_normal_wake(rig):
    _into_backoff(rig, drains=K + 4)
    assert float(w._backoff_secs) >= 120.0
    rig.behaviour[1] = OK
    assert rig.drain() == 1
    assert w._next_try_at is None and float(w._backoff_secs) == 30.0
    assert w._wait_timeout(now=rig.t[0]) == 30.0
    # the next fault starts a fresh schedule at 30 s, not where the last one ended
    rig.add_job(2, 1, "later")
    rig.behaviour[2] = FAIL_LOCK
    for _ in range(K):
        rig.drain()
    assert w._next_try_at - rig.t[0] == 30.0


# ── blocker B: no crash point lets an older job commit after a newer one ───
class _Crash(BaseException):
    """A process death: not an Exception, so no `except Exception` in the worker can absorb it."""


def _dump_at_head(d):
    """The dump committed at HEAD, as text. #5017: git tracks it as the parts in knowledge.sql.d (read_committed_dump
    joins them), so ``git show HEAD:knowledge.sql`` no longer finds it."""
    import engram_backup
    return engram_backup.read_committed_dump("HEAD", repo_dir=str(d)).decode("utf-8")


def _probe_sql_and_sha(d):
    return _dump_at_head(d), _git(d, "rev-parse", "HEAD").strip()


def _quiet():
    return contextlib.redirect_stderr(io.StringIO())


def _restart(wk):
    """A fresh process: module state forgotten, the queue and the repository kept. Runs start_worker
    (seed, reclaim, compact, replay drain), then stops its thread."""
    wk._head_failure = None
    wk._backoff_secs = wk.WAKE_INTERVAL_SECS
    wk._next_try_at = None
    wk._logged_failures.clear()
    wk._started = False
    wk._worker_thread = None
    with _quiet():
        wk.start_worker()
        wk.stop_worker(timeout=5.0)


def _failing_head_then(wk, monkeypatch, after_probe_commit):
    """Head (the sleep job, 'turn 7->8') always fails; the probe commits for real, then
    ``after_probe_commit`` runs (it may raise). Returns the real commit function."""
    real = wk._commit_snapshot_files

    def commit(mode, msg, extra_lines=None):
        if "turn 7->8" in msg:
            return {"git_committed": False, "reason": "git add failed: simulated lock"}
        if extra_lines:
            r = real(mode, msg, extra_lines=extra_lines)
            after_probe_commit()
            return r
        return real(mode, msg)

    monkeypatch.setattr(wk, "_commit_snapshot_files", commit)
    return real


def _two_jobs(server):
    wk = _real_jobs(server, 2)
    jobs = _rewrite_head_as_sleep(wk)
    return wk, jobs[0]


def _assert_no_rewind(wk, d, probe_sql, probe_sha, head):
    assert _dump_at_head(d) == probe_sql, "knowledge.sql at HEAD went back a state"
    assert _git(d, "rev-list", f"{probe_sha}..HEAD", "--", "knowledge.sql", "knowledge.sql.d").strip() == "", "a commit landed after the probe's"
    held = [(e["turn"], e["seq"]) for e in wk._set_aside_entries()]
    pending = [(j["turn"], j["seq"]) for j in wk._pending_jobs()]
    key = (head["turn"], head["seq"])
    assert key in held or key in pending, "the head is neither set aside nor held"
    return held


# ── cell 24 (B1): a crash right after the probe's commit ────────────────────
def test_c24_b1_a_crash_after_the_probe_commit_never_lets_the_older_head_commit(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)

    def die():
        raise _Crash()

    real = _failing_head_then(wk, monkeypatch, die)
    for _ in range(K - 1):
        with _quiet():
            wk._drain_pending()
    with pytest.raises(_Crash), _quiet():
        wk._drain_pending()  # the K-th failure: the probe commits, then the process dies
    probe_sql, probe_sha = _probe_sql_and_sha(d)
    assert "Skips-set-aside: turn=" in _git(d, "log", "-1", "--format=%B"), "rig: the probe did not land"
    # the head's fault clears, the process restarts
    monkeypatch.setattr(wk, "_commit_snapshot_files", real)
    _restart(wk)
    held = _assert_no_rewind(wk, d, probe_sql, probe_sha, head)
    assert (head["turn"], head["seq"]) in held, "the head is set aside, loudly, on the usual surfaces"
    assert (wk._pending_dir() / f"set-aside-{head['turn']}-{head['seq']}.db").exists()
    r = _bl().read_backlog(str(d))
    assert r["status"] == "set_aside" and r["set_aside"][0]["turn"] == head["turn"], r


# ── cell 25 (B2): the set_aside write fails ─────────────────────────────────
@pytest.mark.parametrize("restart", [True, False])
def test_c25_b2_a_failed_set_aside_write_never_lets_the_older_head_commit(store, monkeypatch, restart):
    server, d = store
    wk, head = _two_jobs(server)
    real_append = wk._append_entry

    def append(entry):
        if entry.get("type") == "set_aside":
            raise OSError(28, "No space left on device")
        return real_append(entry)

    real = _failing_head_then(wk, monkeypatch, lambda: None)
    monkeypatch.setattr(wk, "_append_entry", append)
    for _ in range(K - 1):
        with _quiet():
            wk._drain_pending()
    with _quiet():
        try:
            wk._drain_pending()  # the K-th failure: the probe lands, the write fails
        except OSError:
            pass
    probe_sql, probe_sha = _probe_sql_and_sha(d)
    assert "Skips-set-aside: turn=" in _git(d, "log", "-1", "--format=%B"), "rig: the probe did not land"
    # the disk has room again and the head's fault clears
    monkeypatch.setattr(wk, "_append_entry", real_append)
    monkeypatch.setattr(wk, "_commit_snapshot_files", real)
    if restart:
        _restart(wk)
    else:
        with _quiet():
            wk._drain_pending()
    held = _assert_no_rewind(wk, d, probe_sql, probe_sha, head)
    assert (head["turn"], head["seq"]) in held


def test_c25c_a_set_aside_write_that_keeps_failing_holds_the_head(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)
    real_append = wk._append_entry

    def append(entry):
        if entry.get("type") == "set_aside":
            raise OSError(28, "No space left on device")
        return real_append(entry)

    real = _failing_head_then(wk, monkeypatch, lambda: None)
    monkeypatch.setattr(wk, "_append_entry", append)
    for _ in range(K):
        with _quiet():
            try:
                wk._drain_pending()
            except OSError:
                pass
    probe_sql, probe_sha = _probe_sql_and_sha(d)
    monkeypatch.setattr(wk, "_commit_snapshot_files", real)  # the head would now commit
    for _ in range(3):  # the disk stays full: every wake must hold the head back
        with _quiet():
            wk._loop_iteration(threading.Event())
    assert _dump_at_head(d) == probe_sql
    assert _git(d, "rev-list", f"{probe_sha}..HEAD", "--", "knowledge.sql", "knowledge.sql.d").strip() == ""
    assert (head["turn"], head["seq"]) in [(j["turn"], j["seq"]) for j in wk._pending_jobs()], "held, not lost"


# ── cell 26 (B3 control): a crash BEFORE the probe's commit is not a set-aside ──
def test_c26_a_crash_before_the_probe_commit_does_not_set_anything_aside(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)
    real = wk._commit_snapshot_files
    state = {"armed": True}

    def commit(mode, msg, extra_lines=None):
        if "turn 7->8" in msg and state["armed"]:
            return {"git_committed": False, "reason": "git add failed: simulated lock"}
        if extra_lines and state["armed"]:
            raise _Crash()  # dies before the probe commits
        if extra_lines:
            return real(mode, msg, extra_lines=extra_lines)
        return real(mode, msg)

    monkeypatch.setattr(wk, "_commit_snapshot_files", commit)
    for _ in range(K - 1):
        with _quiet():
            wk._drain_pending()
    with pytest.raises(_Crash), _quiet():
        wk._drain_pending()
    n = int(_git(d, "rev-list", "--count", "HEAD"))
    state["armed"] = False  # the fault clears
    _restart(wk)
    assert wk._set_aside_entries() == [], "no probe commit is in git: nothing was set aside"
    assert wk._pending_jobs() == [], "both jobs drained normally"
    assert int(_git(d, "rev-list", "--count", "HEAD")) == n + 2, "the head's snapshot, then the probe's"
    assert not [l for l in _git(d, "log", "--format=%B").splitlines() if l.startswith("Skips-set-aside:")]


# ── cell 28: compaction keeps an open intent ────────────────────────────────
def _intent(turn, seq, probe, base="abc123", **kw):
    e = {"type": "set_aside_intent", "turn": turn, "seq": seq, "probe": list(probe), "base": base,
         "reason": "git add failed: x", "failures": 10, "first_failed_at": 1.0, "last_failed_at": 2.0,
         "intent_at": 3.0}
    e.update(kw)
    return e


def test_c28_compaction_keeps_the_open_intent_of_a_pending_head(rig):
    _write_queue(rig, [_job(1, 1), _intent(1, 1, (2, 1)), _job(2, 1), {"type": "done", "turn": 2, "seq": 1},
                       _job(3, 1), {"type": "done", "turn": 3, "seq": 1}])
    with w._lock:
        w._compact_queue_locked()
    kept = rig.entries()
    assert any(e["type"] == "set_aside_intent" and (e["turn"], e["seq"]) == (1, 1) for e in kept), kept
    assert any(e["type"] == "job" and (e["turn"], e["seq"]) == (1, 1) for e in kept)
    # once the head is done the intent is no longer open and may go
    with w._lock:
        w._append_entry({"type": "done", "turn": 1, "seq": 1})
        w._compact_queue_locked()
    assert rig.entries() == []


# ── cell 30 (S2): a stale worker-state.json ─────────────────────────────────
def test_c30_start_worker_removes_a_stale_worker_state(rig):
    path = w._pending_dir() / "worker-state.json"
    path.write_text(json.dumps({"backoff_secs": 120.0, "next_try_at": 5.0,
                                "head": {"turn": 9, "seq": 1, "reason": "x", "failures": 11}}))
    with contextlib.redirect_stderr(rig.log):
        w.start_worker()
    assert not path.exists(), "a previous process's advisory state is gone at start"


def test_c30b_the_reader_drops_a_next_try_that_is_already_past(tmp_path):
    bl = _bl()
    d = _write_home_queue(tmp_path, [_job(9, 1, ts=T0)])
    nt = 1_700_003_661.0
    (d / "worker-state.json").write_text(json.dumps(
        {"backoff_secs": 120.0, "next_try_at": nt, "head": {"turn": 9, "seq": 1, "reason": "x", "failures": 11}}))
    ahead = bl.read_backlog(str(tmp_path), now=nt - 10)
    assert ahead["line"].endswith("worker backing off, next try 23:14:21 UTC"), ahead["line"]
    past = bl.read_backlog(str(tmp_path), now=nt + 10)
    assert past["status"] == "backlog" and "backing off" not in past["line"], past["line"]


# ── cell 32 (S3b): the seq counter seeds from an ENTRY alone ────────────────
def test_c32_seq_is_seeded_from_a_set_aside_entry_whose_file_is_gone(rig):
    _write_queue(rig, [_job(1, 7), _aside(1, 7)])  # no set-aside-1-7.db, no snapshot file
    w._seq_counter = 0
    w._seed_seq_counter()
    assert w._seq_counter >= 7, "entries seed the counter, files or no files"
    _write_queue(rig, [_aside(1, 9)])  # the job line is gone too: the entry alone
    w._seq_counter = 0
    w._seed_seq_counter()
    assert w._seq_counter >= 9


# ── cell 33 (S4): a crash during discard strands nothing ────────────────────
def test_c33_a_crash_during_discard_strands_no_file(rig, monkeypatch):
    _set_aside_once(rig)
    assert (rig.pending / "set-aside-1-1.db").exists(), "rig: nothing was set aside"
    (rig.pending / "discard-1-1.request").write_text("{}")
    real_unlink = Path.unlink

    def unlink(self, *a, **kw):
        if self.name.startswith("set-aside-"):
            raise _Crash()
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(_Crash), contextlib.redirect_stderr(rig.log):
        w._process_discard_requests()
    monkeypatch.setattr(Path, "unlink", real_unlink)
    with contextlib.redirect_stderr(rig.log):
        w._loop_iteration(threading.Event())  # the restarted worker acts on the request left behind
    assert not list(rig.pending.glob("set-aside-*")), "a kept snapshot file is stranded forever"
    assert w._set_aside_entries() == []
    assert not (rig.pending / "discard-1-1.request").exists()


def test_c33b_an_uncleared_entry_whose_file_is_gone_is_still_loud_and_can_be_discarded(rig):
    _set_aside_once(rig)
    for p in rig.pending.glob("set-aside-*"):
        p.unlink()
    r = _bl().read_backlog(str(rig.tmp))
    assert r["status"] == "set_aside", "a missing file does not hide the hole"
    (rig.pending / "discard-1-1.request").write_text("{}")
    with contextlib.redirect_stderr(rig.log):
        w._process_discard_requests()
    assert w._set_aside_entries() == []


# ── cell 34 (S5): a cleared key never shadows a new job ─────────────────────
CLEARED = {"type": "set_aside_cleared", "turn": 1, "seq": 1, "action": "discard", "cleared_at": 9.0}


def test_c34_a_cleared_set_aside_does_not_shadow_a_new_job_with_the_same_key(rig):
    _write_queue(rig, [_job(1, 1, ts=100.0), _aside(1, 1), CLEARED, _job(1, 1, ts=2000.0)])
    assert [j["ts"] for j in w._pending_jobs()] == [2000.0], "the new job is pending; the cleared old one is not"
    _write_queue(rig, [_job(1, 1, ts=100.0), _aside(1, 1), CLEARED])
    assert w._pending_jobs() == [], "before the new job arrives the cleared one stays gone"
    _write_queue(rig, [_job(1, 1, ts=100.0), _aside(1, 1), _job(2, 1)])
    assert [(j["turn"], j["seq"]) for j in w._pending_jobs()] == [(2, 1)], "uncleared: still not drained"


def test_c34b_the_reader_counts_a_new_job_with_a_cleared_key_as_pending(tmp_path):
    bl = _bl()
    _write_home_queue(tmp_path, [_job(1, 1, ts=T0), _aside(1, 1), CLEARED, _job(1, 1, ts=T0 + 50)])
    r = bl.read_backlog(str(tmp_path), now=T0 + 2000)
    assert r["status"] == "backlog" and r["pending"] == 1, r
    assert r["set_aside"] == []


# ── cell 35 (S6): the landing check reads each commit message once per run ──
def test_c35_the_landing_check_is_cached_per_sha_within_a_run(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from health import series
    repo = tmp_path / "r"
    repo.mkdir()
    for a in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
              ["config", "commit.gpgsign", "false"]):
        _run(repo, *a)
    a = _commit_sql(repo, "a", "[nap] a", "2026-11-20T10:00:00+00:00")
    _commit_sql(repo, "b", "[nap] b", "2026-11-20T10:05:00+00:00")
    reads = []
    real = series._commit_message
    monkeypatch.setattr(series, "_commit_message", lambda r, s: (reads.append(s), real(r, s))[1])
    cache = {}
    ts = datetime(2026, 11, 20, 10, 4, tzinfo=timezone.utc)
    for _ in range(3):
        series.resolve_anchor(repo, a, ts, {a: 1}, message_cache=cache)
    assert len(reads) == 1, f"one read per sha per run, got {len(reads)}"
    # without a cache every call reads (a one-off caller is unchanged)
    del reads[:]
    series.resolve_anchor(repo, a, ts, {a: 1})
    series.resolve_anchor(repo, a, ts, {a: 1})
    assert len(reads) == 2


# ── cell 36 (nit): the discard command carries the plugin-root fallback ─────
def test_c36_the_discard_command_has_the_same_fallback_as_the_health_exam(tmp_path):
    bl = _bl()
    _write_home_queue(tmp_path, [_job(5, 2, ts=T0), _aside(5, 2, reason="r" * 150, set_aside_at=T0 + DAY)])
    line = bl.read_backlog(str(tmp_path), now=T0 + 2 * DAY)["line"]
    assert "${CLAUDE_PLUGIN_ROOT:-${ENGRAM_HOME:-$HOME/.engram}/marketplace/plugins/engram}" in line, line
    assert line.endswith('snapshot_set_aside.py" discard 5 2 --yes.'), line
