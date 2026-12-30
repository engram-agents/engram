"""`Env.arm()` leaves no snapshot worker of the old home running when it changes the home.

The async snapshot worker is a module-level background thread and reads its paths live. A worker that a tool
call started on one home, and that is still in a job when `arm()` moves to the next, writes that job's "done"
line into the NEW home's queue, so the next job there is numbered 2 and not 1.

The job is made slow with an event these cells control, never with a sleep.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from _s41_harness import Env

WAIT_S = 30.0


@pytest.fixture(scope="module")
def env():
    e = Env()
    try:
        yield e
    finally:
        e.close()


def _take_snapshot(env) -> dict:
    """One checkpoint on the current home; the reply's snapshot block."""
    env.core._init_git()
    reply = json.loads(env.call("engram_checkpoint", json.dumps({"message": "worker-stop cell"})))
    assert "error" not in reply, reply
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
    job = SlowJob(env, monkeypatch)
    block = _take_snapshot(env)
    assert block.get("async") is True and block["enqueued_seq"] == 1, block
    assert job.entered.wait(WAIT_S), "the worker never reached the commit step"
    job.thread = job.sw._worker_thread
    yield job
    job.release.set()
    job.thread.join(WAIT_S)


def test_a_a_slow_job_of_the_old_home_writes_nothing_into_the_new_one(env, slow):
    old = env.home
    token = slow.sw._stop

    def release_once_a_stop_is_asked():
        # A stop can only come from arm(): the job is released after arm() has begun, and only when it asks.
        while not slow.release.is_set():
            if token.wait(0.01):
                slow.release.set()

    releaser = threading.Thread(target=release_once_a_stop_is_asked, daemon=True)
    releaser.start()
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
    new = env.arm()
    block = _take_snapshot(env)
    assert block.get("async") is True, block
    job = (block["enqueued_turn"], block["enqueued_seq"])
    assert _until(lambda: job in _done(new)), ("the job never finished", _queue(new))


@pytest.mark.filterwarnings("ignore:snapshot worker still alive")
def test_c_a_worker_that_does_not_stop_in_time_makes_arm_raise(env, slow, monkeypatch):
    old = env.home
    monkeypatch.setattr(env, "worker_stop_bound_s", 0.3, raising=False)
    with pytest.raises(RuntimeError) as failed:
        env.arm()
    assert str(old) in str(failed.value)
    assert env.home == old and Path(env.core.DATA_DIR) == old, "the home changed under a running worker"
    with pytest.raises(RuntimeError):  # still running, so still refused
        env.arm()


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
