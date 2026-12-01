"""#4960 round 3: the round-2 review of PR 4963.

Cells (the numbering continues tests/test_snapshot_set_aside_4960_round2.py):
  40-43  a rename left undone by a crash or an OSError is finished at the start of every drain
         (the downgrade case), for a recovered set-aside too, and never touches a newer job
  44-45  an intent counts only if it follows its job line and no set_aside / set_aside_cleared
         for its key follows it
  46-49  the four crash-safety arms, each pinned against a named mutant:
           46 intent unwritable: the probe does not run
           47 git cannot answer: nothing commits
           48 a stale trailer below ``base`` does not set the head aside
           49 the trailer marker's trailing space: seq=12 is not seq=1
  50     a held drain follows the backoff schedule and logs each distinct error once
  51     an empty repository is decided by HEAD resolving, not by English text
  52     the set-aside line has a stated, tested maximum
"""

import contextlib
import io
import json
import os
import subprocess
import threading

import pytest

from test_snapshot_set_aside_4960 import (  # noqa: F401  (rig and store are fixtures; this import also sets sys.path)
    FAIL_LOCK, K, T0, _aside, _bl, _frozen_old_pending_jobs, _git, _job, _real_jobs,
    _rewrite_head_as_sleep, _set_aside_once, _write_home_queue, _write_queue, rig, store, w,
)
from test_snapshot_set_aside_4960_round2 import (  # noqa: F401
    CLEARED, _Crash, _failing_head_then, _intent, _probe_sql_and_sha, _quiet, _restart, _two_jobs,
)


def _undo_rename(rig, turn=1, seq=1):
    """The state a crash between the set_aside append and the rename leaves: the entry is written,
    the snapshot (and its sidecars) still carry the old name."""
    for suffix in ("", "-wal", "-shm"):
        src = rig.pending / f"set-aside-{turn}-{seq}.db{suffix}"
        if src.exists():
            os.replace(str(src), str(rig.pending / f"snapshot-{turn}-{seq}.db{suffix}"))


def _fail_set_aside_renames(monkeypatch):
    real = os.replace
    seen = []

    def replace(src, dst, *a, **kw):
        if os.path.basename(str(dst)).startswith("set-aside-"):
            seen.append(str(dst))
            raise OSError(13, "Permission denied")
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)
    return real, seen


# ── cell 40: the review's suggestion 2 ──────────────────────────────────────
def test_c40_a_rename_left_undone_is_finished_at_drain_start_so_a_downgrade_cannot_commit_it(rig):
    _set_aside_once(rig)
    (rig.pending / "set-aside-1-1.db-wal").write_bytes(b"w")
    _undo_rename(rig)
    assert (rig.pending / "snapshot-1-1.db").exists() and not (rig.pending / "set-aside-1-1.db").exists(), "rig"
    assert rig.of_type("set_aside"), "rig: the entry is there"
    before = rig.count_attempts(1)
    rig.drain()  # the restarted worker's first drain
    assert (rig.pending / "set-aside-1-1.db").exists()
    assert (rig.pending / "set-aside-1-1.db-wal").exists(), "sidecars follow"
    assert not (rig.pending / "snapshot-1-1.db").exists()
    assert not (rig.pending / "snapshot-1-1.db-wal").exists()
    assert "snapshot-1-1.db" in rig.log.getvalue() and "set-aside-1-1.db" in rig.log.getvalue(), "loud"
    # the downgrade: the old pending rule reads the job as pending; the old build finds no file,
    # retires it, and commits nothing
    old = [j for j in _frozen_old_pending_jobs(rig.entries()) if (j["turn"], j["seq"]) == (1, 1)]
    assert len(old) == 1
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        assert w._process_job(old[0]) is False
    assert "CRITICAL: snapshot missing" in buf.getvalue()
    assert rig.count_attempts(1) == before, "no commit attempt for the set-aside job"
    assert [j for j in _frozen_old_pending_jobs(rig.entries()) if (j["turn"], j["seq"]) == (1, 1)] == []


def test_c40b_a_failed_rename_is_loud_and_tried_again_on_every_wake(rig, monkeypatch):
    _set_aside_once(rig)
    _undo_rename(rig)
    real, seen = _fail_set_aside_renames(monkeypatch)
    rig.drain()
    assert (rig.pending / "snapshot-1-1.db").exists() and not (rig.pending / "set-aside-1-1.db").exists()
    assert "CRITICAL" in rig.log.getvalue() and "Permission denied" in rig.log.getvalue(), rig.log.getvalue()
    rig.drain()
    assert len(seen) >= 2, "tried again on the next wake"
    monkeypatch.setattr(os, "replace", real)
    rig.drain()
    assert (rig.pending / "set-aside-1-1.db").exists() and not (rig.pending / "snapshot-1-1.db").exists()


def test_c40c_a_newer_job_with_the_same_key_never_loses_its_snapshot(rig):
    # an uncleared entry followed by a later job line of the same key (not reachable while seq is
    # monotonic, but the pending rule treats that job as pending, so the rename must not take its file)
    _write_queue(rig, [_job(1, 1, ts=100.0), _aside(1, 1), _job(1, 1, ts=2000.0)])
    (rig.pending / "snapshot-1-1.db").write_bytes(b"x")
    rig.drain()
    assert rig.count_attempts(1) == 1, "the newer job was processed from its own snapshot"
    assert not (rig.pending / "set-aside-1-1.db").exists()


def test_c40d_a_recovered_set_aside_gets_its_rename_finished_too(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)

    def die():
        raise _Crash()

    real = _failing_head_then(wk, monkeypatch, die)
    for _ in range(K - 1):
        with _quiet():
            wk._drain_pending()
    with pytest.raises(_Crash), _quiet():
        wk._drain_pending()
    monkeypatch.setattr(wk, "_commit_snapshot_files", real)
    pending = wk._pending_dir()
    old, new = pending / head["snapshot"], pending / f"set-aside-{head['turn']}-{head['seq']}.db"
    real_replace, _ = _fail_set_aside_renames(monkeypatch)
    _restart(wk)  # recovery sets the head aside; the rename fails
    assert [e.get("recovered") for e in wk._set_aside_entries()] == [True], "rig: recovered"
    assert old.exists() and not new.exists(), "rig: the rename did not happen"
    monkeypatch.setattr(os, "replace", real_replace)
    with _quiet():
        wk._drain_pending()
    assert new.exists() and not old.exists()


# ── cell 44-45: the review's suggestion 1 ───────────────────────────────────
def test_c44_an_intent_counts_only_after_its_job_line_and_before_any_set_aside_or_clear(rig):
    probe = (2, 1)
    # control: job, then intent: open
    _write_queue(rig, [_job(1, 1), _intent(1, 1, probe)])
    assert [(e["turn"], e["seq"]) for e in w._open_intents()] == [(1, 1)]
    # an intent that precedes the pending job line belongs to an earlier incarnation of the key
    _write_queue(rig, [_job(1, 1, ts=1.0), _intent(1, 1, probe), _job(1, 1, ts=2.0)])
    assert w._open_intents() == []
    # a set_aside for the key after the intent closes it, and so does a set_aside_cleared
    _write_queue(rig, [_job(1, 1), _intent(1, 1, probe), _aside(1, 1), CLEARED, _job(1, 1, ts=2.0)])
    assert w._open_intents() == []
    _write_queue(rig, [_job(1, 1), _intent(1, 1, probe), CLEARED])
    assert w._open_intents() == []
    # an intent written for the new incarnation is open
    _write_queue(rig, [_job(1, 1), _intent(1, 1, probe), _aside(1, 1), CLEARED, _job(1, 1, ts=2.0),
                       _intent(1, 1, probe)])
    assert [(e["turn"], e["seq"]) for e in w._open_intents()] == [(1, 1)]


def test_c45_the_reviews_repro_a_new_job_with_a_cleared_key_is_not_set_aside_as_recovered(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)
    real = _failing_head_then(wk, monkeypatch, lambda: None)
    for _ in range(K):
        with _quiet():
            wk._drain_pending()
    pending = wk._pending_dir()
    aside_file = pending / f"set-aside-{head['turn']}-{head['seq']}.db"
    assert [(e["turn"], e["seq"]) for e in wk._set_aside_entries()] == [(head["turn"], head["seq"])], "rig"
    kept = aside_file.read_bytes()
    (pending / f"discard-{head['turn']}-{head['seq']}.request").write_text("{}")
    with _quiet():
        wk._process_discard_requests()
    assert wk._set_aside_entries() == [], "rig: discarded"
    asides = len([e for e in wk._read_queue_lines() if e.get("type") == "set_aside"])
    # a new, healthy job takes the same key; commits work
    monkeypatch.setattr(wk, "_commit_snapshot_files", real)
    (pending / head["snapshot"]).write_bytes(kept)
    wk.enqueue_job(head["turn"], head["seq"], "again", "nap")
    with _quiet():
        wk._drain_pending()
    assert len([e for e in wk._read_queue_lines() if e.get("type") == "set_aside"]) == asides, \
        "a new set_aside entry was written for a healthy job"
    assert wk._set_aside_entries() == []
    assert wk._pending_jobs() == [], "the new job drained normally"


# ── cells 46-49: the arms the PR body states, each pinned ───────────────────
def test_c46_a_set_aside_intent_that_cannot_be_written_means_the_probe_does_not_run(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)
    _failing_head_then(wk, monkeypatch, lambda: None)
    real_append = wk._append_entry

    def append(entry):
        if entry.get("type") == "set_aside_intent":
            raise OSError(28, "No space left on device")
        return real_append(entry)

    monkeypatch.setattr(wk, "_append_entry", append)
    n = int(_git(d, "rev-list", "--count", "HEAD"))
    for _ in range(K + 2):
        with _quiet():
            wk._drain_pending()
    assert int(_git(d, "rev-list", "--count", "HEAD")) == n, "the probe's commit landed without an intent"
    assert "Skips-set-aside:" not in _git(d, "log", "--format=%B")
    assert wk._set_aside_entries() == []
    assert (head["turn"], head["seq"]) in [(j["turn"], j["seq"]) for j in wk._pending_jobs()]


def _crash_after_probe(server, monkeypatch):
    """The probe lands, the process dies: an open intent and the probe's commit in git."""
    wk, head = _two_jobs(server)

    def die():
        raise _Crash()

    real = _failing_head_then(wk, monkeypatch, die)
    for _ in range(K - 1):
        with _quiet():
            wk._drain_pending()
    with pytest.raises(_Crash), _quiet():
        wk._drain_pending()
    monkeypatch.setattr(wk, "_commit_snapshot_files", real)  # the head's fault clears
    return wk, head


def _git_fails_for_log(monkeypatch, calls=None, stderr="fatal: simulated repository failure"):
    import engram_core
    real = engram_core._git

    def fake(*args, **kw):
        if args and args[0] == "log":
            if calls is not None:
                calls.append(args)
            return subprocess.CompletedProcess(args=list(args), returncode=128, stdout="", stderr=stderr)
        return real(*args, **kw)

    monkeypatch.setattr(engram_core, "_git", fake)
    return real


def test_c47_when_git_cannot_answer_for_an_open_intent_nothing_commits(store, monkeypatch):
    server, d = store
    wk, head = _crash_after_probe(server, monkeypatch)
    probe_sql, probe_sha = _probe_sql_and_sha(d)
    import engram_core
    real_git = _git_fails_for_log(monkeypatch)
    try:
        with _quiet():
            wk._drain_pending()
    except Exception:  # noqa: BLE001 - whether a hold raises or returns is not this cell's question
        pass
    assert _git(d, "show", "HEAD:knowledge.sql") == probe_sql, "the head committed over the probe"
    assert _git(d, "rev-list", f"{probe_sha}..HEAD", "--", "knowledge.sql").strip() == ""
    assert (head["turn"], head["seq"]) in [(j["turn"], j["seq"]) for j in wk._pending_jobs()], "held, not lost"
    assert wk._set_aside_entries() == [], "no guess either way"
    # control: once git answers, the head is set aside and still nothing rewinds
    monkeypatch.setattr(engram_core, "_git", real_git)
    with _quiet():
        wk._drain_pending()
    assert (head["turn"], head["seq"]) in [(e["turn"], e["seq"]) for e in wk._set_aside_entries()]
    assert _git(d, "show", "HEAD:knowledge.sql") == probe_sql


def test_c48_a_stale_trailer_below_base_does_not_set_the_current_head_aside(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)
    # an earlier incarnation of this very key left a trailer in history
    _git(d, "commit", "--allow-empty", "-q", "-m",
         f"[nap] old\n\nSkips-set-aside: turn={head['turn']} seq={head['seq']} captured_at=2026-01-01 00:00:00 UTC")
    real = wk._commit_snapshot_files
    state = {"head_fails": True, "probe_fails": True}

    def commit(mode, msg, extra_lines=None):
        if "turn 7->8" in msg and state["head_fails"]:
            return {"git_committed": False, "reason": "git add failed: simulated lock"}
        if extra_lines and state["probe_fails"]:
            return {"git_committed": False, "reason": "git commit failed: simulated disk"}
        return real(mode, msg, extra_lines=extra_lines) if extra_lines else real(mode, msg)

    monkeypatch.setattr(wk, "_commit_snapshot_files", commit)
    for _ in range(K):
        with _quiet():
            wk._drain_pending()
    assert any(e["type"] == "set_aside_intent" for e in wk._read_queue_lines()), "rig: the intent was written"
    assert wk._set_aside_entries() == [], "rig: the probe did not land"
    state["head_fails"] = state["probe_fails"] = False  # the faults clear
    with _quiet():
        wk._drain_pending()
    assert wk._set_aside_entries() == [], "the stale trailer below base set the healthy head aside"
    assert wk._pending_jobs() == [], "the head drained normally"


def test_c49_the_trailer_marker_ends_in_a_space_so_seq_12_is_not_seq_1(store):
    server, d = store
    wk, head = _two_jobs(server)
    base = _git(d, "rev-parse", "HEAD").strip()
    _git(d, "commit", "--allow-empty", "-q", "-m",
         "[nap] other\n\nSkips-set-aside: turn=5 seq=12 captured_at=2026-11-20 10:00:00 UTC")
    assert wk._intent_probe_landed({"turn": 5, "seq": 12, "base": base}) is True, "control: the exact key matches"
    assert wk._intent_probe_landed({"turn": 5, "seq": 1, "base": base}) is False
    assert wk._intent_probe_landed({"turn": 5, "seq": 1, "base": None}) is False, "no base: the whole log, same rule"


# ── cell 50: the hold follows the backoff schedule and logs each distinct error once ──
@pytest.mark.parametrize("fault", ["git cannot answer", "set_aside write fails"])
def test_c50_a_held_drain_follows_the_backoff_schedule_and_logs_the_same_error_once(store, monkeypatch, fault):
    server, d = store
    wk, head = _crash_after_probe(server, monkeypatch)
    clock = [1_000_000.0]
    monkeypatch.setattr(wk, "_now", lambda: clock[0])
    tries = []
    if fault == "git cannot answer":
        _git_fails_for_log(monkeypatch, calls=tries)
        needle = "simulated repository failure"
    else:
        real_append = wk._append_entry

        def append(entry):
            if entry.get("type") == "set_aside":
                tries.append(clock[0])
                raise OSError(28, "No space left on device")
            return real_append(entry)

        monkeypatch.setattr(wk, "_append_entry", append)
        needle = "No space left on device"
    log = io.StringIO()
    attempts = []
    for _ in range(6):
        clock[0] += wk._wait_timeout(now=clock[0])  # the worker sleeps exactly this long
        before = len(tries)
        with contextlib.redirect_stderr(log):
            wk._loop_iteration(threading.Event())
        if len(tries) > before:
            attempts.append(clock[0])
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert len(attempts) >= 4, (attempts, log.getvalue())
    assert all(g >= 30.0 * 2 ** i for i, g in enumerate(gaps)), f"retried faster than the schedule: {gaps}"
    assert log.getvalue().count(needle) == 1, log.getvalue()
    assert (head["turn"], head["seq"]) in [(j["turn"], j["seq"]) for j in wk._pending_jobs()], "held, not lost"


# ── cell 51: an empty repository is decided by HEAD, not by text ────────────
def _localised_log_errors(monkeypatch):
    import engram_core
    real = engram_core._git

    def fake(*args, **kw):
        r = real(*args, **kw)
        if args and args[0] == "log" and r.returncode != 0:
            return subprocess.CompletedProcess(args=list(args), returncode=r.returncode, stdout=r.stdout,
                                               stderr="fatal: la branche courante ne contient aucun commit")
        return r

    monkeypatch.setattr(engram_core, "_git", fake)


def test_c51_an_empty_repository_with_an_open_intent_does_not_hold_forever(store, monkeypatch):
    server, d = store
    wk = _real_jobs(server, 1)
    subprocess.run(["rm", "-rf", str(d / ".git")], check=True)
    for a in (["init", "-q"], ["config", "user.email", "t@example.invalid"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)
    assert subprocess.run(["git", "-C", str(d), "rev-parse", "--verify", "-q", "HEAD"]).returncode == 1, "rig: empty"
    job = [j for j in wk._pending_jobs()][0]
    with wk._lock:
        wk._append_entry(_intent(job["turn"], job["seq"], (job["turn"] + 1, 1), base=None))
    _localised_log_errors(monkeypatch)  # the tool speaks another language
    assert wk._intent_probe_landed({"turn": job["turn"], "seq": job["seq"], "base": None}) is False
    with _quiet():
        done = wk._drain_pending()
    assert done == 1, "the job drained: an empty repository holds no probe commit"
    assert wk._pending_jobs() == []


def test_c51b_a_repository_git_cannot_read_is_not_taken_for_an_empty_one(store, monkeypatch):
    server, d = store
    wk, head = _two_jobs(server)
    (d / ".git" / "HEAD").write_text("garbage\n")
    # with .git/HEAD unreadable git walks up to a parent repository when TMPDIR lies inside a work
    # tree, and that one answers; a ceiling at the parent of the store keeps the garbage the only answer
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(d.parent))
    _localised_log_errors(monkeypatch)
    with pytest.raises(RuntimeError):
        wk._intent_probe_landed({"turn": head["turn"], "seq": head["seq"], "base": None})


def test_c51c_a_git_that_timed_out_is_not_taken_for_an_empty_repository(store, monkeypatch):
    # engram_core._git answers a timeout / missing binary with returncode 1 and the error in stderr;
    # only a clean exit 1 with nothing on stderr (`rev-parse --verify -q HEAD` on an unborn branch)
    # means "no commits yet"
    server, d = store
    wk, head = _two_jobs(server)
    import engram_core
    real = engram_core._git

    def fake(*args, **kw):
        if args and args[0] in ("log", "rev-parse"):
            return subprocess.CompletedProcess(args=list(args), returncode=1, stdout="",
                                               stderr="Command 'git' timed out after 30 seconds")
        return real(*args, **kw)

    monkeypatch.setattr(engram_core, "_git", fake)
    with pytest.raises(RuntimeError):
        wk._intent_probe_landed({"turn": head["turn"], "seq": head["seq"], "base": None})


# ── cell 52: the set-aside line has a stated maximum ────────────────────────
@pytest.mark.parametrize("count", [1, 9999])
def test_c52_the_set_aside_line_never_exceeds_its_stated_maximum_and_keeps_the_command(count):
    bl = _bl()
    bound = getattr(bl, "_MAX_SET_ASIDE_LINE", None)
    assert isinstance(bound, int), "the line's maximum is a stated constant"
    rec = {"turn": 99999, "seq": 99999, "reason": "r" * 400, "_when": T0, "date": "2023-11-14"}
    line = bl._set_aside_line([dict(rec) for _ in range(count)])
    assert len(line) <= bound, (len(line), bound)
    assert len(line) >= bound - 10, "the stated maximum is tight: a loose bound states nothing"
    assert line.endswith('snapshot_set_aside.py" discard 99999 99999 --yes.'), line
    assert "..." in line, "the reason is what gave way"


def test_c52b_the_stated_maximum_holds_for_the_shortest_keys_too():
    bl = _bl()
    bound = getattr(bl, "_MAX_SET_ASIDE_LINE", None)
    assert isinstance(bound, int)
    for turn, seq in ((1, 1), (5, 2), (12345, 1)):
        rec = {"turn": turn, "seq": seq, "reason": "r" * 400, "_when": T0, "date": "2023-11-14"}
        assert len(bl._set_aside_line([rec])) <= bound
