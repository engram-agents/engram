"""`Env.arm()` leaves no snapshot worker of the old home running when it changes the home.

The async snapshot worker is a module-level background thread and reads its paths live. A worker that a tool
call started on one home, and that is still in a job when `arm()` moves to the next, writes that job's "done"
line into the NEW home's queue, so the next job there is numbered 2 and not 1. `close()` leaves the home too,
and a worker that would not stop stays on record until it ends.

The job is made slow with an event these cells control, never with a sleep.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from _s41_harness import Env
from conftest import _stop_and_reset_snapshot_worker

WAIT_S = 30.0


@pytest.fixture(scope="module")
def env():
    e = Env()
    try:
        yield e
    finally:
        e.close()


@pytest.fixture(autouse=True)
def no_refused_worker_left():
    """A refused worker stays on record for the whole process; no cell hands one to the next."""
    yield
    stuck = getattr(Env, "_stuck_workers", [])
    for thread, _home in stuck:
        thread.join(WAIT_S)
    alive = [home for thread, home in stuck if thread.is_alive()]
    stuck.clear()
    assert not alive, alive


def _take_snapshot(env) -> dict:
    """One checkpoint on the current home; the reply's snapshot block."""
    env.core._init_git()
    # The daily `git gc` off: it removes empty object folders under the worker's `git add`, which then fails.
    off = {"skipped": "off in these cells"}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(env.core, "_maybe_run_daily_git_gc", lambda data_dir: off)
        reply = json.loads(env.call("engram_checkpoint", json.dumps({"message": "worker-stop cell"})))
    assert "error" not in reply, reply
    assert reply["version_control"].get("git_gc") == off, reply
    return reply["version_control"]


def _queue(home: Path) -> list:
    path = home / "db-backup" / ".pending" / "queue.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _done(home: Path) -> list:
    return [(e["turn"], e["seq"]) for e in _queue(home) if e.get("type") == "done"]


def _until(predicate) -> bool:
    deadline = time.monotonic() + WAIT_S
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class SlowJob:
    """The first commit step of the worker module blocks until `release` is set."""

    def __init__(self, env, mp: pytest.MonkeyPatch):
        self.entered, self.release, self.finished = threading.Event(), threading.Event(), threading.Event()
        import engram_snapshot_worker as sw

        self.sw = sw
        real_commit, real_done = sw._commit_snapshot_files, sw._mark_done

        def commit(*a, **k):
            if not self.entered.is_set():
                self.entered.set()
                self.release.wait(WAIT_S)
            return real_commit(*a, **k)

        def mark_done(turn, seq):
            real_done(turn, seq)
            self.finished.set()

        mp.setattr(sw, "_commit_snapshot_files", commit)
        mp.setattr(sw, "_mark_done", mark_done)


@pytest.fixture
def slow(env, monkeypatch):
    """A fresh arm whose first snapshot job is held in the worker."""
    env.arm()
    job = _hold_first_job(env, monkeypatch)
    yield job
    _let_go(job)


def _hold_first_job(env, mp: pytest.MonkeyPatch) -> SlowJob:
    job = SlowJob(env, mp)
    block = _take_snapshot(env)
    assert block.get("async") is True and block["enqueued_seq"] == 1, block
    assert job.entered.wait(WAIT_S), "the worker never reached the commit step"
    job.thread = job.sw._worker_thread
    return job


def _let_go(job: SlowJob) -> None:
    """Release the held job and end every worker of its module."""
    job.release.set()
    job.sw.stop_worker(timeout=WAIT_S)  # the newest one, when a cell started a second
    job.thread.join(WAIT_S)


def _release_once_a_stop_is_asked(job: SlowJob) -> threading.Thread:
    token = job.sw._stop

    def run():
        while not job.release.is_set():
            if token.wait(0.01):
                job.release.set()

    releaser = threading.Thread(target=run, daemon=True)
    releaser.start()
    return releaser


@contextlib.contextmanager
def _own_env_with_held_job():
    """An `Env` of its own, for a cell that closes it, with its first snapshot job held."""
    own, job = Env(), None
    with pytest.MonkeyPatch.context() as mp:
        try:
            own.arm()
            job = _hold_first_job(own, mp)
            yield own, job
        finally:
            if job is not None:
                # A job released after close() still reads the core live: give it its own Env's, not the
                # one close() put back.
                with pytest.MonkeyPatch.context() as late:
                    late.setitem(sys.modules, "engram_core", own.core)
                    _let_go(job)
            getattr(Env, "_stuck_workers", []).clear()
            if own.base.exists():  # the cell did not close it, or its close() skipped the cleanup
                own.close()
            shutil.rmtree(own.base, ignore_errors=True)  # a late job makes its folders again


def test_a_a_slow_job_of_the_old_home_writes_nothing_into_the_new_one(env, slow):
    old = env.home
    # A stop can only come from arm(): the job is released after arm() has begun, and only when it asks.
    releaser = _release_once_a_stop_is_asked(slow)
    new = env.arm()
    running_after_arm = slow.thread.is_alive()
    slow.release.set()  # an arm() that asked for no stop left the job held
    releaser.join(WAIT_S)
    assert slow.finished.wait(WAIT_S), "the held job never finished"

    assert _queue(new) == [], "the new home's queue holds lines of the old home's job"
    assert not running_after_arm, "arm() returned with the old home's worker still running"
    assert _done(old) == [(_queue(old)[0]["turn"], 1)], _queue(old)
    block = _take_snapshot(env)
    assert block["enqueued_seq"] == 1, block


def test_b_a_snapshot_after_arm_is_async_again_and_its_job_finishes(env):
    env.arm()
    first = _take_snapshot(env)
    assert first.get("async") is True, first
    idle = sys.modules["engram_snapshot_worker"]._worker_thread
    first_job = (first["enqueued_turn"], first["enqueued_seq"])
    assert _until(lambda: first_job in _done(env.home)), ("the first job never finished", _queue(env.home))
    new = env.arm()
    assert not idle.is_alive(), "arm() left the old home's idle worker running"
    block = _take_snapshot(env)
    assert block.get("async") is True, block
    job = (block["enqueued_turn"], block["enqueued_seq"])
    assert _until(lambda: job in _done(new)), ("the job never finished", _queue(new))


@pytest.mark.filterwarnings("ignore:snapshot worker still alive")
def test_c_a_worker_that_does_not_stop_in_time_makes_arm_raise(env, slow, monkeypatch):
    old = env.home
    monkeypatch.setattr(env, "worker_stop_bound_s", 0.3, raising=False)
    began = time.monotonic()
    with pytest.raises(RuntimeError) as failed:
        env.arm()
    assert time.monotonic() - began < 10.0, "the bound was not used"
    assert str(old) in str(failed.value)
    assert env.home == old and Path(env.core.DATA_DIR) == old, "the home changed under a running worker"
    with pytest.raises(RuntimeError):  # still running, so still refused
        env.arm()


def _refuse(env, monkeypatch) -> str:
    """One arm() that finds its worker unable to stop in time; the error text."""
    with monkeypatch.context() as short:
        short.setattr(env, "worker_stop_bound_s", 0.3)
        with pytest.raises(RuntimeError) as failed:
            env.arm()
    return str(failed.value)


@pytest.mark.filterwarnings("ignore:snapshot worker still alive")
def test_e_a_second_worker_does_not_hide_a_refused_one(env, slow, monkeypatch):
    old = env.home
    _refuse(env, monkeypatch)
    _take_snapshot(env)
    second = slow.sw._worker_thread
    assert second is not None and second is not slow.thread and second.is_alive(), second

    with pytest.raises(RuntimeError):
        env.arm()
    assert env.home == old and Path(env.core.DATA_DIR) == old, "the home changed under a running worker"
    assert second.is_alive(), "the refused arm() touched the second worker"

    slow.release.set()
    slow.thread.join(WAIT_S)
    assert not slow.thread.is_alive()
    new = env.arm()
    assert not second.is_alive(), "arm() left the second worker running"
    assert _queue(new) == [], _queue(new)


@pytest.mark.filterwarnings("ignore:snapshot worker still alive")
def test_f_the_teardown_reset_does_not_hide_a_refused_worker(env, slow, monkeypatch):
    old = env.home
    _refuse(env, monkeypatch)
    _stop_and_reset_snapshot_worker("cell f", first_join_s=0.1, bound_s=0.2)
    assert slow.sw._worker_thread is None and slow.thread.is_alive(), "the module still holds the refused thread"

    assert str(old) in _refuse(env, monkeypatch)
    assert env.home == old and Path(env.core.DATA_DIR) == old, "the home changed under a running worker"


def test_g_close_stops_the_worker():
    with _own_env_with_held_job() as (own, job):
        releaser = _release_once_a_stop_is_asked(job)
        own.close()
        running_after_close = job.thread.is_alive()
        job.release.set()
        releaser.join(WAIT_S)
        assert not running_after_close, "close() returned with its worker still running"


@pytest.mark.filterwarnings("ignore:snapshot worker still alive")
def test_h_close_cleans_up_and_raises_when_the_worker_will_not_stop(env):
    env.arm()  # a late job must never meet the template
    env_before, core_before = os.environ.get("ENGRAM_HOME"), sys.modules.get("engram_core")
    with _own_env_with_held_job() as (own, job):
        refused_home = own.home
        own.worker_stop_bound_s = 0.3
        with pytest.raises(RuntimeError) as failed:
            own.close()
        assert str(refused_home) in str(failed.value)
        assert job.thread.is_alive()
        assert not own.base.exists(), "close() raised and left its folder"
        assert os.environ.get("ENGRAM_HOME") == env_before
        assert sys.modules.get("engram_core") is core_before

        # Another Env, with another current home: refused too, and told whose worker it is.
        home = env.home
        with pytest.raises(RuntimeError) as later:
            env.arm()
        assert str(refused_home) in str(later.value) and str(home) not in str(later.value), later.value
        assert env.home == home


def test_d_with_no_worker_module_arm_starts_none(env, monkeypatch):
    monkeypatch.delitem(sys.modules, "engram_snapshot_worker", raising=False)
    before = set(threading.enumerate())
    home = env.arm()
    assert env.home == home
    assert "engram_snapshot_worker" not in sys.modules
    assert set(threading.enumerate()) == before


def test_d_with_no_worker_started_arm_changes_nothing_in_the_module(env, monkeypatch):
    import engram_snapshot_worker as sw

    token = threading.Event()
    monkeypatch.setattr(sw, "_worker_thread", None)
    monkeypatch.setattr(sw, "_stop", token)
    monkeypatch.setattr(sw, "_seq_counter", 7)
    before = set(threading.enumerate())
    home = env.arm()
    assert env.home == home
    assert not token.is_set() and sw._worker_thread is None and sw._seq_counter == 7
    assert set(threading.enumerate()) == before
