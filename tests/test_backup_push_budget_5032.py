"""Contract tests for #5032: the off-disk backup push has its own time budget and a ``timeout`` result.

Written before the implementation. A program named ``git`` stands in front of the real one: it answers ``push``
as the cell says and hands everything else on. The budgets are patched to seconds: GIT_TIMEOUT also covers the
real ``git add`` and ``git commit`` of a cell, so it stays at 4 s or more. Only tmp-dir repos are touched.
"""

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import engram_core
import engram_snapshot_worker as worker

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-session-start-hook.py"
STATUS_NAME = "backup-push-status.json"
GH001 = "remote: error: GH001: Large files detected."
STEP = "git push -u origin HEAD"

pytestmark = [pytest.mark.usefixtures("isolate_hook_loads"),
              pytest.mark.skipif(os.name == "nt", reason="the stand-in git is a shell script")]


def sh(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, f"git {args} failed: {r.stderr}"
    return r.stdout.strip()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A tmp ENGRAM home with a bare remote; ``home.push(script)`` sets what ``git push`` does."""
    h, bare = tmp_path / "home", tmp_path / "remote.git"
    h.mkdir()
    sh(tmp_path, "init", "-q", "--bare", str(bare))
    sh(h, "init", "-q", "-b", "master")
    sh(h, "config", "user.email", "t@example.invalid")
    sh(h, "config", "user.name", "t")
    (h / ".gitignore").write_text("\n".join(engram_core.ENGRAM_GITIGNORE_PATTERNS) + "\n")
    (h / "graph_snapshot.md").write_text("0\n")
    sh(h, "add", "-A")
    sh(h, "commit", "-q", "-m", "first")
    sh(h, "remote", "add", "origin", str(bare))
    monkeypatch.setattr(engram_core, "DATA_DIR", h)
    monkeypatch.setattr(engram_core, "SNAPSHOT_PATH", h / "graph_snapshot.md")
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()

    class Home:
        path = h

        @staticmethod
        def push(script):
            fake.write_text(f'#!/bin/sh\nif [ "$1" = push ]; then\n{script}\nfi\nexec {shutil.which("git")} "$@"\n')
            fake.chmod(0o755)
            monkeypatch.setattr(engram_core, "GIT_EXE", str(fake))

        @staticmethod
        def status():
            return json.loads((h / STATUS_NAME).read_text())

    return Home


def budgets(monkeypatch, short, long):
    monkeypatch.setattr(engram_core, "GIT_TIMEOUT", short)
    monkeypatch.setattr(engram_core, "GIT_PUSH_TIMEOUT", long)


def via_worker(home, n="1"):
    (home.path / "graph_snapshot.md").write_text(n + "\n")
    return worker._commit_snapshot_files("nap", n)


def via_sync(home):
    (home.path / "graph_snapshot.md").write_text("sync\n")
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    with patch.object(engram_core, "_generate_snapshot", lambda c: "# snapshot\n"), \
         patch("engram_backup.dump_stripped", return_value={}), \
         patch.object(engram_core, "_maybe_run_daily_git_gc", return_value={"skipped": True}), \
         patch.object(engram_core, "_git_available", True):
        return engram_core._commit_snapshot_sync(conn, "t", "nap", skip_checkpoint=True)


def beating(path):
    """A child that writes on for a minute: it holds git's output open, as a transport helper does."""
    return f'( i=0; while [ $i -lt 300 ]; do echo . >> {path}; sleep 0.2; i=$((i+1)); done )'


def assert_stopped(beat):
    size = beat.stat().st_size
    assert size, "the child never ran, so this shows nothing"
    time.sleep(1.5)
    assert beat.stat().st_size == size, "a child of the stopped push was still running"


# -- the worker's push has its own budget ---------------------------------------
def test_the_push_budget_is_its_own_and_longer():
    assert engram_core.GIT_PUSH_TIMEOUT == 300
    assert engram_core.GIT_TIMEOUT == 15


def test_a_size_refusal_that_comes_after_the_old_limit_is_rejected_size(home, monkeypatch):
    budgets(monkeypatch, short=4, long=60)
    home.push(f'sleep 5; echo "{GH001}" >&2; exit 1')
    assert via_worker(home)["git_committed"] is True
    assert home.status()["result"] == "rejected-size"


def test_a_push_that_succeeds_after_the_old_limit_is_ok(home, monkeypatch):
    budgets(monkeypatch, short=4, long=60)
    home.push("sleep 5")
    assert via_worker(home)["remote_push"] == "success"
    assert home.status()["result"] == "ok"


def test_out_of_time_is_timeout_and_the_commit_stays(home, monkeypatch):
    budgets(monkeypatch, short=15, long=0.5)
    home.push("sleep 30")
    t0 = time.monotonic()
    r = via_worker(home)
    assert time.monotonic() - t0 < 10
    assert r["git_committed"] is True and r["commit_sha"] == sh(home.path, "rev-parse", "HEAD")
    assert r["remote_push"].startswith("timeout: ")
    st = home.status()
    assert st["result"] == "timeout"
    assert "did not finish within 0.5 s" in st["stderr_tail"] and STEP in st["stderr_tail"]


def test_out_of_time_leaves_no_child_and_does_not_wait_for_one(home, monkeypatch, tmp_path):
    """git's transport helper is a child that holds the output open and can go on sending."""
    budgets(monkeypatch, short=15, long=3)
    beat = tmp_path / "beat"
    home.push(f'{beating(beat)} & wait')
    t0 = time.monotonic()
    via_worker(home)
    assert time.monotonic() - t0 < 30
    assert home.status()["result"] == "timeout"
    assert_stopped(beat)


@pytest.mark.parametrize("code, words, result, text", [
    (0, "", "ok", "success"), (1, GH001, "rejected-size", f"failed: {GH001}")])
def test_a_git_that_has_ended_gives_its_own_answer_though_a_child_holds_the_output(
        home, monkeypatch, tmp_path, code, words, result, text):
    budgets(monkeypatch, short=15, long=3)
    beat = tmp_path / "beat"
    home.push(f'{beating(beat)} &\n[ -z "{words}" ] || echo "{words}" >&2\nexit {code}')
    assert via_worker(home)["remote_push"] == text
    assert home.status()["result"] == result
    assert_stopped(beat)


def test_what_the_host_said_before_a_stall_is_kept_and_the_step_too(home, monkeypatch):
    budgets(monkeypatch, short=15, long=3)
    home.push(f'echo "{"x" * 400}" >&2; echo "{GH001}" >&2; sleep 60')
    r = via_worker(home)
    st = home.status()
    assert st["result"] == "timeout"
    for said in (st["stderr_tail"], r["remote_push"]):
        assert GH001 in said and "within 3 s" in said and said.endswith(engram_core.BACKUP_PUSH_TIMEOUT_STEP)


@pytest.mark.parametrize("cut", [r"\342\200", r"\351"])
def test_a_stall_in_the_middle_of_a_character_is_a_timeout(home, monkeypatch, cut):
    """The host's text can stop inside a UTF-8 character; that must not turn the timeout into an exception."""
    budgets(monkeypatch, short=15, long=3)
    home.push(f"printf '{GH001} {cut}' >&2; exec sleep 60")
    assert via_worker(home)["remote_push"].startswith("timeout: ")
    st = home.status()
    assert st["result"] == "timeout" and GH001 in st["stderr_tail"] and STEP in st["stderr_tail"]


@pytest.mark.parametrize("last, result", [("exit 1", "rejected-size"), ("exec sleep 60", "timeout")])
def test_a_child_that_left_the_group_does_not_lose_what_the_host_said(home, monkeypatch, tmp_path, last, result):
    """It cannot be stopped with the group and keeps the pipe open past the kill."""
    budgets(monkeypatch, short=15, long=3)
    ran = tmp_path / "ran"
    home.push(f"""{sys.executable} -c 'import os, time; os.setsid(); open("{ran}", "w").close(); time.sleep(20)' &
printf '{GH001} \\351\\n' >&2; {last}""")  # a lone latin-1 byte: this text is decoded on its own path
    t0 = time.monotonic()
    via_worker(home)
    assert ran.exists() and 7 < time.monotonic() - t0 < 19, "the child did not hold the pipe, or the caller waited for it"
    st = home.status()
    assert st["result"] == result and GH001 in st["stderr_tail"]


def test_the_last_success_survives_a_timeout(home, monkeypatch):
    budgets(monkeypatch, short=15, long=20)
    via_worker(home, "1")
    first = home.status()["last_success_utc"]
    assert first
    budgets(monkeypatch, short=15, long=0.5)
    home.push("sleep 30")
    via_worker(home, "2")
    st = home.status()
    assert (st["result"], st["last_success_utc"], st["ahead"]) == ("timeout", first, 1)


# -- what is NOT a timeout -------------------------------------------------------
@pytest.mark.parametrize("words", ["fatal: unable to access: Connection timed out", "nope",
                                   "Command timed out after 15 seconds"])
def test_a_failure_the_push_itself_reports_is_error(home, monkeypatch, words):
    budgets(monkeypatch, short=15, long=20)
    home.push(f'echo "{words}" >&2; exit 1')
    r = via_worker(home)
    assert home.status()["result"] == "error"
    assert r["remote_push"].startswith("failed: ") and words in r["remote_push"]


def test_a_git_that_cannot_start_is_error(home, monkeypatch, tmp_path):
    monkeypatch.setattr(engram_core, "GIT_EXE", str(tmp_path / "no-such-git"))
    push = engram_core._push_head_ensuring_upstream(timeout=5)
    assert push.returncode != 0
    assert engram_core._push_result(push, True) == "error"


# -- which call uses which budget ------------------------------------------------
def recorded(result_value=0):
    seen = []

    def fake(timeout=None):
        seen.append(timeout)
        return subprocess.CompletedProcess([], result_value, "", "")
    return seen, fake


def layout_only(monkeypatch):
    """The other push of each path: the layout commit is this run's whole commit."""
    monkeypatch.setattr(worker, "make_layout_commit",
                        lambda git, d: {"ok": True, "made": True, "sha": git("rev-parse", "HEAD").stdout.strip()})
    monkeypatch.setattr(worker, "stage_split_dump", lambda *a, **k: {"ok": True})


@pytest.mark.parametrize("layout", [False, True])
def test_the_worker_uses_the_long_budget(home, monkeypatch, layout):
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    if layout:
        (home.path / "knowledge.sql.d").mkdir()
        (home.path / "knowledge.sql.d" / "MANIFEST.json").write_text("{}")
        sh(home.path, "add", "-A", "-f")
        sh(home.path, "commit", "-q", "-m", "parts")
        layout_only(monkeypatch)
        r = worker._commit_snapshot_files("nap", "x")
        assert r["layout_commit_sha"] == r["commit_sha"]
    else:
        r = via_worker(home)
    assert r["git_committed"] is True, r
    assert seen == [engram_core.GIT_PUSH_TIMEOUT]


def test_the_direct_path_keeps_the_short_limit_and_says_timeout(home, monkeypatch):
    budgets(monkeypatch, short=4, long=60)
    home.push("exec sleep 60")
    t0 = time.monotonic()
    r = via_sync(home)
    assert time.monotonic() - t0 < 30
    assert r["git_committed"] is True, r
    assert r["remote_push"].startswith("timeout: ") and "within 4 s" in r["remote_push"]
    assert STEP in r["remote_push"]


@pytest.fixture
def fresh_worker(home, monkeypatch):
    """The worker module as a new process has it, on the tmp home; its thread is stopped at the end."""
    monkeypatch.setattr(worker, "_data_dir", lambda: home.path)
    monkeypatch.setattr(worker, "_regenerate_derived_files", lambda snap, captured_at=None: None)
    worker.stop_worker(timeout=20)
    for name, value in (("_started", False), ("_worker_thread", None), ("_seq_counter", 0), ("_push_owed", False)):
        monkeypatch.setattr(worker, name, value)
    worker._work_event.clear()
    yield worker
    worker.stop_worker(timeout=20)


def enqueue(home, turn, seq):
    worker._pending_dir().mkdir(parents=True, exist_ok=True)
    (worker._pending_dir() / worker._snapshot_name(turn, seq)).write_bytes(b"x")
    (home.path / "graph_snapshot.md").write_text(f"{turn}.{seq}\n")
    worker.enqueue_job(turn, seq, f"job {seq}", "nap")


def wait_until(true, seconds=30):
    end = time.monotonic() + seconds
    while not true() and time.monotonic() < end:
        time.sleep(0.05)
    assert true()


def settle(worker):
    """Two more wakes of the thread, so that a push it should not make has had its chance."""
    for _ in range(2):
        worker._work_event.set()
        wait_until(lambda: not worker._work_event.is_set())
        time.sleep(0.3)


@pytest.mark.parametrize("jobs", [1, 3])
def test_the_start_waits_for_no_push_however_many_jobs_are_left(home, monkeypatch, tmp_path, fresh_worker, jobs):
    """start_worker drains what an earlier process left BEFORE the server answers its client."""
    budgets(monkeypatch, short=15, long=60)
    pushes = tmp_path / "pushes"
    home.push(f"echo . >> {pushes}; exec sleep 8")
    changing_snapshot(home, monkeypatch)
    for seq in range(1, jobs + 1):
        enqueue(home, 1, seq)
    before = int(sh(home.path, "rev-list", "--count", "HEAD"))
    t0 = time.monotonic()
    worker.start_worker()
    assert time.monotonic() - t0 < 6, "the start waited for a push"
    assert not worker._pending_jobs() and int(sh(home.path, "rev-list", "--count", "HEAD")) == before + jobs
    wait_until(lambda: (home.path / STATUS_NAME).exists())
    assert home.status()["result"] == "ok" and pushes.read_text() == ".\n"


def test_one_push_after_the_replay_carries_every_commit_and_has_the_long_limit(home, monkeypatch, tmp_path, fresh_worker):
    real, seen = engram_core._push_head_ensuring_upstream, []

    def push(timeout=None):
        seen.append((timeout, threading.current_thread() is worker._worker_thread))
        return real(timeout=timeout)
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", push)
    changing_snapshot(home, monkeypatch)
    for seq in (1, 2, 3):
        enqueue(home, 1, seq)
    before = int(sh(home.path, "rev-list", "--count", "HEAD"))
    worker.start_worker()
    assert int(sh(home.path, "rev-list", "--count", "HEAD")) == before + 3
    wait_until(lambda: (home.path / STATUS_NAME).exists())
    settle(worker)
    assert seen == [(engram_core.GIT_PUSH_TIMEOUT, True)]
    head = sh(home.path, "rev-parse", "HEAD")
    assert sh(tmp_path / "remote.git", "rev-parse", "master") == head
    st = home.status()
    assert (st["result"], st["last_commit_sha"], st["ahead"]) == ("ok", head, 0)


def changing_snapshot(home, monkeypatch):
    """Each job changes a snapshot file, as a real dump does, so each job makes a commit of its own."""
    count = iter(range(100))
    monkeypatch.setattr(worker, "_regenerate_derived_files",
                        lambda snap, captured_at=None: (home.path / "graph_snapshot.md").write_text(f"dump {next(count)}\n"))


def test_the_owed_push_records_the_commit_it_carries(home, monkeypatch, fresh_worker):
    """Another process may commit between the replay and the push."""
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    enqueue(home, 1, 1)
    real = threading.Thread.start

    def late(thread):
        if thread.name == "engram-snapshot-worker":
            sh(home.path, "commit", "-q", "--allow-empty", "-m", "another process")
        real(thread)
    monkeypatch.setattr(threading.Thread, "start", late)
    worker.start_worker()
    wait_until(lambda: (home.path / STATUS_NAME).exists())
    assert home.status()["last_commit_sha"] == sh(home.path, "rev-parse", "HEAD")


def test_a_failed_push_after_the_replay_is_recorded_and_not_repeated(home, monkeypatch, tmp_path, fresh_worker):
    pushes = tmp_path / "pushes"
    home.push(f'echo . >> {pushes}; echo "{GH001}" >&2; exit 1')
    enqueue(home, 1, 1)
    worker.start_worker()
    wait_until(lambda: (home.path / STATUS_NAME).exists())
    settle(worker)
    assert home.status()["result"] == "rejected-size" and pushes.read_text() == ".\n"


def test_a_job_that_comes_before_the_owed_push_carries_it(home, monkeypatch, fresh_worker):
    """The thread drains first: one push then serves the replayed commits and the new one."""
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    changing_snapshot(home, monkeypatch)
    enqueue(home, 1, 1)
    real = threading.Thread.start

    def late(thread):
        if thread.name == "engram-snapshot-worker":
            enqueue(home, 2, 2)
        real(thread)
    monkeypatch.setattr(threading.Thread, "start", late)
    worker.start_worker()
    wait_until(lambda: seen and not worker._pending_jobs())
    settle(worker)
    assert seen == [engram_core.GIT_PUSH_TIMEOUT]


def test_the_owed_push_is_made_also_when_the_next_job_fails(home, monkeypatch, fresh_worker):
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    regenerated = []

    def once(snap, captured_at=None):
        regenerated.append(snap)
        if len(regenerated) > 1:
            raise OSError("disk full")
    monkeypatch.setattr(worker, "_regenerate_derived_files", once)
    enqueue(home, 1, 1)
    enqueue(home, 1, 2)
    worker.start_worker()
    wait_until(lambda: seen)
    settle(worker)
    assert seen == [engram_core.GIT_PUSH_TIMEOUT] and len(worker._pending_jobs()) == 1


def test_the_owed_push_does_not_wait_for_the_next_timed_wake(home, monkeypatch, fresh_worker):
    """In a new process nothing has been queued yet, so only start_worker itself can wake the thread."""
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    monkeypatch.setattr(worker, "WAKE_INTERVAL_SECS", 3600)
    enqueue(home, 1, 1)
    worker._work_event.clear()
    worker.start_worker()
    wait_until(lambda: seen)


def test_a_worker_told_to_stop_leaves_the_owed_push_to_the_next(home, monkeypatch, fresh_worker):
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    real, calls = worker._drain_pending, []

    def stopped_in_the_thread(stop=None):
        calls.append(1)
        done = real(stop)
        if len(calls) == 2:
            stop.set()
        return done
    monkeypatch.setattr(worker, "_drain_pending", stopped_in_the_thread)
    enqueue(home, 1, 1)
    worker.start_worker()
    worker._worker_thread.join(30)
    assert not worker._worker_thread.is_alive() and seen == []
    worker.start_worker()
    wait_until(lambda: seen)
    settle(worker)
    assert seen == [engram_core.GIT_PUSH_TIMEOUT]


def test_a_replay_that_breaks_still_gets_its_commits_pushed(home, monkeypatch, fresh_worker):
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    real, calls = worker._drain_pending, []

    def breaks_once(stop=None):
        calls.append(1)
        done = real(stop)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return done
    monkeypatch.setattr(worker, "_drain_pending", breaks_once)
    enqueue(home, 1, 1)
    worker.start_worker()
    wait_until(lambda: seen)
    enqueue(home, 2, 2)
    wait_until(lambda: len(seen) == 2)
    settle(worker)
    assert seen == [engram_core.GIT_PUSH_TIMEOUT] * 2


@pytest.mark.parametrize("left", [False, True])
def test_a_start_that_commits_nothing_pushes_nothing(home, monkeypatch, fresh_worker, left):
    seen, fake = recorded()
    monkeypatch.setattr(engram_core, "_push_head_ensuring_upstream", fake)
    if left:
        enqueue(home, 1, 1)
        sh(home.path, "add", "-A")
        sh(home.path, "commit", "-q", "-m", "by hand")
    worker.start_worker()
    settle(worker)
    assert seen == [] and not worker._pending_jobs()


def test_every_push_call_site_is_listed_here():
    """A new caller, in any module, must choose a budget on purpose."""
    root, calls = REPO_ROOT / "src" / "engram", []
    for path in sorted(root.rglob("*.py")):
        for args in re.findall(r"(?<!def )\b_push_head_ensuring_upstream\(([^\n]*)\n", path.read_text(encoding="utf-8")):
            calls.append((path.relative_to(root).as_posix(), args))
    assert calls == [("engram_core.py", ")")] * 2 + [
        ("engram_snapshot_worker.py", "timeout=engram_core.GIT_PUSH_TIMEOUT)")]


# -- readers ---------------------------------------------------------------------
def test_the_view_names_the_next_step_for_a_timeout_only(home):
    for result in ("timeout", "error", "refused", "ok"):
        engram_core._write_backup_push_status(result=result, stderr="x", commit_sha="a", ahead=1, behind=0)
        view = engram_core._backup_push_view()
        assert view["result"] == result
        assert (STEP in view.get("next_step", "")) is (result == "timeout")
        assert ("next_step" in view) is (result == "timeout")


def test_a_timeout_flares_like_any_failure(home):
    view = {"result": "timeout", "last_success_utc": None, "behind": 0}
    assert engram_core._backup_push_flare(view) is True
    assert engram_core._backup_push_flare({**view, "last_success_utc": engram_core._utc_stamp()}) is False


def test_the_session_start_line_names_the_next_step(home, monkeypatch):
    budgets(monkeypatch, short=15, long=0.5)
    home.push("sleep 30")
    via_worker(home)
    monkeypatch.setenv("ENGRAM_HOME", str(home.path))
    monkeypatch.setitem(sys.modules, "context_tracker", MagicMock())
    spec = importlib.util.spec_from_file_location("engram_session_start_hook", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    line = mod._backup_push_health_line(str(home.path))
    assert "timeout since never" in line and "\n" not in line
    assert STEP in line and "ENGRAM home" in line and "answer" in line


def test_the_step_fits_the_120_characters_the_session_start_line_keeps():
    assert len(engram_core.BACKUP_PUSH_TIMEOUT_STEP) <= 120
