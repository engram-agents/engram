"""#4960: a job-specific failing snapshot job is set aside after a discriminator; an
environment fault backs the worker off; the hole stays loud.

Design of record: the design comment on #4960 and the design seat's ruling on it (its
process rule 8: these cells exist and are red before the code), plus the two accepted
amendments (by hand is discard only; the kept snapshot is renamed so a downgrade cannot
commit it).

The rule under test. After K = 10 identical failures of the head pending job the worker
tries the NEXT job once, with extra commit-message lines. Only if that job COMMITS
(git_committed True; a benign no-commit is no proof) is the head job set aside. Any other
outcome (the next job fails the same way, fails differently, is a benign no-op, or does
not exist) sets nothing aside and backs the worker off (30 s doubling to 3600 s).

Cells:
   1 head always fails, a later job commits: set aside after K, drain continues
   2 head alone: never set aside; backoff reaches the cap; worker-state shows it
   3 head and next fail the same way: nothing set aside; backoff
   4 head and next fail differently: nothing set aside (4b: benign no-op is no proof)
   5 a failure that clears before K: nothing set aside; backoff is 30 s after success
   6 compaction keeps an uncleared set_aside and its job; drops all three once cleared
   7 downgrade (old pending rule) reads the set-aside job as pending
   8 the landing commit carries the trailer and the turn line (real git)
   9 the backlog reader: line, a day later, cleared; backup_ok untouched
  10 resolve_anchor: unresolved / set_aside_gap for a trailer commit; control still pairs
  11 K is bound to BACKLOG_THRESHOLD_SECS
  12 a job enqueued during backoff wakes the worker and is tried once
  13 discard request: cleared entry, files gone, request gone; unknown request removed
  14 downgrade, end to end: the old build retires the job with no commit (real git)
  15 orphan reclaim leaves set-aside-* files alone
  16 (mutants, run by hand, see the PR)
  17 the seq counter is seeded above set-aside jobs
  18 the by-hand tool: list, and discard needs --yes and writes only the request file
  19 SessionStart prints every line the reader returns
"""

import contextlib
import importlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src" / "engram"
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if str(_SRC) not in sys.path:
    sys.path.append(str(_SRC))
if _TESTS_DIR not in sys.path:
    sys.path.append(_TESTS_DIR)

import engram_snapshot_worker as w  # noqa: E402

K = 10
FAIL_LOCK = {"git_committed": False, "reason": "git add failed: index.lock held"}
FAIL_OTHER = {"git_committed": False, "reason": "git commit failed: disk full"}
BENIGN = {"git_committed": False, "reason": "no changes since last commit"}
OK = {"git_committed": True, "commit_sha": "abc"}


def _need(name):
    """The worker must have ``name``; a missing symbol is a red assertion, not an ImportError."""
    obj = getattr(w, name, None)
    assert obj is not None, f"engram_snapshot_worker has no {name}"
    return obj


def _bl():
    sys.modules.pop("engram_snapshot_backlog", None)
    return importlib.import_module("engram_snapshot_backlog")


# ── the simple rig: tmp data dir, commit and regen stubbed ─────────────────
@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "_data_dir", lambda: tmp_path)
    w.stop_worker(timeout=1.0)
    w._seq_counter = 0
    w._started = False
    w._worker_thread = None
    w._stop = threading.Event()
    w._work_event.clear()
    w._logged_failures.clear()
    for name, value in (("_head_failure", None), ("_backoff_secs", 30.0), ("_next_try_at", None)):
        monkeypatch.setattr(w, name, value, raising=False)
    r = _Rig(tmp_path, monkeypatch)
    yield r
    w.stop_worker(timeout=1.0)


class _Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.behaviour = {}   # turn -> commit result dict (default OK)
        self.calls = []       # (turn, extra_lines) per commit attempt
        self.times = []       # (turn, clock) per commit attempt
        self.cur = None
        self.t = [1_000_000.0]
        self.log = io.StringIO()
        monkeypatch.setattr(w, "_now", lambda: self.t[0], raising=False)
        monkeypatch.setattr(w, "_regenerate_derived_files", self._regen)
        monkeypatch.setattr(w, "_commit_snapshot_files", self._commit)

    def _regen(self, p, **kw):
        self.cur = int(Path(p).stem.split("-")[1])

    def _commit(self, mode, msg, extra_lines=None):
        self.calls.append((self.cur, extra_lines))
        self.times.append((self.cur, self.t[0]))
        b = self.behaviour.get(self.cur, OK)
        return b() if callable(b) else b

    @property
    def pending(self):
        return self.tmp / "db-backup" / ".pending"

    def add_job(self, turn, seq=1, message="m", mode="nap", captured_at=None):
        w._pending_dir().joinpath(f"snapshot-{turn}-{seq}.db").write_bytes(b"x")
        w.enqueue_job(turn, seq, message, mode, captured_at=captured_at)

    def drain(self):
        with contextlib.redirect_stderr(self.log):
            return w._drain_pending()

    def advance_to_next_try(self):
        nt = getattr(w, "_next_try_at", None)
        if nt is not None:
            self.t[0] = max(self.t[0], nt + 1.0)

    def entries(self):
        qp = self.pending / "queue.jsonl"
        return [json.loads(l) for l in qp.read_text().splitlines() if l.strip()]

    def of_type(self, typ):
        return [e for e in self.entries() if e.get("type") == typ]

    def state(self):
        p = self.pending / "worker-state.json"
        return json.loads(p.read_text()) if p.exists() else None

    def count_attempts(self, turn):
        return sum(1 for t, _ in self.calls if t == turn)


def _set_aside_once(rig, drains=K):
    """Head turn 1 fails; turn 2 commits; turn 3 commits. Returns after ``drains`` drains."""
    rig.add_job(1, 1, "head")
    rig.add_job(2, 1, "next")
    rig.add_job(3, 1, "third")
    rig.behaviour[1] = FAIL_LOCK
    for _ in range(drains):
        rig.drain()


# ── cell 1 ──────────────────────────────────────────────────────────────────
def test_c01_head_set_aside_after_k_failures_and_drain_continues(rig):
    rig.add_job(1, 1, "head", captured_at="2026-11-20 10:00:00 UTC")
    rig.add_job(2, 1, "next")
    rig.add_job(3, 1, "third")
    rig.behaviour[1] = FAIL_LOCK
    for i in range(K - 1):
        rig.drain()
        assert rig.of_type("set_aside") == [], f"set aside after only {i + 1} failures"
    done = rig.drain()  # the K-th failure
    sa = rig.of_type("set_aside")
    assert len(sa) == 1, rig.log.getvalue()
    e = sa[0]
    assert (e["turn"], e["seq"]) == (1, 1)
    assert e["reason"] == "git add failed: index.lock held"
    assert e["failures"] == K
    assert e["snapshot"] == "set-aside-1-1.db"
    assert e["landed_by"] == [2, 1]
    for k in ("first_failed_at", "last_failed_at", "set_aside_at"):
        assert k in e, k
    assert (rig.pending / "set-aside-1-1.db").exists()
    assert not (rig.pending / "snapshot-1-1.db").exists()
    assert done == 2, "the probe job and the third job both commit in the same drain"
    assert w._pending_jobs() == []
    probe_extra = [x for t, x in rig.calls if t == 2][0]
    assert probe_extra and any(l.startswith("Skips-set-aside: turn=1 seq=1") for l in probe_extra)
    assert "captured_at=2026-11-20 10:00:00 UTC" in "\n".join(probe_extra)
    third_extra = [x for t, x in rig.calls if t == 3][0]
    assert not third_extra, "only the probe carries the trailer"
    assert [(x["turn"], x["seq"]) for x in _need("_set_aside_entries")()] == [(1, 1)]


# ── cell 2 ──────────────────────────────────────────────────────────────────
def test_c02_head_alone_never_set_aside_backoff_reaches_cap(rig):
    rig.add_job(1, 1, "head")
    rig.behaviour[1] = FAIL_LOCK
    waits = []
    for _ in range(K + 8):
        rig.drain()
        waits.append(float(_need("_backoff_secs")))
        rig.advance_to_next_try()
    assert rig.of_type("set_aside") == []
    assert (rig.pending / "snapshot-1-1.db").exists()
    assert waits[: K - 1] == [30.0] * (K - 1), "no backoff before K failures"
    # the first backoff wait is the base 30 s (#4960 round 2), then it doubles to the cap
    assert waits[K - 1:] == [30.0, 60.0, 120.0, 240.0, 480.0, 960.0, 1920.0, 3600.0, 3600.0]
    st = rig.state()
    assert st is not None, "worker-state.json is written while backing off"
    assert st["backoff_secs"] == 3600.0
    assert st["next_try_at"] is not None
    assert st["head"]["turn"] == 1 and st["head"]["seq"] == 1 and st["head"]["failures"] == K + 8
    assert st["head"]["reason"] == "git add failed: index.lock held"


# ── cell 3 ──────────────────────────────────────────────────────────────────
def test_c03_same_reason_on_next_job_is_environment(rig):
    rig.add_job(1, 1, "head")
    rig.add_job(2, 1, "next")
    rig.behaviour[1] = FAIL_LOCK
    rig.behaviour[2] = FAIL_LOCK
    for _ in range(K + 2):
        rig.drain()
        rig.advance_to_next_try()
    assert rig.of_type("set_aside") == []
    assert (rig.pending / "snapshot-1-1.db").exists() and (rig.pending / "snapshot-2-1.db").exists()
    assert [j["turn"] for j in w._pending_jobs()] == [1, 2]
    assert float(_need("_backoff_secs")) > 30.0
    assert rig.state()["next_try_at"] is not None


# ── cell 4 ──────────────────────────────────────────────────────────────────
def test_c04_different_reasons_set_nothing_aside(rig):
    rig.add_job(1, 1, "head")
    rig.add_job(2, 1, "next")
    rig.behaviour[1] = FAIL_LOCK
    rig.behaviour[2] = FAIL_OTHER
    for _ in range(K + 2):
        rig.drain()
        rig.advance_to_next_try()
    assert rig.of_type("set_aside") == []
    assert [j["turn"] for j in w._pending_jobs()] == [1, 2]
    assert float(_need("_backoff_secs")) > 30.0


def test_c04b_a_benign_no_commit_is_not_proof(rig):
    rig.add_job(1, 1, "head")
    rig.add_job(2, 1, "next")
    rig.add_job(3, 1, "third")
    rig.behaviour[1] = FAIL_LOCK
    rig.behaviour[2] = BENIGN
    for _ in range(K):
        rig.drain()
    assert rig.of_type("set_aside") == [], "a benign no-commit is not a commit"
    assert (rig.pending / "snapshot-1-1.db").exists()
    assert _need("_next_try_at") is not None, "backing off (the first wait is the base 30 s)"


# ── cell 5 ──────────────────────────────────────────────────────────────────
def test_c05_failure_that_clears_before_k(rig):
    rig.add_job(1, 1, "head")
    rig.add_job(2, 1, "next")
    rig.behaviour[1] = FAIL_LOCK
    for _ in range(5):
        rig.drain()
    st = rig.state()
    assert st is not None and st["head"]["failures"] == 5 and st["next_try_at"] is None
    for _ in range(K - 1 - 5):
        rig.drain()
    rig.behaviour[1] = OK
    done = rig.drain()
    assert done == 2
    assert rig.of_type("set_aside") == []
    assert float(_need("_backoff_secs")) == 30.0
    assert _need("_wait_timeout")() == 30.0
    assert rig.state() is None, "worker-state.json is removed on recovery"
    assert getattr(w, "_head_failure", "unset") is None


def test_c05b_backoff_resets_after_success(rig):
    rig.add_job(1, 1, "head")
    rig.behaviour[1] = FAIL_LOCK
    for _ in range(K + 3):
        rig.drain()
        rig.advance_to_next_try()
    assert float(_need("_backoff_secs")) > 30.0
    rig.behaviour[1] = OK
    assert rig.drain() == 1
    assert float(w._backoff_secs) == 30.0
    assert w._wait_timeout() == 30.0
    assert rig.state() is None


# ── cell 6 ──────────────────────────────────────────────────────────────────
def _write_queue(rig, entries):
    qp = w._queue_path()
    qp.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def _job(turn, seq, ts=1_000.0, mode="nap", message="m"):
    return {"type": "job", "turn": turn, "seq": seq, "snapshot": f"snapshot-{turn}-{seq}.db",
            "ts": ts, "message": message, "mode": mode}


def _aside(turn, seq, **kw):
    e = {"type": "set_aside", "turn": turn, "seq": seq, "reason": "git add failed: x", "failures": 10,
         "first_failed_at": 1.0, "last_failed_at": 2.0, "set_aside_at": 3.0,
         "snapshot": f"set-aside-{turn}-{seq}.db", "landed_by": [turn + 1, 1]}
    e.update(kw)
    return e


def test_c06_compaction_keeps_the_hole_until_cleared(rig):
    _write_queue(rig, [_job(1, 1), _aside(1, 1), _job(2, 1), {"type": "done", "turn": 2, "seq": 1},
                       _job(3, 1), {"type": "done", "turn": 3, "seq": 1}])
    with w._lock:
        w._compact_queue_locked()
    kept = rig.entries()
    assert any(e["type"] == "set_aside" and (e["turn"], e["seq"]) == (1, 1) for e in kept), kept
    assert any(e["type"] == "job" and (e["turn"], e["seq"]) == (1, 1) for e in kept), kept
    assert not any((e["turn"], e["seq"]) in ((2, 1), (3, 1)) for e in kept)
    with w._lock:
        w._append_entry({"type": "set_aside_cleared", "turn": 1, "seq": 1, "action": "discard", "cleared_at": 9.0})
        w._compact_queue_locked()
    assert rig.entries() == [], "cleared: job, set_aside and cleared entry may all go"


# ── cell 7 ──────────────────────────────────────────────────────────────────
def _frozen_old_pending_jobs(entries):
    """dev's _pending_jobs body at the cut for #4960, copied verbatim (an older build)."""
    done = set()
    jobs = []
    for e in entries:
        key = (e.get("turn"), e.get("seq"))
        if e.get("type") == "done":
            done.add(key)
        elif e.get("type") == "job":
            jobs.append(e)
    return [j for j in jobs if (j.get("turn"), j.get("seq")) not in done]


def test_c07_old_pending_rule_reads_the_set_aside_job_as_pending(rig):
    _set_aside_once(rig)
    entries = rig.entries()
    assert any(e["type"] == "set_aside" for e in entries), "rig: no set_aside entry was written"
    old = [(j["turn"], j["seq"]) for j in _frozen_old_pending_jobs(entries)]
    assert old == [(1, 1)], "a downgraded build must see the set-aside job as pending again"
    assert w._pending_jobs() == [], "the new build must not"


# ── cell 11 ─────────────────────────────────────────────────────────────────
def test_c11_k_is_bound_to_the_backlog_threshold():
    bl = _bl()
    assert _need("WAKE_INTERVAL_SECS") == 30.0
    assert _need("SET_ASIDE_AFTER") == K
    assert w.SET_ASIDE_AFTER * w.WAKE_INTERVAL_SECS == bl.BACKLOG_THRESHOLD_SECS


# ── cell 12 ─────────────────────────────────────────────────────────────────
def test_c12_a_job_enqueued_during_backoff_wakes_the_worker_and_is_tried_once(rig):
    rig.add_job(1, 1, "head")
    rig.behaviour[1] = FAIL_LOCK
    for _ in range(K + 2):
        rig.drain()
        rig.advance_to_next_try()
    backoff = float(_need("_backoff_secs"))
    assert backoff > 30.0
    next_try = w._next_try_at
    assert w._wait_timeout() >= 0.0
    w._work_event.clear()
    rig.t[0] = next_try - backoff / 2  # in the middle of the backoff window
    assert w._wait_timeout() == pytest.approx(backoff / 2)
    before = rig.count_attempts(1)
    rig.behaviour[2] = FAIL_LOCK  # the fault is still in the environment: the new job fails too
    rig.add_job(2, 1, "newer")  # a checkpoint
    assert w._work_event.is_set(), "enqueue wakes the worker"
    stop = threading.Event()
    with contextlib.redirect_stderr(rig.log):
        _need("_loop_iteration")(stop)
    assert rig.count_attempts(1) == before + 1, "the head is tried once for this wake"
    assert float(w._backoff_secs) == backoff, "an early try does not escalate the backoff"
    assert w._next_try_at == next_try, "an early try does not move the scheduled try"
    assert rig.of_type("set_aside") == []


# ── cell 13 ─────────────────────────────────────────────────────────────────
def test_c13_discard_request_clears_the_hole(rig):
    _set_aside_once(rig)
    assert rig.of_type("set_aside"), "rig: nothing was set aside"
    req = rig.pending / "discard-1-1.request"
    unknown = rig.pending / "discard-77-1.request"
    req.write_text("{}")
    unknown.write_text("{}")
    with contextlib.redirect_stderr(rig.log):
        _need("_loop_iteration")(threading.Event())
    cleared = rig.of_type("set_aside_cleared")
    assert [(c["turn"], c["seq"], c["action"]) for c in cleared] == [(1, 1, "discard")]
    assert "cleared_at" in cleared[0]
    assert not req.exists() and not unknown.exists()
    assert not list(rig.pending.glob("set-aside-*"))
    assert _need("_set_aside_entries")() == []
    assert "77" in rig.log.getvalue(), "an unknown request is logged"
    assert len(rig.of_type("set_aside_cleared")) == 1, "the unknown request changed nothing else"


# ── cell 15 ─────────────────────────────────────────────────────────────────
def test_c15_orphan_reclaim_leaves_set_aside_files_alone(rig):
    _set_aside_once(rig)
    assert (rig.pending / "set-aside-1-1.db").exists(), "rig: nothing was set aside"
    (rig.pending / "set-aside-1-1.db-wal").write_bytes(b"w")
    with contextlib.redirect_stderr(rig.log):
        assert w._reclaim_orphan_snapshots() == 0
    assert (rig.pending / "set-aside-1-1.db").exists()
    assert (rig.pending / "set-aside-1-1.db-wal").exists()


# ── cell 17 ─────────────────────────────────────────────────────────────────
def test_c17_seq_is_seeded_above_a_set_aside_job(rig):
    _set_aside_once(rig)
    assert rig.of_type("set_aside"), "rig: nothing was set aside"
    # a restart: only the set-aside job (seq 5) is left in the queue
    _write_queue(rig, [_job(1, 5), _aside(1, 5)])
    (rig.pending / "set-aside-1-5.db").write_bytes(b"x")
    w._seq_counter = 0
    w._seed_seq_counter()
    assert w._seq_counter >= 5, "a new job must never reuse a set-aside job's key"


# ── store rig: a real store and a real git history ─────────────────────────
def _stop_leftover_workers():
    """Stop every snapshot worker thread an earlier test left running. The worker reads engram_core
    lazily through sys.modules, so a leftover thread would see THIS test's data directory and drain
    its queue alongside the test (a CI flake on PR #4963: an earlier test file leaves two running).
    Each thread is stopped by its own token and its own module's wake event (#4833's per-worker stop)."""
    for t in threading.enumerate():
        if t.name != "engram-snapshot-worker" or not t.is_alive():
            continue
        target, args = getattr(t, "_target", None), getattr(t, "_args", ())
        if target is not None and args:
            args[0].set()
            target.__globals__["_work_event"].set()
        t.join(timeout=10.0)
    left = [t for t in threading.enumerate() if t.name == "engram-snapshot-worker" and t.is_alive()]
    assert not left, f"{len(left)} snapshot worker thread(s) from an earlier test still running"


@pytest.fixture
def store(monkeypatch):
    _stop_leftover_workers()
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    env_before = dict(os.environ)
    path_before = list(sys.path)
    mods_before = {k: v for k, v in sys.modules.items() if k == "server" or k.startswith("engram_")}
    d = tempfile.mkdtemp(prefix="aside4960-")
    try:
        for k in [k for k in sys.modules if k == "server" or k.startswith("engram_")]:
            del sys.modules[k]
        sys.path.insert(0, str(_REPO_ROOT))
        if str(_SRC) not in sys.path:
            sys.path.append(str(_SRC))
        import server
        server._configure_paths(d)
        server._ensure_data_dir()
        for a in (["init", "-q"], ["config", "user.email", "t@example.invalid"],
                  ["config", "user.name", "t"], ["commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", d, *a], check=True, capture_output=True)
        yield server, Path(d)
    finally:
        for k in [k for k in sys.modules if k == "server" or k.startswith("engram_")]:
            del sys.modules[k]
        sys.modules.update(mods_before)
        sys.path[:] = path_before
        os.environ.clear()
        os.environ.update(env_before)
        shutil.rmtree(d, ignore_errors=True)


def _real_jobs(server, n):
    import engram_snapshot_worker as wk
    real = wk.start_worker
    wk.start_worker = lambda: None
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            for i in range(n):
                server._nap_impl(message=f"probe {i}")
    finally:
        wk.start_worker = real
    return wk


def _git(d, *args):
    return subprocess.run(["git", "-C", str(d), *args], capture_output=True, text=True, check=True).stdout


def _rewrite_head_as_sleep(wk):
    """Turn the first queued job into a sleep job whose message states turn 7->8."""
    qp = wk._queue_path()
    lines = [json.loads(l) for l in qp.read_text().splitlines() if l.strip()]
    for e in lines:
        if e["type"] == "job":
            e["message"], e["mode"] = "Dream 2026-11-20 (turn 7->8)", "sleep"
            break
    qp.write_text("".join(json.dumps(e) + "\n" for e in lines), encoding="utf-8")
    return [e for e in lines if e["type"] == "job"]


def _install_failing_head(wk, monkeypatch):
    real = wk._commit_snapshot_files

    def commit(mode, msg, extra_lines=None):
        if "turn 7->8" in msg:
            return {"git_committed": False, "reason": "git add failed: simulated lock"}
        if extra_lines:
            return real(mode, msg, extra_lines=extra_lines)
        return real(mode, msg)

    monkeypatch.setattr(wk, "_commit_snapshot_files", commit)


def _drain_k(wk):
    for _ in range(K):
        with contextlib.redirect_stderr(io.StringIO()):
            wk._drain_pending()


# ── cell 8 ──────────────────────────────────────────────────────────────────
def test_c08_landing_commit_carries_trailer_and_turn_line(store, monkeypatch):
    server, d = store
    wk = _real_jobs(server, 2)
    jobs = _rewrite_head_as_sleep(wk)
    _install_failing_head(wk, monkeypatch)
    before = int(_git(d, "rev-list", "--count", "HEAD"))
    _drain_k(wk)
    assert int(_git(d, "rev-list", "--count", "HEAD")) == before + 1, "exactly the landing commit"
    msg = _git(d, "log", "-1", "--format=%B")
    head = jobs[0]
    assert re.search(rf"^Skips-set-aside: turn={head['turn']} seq={head['seq']} captured_at=\S", msg, re.M), msg
    assert "turn 7->8" in msg
    from health import series
    assert series.parse_turn_from_message(msg) == 8
    assert msg.startswith("[nap] probe 1"), "the landing job's own subject is kept"


# ── cell 14 ─────────────────────────────────────────────────────────────────
def test_c14_downgrade_retires_the_renamed_job_without_a_commit(store, monkeypatch):
    server, d = store
    wk = _real_jobs(server, 2)
    jobs = _rewrite_head_as_sleep(wk)
    _install_failing_head(wk, monkeypatch)
    _drain_k(wk)
    head = jobs[0]
    pending = wk._pending_dir()
    assert (pending / f"set-aside-{head['turn']}-{head['seq']}.db").exists(), "rig: nothing was set aside"
    assert not (pending / head["snapshot"]).exists()
    # an older build ignores the unknown entry type: strip it, and the job reads as pending again
    qp = wk._queue_path()
    kept = [json.loads(l) for l in qp.read_text().splitlines() if l.strip()]
    kept = [e for e in kept if e["type"] != "set_aside"]
    qp.write_text("".join(json.dumps(e) + "\n" for e in kept), encoding="utf-8")
    old_view = [j for j in wk._pending_jobs() if j["turn"] == head["turn"] and j["seq"] == head["seq"]]
    assert len(old_view) == 1
    before = _git(d, "rev-list", "HEAD")
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        assert wk._process_job(old_view[0]) is False
    assert "CRITICAL: snapshot missing" in buf.getvalue()
    assert _git(d, "rev-list", "HEAD") == before, "the old build commits nothing"
    assert wk._pending_jobs() == [], "the old build retires it"


# ── cell 9 ──────────────────────────────────────────────────────────────────
DAY = 86400.0
T0 = 1_700_000_000.0  # 2023-11-14 UTC


def _write_home_queue(home, entries):
    d = Path(home) / "db-backup" / ".pending"
    d.mkdir(parents=True, exist_ok=True)
    (d / "queue.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return d


SET_ASIDE_RE = re.compile(
    r"^Snapshot commits: (\d+) job\(s\) set aside; oldest from (\d{4}-\d{2}-\d{2}) \(turn (\d+)\): (.*?)\. "
    r"History has a gap there; to discard after reading the reason: (.+)\.$")


def test_c09_reader_reports_the_hole_until_cleared(tmp_path):
    bl = _bl()
    entries = [_job(5, 2, ts=T0), _aside(5, 2, reason="git add failed: boom", set_aside_at=T0 + 3 * DAY),
               _job(6, 1, ts=T0 + 100), {"type": "done", "turn": 6, "seq": 1}]
    _write_home_queue(tmp_path, entries)
    for now in (T0 + 3 * DAY + 60, T0 + 4 * DAY + 60):
        r = bl.read_backlog(str(tmp_path), now=now)
        assert r["status"] == "set_aside", r
        assert len(r["lines"]) == 1 and r["line"] == r["lines"][0]
        m = SET_ASIDE_RE.match(r["line"])
        assert m, r["line"]
        assert m.group(1) == "1" and m.group(2) == "2023-11-14" and m.group(3) == "5"
        assert m.group(4) == "git add failed: boom"
        assert "snapshot_set_aside.py" in m.group(5) and "discard 5 2" in m.group(5)
        assert r["pending"] == 0
        assert set(r["set_aside"][0]) >= {"turn", "seq", "reason", "set_aside_at", "snapshot"}
        assert set(r) >= {"status", "pending", "oldest_age_secs", "bytes", "line", "set_aside", "lines"}
    _write_home_queue(tmp_path, entries + [{"type": "set_aside_cleared", "turn": 5, "seq": 2,
                                            "action": "discard", "cleared_at": T0 + 5 * DAY}])
    r = bl.read_backlog(str(tmp_path), now=T0 + 6 * DAY)
    assert r["status"] == "ok" and r["line"] is None and r["lines"] == [] and r["set_aside"] == []


def test_c09b_backlog_and_hole_together(tmp_path):
    bl = _bl()
    _write_home_queue(tmp_path, [_job(5, 2, ts=T0), _aside(5, 2), _job(9, 1, ts=T0 + 10)])
    r = bl.read_backlog(str(tmp_path), now=T0 + 10 + 2000)
    assert r["status"] == "backlog" and r["pending"] == 1
    assert len(r["lines"]) == 2 and r["line"] == r["lines"][0]
    assert "job(s) pending" in r["lines"][0] and "set aside" in r["lines"][1]


def test_c09c_backoff_is_stated_and_a_bad_state_file_never_hides_the_line(tmp_path):
    bl = _bl()
    d = _write_home_queue(tmp_path, [_job(9, 1, ts=T0)])
    nt = 1_700_003_661.0  # 2023-11-14 23:14:21 UTC
    (d / "worker-state.json").write_text(json.dumps(
        {"backoff_secs": 120.0, "next_try_at": nt, "head": {"turn": 9, "seq": 1, "reason": "x", "failures": 11}}))
    r = bl.read_backlog(str(tmp_path), now=T0 + 2000)
    assert r["status"] == "backlog"
    assert r["line"].endswith("; worker backing off, next try 23:14:21 UTC"), r["line"]
    for junk in ("not json", "[]", '{"next_try_at": "soon"}', "\x00\x01"):
        (d / "worker-state.json").write_text(junk)
        r = bl.read_backlog(str(tmp_path), now=T0 + 2000)
        assert r["status"] == "backlog" and "job(s) pending" in r["line"] and "backing off" not in r["line"]


def test_c09d_cli_exit_code_for_a_hole_alone_is_one(tmp_path, capsys):
    bl = _bl()
    _write_home_queue(tmp_path, [_job(5, 2, ts=T0), _aside(5, 2)])
    assert bl.main([str(tmp_path)]) == 1
    assert "set aside" in capsys.readouterr().out


def test_c09e_nap_record_carries_the_hole_and_backup_ok_is_untouched(store):
    server, d = store
    import engram_lifecycle as lc
    _write_home_queue(d, [_job(5, 2, ts=T0), _aside(5, 2)])
    lc._write_last_checkpoint_record("2026-11-30T00:00:00", None,
                                     {"db_backup": {"path": "x"}, "binary_backup": {"path": "y"}})
    rec = json.loads((d / "compact" / "last-checkpoint.json").read_text())
    assert rec["backup_ok"] is True, "a set-aside job is not a failed backup"
    sb = rec["snapshot_backlog"]
    assert sb["status"] == "set_aside"
    assert len(sb["lines"]) == 1 and sb["line"] == sb["lines"][0]
    assert sb["set_aside"][0]["turn"] == 5


# ── cell 10 ─────────────────────────────────────────────────────────────────
def _run(repo, *args, env=None):
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=e)


def _commit_sql(repo, content, message, when):
    (repo / "knowledge.sql").write_text(content)
    _run(repo, "add", "--", "knowledge.sql")
    _run(repo, "commit", "-q", "-m", message, env={"GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
    return _run(repo, "rev-parse", "HEAD").stdout.strip()


def test_c10_resolve_anchor_never_pairs_a_snapshot_with_a_landing_commit(tmp_path):
    from health import series
    from datetime import datetime, timedelta, timezone
    repo = tmp_path / "r"
    repo.mkdir()
    for a in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"],
              ["config", "commit.gpgsign", "false"]):
        _run(repo, *a)
    a = _commit_sql(repo, "a", "[nap] a", "2026-11-20T10:00:00+00:00")
    landing = _commit_sql(
        repo, "b", "[nap] b\n\nCarries turn 7->8 from the set-aside job\n\n"
                   "Skips-set-aside: turn=3 seq=1 captured_at=2026-11-20 10:00:00 UTC",
        "2026-11-20T10:05:00+00:00")
    normal = _commit_sql(repo, "c", "[nap] c", "2026-11-20T10:10:00+00:00")
    ts = datetime(2026, 11, 20, 10, 4, tzinfo=timezone.utc)
    # by anchor: the first knowledge commit after `a` is the landing commit -> unresolved
    assert series.resolve_anchor(repo, a, ts, {a: 1}) == ("unresolved", None, None, "set_aside_gap")
    # by time: the chosen commit is the landing commit -> unresolved
    assert series.resolve_anchor(repo, None, ts, {}) == ("unresolved", None, None, "set_aside_gap")
    # control: a normal commit still pairs
    st, sha, _, reason = series.resolve_anchor(repo, landing, ts, {landing: 1})
    assert (st, sha, reason) == ("child_of_anchor", normal, None)


# ── cell 18 ─────────────────────────────────────────────────────────────────
def _tool(*args):
    return subprocess.run([sys.executable, str(_SRC / "tools" / "snapshot_set_aside.py"), *args],
                          capture_output=True, text=True)


def test_c18_tool_lists_and_discard_writes_only_the_request(tmp_path):
    d = _write_home_queue(tmp_path, [_job(5, 2, ts=T0), _aside(5, 2, reason="git add failed: boom")])
    (d / "set-aside-5-2.db").write_bytes(b"x")
    r = _tool("list", "--home", str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "turn 5" in r.stdout and "git add failed: boom" in r.stdout and "2023-11-14" in r.stdout
    r = _tool("discard", "5", "2", "--home", str(tmp_path))
    assert r.returncode != 0 and "--yes" in (r.stdout + r.stderr)
    assert not list(d.glob("discard-*"))
    assert "git add failed: boom" in r.stdout + r.stderr, "the reason is shown before asking for --yes"
    r = _tool("discard", "99", "1", "--yes", "--home", str(tmp_path))
    assert r.returncode != 0 and not list(d.glob("discard-*"))
    r = _tool("discard", "5", "2", "--yes", "--home", str(tmp_path))
    assert r.returncode == 0, r.stderr
    assert [p.name for p in d.glob("discard-*")] == ["discard-5-2.request"]
    assert (d / "set-aside-5-2.db").exists(), "the tool never deletes; the worker does, under its lock"
    assert len([l for l in (d / "queue.jsonl").read_text().splitlines()]) == 2, "the tool never writes the queue"


# ── cell 19 ─────────────────────────────────────────────────────────────────
@pytest.mark.usefixtures("isolate_hook_loads")
def test_c19_session_start_prints_every_reader_line(tmp_path):
    from test_snapshot_backlog_visibility_4843 import _hook_context
    home = tmp_path / "engram"
    (home / "sessions").mkdir(parents=True)
    _write_home_queue(home, [_job(5, 2, ts=T0), _aside(5, 2, reason="git add failed: boom")])
    ctx = _hook_context(tmp_path, home)
    hits = [l.strip() for l in ctx.splitlines() if l.strip().startswith("Snapshot commits:")]
    assert len(hits) == 1 and "job(s) set aside" in hits[0], ctx[:3000]
    assert "ENGRAM substrate health" in ctx
    home2 = tmp_path / "engram2"
    (home2 / "sessions").mkdir(parents=True)
    _write_home_queue(home2, [_job(5, 2, ts=T0), _aside(5, 2), _job(9, 1, ts=time.time() - 5000)])
    ctx2 = _hook_context(tmp_path, home2)
    hits2 = [l.strip() for l in ctx2.splitlines() if l.strip().startswith("Snapshot commits:")]
    assert len(hits2) == 2, ctx2[:3000]
