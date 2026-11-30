"""#4960 round 4: the round-3 review of PR 4963.

Cells (the numbering continues tests/test_snapshot_set_aside_4960_round3.py):
  53   a hold that clears with no head failure tracked leaves no backoff behind: the first K
       failures of a head that then fails run on the normal wake
  54   a held drain (recovery raises, or the process is killed inside it) still finishes an undone rename
  55   log-once: a rename that keeps failing, and a held-drain error that persists, are one line each
       until they clear, and are logged again when they recur
  56   a leftover with only a sidecar of the old name is renamed too
"""

import os

import pytest

from test_snapshot_set_aside_4960 import (  # noqa: F401  (rig is a fixture; this import also sets sys.path)
    FAIL_LOCK, K, _set_aside_once, rig, w,
)
from test_snapshot_set_aside_4960_round2 import _Crash  # noqa: F401
from test_snapshot_set_aside_4960_round3 import _fail_set_aside_renames, _undo_rename  # noqa: F401


def _hold_recovery(monkeypatch, exc):
    """Make the set-aside recovery raise ``exc`` (git cannot answer); returns the real function."""
    real = w._recover_set_aside_intents

    def recover():
        raise exc

    monkeypatch.setattr(w, "_recover_set_aside_intents", recover)
    return real


# ── cell 53: the review's suggestion 2 ──────────────────────────────────────
def test_c53_a_hold_that_clears_leaves_no_backoff_so_the_first_k_failures_run_on_the_normal_wake(rig, monkeypatch):
    rig.add_job(1, 1, "head")
    rig.add_job(2, 1, "next")
    rig.behaviour[1] = FAIL_LOCK
    real = _hold_recovery(monkeypatch, RuntimeError("git cannot answer"))
    for _ in range(4):  # a hold for a few wakes: the schedule doubles
        rig.t[0] += w._wait_timeout(now=rig.t[0])
        rig.drain()
    assert w._head_failure is None and w._next_try_at is not None, "rig: held, backing off, no head failure"
    assert w._backoff_secs > w.WAKE_INTERVAL_SECS, "rig: the schedule has grown"
    monkeypatch.setattr(w, "_recover_set_aside_intents", real)  # git answers again
    for i in range(1, K):  # failures 1 .. K-1 of the same head with the same reason
        rig.t[0] += w._wait_timeout(now=rig.t[0])
        rig.drain()
        assert w._head_failure["failures"] == i, "rig"
        assert w._next_try_at is None, f"failure {i}: the hold's schedule is still in force"
        assert w._backoff_secs == w.WAKE_INTERVAL_SECS
        assert w._wait_timeout(now=rig.t[0]) == w.WAKE_INTERVAL_SECS, "the normal wake"
        assert rig.of_type("set_aside") == [], f"set aside after only {i} failures"
    rig.t[0] += w._wait_timeout(now=rig.t[0])
    rig.drain()  # failure K: set aside as usual
    assert [(e["turn"], e["seq"]) for e in rig.of_type("set_aside")] == [(1, 1)]


# ── cell 54: the review's suggestion 1 ──────────────────────────────────────
@pytest.mark.parametrize("how", ["recovery raises (held)", "the process dies inside the recovery"])
def test_c54_a_held_drain_still_finishes_an_undone_rename(rig, monkeypatch, how):
    _set_aside_once(rig)
    _undo_rename(rig)
    assert (rig.pending / "snapshot-1-1.db").exists() and not (rig.pending / "set-aside-1-1.db").exists(), "rig"
    _hold_recovery(monkeypatch, RuntimeError("git cannot answer") if how.startswith("recovery") else _Crash())
    if how.startswith("recovery"):
        rig.drain()
    else:
        with pytest.raises(_Crash):
            rig.drain()
    assert (rig.pending / "set-aside-1-1.db").exists(), "the held drain did not finish the rename"
    assert not (rig.pending / "snapshot-1-1.db").exists()


# ── cell 55: the review's suggestion 3 ──────────────────────────────────────
def test_c55a_a_rename_that_keeps_failing_is_logged_once_and_again_when_it_recurs(rig, monkeypatch):
    _set_aside_once(rig)
    _undo_rename(rig)
    real, seen = _fail_set_aside_renames(monkeypatch)
    for _ in range(4):
        rig.drain()
    assert len(seen) >= 4, "rig: tried on every wake"
    assert rig.log.getvalue().count("CRITICAL: set-aside of turn=1,seq=1") == 1, rig.log.getvalue()
    monkeypatch.setattr(os, "replace", real)  # it succeeds ...
    rig.drain()
    assert (rig.pending / "set-aside-1-1.db").exists(), "rig: renamed"
    _undo_rename(rig)  # ... and later fails anew
    _fail_set_aside_renames(monkeypatch)
    rig.drain()
    rig.drain()
    assert rig.log.getvalue().count("CRITICAL: set-aside of turn=1,seq=1") == 2, rig.log.getvalue()


def test_c55b_a_held_drain_error_is_logged_once_and_again_when_it_clears_and_recurs(rig, monkeypatch):
    rig.add_job(1, 1, "head")
    real = _hold_recovery(monkeypatch, RuntimeError("git cannot answer"))
    for _ in range(4):
        rig.drain()
    assert rig.log.getvalue().count("git cannot answer") == 1, rig.log.getvalue()
    monkeypatch.setattr(w, "_recover_set_aside_intents", real)
    rig.drain()  # clears
    _hold_recovery(monkeypatch, RuntimeError("git cannot answer"))
    rig.drain()
    rig.drain()
    assert rig.log.getvalue().count("git cannot answer") == 2, rig.log.getvalue()


# ── cell 56: the review's "sidecar-only" remark ─────────────────────────────
@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_c56_a_leftover_with_only_a_sidecar_of_the_old_name_is_renamed(rig, suffix):
    _set_aside_once(rig)
    for sfx in ("", "-wal", "-shm"):  # nothing of the set-aside's kept snapshot but one old-named sidecar
        (rig.pending / f"set-aside-1-1.db{sfx}").unlink(missing_ok=True)
        (rig.pending / f"snapshot-1-1.db{sfx}").unlink(missing_ok=True)
    (rig.pending / f"snapshot-1-1.db{suffix}").write_bytes(b"s")
    assert rig.of_type("set_aside"), "rig: the entry is uncleared"
    rig.drain()
    assert (rig.pending / f"set-aside-1-1.db{suffix}").exists()
    assert not (rig.pending / f"snapshot-1-1.db{suffix}").exists()
