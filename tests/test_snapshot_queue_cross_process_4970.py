"""#4970: the snapshot queue is safe across server processes sharing one data dir.

Every guard the worker had was per process (a threading lock, an in-memory seq counter), so
two processes on one data dir handed out the same snapshot key (measured 3/3), could lose an
append to the other's compaction, could both drain one queue, and could delete each other's
not-yet-enqueued capture at startup.

The cells use real subprocesses (a small driver run with the test interpreter) on one temp
data dir. The driver puts a fake ``engram_core`` (DATA_DIR only) in sys.modules, so no server
import is needed.

Cells:
  a  two processes nap once each: two distinct keys, two snapshot files, two job lines
  a2 (in process) a seq whose capture failed is never handed out again; last-seq is written
  b  a compaction racing an append from another process loses nothing
  b2 the same race with a done / set_aside line as the appended entry, and with the compaction
     coming from the worker loop and from start_worker (with and without the drainer lock)
  c  two processes with workers on a queue of N jobs: each job committed exactly once
  c2 the same for two workers already running (steady-state loop, not startup replay)
  d  a process SIGKILLed while holding the queue lock (and one holding the drainer lock) does
     not block the next one; a held queue lock does block a live peer
  e  a young snapshot with no job survives another process's startup reclaim; an old one is
     reclaimed; a process that cannot get the drainer lock reclaims nothing
  f  lock files: created 0o600, a symlink in their place is refused
"""

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_TESTS_DIR)
_SRC = os.path.join(_REPO_ROOT, "src", "engram")
sys.path.append(_SRC)

import engram_snapshot_worker as w  # noqa: E402

DRIVER = textwrap.dedent('''
    import json, os, sys, threading, time, types, sqlite3
    sys.path.insert(0, SRC)
    data_dir, scenario, sync = sys.argv[1], sys.argv[2], sys.argv[3]
    extra = sys.argv[4:]
    core = types.ModuleType("engram_core")
    from pathlib import Path
    core.DATA_DIR = Path(data_dir)
    sys.modules["engram_core"] = core
    import engram_snapshot_worker as w

    def touch(name):
        Path(sync, name).write_text("1")

    def wait_for(name, timeout=30.0):
        end = time.time() + timeout
        while not Path(sync, name).exists():
            if time.time() > end:
                raise SystemExit("timeout waiting for " + name)
            time.sleep(0.02)

    def nap(turn=7):
        db = Path(data_dir) / "live.db"
        conn = sqlite3.connect(str(db))
        conn.execute("create table if not exists t (x)")
        conn.commit()
        seq = w.next_seq()
        cap = w.write_durable_snapshot(conn, turn, seq)
        assert not cap.get("error"), cap
        w.enqueue_job(turn, seq, "m", "nap", captured_at=cap.get("captured_at"))
        conn.close()
        return seq

    def queue_locked():
        ql = getattr(w, "_queue_locked", None)
        if ql is not None:
            return ql()
        return w._lock  # unmodified code: the only queue guard there is

    if scenario == "nap":
        w._seed_seq_counter()                 # "start": seed from disk
        touch("ready-" + extra[0])
        for other in extra[1:]:
            wait_for("ready-" + other)
        print(json.dumps({"seq": nap()}))
    elif scenario == "compact":
        real = os.replace
        def hook(src, dst, *a, **k):
            if str(dst).endswith("queue.jsonl"):
                touch("at_replace")
                wait_for("go")
            return real(src, dst, *a, **k)
        os.replace = hook
        with queue_locked():
            w._compact_queue_locked()
        touch("compacted")
    elif scenario in ("compact_loop", "compact_start"):
        real = os.replace
        def hook(src, dst, *a, **k):
            if str(dst).endswith("queue.jsonl"):
                touch("at_replace")
                wait_for("go")
            return real(src, dst, *a, **k)
        os.replace = hook
        if scenario == "compact_loop":
            w._QUEUE_COMPACT_THRESHOLD = 0
            w._loop_iteration(threading.Event())
        else:
            w._regenerate_derived_files = lambda p, **kw: None
            w._commit_snapshot_files = lambda mode, msg, extra_lines=None: {"git_committed": True}
            w.start_worker()
            w.stop_worker(timeout=5)
        touch("compacted")
    elif scenario == "append_kind":
        wait_for("at_replace")
        threading.Timer(1.5, lambda: touch("go")).start()
        kind = extra[0]
        if kind == "job":
            w.enqueue_job(99, 99, "late", "nap")
        elif kind == "done":
            w._mark_done(99, 99)
        else:
            w._set_aside_job({"turn": 99, "seq": 99},
                             {"reason": "r", "failures": 3, "first_failed_at": 1, "last_failed_at": 2},
                             {"turn": 100, "seq": 100})
        touch("appended")
    elif scenario == "append":
        wait_for("at_replace")
        threading.Timer(1.5, lambda: touch("go")).start()
        w.enqueue_job(99, 99, "late", "nap")
        touch("appended")
    elif scenario == "drain":
        name = extra[0]
        commits = Path(sync, "commits.log")
        cur = {}
        def regen(p, **kw):
            cur["key"] = Path(p).stem
        def commit(mode, msg, extra_lines=None):
            time.sleep(0.05)
            fd = os.open(str(commits), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            os.write(fd, (cur["key"] + "\\n").encode())
            os.close(fd)
            return {"git_committed": True, "commit_sha": "x"}
        w._regenerate_derived_files = regen
        w._commit_snapshot_files = commit
        touch("ready-" + name)
        for other in extra[1:]:
            wait_for("ready-" + other)
        w.start_worker()
        end = time.time() + 40
        while w._pending_jobs() and time.time() < end:
            time.sleep(0.05)
        time.sleep(1.0)
        w.stop_worker(timeout=5)
        print(json.dumps({"pending": len(w._pending_jobs())}))
    elif scenario == "drain_loop":
        # steady state: the worker is already running on an empty queue when the jobs arrive
        name = extra[0]
        commits = Path(sync, "commits.log")
        cur = {}
        def regen(p, **kw):
            cur["key"] = Path(p).stem
        def commit(mode, msg, extra_lines=None):
            time.sleep(0.05)
            fd = os.open(str(commits), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
            os.write(fd, (cur["key"] + "\\n").encode())
            os.close(fd)
            return {"git_committed": True, "commit_sha": "x"}
        w._regenerate_derived_files = regen
        w._commit_snapshot_files = commit
        w.start_worker()
        touch("started-" + name)
        for other in extra[1:]:
            wait_for("started-" + other)
        wait_for("jobs")
        w._work_event.set()                   # wake this worker's loop now
        end = time.time() + 40
        while w._pending_jobs() and time.time() < end:
            time.sleep(0.05)
        time.sleep(1.0)
        w.stop_worker(timeout=5)
        print(json.dumps({"pending": len(w._pending_jobs())}))
    elif scenario == "hold_queue":
        with queue_locked():
            touch("holding")
            time.sleep(600)
    elif scenario == "hold_drainer":
        with w._drainer_lock() as held:
            touch("holding-" + str(held))
            time.sleep(600)
    elif scenario == "try_drainer":
        with w._drainer_lock() as held:
            print(json.dumps({"held": held}))
    elif scenario == "start":
        w._regenerate_derived_files = lambda p, **kw: None
        w._commit_snapshot_files = lambda mode, msg, extra_lines=None: {"git_committed": True}
        w.start_worker()
        w.stop_worker(timeout=5)
''').replace("SRC", repr(_SRC))


@pytest.fixture
def rig(tmp_path):
    drv = tmp_path / "drv" / "driver.py"
    drv.parent.mkdir()
    drv.write_text(DRIVER)
    data = tmp_path / "data"
    sync = tmp_path / "sync"
    data.mkdir()
    sync.mkdir()
    procs = []

    class Rig:
        pass

    r = Rig()
    r.data, r.sync = data, sync
    r.pending = data / "db-backup" / ".pending"
    r.pending.mkdir(parents=True)

    def spawn(scenario, *extra):
        p = subprocess.Popen([sys.executable, str(drv), str(data), scenario, str(sync), *extra],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        procs.append(p)
        return p

    def wait_file(name, timeout=30.0):
        end = time.time() + timeout
        while not (sync / name).exists():
            assert time.time() < end, f"timed out waiting for {name}"
            time.sleep(0.02)

    def finish(p, timeout=60.0):
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err

    def entries():
        qp = r.pending / "queue.jsonl"
        if not qp.exists():
            return []
        return [json.loads(x) for x in qp.read_text().splitlines() if x.strip()]

    r.spawn, r.wait_file, r.finish, r.entries = spawn, wait_file, finish, entries
    yield r
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.communicate()


# ── cell a ─────────────────────────────────────────────────────────────────
def test_a_two_processes_nap_get_distinct_keys(rig):
    p1 = rig.spawn("nap", "p1", "p2")
    p2 = rig.spawn("nap", "p2", "p1")
    out = []
    for p in (p1, p2):
        rc, o, e = rig.finish(p)
        assert rc == 0, e
        out.append(json.loads(o.strip().splitlines()[-1])["seq"])
    assert out[0] != out[1], f"both processes were handed seq {out[0]}"
    jobs = [e for e in rig.entries() if e.get("type") == "job"]
    assert len(jobs) == 2 and len({(j["turn"], j["seq"]) for j in jobs}) == 2
    assert len(list(rig.pending.glob("snapshot-*.db"))) == 2, "a capture overwrote the other"


def test_a2_a_handed_out_seq_is_never_reused_even_if_its_capture_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "_data_dir", lambda: tmp_path)
    w._seq_counter = 0
    first = w.next_seq()   # the capture for this seq "fails": nothing is written
    w._seq_counter = 0     # and the in-memory cache is gone (a restart)
    second = w.next_seq()
    assert second > first
    last = (w._pending_dir() / "last-seq").read_text().strip()
    assert last == str(second)


# ── cell a3: upgrade path (data dir laid out before last-seq existed) ──────
def _lay_out_pre_4970(n=9):
    pend = w._pending_dir()
    pend.mkdir(parents=True, exist_ok=True)
    (pend / "queue.jsonl").write_text(
        "".join(json.dumps({"type": "job", "turn": 3, "seq": s}) + "\n" for s in (n - 4, n - 1)))
    (pend / ("snapshot-3-%d.db" % n)).write_bytes(b"x")
    (pend / ("set-aside-3-%d.db" % (n - 2))).write_bytes(b"x")
    assert not (pend / "last-seq").exists()


def test_a3_upgrade_path_first_seq_is_max_plus_one_then_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "_data_dir", lambda: tmp_path)
    w._seq_counter = 0
    _lay_out_pre_4970(n=9)
    assert w.next_seq() == 10
    assert (w._pending_dir() / "last-seq").read_text().strip() == "10"
    w._seq_counter = 0   # a second process starting after
    assert w.next_seq() == 11


def test_a3_last_seq_lower_than_disk_max_still_yields_max_plus_one(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "_data_dir", lambda: tmp_path)
    w._seq_counter = 0
    _lay_out_pre_4970(n=9)
    (w._pending_dir() / "last-seq").write_text("3\n")   # e.g. a restored backup
    assert w.next_seq() == 10
    assert (w._pending_dir() / "last-seq").read_text().strip() == "10"


# ── cell b ─────────────────────────────────────────────────────────────────
def test_b_append_during_compaction_survives(rig):
    lines = []
    for i in range(1, 6):
        lines.append({"type": "job", "turn": 1, "seq": i, "snapshot": f"snapshot-1-{i}.db"})
        lines.append({"type": "done", "turn": 1, "seq": i})
    (rig.pending / "queue.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))
    p1 = rig.spawn("compact", "x")
    rig.wait_file("at_replace")          # P1 has read the queue and is about to replace it
    p2 = rig.spawn("append", "x")        # P2 appends now; "go" comes 1.5 s later
    for p in (p1, p2):
        rc, o, e = rig.finish(p)
        assert rc == 0, e
    assert any(e.get("type") == "job" and e.get("seq") == 99 for e in rig.entries()), \
        "the appended job line was lost to the compaction's replace"


# ── cell b2 ────────────────────────────────────────────────────────────────
def _seed_done_pairs(rig):
    lines = []
    for i in range(1, 6):
        lines.append({"type": "job", "turn": 1, "seq": i, "snapshot": f"snapshot-1-{i}.db"})
        lines.append({"type": "done", "turn": 1, "seq": i})
    (rig.pending / "queue.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


@pytest.mark.parametrize("compactor", ["compact_loop", "compact_start", "compact_start_no_drainer"])
@pytest.mark.parametrize("kind", ["job", "done", "set_aside"])
def test_b2_append_of_any_kind_during_loop_or_startup_compaction_survives(rig, compactor, kind):
    _seed_done_pairs(rig)
    holder = None
    if compactor == "compact_start_no_drainer":
        holder = rig.spawn("hold_drainer", "x")
        rig.wait_file("holding-True")
        compactor = "compact_start"
    p1 = rig.spawn(compactor, "x")
    rig.wait_file("at_replace")          # P1 has read the queue and is about to replace it
    p2 = rig.spawn("append_kind", kind)  # P2 appends now; "go" comes 1.5 s later
    for p in (p1, p2):
        rc, o, e = rig.finish(p)
        assert rc == 0, e
    assert any(e.get("type") == kind and e.get("seq") == 99 for e in rig.entries()), \
        f"the appended {kind} line was lost to the compaction's replace"


# ── cell c ─────────────────────────────────────────────────────────────────
def test_c_two_workers_commit_each_job_exactly_once(rig):
    n = 12
    with open(rig.pending / "queue.jsonl", "w") as f:
        for i in range(1, n + 1):
            (rig.pending / f"snapshot-{i}-{i}.db").write_bytes(b"x")
            f.write(json.dumps({"type": "job", "turn": i, "seq": i, "snapshot": f"snapshot-{i}-{i}.db",
                                "ts": 1, "message": "m", "mode": "nap"}) + "\n")
    p1 = rig.spawn("drain", "a", "b")
    p2 = rig.spawn("drain", "b", "a")
    for p in (p1, p2):
        rc, o, e = rig.finish(p)
        assert rc == 0, e
        assert json.loads(o.strip().splitlines()[-1])["pending"] == 0, "a job was lost"
    commits = (rig.sync / "commits.log").read_text().split()
    assert len(commits) == n and len(set(commits)) == n, f"commits: {sorted(commits)}"
    done = [(e["turn"], e["seq"]) for e in rig.entries() if e.get("type") == "done"]
    assert len(done) == len(set(done)), "a job was marked done twice"


def test_c2_two_running_workers_commit_each_job_exactly_once(rig):
    """The steady-state loop (not startup replay) takes the drainer lock too."""
    n = 12
    p1 = rig.spawn("drain_loop", "a", "b")
    p2 = rig.spawn("drain_loop", "b", "a")
    rig.wait_file("started-a")
    rig.wait_file("started-b")
    tmp = rig.pending / "queue.jsonl.new"
    with open(tmp, "w") as f:
        for i in range(1, n + 1):
            (rig.pending / f"snapshot-{i}-{i}.db").write_bytes(b"x")
            f.write(json.dumps({"type": "job", "turn": i, "seq": i, "snapshot": f"snapshot-{i}-{i}.db",
                                "ts": 1, "message": "m", "mode": "nap"}) + "\n")
    os.replace(tmp, rig.pending / "queue.jsonl")
    (rig.sync / "jobs").write_text("1")
    for p in (p1, p2):
        rc, o, e = rig.finish(p)
        assert rc == 0, e
        assert json.loads(o.strip().splitlines()[-1])["pending"] == 0, "a job was lost"
    commits = (rig.sync / "commits.log").read_text().split()
    assert len(commits) == n and len(set(commits)) == n, f"commits: {sorted(commits)}"


# ── cell d ─────────────────────────────────────────────────────────────────
def test_d_killed_queue_lock_holder_does_not_block_the_next_process(rig):
    holder = rig.spawn("hold_queue", "x")
    rig.wait_file("holding")
    napper = rig.spawn("nap", "n1")
    time.sleep(1.5)
    assert napper.poll() is None, "the nap was not held back by a live queue-lock holder"
    holder.send_signal(signal.SIGKILL)
    t0 = time.time()
    rc, o, e = rig.finish(napper, timeout=30)
    assert rc == 0, e
    assert time.time() - t0 < 20


def test_d2_killed_drainer_lock_holder_does_not_block_the_next_process(rig):
    holder = rig.spawn("hold_drainer", "x")
    rig.wait_file("holding-True")
    rc, o, e = rig.finish(rig.spawn("try_drainer", "x"))
    assert rc == 0 and json.loads(o)["held"] is False, "a live holder did not exclude a second drainer"
    holder.send_signal(signal.SIGKILL)
    holder.wait(timeout=10)
    rc, o, e = rig.finish(rig.spawn("try_drainer", "x"))
    assert rc == 0 and json.loads(o)["held"] is True, "the lock outlived its killed holder"


# ── cell e ─────────────────────────────────────────────────────────────────
def _seed_two_snapshots(rig):
    young = rig.pending / "snapshot-5-1.db"
    old = rig.pending / "snapshot-5-2.db"
    young.write_bytes(b"young")
    old.write_bytes(b"old")
    t = time.time() - 7200  # well past any sane grace period
    os.utime(old, (t, t))
    return young, old


def test_e_young_snapshot_survives_startup_reclaim_old_one_is_reclaimed(rig):
    young, old = _seed_two_snapshots(rig)
    rc, o, e = rig.finish(rig.spawn("start", "x"))
    assert rc == 0, e
    assert young.exists(), "a young capture with no job yet was deleted by another process's startup"
    assert not old.exists(), "an old orphan was not reclaimed"
    assert "snapshot-5-1.db" in e, "the skipped file is not logged"


def test_e2_a_process_without_the_drainer_lock_reclaims_nothing(rig):
    young, old = _seed_two_snapshots(rig)
    holder = rig.spawn("hold_drainer", "x")
    rig.wait_file("holding-True")
    rc, o, e = rig.finish(rig.spawn("start", "x"))
    assert rc == 0, e
    assert old.exists() and young.exists(), "reclaim ran without the drainer lock"


# ── cell f ─────────────────────────────────────────────────────────────────
def test_f_lock_files_are_0600_and_a_symlink_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "_data_dir", lambda: tmp_path)
    with w._queue_locked():
        pass
    with w._drainer_lock() as held:
        assert held
    for name in ("queue.lock", "drainer.lock"):
        mode = (w._pending_dir() / name).stat().st_mode & 0o777
        assert mode == 0o600, f"{name} mode {oct(mode)}"
    lock = w._pending_dir() / "queue.lock"
    lock.unlink()
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    lock.symlink_to(target)
    with pytest.raises(OSError):
        with w._queue_locked():
            pass
    assert target.read_text() == "keep"
    # and a refused lock does not leave the in-process lock held
    assert w._lock.acquire(blocking=False)
    w._lock.release()
