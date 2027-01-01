"""Async snapshot worker (#1673) — moves the iterdump→knowledge.sql text dump and
the git commit/push off the turn-advance path.

Design (approved by Kepler, issue #1673):

  SYNC (in _commit_snapshot, before the tool returns — the durability boundary; a checkpoint captures
  first and enqueues after the turn counter and session-log line are written, #2652):
    a per-turn fsync'd binary snapshot of knowledge.db is captured under the #786
    WAL read-mark and its job is enqueued+fsync'd to a durable queue. That fsync'd
    binary is the durability backstop the #1684 WAL+synchronous=NORMAL window leans
    on — strictly stronger than the previous un-fsync'd text+git-commit.

  ASYNC (this module's single serialized worker thread, FIFO):
    consumes the queue in order; for each job it opens the *immutable* captured
    snapshot-<turn>-<seq>.db (never the live WAL — #786/R5 race window does not
    exist for the worker), regenerates knowledge.sql (dump_stripped) AND
    graph_snapshot.md from that captured image, git-commits the explicit file set,
    pushes best-effort, then marks the job done and unlinks the consumed snapshot.

Crash safety:
  * Each captured snapshot is fsync'd and immutable; the queue append is fsync'd
    before advance_turn returns. A crash between enqueue and commit loses nothing
    durable — the binary is on disk and the commit is replayed on restart.
  * Job key is (turn, seq): multiple naps within one turn must not collide on a
    turn-only filename (Kepler rider b).
  * Restart replay clears a stale .git/index.lock left by a process SIGKILL'd
    mid-commit before replaying, loudly — otherwise one such kill deadlocks the
    whole async lane and R3's worker_alive=false would not reveal it as
    self-inflicted (Kepler rider a).

R-map (issue #1673): R1/R2 sync fsync'd per-turn binary (in _commit_snapshot);
R3 loud snapshot_lag surfaced at the next turn (compute_snapshot_lag); R4 retention
≥ async lag is structural (a snapshot file survives exactly until its commit lands);
R5 #786 invariants — read-mark wraps the sync .backup(), worker touches only the
captured file.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Optional

try:  # POSIX advisory file locks; absent on Windows (not a supported platform for the worker)
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

# ── Durable queue layout ───────────────────────────────────────────────────
# Everything lives under DATA_DIR/db-backup/.pending/ (db-backup is gitignored,
# so captured snapshots + the queue are never committed).
#   queue.jsonl            — append-only durable log: {"type":"job"|"done"|"set_aside"|
#                            "set_aside_intent"|"set_aside_cleared", turn, seq, ...}; an intent is
#                            written before the discriminator's probe runs (#4960 round 2)
#   snapshot-<turn>-<seq>.db — immutable captured binary, unlinked once committed
#   set-aside-<turn>-<seq>.db — the same file, renamed when the job is set aside (#4960); kept
#                            until a person discards it (an older build then finds no snapshot)
#   worker-state.json      — advisory backoff / head-failure state for the readers (#4960)
#   discard-<turn>-<seq>.request — a by-hand discard request, acted on by the worker only
#   queue.lock             — flock(LOCK_EX) held for every queue append, compaction and seq handout (#4970)
#   drainer.lock           — non-blocking flock held while a process drains / reclaims (#4970)
#   last-seq               — the highest seq ever handed out, a small text int (#4970)
_PENDING_SUBPATH = ("db-backup", ".pending")

# Explicit commit set (never `git add .`). knowledge.db (binary) is gitignored;
# the text dump is the linear-diff-friendly equivalent. This set moves here
# from engram_core._commit_snapshot when the sync git step is gutted (increment 2).
# The dump itself is NOT in this list (#5017): git tracks it as the statement-aligned parts under
# knowledge.sql.d/, staged by stage_split_dump (deletions included); the local knowledge.sql is gitignored.
_COMMIT_FILES = (
    "graph_snapshot.md",
    "session_log.md",
    "config.json",
    "warm-briefing.md",
)

# Compact the append-only queue when it grows past this many lines (hygiene —
# append-only done-markers grow unbounded otherwise; Kepler note).
_QUEUE_COMPACT_THRESHOLD = 256

# A snapshot lag of >= this many un-committed turns reads as a warning (R3).
_LAG_WARN_TURNS = 2

# Age (seconds) past which a .git/index.lock whose owner is gone is deemed stale.
_INDEX_LOCK_STALE_SECS = 120

# ── Set-aside and backoff (#4960) ──────────────────────────────────────────
# The worker's base wake interval: how long it waits between tries of a pending job.
WAKE_INTERVAL_SECS = 30.0
# K = 10 makes the discriminator run exactly when the backlog line appears
# (BACKLOG_THRESHOLD_SECS = 300 = ten wakes). That transients clear or change reason within
# ten wakes is an expectation, not a measurement. tests/test_snapshot_set_aside_4960.py cell 11
# fails when K * WAKE_INTERVAL_SECS and engram_snapshot_backlog.BACKLOG_THRESHOLD_SECS drift apart.
SET_ASIDE_AFTER = 10
# An environment fault (the next job fails too, or fails differently, or there is no next job)
# doubles the wait from WAKE_INTERVAL_SECS up to this cap; any successful job resets it.
BACKOFF_CAP_SECS = 3600.0
# The wait never drops below this, so a wake that finds its scheduled time already past
# cannot spin.
_MIN_WAIT_SECS = 1.0

# ── Cross-process guards (#4970) ───────────────────────────────────────────
# Two server processes can share one data dir. Every in-process guard below (_lock, the seq
# counter) is per process, so the queue, the seq handout, the drain and the startup reclaim are
# also guarded by flock(2) on files in .pending/. flock is released by the kernel when its
# holder exits, however it exits, so a killed process never blocks the next one.
_QUEUE_LOCK_NAME = "queue.lock"
_DRAINER_LOCK_NAME = "drainer.lock"
_SPLIT_LOCK_NAME = "split.lock"
_LAST_SEQ_NAME = "last-seq"
# Startup reclaim skips a snapshot file younger than this: another process may have captured it
# and not yet enqueued it (the turn counter and the session log are written in between, and a
# capture that outlived the checkpoint's bound is enqueued when it ends). A real orphan is deleted by
# a later start.
_ORPHAN_GRACE_SECS = 600.0


# ── Module state (per process; the worker is a singleton) ──────────────────
_lock = threading.Lock()          # serializes this process's queue-file writes + seq handout; taken
                                  # BEFORE the queue file lock (_queue_locked), never the reverse
_work_event = threading.Event()   # set when a new job is enqueued
_worker_thread: Optional[threading.Thread] = None
# The CURRENT worker's stop token (#4833). Each worker thread owns its own token: it is
# only ever SET, never cleared, and start_worker() REBINDS this name to a fresh Event
# instead of clearing the old one, so a stop given to a worker is never undone (an
# orphan still in a job exits after it, whatever starts later).
_stop = threading.Event()
_seq_counter = 0                  # a cache of the last seq this process handed out; never the source (#4970)
_started = False


# Failure keys already logged by _process_job: (turn, seq, first line of reason). A job that
# stays pending is retried every wake (<= 30 s); logging each retry would flood the server
# log, so a given reason is logged once per job per process, and a new reason logs again.
_logged_failures: set = set()

# Held-drain and unfinished-rename errors already logged (#4960 round 3): a condition that lasts is
# logged once per distinct error, then again only after it has cleared and come back. Keys are
# ("hold", text) and ("rename", turn, seq, text).
_logged_holds: set = set()

# True once this process's worker has logged that another process holds the drainer lock, so a
# lasting hold is one line, not one per wake.
_drainer_skip_logged = False

# Failure tracking for the head pending job (#4960). In memory: a restart restarts the count,
# which only delays a set-aside by up to K wakes and never sets one aside wrongly.
#   _head_failure = {"turn", "seq", "reason" (first line), "failures", "first_failed_at", "last_failed_at"}
_head_failure: Optional[dict] = None
_backoff_secs: float = WAKE_INTERVAL_SECS
_next_try_at: Optional[float] = None      # epoch seconds; None unless backing off

# What the last _process_job call saw, for _drain_pending's discriminator: {"reason": first line
# or None, "committed": bool, "retired": bool}. Thread-local so a concurrent caller (a test, an
# orphaned worker) never reads another call's outcome.
_outcome = threading.local()
# ``_replay.active`` is True on a thread inside start_worker's replay (#5032): the server (at start, before it
# answers its client) or a checkpoint waits for that drain, so its jobs commit and do not push.
_replay = threading.local()
# True while the replay has left commits for the worker thread to push. One push carries them all.
_push_owed = False


def _now() -> float:
    return time.time()


def _log(msg: str) -> None:
    """Loud, unconditional stderr log — a silent durability failure (a backup/commit
    that fails with no one noticing) is exactly the class this module exists to
    eliminate, so every failure path here is noisy by design."""
    print(f"[engram snapshot-worker] {msg}", file=sys.stderr, flush=True)


# ── Path + fsync helpers ───────────────────────────────────────────────────
def _data_dir() -> Path:
    import engram_core  # lazy: avoid circular import at module load
    return engram_core.DATA_DIR


def _pending_dir() -> Path:
    d = _data_dir().joinpath(*_PENDING_SUBPATH)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _queue_path() -> Path:
    return _pending_dir() / "queue.jsonl"


def _fsync_file(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    # Directory fsync makes a rename/create durable. Best-effort on platforms
    # that refuse O_RDONLY on a dir (none of our targets), never fatal.
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        _log(f"dir fsync skipped for {path}: {e}")


def _snapshot_name(turn: int, seq: int) -> str:
    return f"snapshot-{turn}-{seq}.db"


# ── Cross-process locks (#4970) ────────────────────────────────────────────
def _open_lock_fd(name: str) -> int:
    """Open .pending/<name> as ONE regular file, created 0o600; a symlink, FIFO or hard-linked
    file is refused with engram_regular_io.NotRegularFile (the strict open of #3773)."""
    import engram_regular_io  # lazy, like the other worker imports
    return engram_regular_io._open_single_regular(
        str(_pending_dir() / name), os.O_RDWR | os.O_CREAT, 0o600)


@contextlib.contextmanager
def _queue_locked():
    """Hold the in-process ``_lock`` AND an exclusive flock on .pending/queue.lock. Everything that
    appends to, rewrites or reads-to-decide on the queue, and the seq handout, runs inside it, so
    another server process on the same data dir can neither interleave an append with a compaction
    nor be handed the same seq. Order is ``_lock`` then the file lock, everywhere. Not reentrant
    (like ``_lock``).

    The flock wait is UNBOUNDED: a holder that is stopped (SIGSTOP, a debugger) rather than killed
    keeps the lock and blocks every other caller, naps included, until it resumes or dies. Normal
    holds are milliseconds (file reads and small writes; no version-control or subprocess call runs
    under it), so the wait is not expected to be noticed. A killed holder is harmless: the kernel
    drops its flock."""
    with _lock:
        fd = _open_lock_fd(_QUEUE_LOCK_NAME)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the flock


def split_knowledge_dump(sql_path, out_dir) -> dict:
    """``engram_backup.split_dump(sql_path, out_dir)`` under an exclusive flock on .pending/split.lock (#5017), for
    both commit paths. The split swaps its output directory in by rename; two splits of the SAME directory at once
    (two processes on one data dir, or a duplicate job) can fail one of them with ENOTEMPTY, so they take turns.
    Any error, DumpSplitError included, propagates: it is never swallowed here. A killed holder is harmless (the
    kernel drops its flock)."""
    import engram_backup  # lazy, like the other worker imports
    fd = _open_lock_fd(_SPLIT_LOCK_NAME)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        return engram_backup.split_dump(str(sql_path), str(out_dir))
    finally:
        os.close(fd)  # closing the descriptor releases the flock


@contextlib.contextmanager
def _drainer_lock():
    """Try, without blocking, for the exclusive flock on .pending/drainer.lock; yield True when held
    and False when another process holds it. Acquired per drain attempt rather than held for the
    worker's life: a process that stalls never keeps the jobs from the others for longer than the
    attempt it is in, and nothing has to release the lock on a clean shutdown."""
    fd = _open_lock_fd(_DRAINER_LOCK_NAME)
    held = False
    try:
        if fcntl is None:
            held = True
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    raise
        yield held
    finally:
        os.close(fd)


# ── Durable queue read/append/compact ──────────────────────────────────────
def _read_queue_lines() -> list[dict]:
    qp = _queue_path()
    if not qp.exists():
        return []
    out: list[dict] = []
    for line in qp.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            _log(f"skipping malformed queue line: {line[:120]}")
    return out


def _pending_jobs(entries: Optional[list[dict]] = None) -> list[dict]:
    """Return job entries with no matching done marker and no set_aside entry (#4960), in FIFO
    (append) order. A set-aside job is not drained; it stays in the queue as the record of a hole.

    A set_aside entry covers only the job lines BEFORE it, so a new job that later reuses a cleared
    (turn, seq) is pending, not shadowed by the old, cleared entry (#4960 round 2)."""
    if entries is None:
        entries = _read_queue_lines()
    done: set[tuple] = set()
    last_aside: dict[tuple, int] = {}
    jobs: list[tuple[int, dict]] = []
    for i, e in enumerate(entries):
        key = (e.get("turn"), e.get("seq"))
        if e.get("type") == "done":
            done.add(key)
        elif e.get("type") == "set_aside":
            last_aside[key] = i
        elif e.get("type") == "job":
            jobs.append((i, e))
    return [j for i, j in jobs
            if (j.get("turn"), j.get("seq")) not in done
            and last_aside.get((j.get("turn"), j.get("seq")), -1) < i]


def _set_aside_entries(entries: Optional[list[dict]] = None) -> list[dict]:
    """The set_aside records that have no later set_aside_cleared entry, in append order (#4960)."""
    if entries is None:
        entries = _read_queue_lines()
    last_cleared: dict[tuple, int] = {}
    for i, e in enumerate(entries):
        if e.get("type") == "set_aside_cleared":
            last_cleared[(e.get("turn"), e.get("seq"))] = i
    return [e for i, e in enumerate(entries)
            if e.get("type") == "set_aside" and last_cleared.get((e.get("turn"), e.get("seq")), -1) < i]


def _open_intents(entries: Optional[list[dict]] = None) -> list[dict]:
    """The latest set_aside_intent entry of each head job that is still pending (#4960 round 2).
    An intent is written BEFORE the discriminator's probe runs. It stays open until its head job
    is set aside (a set_aside entry) or done; _recover_set_aside_intents completes or ignores it
    according to what git holds.

    Positional, like the set_aside rule in _pending_jobs (#4960 round 3): an intent counts only if
    it FOLLOWS the pending job line of its key (an earlier one belongs to an older incarnation of
    the key), and it is dropped once a set_aside or set_aside_cleared for the key follows it."""
    if entries is None:
        entries = _read_queue_lines()
    pending = {(j.get("turn"), j.get("seq")) for j in _pending_jobs(entries)}
    pending_at: dict[tuple, int] = {}  # key -> the position of its latest job line
    closed_at: dict[tuple, int] = {}
    latest: dict[tuple, tuple[int, dict]] = {}
    for i, e in enumerate(entries):
        key = (e.get("turn"), e.get("seq"))
        if e.get("type") == "job" and key in pending:
            pending_at[key] = i
        elif e.get("type") in ("set_aside", "set_aside_cleared"):
            closed_at[key] = i
        elif e.get("type") == "set_aside_intent":
            latest[key] = (i, e)
    return [e for k, (i, e) in latest.items()
            if k in pending_at and i > pending_at[k] and closed_at.get(k, -1) < i]


def _append_entry(entry: dict) -> None:
    """Append one JSON line to the durable queue and fsync (file + dir)."""
    qp = _queue_path()
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with open(qp, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    _fsync_dir(qp.parent)


def _compact_queue_locked() -> None:
    """Rewrite queue.jsonl keeping only still-pending jobs (drop job+done pairs) and, for every
    set-aside job that is not yet cleared, its job line and its set_aside entry (#4960: without
    them compaction would delete the only record of the hole), and the open set_aside_intent of
    every pending head job (#4960 round 2: it is what lets a restart finish a set-aside whose
    probe already committed).
    Atomic: write tmp, fsync, rename, fsync dir. Caller must hold _queue_locked()."""
    qp = _queue_path()
    entries = _read_queue_lines()
    keep_ids = {id(j) for j in _pending_jobs(entries)} | {id(e) for e in _open_intents(entries)}
    aside = _set_aside_entries(entries)
    keep_ids |= {id(e) for e in aside}
    # a job line is kept while an uncleared set_aside entry for its key FOLLOWS it
    pos = {id(e): i for i, e in enumerate(entries)}
    aside_at = {(e.get("turn"), e.get("seq")): pos[id(e)] for e in aside}
    kept = [e for i, e in enumerate(entries)
            if id(e) in keep_ids
            or (e.get("type") == "job" and aside_at.get((e.get("turn"), e.get("seq")), -1) > i)]
    if len(entries) <= len(kept):
        return  # nothing to reclaim
    tmp = qp.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for e in kept:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(str(tmp), str(qp))
    _fsync_dir(qp.parent)
    _log(f"compacted queue: {len(entries)} → {len(kept)} lines")


# ── Sync-side helpers (called from _commit_snapshot under the read-mark) ────
def _read_last_seq() -> int:
    """The highest seq ever handed out, from .pending/last-seq; absent or unreadable reads as 0
    (the other sources in _max_seq_on_disk still apply)."""
    try:
        import engram_regular_io  # lazy
        text = engram_regular_io.read_regular_text_strict(str(_pending_dir() / _LAST_SEQ_NAME))
        return max(0, int(text.strip()))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as e:
        _log(f"could not read {_LAST_SEQ_NAME} ({e}); seq falls back to the queue and snapshot files")
        return 0


def _max_seq_on_disk() -> int:
    """The highest seq named by any queue line (whatever its type) or any snapshot-/set-aside- file."""
    top = 0
    for e in _read_queue_lines():
        if isinstance(e.get("seq"), int) and not isinstance(e.get("seq"), bool):
            top = max(top, e["seq"])
    try:
        for pattern in ("snapshot-*-*.db", "set-aside-*-*.db"):
            for p in _pending_dir().glob(pattern):
                m = re.fullmatch(r"(?:snapshot|set-aside)-(\d+)-(\d+)\.db", p.name)
                if m:
                    top = max(top, int(m.group(2)))
    except OSError:
        pass
    return top


def next_seq() -> int:
    """Hand out a sequence number no process will ever hand out again (guards nap-within-turn
    collisions on the snapshot filename and, since #4970, collisions between server processes
    sharing a data dir). Under the queue lock: one more than the highest of .pending/last-seq, the
    queue lines and the snapshot / set-aside files, written back to last-seq (synced, replaced
    atomically) before it is returned, so a seq whose capture then fails is still never reused.
    ``_seq_counter`` is only a cache of the answer.

    Raises if the lock file cannot be opened (engram_regular_io.NotRegularFile for a symlink or
    FIFO, or an OSError) or last-seq cannot be written. There is no fallback here: the exception
    propagates to the caller. ``_commit_snapshot_async`` catches it (and only it), logs one CRITICAL
    line to stderr, releases the read-mark and returns None, so ``_commit_snapshot`` takes the
    synchronous commit instead and the checkpoint still succeeds. No async snapshot is taken and no
    job is enqueued."""
    global _seq_counter
    import engram_regular_io  # lazy
    with _queue_locked():
        seq = max(_read_last_seq(), _max_seq_on_disk()) + 1
        path = _pending_dir() / _LAST_SEQ_NAME
        tmp = path.with_suffix(".tmp")
        engram_regular_io.write_regular_bytes_synced(str(tmp), f"{seq}\n".encode("ascii"))
        os.replace(str(tmp), str(path))
        _fsync_dir(path.parent)
        _seq_counter = seq
        return seq


def write_durable_snapshot(conn: sqlite3.Connection, turn: int, seq: int) -> dict:
    """Capture a fsync'd, immutable per-turn binary snapshot of the live DB (R1/R2).

    MUST be called while the caller holds the #786 WAL read-mark on ``conn`` so the
    temporary destination connection is never seen as the last WAL reader (R5).
    The caller keeps ``conn`` (and its read-mark) open for the whole call; the fresh
    read-only source connection and the destination connection opened here are
    temporaries opened and closed inside that window.
    write-to-tmp → fsync file → atomic rename → fsync dir.

    The backup is taken from a FRESH ``mode=ro`` connection on the file behind
    ``conn`` (path read from the ``main`` row of ``PRAGMA database_list``), never
    from ``conn`` itself: ``conn.backup()`` on a connection holding an uncommitted
    WRITE transaction hangs forever (#3232). ``conn`` is left untouched (no commit,
    no rollback).

    Trade-off: the snapshot is the COMMITTED state. Rows the caller has not
    committed are left out without any error. Callers commit before snapshotting.

    If ``conn`` has no file behind it (``:memory:`` / temp DB) a fresh connection
    would open a different, empty DB, so that is a failure, not a silent empty
    snapshot.

    Returns {"path", "bytes", "fsynced": True, "captured_at"} on success or {"error": str}; ``captured_at`` is the
    time the copy was taken (``engram_backup.format_dump_time`` format), carried to the dump's marker (#4647).
    """
    pending = _pending_dir()
    final = pending / _snapshot_name(turn, seq)
    tmp = pending / (_snapshot_name(turn, seq) + ".tmp")
    try:
        db_path = ""
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                db_path = row[2] or ""
                break
        if not db_path:
            raise RuntimeError(
                "cannot snapshot: caller connection has no file behind it "
                "(empty main path: :memory: or temp DB); a fresh connection would "
                "open a different, empty database"
            )
        # The CAPTURE time, read before the copy so it is never later than the state it stamps (#4647): the dump
        # of this copy happens later, and its marker must say when the content was true of the live graph.
        try:
            import engram_backup  # lazy, like the other worker imports
            captured_at = engram_backup.format_dump_time()
        except Exception:  # noqa: BLE001 - a missing stamp must never fail the capture; the dump falls back to the mtime
            captured_at = None
        src = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            dest = sqlite3.connect(str(tmp))
            try:
                src.backup(dest)  # consistent hot copy of the committed main+WAL view
            finally:
                dest.close()
        finally:
            src.close()
        _fsync_file(tmp)
        os.replace(str(tmp), str(final))
        _fsync_dir(pending)
        return {"path": str(final), "bytes": final.stat().st_size, "fsynced": True, **({"captured_at": captured_at} if captured_at else {})}
    except Exception as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        _log(f"CRITICAL: durable snapshot capture failed (turn={turn},seq={seq}): {e}")
        return {"error": str(e)}


def owner_snapshot_dest(turn: int, seq: int) -> Path:
    """The final path of the per-turn snapshot for ``(turn, seq)``: where the owner is asked to put its copy
    (B-2, #5063). The owner stages it as ``.<name>.<random>.snapshot-tmp`` in the SAME directory, fsyncs it and
    ``os.replace()``s it onto this name, so nothing is ever at this name but a complete snapshot. A staged name
    starts with a dot and ends ``.snapshot-tmp``, so none of this module's globs (``snapshot-*-*.db``,
    ``set-aside-*-*.db``, ``snapshot-*.db``) matches a leftover one."""
    return _pending_dir() / _snapshot_name(turn, seq)


def adopt_owner_snapshot(final: Path, captured_at: Optional[str] = None) -> dict:
    """Take the file the OWNER wrote at ``final`` (``owner_snapshot_dest``) as this turn's durable snapshot (B-2,
    #5063). The owner has already fsynced the file and renamed it into place; what is left is the directory
    entry, so this fsyncs the pending directory (what ``write_durable_snapshot`` does last), then reports the
    same dict ``write_durable_snapshot`` does: ``{"path", "bytes", "fsynced": True, "captured_at"}`` or
    ``{"error": str}``. ``captured_at`` is the time read BEFORE the owner was asked (#4647), as there."""
    try:
        _fsync_dir(final.parent)
        return {"path": str(final), "bytes": final.stat().st_size, "fsynced": True,
                **({"captured_at": captured_at} if captured_at else {})}
    except Exception as e:
        _log(f"CRITICAL: owner snapshot at {final} could not be adopted: {e}")
        return {"error": str(e)}


def enqueue_job(turn: int, seq: int, message: str, mode: str, captured_at: Optional[str] = None) -> dict:
    """Durably enqueue the async commit job for a captured snapshot and wake the
    worker. fsync'd before returning — advance_turn returns only after this.

    ``captured_at`` (``write_durable_snapshot``'s) rides in the job record: the worker stamps it into the dump of the
    captured copy as the dump's marker time (#4647). A record without one (an older queue) falls back to the
    captured file's mtime."""
    entry = {
        "type": "job",
        "turn": turn,
        "seq": seq,
        "snapshot": _snapshot_name(turn, seq),
        "ts": time.time(),
        "message": message,
        "mode": mode,
    }
    if captured_at:
        entry["captured_at"] = captured_at
    with _queue_locked():
        _append_entry(entry)
    _work_event.set()
    return {"enqueued": [turn, seq]}


def compute_snapshot_lag() -> dict:
    """R3 liveness signal, surfaced in the advance_turn/nap tool result.

    behind_turns counts distinct un-committed turns still pending. worker_alive is
    False if the singleton worker thread has died — a git history that silently
    stops advancing while the graph advances is a false-in-the-graph failure."""
    pending = _pending_jobs()
    turns = sorted({j.get("turn") for j in pending if j.get("turn") is not None})
    alive = bool(_worker_thread and _worker_thread.is_alive())
    lag = {
        "behind_turns": len(turns),
        "oldest_pending_turn": turns[0] if turns else None,
        "pending_jobs": len(pending),
        "worker_alive": alive,
    }
    if len(turns) >= _LAG_WARN_TURNS or (not alive and pending):
        lag["warning"] = (
            f"snapshot worker behind by {len(turns)} turn(s)"
            + ("" if alive else "; worker thread is NOT alive")
        )
    return lag


def stage_split_dump(git, data_dir, files=(), include_split=True) -> dict:
    """Stage ``files`` and the split dump for a commit (#5017) in ONE ``git add -A -- <files> [.gitignore]
    knowledge.sql.d`` (one index lock, not several: two processes racing on the same job collide less), so a part
    that no longer exists leaves the tree. Before it, the data dir's ``.gitignore`` gets the line ``/knowledge.sql``
    (appended when missing; staged in the same add); after it, when the single ``knowledge.sql`` is still tracked,
    ``git rm --cached`` it in the same commit. Idempotent: once the directory is current, the line is there and the
    file is untracked, nothing more is staged. Returns ``{"ok": True}`` or ``{"ok": False, "reason": "git add
    failed: ..."}``; it never raises on a git failure, and a failure is the caller's to report (a job stays
    pending). With no directory (the dump was not split), or ``include_split=False`` (the caller's check-ignore
    found the directory ignored), it stages ``files`` plainly and touches nothing else, in particular it never
    untracks the old file: the old backup stays the only one. The caller decides; this helper never re-derives
    "split ready" from the disk alone, or an ignored directory would be force-fed to ``git add``."""
    import engram_backup, engram_regular_io  # lazy, like the other worker imports
    data_dir = Path(data_dir)
    files = list(files)

    def left():
        # "knowledge.sql left tracked" is true only while the single file is still tracked (the transition not done)
        if git("ls-files", "--error-unmatch", "--", "knowledge.sql").returncode == 0:
            return "knowledge.sql left tracked"
        return "the previous commit's split stays in place"

    if not include_split or not (data_dir / "knowledge.sql.d").is_dir():
        if files:
            add = git("add", "--", *files)
            if add.returncode != 0:
                return {"ok": False, "reason": f"git add failed: {add.stderr.strip()}"}
        return {"ok": True}

    # Only a complete split may replace the single file: split_dump writes MANIFEST.json last, so a directory
    # without it is damaged or half-copied. Refuse before touching .gitignore or the index.
    if not (data_dir / "knowledge.sql.d" / "MANIFEST.json").is_file():
        return {"ok": False, "reason": "git add failed: knowledge.sql.d has no MANIFEST.json (incomplete split); "
                                       + left()}

    gi = data_dir / ".gitignore"
    gi_changed = False
    try:
        text = engram_regular_io.read_regular_text(str(gi), encoding="utf-8") if os.path.lexists(gi) else ""
        if "/knowledge.sql" not in [ln.strip() for ln in text.splitlines()]:
            if text and not text.endswith("\n"):
                text += "\n"
            engram_regular_io.write_regular_bytes_synced(str(gi), (text + "/knowledge.sql\n").encode("utf-8"))
            gi_changed = True
    except OSError as e:
        return {"ok": False, "reason": f"git add failed: could not write {gi.name}: {e}"}

    add = git("add", "-A", "--", *files, *([".gitignore"] if gi_changed else []), "knowledge.sql.d")
    if add.returncode != 0:
        return {"ok": False, "reason": f"git add failed: {add.stderr.strip()}"}

    # Every part the staged manifest lists must be in the index before the single file leaves it, so no commit can
    # hold neither layout. `add -A` skips ignored files inside the directory without an error (a *.sql rule stages
    # the manifest alone), so checking the manifest is not enough. On a refusal the directory goes back to its
    # HEAD state in the index: a manifest left staged without its parts would make any later commit unreadable.
    try:
        missing = engram_backup.split_parts_not_in_index(data_dir, git=git)
    except (engram_backup.DumpJoinError, RuntimeError) as e:
        missing, why = None, f"{type(e).__name__}: {e}"
    if missing != []:
        if git("rev-parse", "-q", "--verify", "HEAD").returncode == 0:
            git("reset", "-q", "HEAD", "--", "knowledge.sql.d")
        else:
            git("rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", "knowledge.sql.d")
        if missing is not None:
            why = (f"not in the index after git add: {', '.join(missing)} (an ignore rule matches "
                   f"{'it' if len(missing) == 1 else 'them'}; check .gitignore for a rule such as *.sql)")
        return {"ok": False, "reason": f"git add failed: knowledge.sql.d incomplete, {why}; {left()}"}
    tracked = git("ls-files", "--error-unmatch", "--", "knowledge.sql")
    if tracked.returncode == 0:
        rm = git("rm", "--cached", "-q", "--", "knowledge.sql")
        if rm.returncode != 0:
            return {"ok": False, "reason": f"git add failed: git rm --cached knowledge.sql: {rm.stderr.strip()}"}
    elif tracked.returncode != 1:
        return {"ok": False, "reason": f"git add failed: git ls-files knowledge.sql: {tracked.stderr.strip()}"}
    return {"ok": True}


def _heal_index_after_layout_commit(git) -> str:
    """Finish an index sync that a layout commit (#5039) left undone. After the swap HEAD holds the split layout, but
    if the index-only reset failed (another git process held index.lock: ``update-ref`` does not take it) the index
    still tracks the single ``knowledge.sql`` and the old ``.gitignore``. Then ``git rm --cached knowledge.sql`` in
    stage_split_dump refuses on every later run, because HEAD is split now and no layout commit is made again. So:
    when HEAD tracks the split manifest and not ``knowledge.sql`` while the index still tracks ``knowledge.sql``, run
    the same index-only reset. In every other state (no HEAD yet, HEAD not split, the index already right) it does
    nothing. Returns "" when nothing was needed or the heal worked, else the reason to fail the run with."""
    tracked = git("ls-files", "--error-unmatch", "--", "knowledge.sql")
    if tracked.returncode != 0:
        return ""  # the index does not track it: the normal split state
    at_head = git("ls-tree", "--name-only", "HEAD", "--", "knowledge.sql", "knowledge.sql.d/MANIFEST.json")
    if at_head.returncode != 0:
        return ""  # no HEAD yet (or git cannot say): not the state a layout commit leaves; the staging reports it
    names = set(str(at_head.stdout).split())
    if "knowledge.sql.d/MANIFEST.json" not in names or "knowledge.sql" in names:
        return ""
    sync = git("reset", "-q", "HEAD", "--", ".gitignore", "knowledge.sql", "knowledge.sql.d")
    if sync.returncode != 0:
        return f"index still tracks knowledge.sql after the layout commit; git reset failed: {str(sync.stderr).strip()}"
    _log("index brought to HEAD after an earlier layout commit's sync failed (knowledge.sql untracked)")
    return ""


def make_layout_commit(git, data_dir) -> dict:
    """The first half of the split transition (#5039). When HEAD tracks the single ``knowledge.sql`` (and not the
    split manifest), commit the LAYOUT CHANGE alone: ``knowledge.sql.d/`` cut from the dump as committed at HEAD
    (never the fresh one), the single file gone from the tree, ``/knowledge.sql`` in ``.gitignore``. Joined, the
    parts equal the committed file byte for byte; the message carries the sha256 and length. The caller's ordinary
    staging runs after it against the new HEAD, so the content change is the NEXT commit and shows as per-part diffs.
    Both commit paths call this before ``stage_split_dump``, only when the split is enabled for the call.

    The commit is built with plumbing through the CALLER'S ``git`` runner (``engram_backup.build_layout_commit``: no
    index, no working tree), then HEAD moves with a compare-and-swap, ``update-ref HEAD <new> <old>``: a HEAD that
    moved meanwhile refuses. The index is then brought to the new HEAD for ``.gitignore``, ``knowledge.sql`` and
    ``knowledge.sql.d`` only (``git reset -q HEAD -- ...``; the working tree is never touched), so the ordinary
    staging that follows starts from what HEAD holds, and ``knowledge.sql`` is already untracked.

    Returns ``{"ok": bool, "made": bool, "reason": str, "sha": str|None}``. ``ok`` False means nothing moved and the
    single layout is still what is tracked; the caller must fail its commit, never fall through to a one-commit
    transition. ``made`` False with ``ok`` True: nothing to do (HEAD already split, or no commit yet). When HEAD is
    already split but an earlier run's index sync failed, the sync is finished first (_heal_index_after_layout_commit);
    if that fails, ``ok`` is False and this run fails, so the next one tries again. Never raises."""
    import engram_backup  # lazy, like the other worker imports
    out = {"ok": False, "made": False, "reason": "", "sha": None}
    try:
        try:
            single = engram_backup.rev_tracks_single_dump(git, "HEAD")
        except RuntimeError as e:  # git cannot answer; the reason keeps git's own text (see _is_benign_no_commit)
            return {**out, "reason": str(e)}
        if not single:
            healed = _heal_index_after_layout_commit(git)
            if healed:
                return {**out, "reason": healed}
            return {**out, "ok": True, "reason": "HEAD does not track the single knowledge.sql"}
        old = git("rev-parse", "--verify", "-q", "HEAD^{commit}")
        old_sha = str(old.stdout).strip()
        if old.returncode != 0 or not old_sha:
            return {**out, "reason": f"git rev-parse HEAD failed: {str(old.stderr).strip()}"}
        built = engram_backup.build_layout_commit(
            git, data_dir, old_sha, tmp_parent=Path(data_dir).joinpath(*_PENDING_SUBPATH))
        if "cleanup_warning" in built:
            _log(built["cleanup_warning"])
        if not built["ok"]:
            return {**out, "reason": built["reason"]}
        swap = git("update-ref", "-m", "backup: layout-only split commit (#5039)", "HEAD", built["sha"], old_sha)
        if swap.returncode != 0:
            return {**out, "reason": f"git update-ref HEAD refused (HEAD moved or locked): {str(swap.stderr).strip()}"}
        # HEAD now holds the parts and the new .gitignore and no knowledge.sql; the index still holds the old
        # ones. Bring those paths to HEAD: otherwise a failure of the ordinary staging would leave the index
        # looking like a deletion of the parts, and `git rm --cached knowledge.sql` in stage_split_dump would
        # refuse ("staged content different from both the file and the HEAD"). Best effort; reset only writes
        # the index, never the working tree.
        sync = git("reset", "-q", "HEAD", "--", ".gitignore", "knowledge.sql", "knowledge.sql.d")
        if sync.returncode != 0:
            _log(f"layout commit {built['sha'][:12]} landed; index sync failed: {str(sync.stderr).strip()}")
        return {"ok": True, "made": True, "reason": "", "sha": built["sha"]}
    except Exception as e:  # noqa: BLE001 - never raises; the caller reports the reason
        return {**out, "reason": f"{type(e).__name__}: {e}"}


# ── Git commit of one snapshot's derived files (moved async from _commit_snapshot) ──
def _push_commit(engram_core, commit_sha) -> str:
    """Push HEAD, record the attempt and return the ``remote_push`` text. Inside start_worker's replay, which its
    caller waits for, nothing is pushed: the worker thread makes one push for all its commits (#5032)."""
    global _push_owed
    if getattr(_replay, "active", False):
        _push_owed = True
        return "left to the worker thread"
    _push_owed = False  # HEAD carries every earlier commit too; an attempt that fails is recorded, not repeated
    # Wires up the upstream tracking ref on the first successful push if it's
    # missing, so `git status -sb` can report backlog instead of staying silent (#2046).
    push = engram_core._push_head_ensuring_upstream(timeout=engram_core.GIT_PUSH_TIMEOUT)
    _record_push_status(engram_core, push, commit_sha)
    return engram_core._remote_push_text(push)


def _commit_snapshot_files(mode: str, message: str, extra_lines: Optional[list] = None) -> dict:
    """Stage the explicit file set, commit, and push (best-effort). Mirrors the
    steps previously inline in engram_core._commit_snapshot; reuses engram_core._git.

    knowledge.sql + graph_snapshot.md are regenerated from the captured snapshot by
    the caller before this runs.

    ``extra_lines`` (#4960) are appended to the commit message after a blank line, after the
    500-character clip, so a trailer is never cut off. The commit either lands with them or
    does not land."""
    import engram_core  # lazy
    git = engram_core._git
    data_dir = engram_core.DATA_DIR

    files = [f for f in _COMMIT_FILES if (data_dir / f).exists()]
    has_split = (data_dir / "knowledge.sql.d").is_dir()
    diary = data_dir / "diary"
    if diary.is_dir():
        for f in diary.iterdir():
            if f.is_file() and f.name != ".key" and "__pycache__" not in str(f):
                files.append(f"diary/{f.name}")
    if not files and not has_split:
        return {"git_committed": False, "reason": "no tracked files exist"}

    # Filter gitignored paths (#731). rc 0 → some ignored (listed on stdout);
    # rc 1 → none; rc >1 → git error, keep all (best-effort).
    # The split dump directory is checked like any other candidate (#5017): an ignored one is skipped, not staged.
    cands = files + (["knowledge.sql.d"] if has_split else [])
    if cands:
        ci = git("check-ignore", "--", *cands)
        if ci.returncode == 0:
            ignored = {p.strip() for p in ci.stdout.splitlines() if p.strip()}
            files = [p for p in files if p not in ignored]
            if "knowledge.sql.d" in ignored:
                has_split = False
    if not files and not has_split:
        return {"git_committed": False, "reason": "all stageable files are gitignored"}

    # The split transition is two commits (#5039): when HEAD still tracks the single knowledge.sql, a layout-only
    # commit cut from the COMMITTED dump comes first; the ordinary commit below then carries this snapshot's content.
    # A failure leaves the single layout tracked and is reported: never a one-commit transition in its place.
    layout_sha = None
    if has_split:
        layout = make_layout_commit(git, data_dir)
        if not layout["ok"]:
            return {"git_committed": False, "reason": f"layout commit failed: {layout['reason']}"}
        layout_sha = layout["sha"] if layout["made"] else None

    # Stage the files and, when there is one, the split dump (#5017): its parts with removals, and the one-time
    # untracking of the single file. One `git add` either way.
    staged = stage_split_dump(git, data_dir, files, include_split=has_split)
    if not staged["ok"]:
        return {"git_committed": False, "reason": staged["reason"],
                **({"layout_commit_sha": layout_sha} if layout_sha else {})}

    status = git("status", "--porcelain")
    if status.returncode == 0 and not status.stdout.strip():
        if layout_sha:
            # The fresh dump equals the committed one: the layout commit IS this snapshot's commit. It is a commit
            # the caller must report and push, not "no changes".
            result = {
                "git_committed": True,
                "commit_sha": layout_sha,
                "layout_commit_sha": layout_sha,
                "files_committed": ["knowledge.sql.d"],
            }
            result["remote_push"] = _push_commit(engram_core, result["commit_sha"])
            return result
        sha = git("rev-parse", "HEAD")
        return {
            "git_committed": False,
            "reason": "no changes since last commit",
            "head_sha": sha.stdout.strip() if sha.returncode == 0 else None,
        }

    commit_msg = f"[{mode}] {message}".strip()
    if len(commit_msg) > 500:
        commit_msg = commit_msg[:497] + "..."
    if extra_lines:
        commit_msg += "\n\n" + "\n".join(extra_lines)
    commit = git("commit", "-m", commit_msg)
    if commit.returncode != 0:
        # a layout commit that already landed is reported, so the caller knows HEAD moved (#5039)
        return {"git_committed": False, "reason": f"git commit failed: {commit.stderr.strip()}",
                **({"layout_commit_sha": layout_sha} if layout_sha else {})}

    sha = git("rev-parse", "HEAD")
    result = {
        "git_committed": True,
        "commit_sha": sha.stdout.strip() if sha.returncode == 0 else "unknown",
        "files_committed": files + (["knowledge.sql.d"] if has_split else []),
    }
    if layout_sha:
        result["layout_commit_sha"] = layout_sha
    result["remote_push"] = _push_commit(engram_core, result["commit_sha"])
    return result


def _record_push_status(engram_core, push, commit_sha) -> None:
    """Persist this push attempt to backup-push-status.json (#4205) so a refused
    push is readable by SessionStart / checkpoint / diagnose, not only in this
    worker's stderr. Best-effort: never raises, never changes the job outcome."""
    try:
        remotes = engram_core._git("remote")
        has_remote = not (remotes.returncode == 0 and not remotes.stdout.strip())
        result = engram_core._push_result(push, has_remote)
        if result == "refused":
            # Refresh the tracking ref so `behind` reflects the diverged remote.
            engram_core._git("fetch", "origin")
        ahead, behind = engram_core._ahead_behind() if result != "no-remote" else (None, None)
        engram_core._write_backup_push_status(
            result=result, stderr=push.stderr or "", commit_sha=commit_sha,
            ahead=ahead, behind=behind,
        )
    except Exception as e:  # noqa: BLE001
        _log(f"could not record backup push status: {e}")


def _regenerate_derived_files(snapshot_path: Path, captured_at: Optional[str] = None) -> None:
    """Regenerate knowledge.sql AND graph_snapshot.md from the *captured* immutable
    snapshot (not the live DB).

    Design nuance beyond the issue spec (flagged for review): graph_snapshot.md must
    be regenerated from the captured image too, not left as the live sync-written
    copy — otherwise the next turn's sync step overwrites it before this job commits,
    the same producer/consumer race Kepler flagged for the .db. Both derived text
    files are thus consistent with the snapshot the commit represents. The identity
    files (session_log/config/warm-briefing/diary) are committed at their live state
    — they are append/identity artifacts and a small turn-tag skew is acceptable."""
    import engram_core  # lazy
    # knowledge.sql from the captured binary
    import engram_backup
    # The marker is the CAPTURE time (#4647), not the time of this dump: the job's captured_at, else (a record from
    # before the field existed) the captured file's mtime, the closest value the worker still has.
    if not captured_at:
        try:
            captured_at = engram_backup.format_dump_time(Path(snapshot_path).stat().st_mtime)
        except OSError:
            captured_at = None
    engram_backup.dump_stripped(str(snapshot_path), str(engram_core.DATA_DIR / "knowledge.sql"),
                                dumped_at=captured_at)
    # A dump that differs from the committed one by the marker alone is unchanged: keep the old file.
    engram_backup.keep_committed_dump_if_unchanged(engram_core._git, engram_core.DATA_DIR / "knowledge.sql")
    # Git tracks the dump as parts (#5017). A DumpSplitError is NOT caught here: it fails the job exactly as a dump
    # failure does (the job stays pending, the reason is logged and reported), and the old parts stay as they were.
    split_knowledge_dump(engram_core.DATA_DIR / "knowledge.sql", engram_core.DATA_DIR / "knowledge.sql.d")
    # graph_snapshot.md from the captured binary (read-only)
    # immutable=1: the captured snapshot never changes, so tell SQLite to skip all
    # locking and WAL/-shm handling — otherwise a WAL-header'd snapshot leaves -wal/
    # -shm sidecars in .pending/ that outlive the unlinked snapshot (reviewer catch).
    conn = sqlite3.connect(Path(snapshot_path).absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        md = engram_core._generate_snapshot(conn)
    finally:
        conn.close()
    (engram_core.DATA_DIR / "graph_snapshot.md").write_text(md, encoding="utf-8")


def _is_benign_no_commit(reason: str) -> bool:
    """True iff ``reason`` (from _commit_snapshot_files, git_committed False) means there is
    nothing more a retry could commit, so the job may be retired. An ALLOW-list: an
    unlisted reason is NOT benign."""
    # Read from _commit_snapshot_files' own return values (the literals above).
    if reason in (
        "no changes since last commit",
        "no tracked files exist",
        "all stageable files are gitignored",
    ):
        return True
    # The layout step (#5039) reads HEAD before anything is added, so a missing repository or git binary now
    # surfaces as ITS git failure ("layout commit failed: git ls-tree HEAD failed: <stderr>") instead of the
    # add's. It is the same fact with the same stderr: classify it by the same rules, nothing wider.
    _layout_pfx = "layout commit failed: git ls-tree HEAD failed: "
    if reason.startswith(_layout_pfx):
        reason = "git add failed: " + reason[len(_layout_pfx):]
    # S1 no repository. Two conditions, both required. (a) Read from git 2.43.0: `git add`
    # in a directory that is not a repository prints `fatal: not a git repository (or any of
    # the parent directories): .git`. (b) DATA_DIR/.git does not exist (os.path.lexists, so a
    # broken symlink counts as existing). A DAMAGED repository (garbage, empty or missing
    # .git/HEAD; missing .git/objects) prints the same text, and it can be repaired, so its
    # job must stay pending rather than be retired.
    if reason.startswith("git add failed: fatal: not a git repository"):
        import engram_core  # lazy
        return not os.path.lexists(engram_core.DATA_DIR / ".git")
    # S2 no git binary. Read from engram_core._git, which turns the FileNotFoundError into
    # stderr = str(e); for a missing executable that is `[Errno 2] No such file or
    # directory: '<GIT_EXE>'`. It must name the git executable itself: a
    # FileNotFoundError naming any other path (a missing data dir) is not this case.
    if reason.startswith("git add failed: [Errno 2]"):
        import engram_core  # lazy
        return reason.endswith(repr(engram_core.GIT_EXE))
    return False


def _process_job(job: dict, extra_lines: Optional[list] = None) -> bool:
    """Process one pending job: regenerate derived files from its captured snapshot,
    commit, mark done, unlink the snapshot. Returns True on success (job done),
    False on failure (job left pending for replay). Never raises.

    ``extra_lines`` (#4960, the discriminator's probe only) go into the landing commit's
    message. What happened is left in ``_outcome.value`` for _drain_pending: ``reason`` (first
    line, None when the job was retired), ``committed`` (git_committed True; a benign no-commit
    is not a commit) and ``retired``."""
    turn, seq = job.get("turn"), job.get("seq")
    snap = _pending_dir() / job.get("snapshot", _snapshot_name(turn, seq))
    _outcome.value = {"reason": None, "committed": False, "retired": False}
    try:
        if not snap.exists():
            # The captured binary is gone but the job wasn't marked done. This is a
            # corrupted state (enqueue fsync'd it) — record loudly and retire the job
            # so the lane isn't wedged forever; the graph is unharmed (live DB intact).
            _log(f"CRITICAL: snapshot missing for job turn={turn},seq={seq} ({snap.name}); retiring job")
            _mark_done(turn, seq)
            _outcome.value["retired"] = True
            return False
        _regenerate_derived_files(snap, captured_at=job.get("captured_at"))
        if extra_lines:
            commit = _commit_snapshot_files(job.get("mode", "nap"), job.get("message", ""), extra_lines=extra_lines)
        else:
            commit = _commit_snapshot_files(job.get("mode", "nap"), job.get("message", ""))
        if not commit.get("git_committed") and not _is_benign_no_commit(commit.get("reason", "")):
            # Allow-list (#4843): ONLY the reasons in _is_benign_no_commit retire a job
            # that did not commit. Everything else (index.lock held, timeout, any other
            # add error, commit failed, an unknown reason) leaves it pending with its
            # snapshot kept, so the commit is retried; the backlog reader makes a stuck
            # job visible once it is older than its threshold.
            reason = commit.get("reason", "")
            first = reason.split("\n", 1)[0]
            _outcome.value["reason"] = first
            key = (turn, seq, first)
            if key not in _logged_failures:
                _logged_failures.add(key)
                _log(f"commit FAILED for turn={turn},seq={seq}: {reason} — leaving job pending")
            return False
        # git_committed True, or a benign no-op: the snapshot has been processed as far as
        # it can be — mark done + reclaim.
        _mark_done(turn, seq)
        _outcome.value["committed"] = bool(commit.get("git_committed"))
        for k in [k for k in _logged_failures if k[:2] == (turn, seq)]:
            _logged_failures.discard(k)
        # Reclaim the snapshot AND any -wal/-shm sidecars (dump_stripped opens its own
        # connection to the snapshot; a WAL-header'd image can spawn sidecars).
        for p in (snap, snap.with_name(snap.name + "-wal"), snap.with_name(snap.name + "-shm")):
            try:
                p.unlink(missing_ok=True)
            except OSError as e:
                _log(f"could not unlink {p.name}: {e}")
        return True
    except Exception as e:
        # Same log-once-per-(job, reason) rule as the commit-failure path (#4843).
        first = (str(e).split("\n", 1) or [""])[0]
        reason = f"raised: {type(e).__name__}: {first}"
        _outcome.value["reason"] = reason
        key = (turn, seq, reason)
        if key not in _logged_failures:
            _logged_failures.add(key)
            _log(f"job turn={turn},seq={seq} {reason} — leaving job pending")
        return False


def _mark_done(turn: int, seq: int) -> None:
    with _queue_locked():
        _append_entry({"type": "done", "turn": turn, "seq": seq, "ts": time.time()})


# ── Stale index-lock clearing (Kepler rider a) ─────────────────────────────
def _clear_stale_index_lock() -> None:
    """Remove a .git/index.lock abandoned by a process killed mid-commit, before
    replay — else one such kill wedges the whole async lane (rider a).

    Detection is AGE-BASED, not pid-based. git's index.lock carries no owner pid:
    git creates it via O_EXCL and, while writing a new index, fills it with the new
    index *bytes* (never a pid), leaving it empty when idle-locked (verified against
    git 2.50.1). So liveness cannot be read from the file. Instead: a healthy local
    index op (add/commit) holds index.lock for milliseconds, so a lock older than
    _INDEX_LOCK_STALE_SECS is an abandoned orphan. The age gate is also the guard
    that a (pathological, unsupported) concurrently-live git op is never ripped out
    from under — ENGRAM is single-server-per-install and this runs at
    startup/first-worker-start, before this process performs any git op, so a present
    lock is from the prior (now-exited) process. A fresh lock is left in place; the
    resulting commit stall surfaces via snapshot_lag (R3) and self-heals on the next
    start or once it ages out. (git's own O_EXCL lock prevents actual corruption if
    two writers ever do race — one fails cleanly rather than corrupting the index.)
    """
    lock = _data_dir() / ".git" / "index.lock"
    if not lock.exists():
        return
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        age = None  # can't stat → treat as orphan (the file exists but is unreadable)
    if age is None or age >= _INDEX_LOCK_STALE_SECS:
        age_str = "unknown" if age is None else f"{age:.0f}s"
        try:
            lock.unlink()
            _log(f"removed abandoned .git/index.lock (age {age_str} ≥ "
                 f"{_INDEX_LOCK_STALE_SECS}s; index.lock carries no owner-pid to check)")
        except OSError as e:
            _log(f"could not remove abandoned index.lock: {e}")
    else:
        _log(f".git/index.lock present but only {age:.0f}s old (< {_INDEX_LOCK_STALE_SECS}s) "
             f"— leaving it in case a git op is genuinely in flight; a resulting commit "
             f"stall surfaces via snapshot_lag (R3)")


# ── Worker thread + lifecycle ──────────────────────────────────────────────
def _reclaim_orphan_snapshots(grace_secs: float = 0.0) -> int:
    """Delete .pending/snapshot-*.db (+ sidecars) with NO pending job entry.

    Such a file is an orphan from a crash in the narrow window between
    write_durable_snapshot's fsync'd rename (the file is on disk) and enqueue_job's
    fsync (the job is recorded). Without this, that snapshot is never consumed and
    leaks unboundedly across crashes — breaking R4's "a snapshot survives exactly
    until consumed". A crash in this window loses nothing durable: the turn's data is
    still in the live DB (and the git history simply skips that un-enqueued snapshot),
    so discarding the orphan is safe. Called once at startup, after the seq counter is
    seeded from these files. Returns the count reclaimed. (Colleague-review catch.)

    ``grace_secs`` (#4970): a file modified less than this long ago is skipped, loudly. With two
    server processes on one data dir, the other may have captured a snapshot and not yet enqueued
    it; deleting it would leave a job for a missing file. start_worker passes _ORPHAN_GRACE_SECS
    and calls this under the drainer lock; a bare call (grace 0) deletes every orphan.
    """
    pending = _pending_dir()
    keep = {(j.get("turn"), j.get("seq")) for j in _pending_jobs()}
    # A set-aside job's snapshot is renamed to set-aside-*.db, which the glob below never
    # matches; keeping its key too covers a rename that failed and left the old name behind.
    keep |= {(e.get("turn"), e.get("seq")) for e in _set_aside_entries()}
    try:
        snaps = list(pending.glob("snapshot-*.db"))
    except OSError:
        return 0
    reclaimed = 0
    skipped = []
    for snap in snaps:
        parts = snap.stem.split("-")  # snapshot-<turn>-<seq>
        if len(parts) != 3 or not (parts[1].isdigit() and parts[2].isdigit()):
            continue
        if (int(parts[1]), int(parts[2])) in keep:
            continue  # referenced by a pending job → replay will consume it
        if grace_secs > 0:
            try:
                age = time.time() - snap.stat().st_mtime
            except OSError:
                continue  # already gone (enqueued and consumed, or reclaimed by someone else)
            if age < grace_secs:
                skipped.append(f"{snap.name} ({age:.0f}s old)")
                continue
        for p in (snap, snap.with_name(snap.name + "-wal"), snap.with_name(snap.name + "-shm")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        reclaimed += 1
    if skipped:
        _log(f"left {len(skipped)} young snapshot file(s) with no job entry alone "
             f"(< {grace_secs:.0f}s old; another process may be about to enqueue them): {', '.join(skipped)}")
    if reclaimed:
        _log(f"reclaimed {reclaimed} orphaned snapshot file(s) with no job entry "
             f"(crash between capture and enqueue)")
    return reclaimed


def _seed_seq_counter() -> None:
    """Seed the per-process seq counter above the max seq seen in pending jobs and
    leftover snapshot files, so a restart can't reuse a filename still on disk."""
    global _seq_counter
    max_seq = 0
    # A set-aside job keeps its (turn, seq) key in the queue until a person clears it (#4960),
    # so a new job must never reuse it: the pending rule would read the new job as set aside.
    for j in [*_pending_jobs(), *_set_aside_entries()]:
        if isinstance(j.get("seq"), int):
            max_seq = max(max_seq, j["seq"])
    try:
        for pattern in ("snapshot-*-*.db", "set-aside-*-*.db"):
            for p in _pending_dir().glob(pattern):
                m = re.fullmatch(r"(?:snapshot|set-aside)-(\d+)-(\d+)\.db", p.name)
                if m:
                    max_seq = max(max_seq, int(m.group(2)))
    except OSError:
        pass
    _seq_counter = max_seq


# ── Failure tracking, backoff, and worker state (#4960) ────────────────────
def _next_backoff_secs(current: float) -> float:
    """The next wait: double the current one, capped. Never below the base wake interval."""
    return min(max(current, WAKE_INTERVAL_SECS) * 2.0, BACKOFF_CAP_SECS)


def _wait_timeout(now: Optional[float] = None) -> float:
    """How long the worker loop waits for its next wake: the base interval, or, while backing
    off, the time left until the scheduled try. A newly enqueued job sets the work event and
    wakes the loop early either way (one try per checkpoint, bounded by the checkpoints).

    A schedule already in the past is never read as "due now": every drain that fails the head
    moves the schedule forward, so a past one means nothing did (a drain that raised or did not
    run), and the worker then waits one full backoff interval, never the floor (#4960 round 2)."""
    if _next_try_at is None:
        return WAKE_INTERVAL_SECS
    if now is None:
        now = _now()
    remaining = _next_try_at - now
    if remaining <= 0:
        return max(_MIN_WAIT_SECS, _backoff_secs)
    return max(_MIN_WAIT_SECS, remaining)


def _write_worker_state() -> None:
    """Persist the backoff / head-failure state for the stdlib readers, atomically (tmp + fsync +
    replace + dir fsync); remove the file when there is nothing to report. Advisory only: it is
    never read back by the worker and never decides what drains. Never raises."""
    try:
        path = _pending_dir() / "worker-state.json"
        if _head_failure is None and _next_try_at is None:
            if path.exists():
                path.unlink(missing_ok=True)
                _fsync_dir(path.parent)
            return
        head = None
        if _head_failure is not None:
            head = {k: _head_failure[k] for k in ("turn", "seq", "reason", "failures")}
        state = {"backoff_secs": _backoff_secs, "next_try_at": _next_try_at, "head": head}
        tmp = path.with_suffix(".json.tmp")
        import engram_regular_io  # lazy; the strict write that never truncates through a link (#4380)
        engram_regular_io.write_regular_bytes_synced(str(tmp), json.dumps(state).encode("utf-8"))
        os.replace(str(tmp), str(path))
        _fsync_dir(path.parent)
    except Exception as e:  # noqa: BLE001 - advisory file; its failure must not touch a job
        _log(f"could not write worker-state.json: {e}")


def _reset_failure_state() -> None:
    """Forget the head failure and end any backoff (a job succeeded, or the head is gone)."""
    global _head_failure, _backoff_secs, _next_try_at
    changed = _head_failure is not None or _next_try_at is not None or _backoff_secs != WAKE_INTERVAL_SECS
    _head_failure = None
    _backoff_secs = WAKE_INTERVAL_SECS
    _next_try_at = None
    if changed:
        _write_worker_state()


def _note_head_failure(job: dict, reason: str) -> int:
    """Count one more failure of the head job and return the consecutive count. Identical means
    the same (turn, seq, first line of reason), the key _process_job logs once; a different
    reason (or job) restarts the count at 1."""
    global _head_failure
    turn, seq = job.get("turn"), job.get("seq")
    now = _now()
    hf = _head_failure
    if hf is not None and (hf["turn"], hf["seq"], hf["reason"]) == (turn, seq, reason):
        hf["failures"] += 1
        hf["last_failed_at"] = now
    else:
        _head_failure = {"turn": turn, "seq": seq, "reason": reason, "failures": 1,
                         "first_failed_at": now, "last_failed_at": now}
    _write_worker_state()
    return _head_failure["failures"]


def _enter_backoff(why: str = "the next job gave no proof that this job alone is at fault") -> None:
    """An environment fault (the discriminator found no proof the head job alone is at fault):
    set nothing aside. The first wait is the base interval; every later one doubles, up to the cap.
    Also called for a failure of the head while already backing off, whatever its reason (a reason
    change restarts the failure COUNT, never the schedule). A try that a newly enqueued job woke
    before its scheduled time keeps the schedule instead of escalating it, so checkpoints
    cannot ratchet the wait up faster than time does."""
    global _backoff_secs, _next_try_at
    now = _now()
    if _next_try_at is None:
        _backoff_secs = WAKE_INTERVAL_SECS
        due = True
    else:
        due = now >= _next_try_at
        if due:
            _backoff_secs = _next_backoff_secs(_backoff_secs)
    if due:
        _next_try_at = now + _backoff_secs
        if _head_failure is None:
            _log(f"snapshot drain held: {why}; backing off, next try in {int(_backoff_secs)}s")
        else:
            hf = _head_failure
            _log(f"snapshot commits are failing for turn={hf.get('turn')},seq={hf.get('seq')} "
                 f"({hf.get('failures')} identical failures) and {why}; "
                 f"backing off, next try in {int(_backoff_secs)}s")
    _write_worker_state()


def _attempt(job: dict, extra_lines: Optional[list] = None) -> tuple[bool, dict]:
    """Run _process_job and return (ok, what it saw). Calls it with ONE argument unless there
    are extra lines, so a replacement taking only the job still works."""
    _outcome.value = {}
    ok = _process_job(job, extra_lines=extra_lines) if extra_lines else _process_job(job)
    return ok, dict(getattr(_outcome, "value", None) or {})


def _set_aside_lines(head: dict) -> list:
    """The commit-message lines for the job that lands in place of ``head``: a ``turn N->M`` line
    when the head job's message states one (so the series engine still finds that turn label),
    and the Skips-set-aside trailer naming the hole."""
    lines: list = []
    m = re.search(r"turn (\d+)->(\d+)", head.get("message") or "")
    if m:
        lines += [f"Carries turn {m.group(1)}->{m.group(2)} from the set-aside job", ""]
    captured = head.get("captured_at") or head.get("ts")
    lines.append(f"Skips-set-aside: turn={head.get('turn')} seq={head.get('seq')} captured_at={captured}")
    return lines


def _git_head_sha() -> Optional[str]:
    """The data repository's HEAD sha, or None when there is no commit (or no answer)."""
    import engram_core  # lazy
    try:
        r = engram_core._git("rev-parse", "HEAD")
    except Exception:  # noqa: BLE001 - no git, no repository: the intent then searches the whole log
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _write_set_aside_intent(job: dict, failure: dict, probe: dict) -> None:
    """Record, durably, that the probe is about to run for ``job`` (#4960 round 2). Written BEFORE the
    probe, so there is no crash point between the probe's commit and the head's set-aside at which a
    restarted worker would commit the head's older snapshot over the probe's newer one: recovery
    (_recover_set_aside_intents) finds this entry, finds the probe's trailer in git, and sets the head
    aside first. ``base`` is the repository HEAD before the probe, so the trailer is searched for only
    in commits made since."""
    entry = {
        "type": "set_aside_intent", "turn": job.get("turn"), "seq": job.get("seq"),
        "probe": [probe.get("turn"), probe.get("seq")], "base": _git_head_sha(),
        "reason": failure["reason"], "failures": failure["failures"],
        "first_failed_at": failure["first_failed_at"], "last_failed_at": failure["last_failed_at"],
        "intent_at": _now(),
    }
    with _queue_locked():
        _append_entry(entry)


def _intent_probe_landed(intent: dict) -> bool:
    """True iff git holds the probe's commit for this intent: a commit since ``base`` whose message
    carries ``Skips-set-aside: turn=T seq=S``. Raises when git cannot answer, so the caller holds
    the head back instead of guessing."""
    import engram_core  # lazy
    if not os.path.lexists(engram_core.DATA_DIR / ".git"):
        return False  # no repository (the same condition _is_benign_no_commit reads): no probe commit exists
    marker = f"Skips-set-aside: turn={intent.get('turn')} seq={intent.get('seq')} "
    base = intent.get("base")
    err = ""
    for rng in ([f"{base}..HEAD"] if base else []) + ["HEAD"]:  # a base git no longer knows falls back to the whole log
        r = engram_core._git("log", "--fixed-strings", f"--grep={marker}", "--format=%H", rng)
        if r.returncode == 0:
            return bool(r.stdout.strip())
        err = (r.stderr or "").strip()
    # The log failed. Ask the repository whether HEAD resolves, by exit code and not by its words (they
    # are translated): `rev-parse --verify -q HEAD` exits 1 with nothing on stderr when the branch has no
    # commit yet, and 128 for a repository it cannot read. engram_core._git reports a timeout or a missing
    # binary as exit 1 WITH the error on stderr, so a clean empty stderr is part of the test (#4960 round 3).
    head = engram_core._git("rev-parse", "--verify", "-q", "HEAD")
    if head.returncode == 1 and not (head.stderr or "").strip():
        return False  # an empty repository holds no probe commit
    raise RuntimeError(f"git log could not answer for the set-aside intent: {err[:200]}")


def _recover_set_aside_intents() -> int:
    """Finish a set-aside whose probe committed but whose set_aside entry was never written (a crash,
    or a failed write, between the two): for each open intent whose probe commit is in git, set the
    head job aside, loudly, BEFORE any job is tried. An intent whose probe never committed is left
    alone (the head is retried normally). If the set_aside write fails, this raises and the drain
    holds every job back, so the older head can never commit after the probe's newer commit."""
    recovered = 0
    jobs = {(j.get("turn"), j.get("seq")): j for j in _pending_jobs()}
    for intent in _open_intents():
        head = jobs.get((intent.get("turn"), intent.get("seq")))
        if head is None or not _intent_probe_landed(intent):
            continue
        probe = intent.get("probe") or [None, None]
        _set_aside_job(head, intent, {"turn": probe[0], "seq": probe[1]}, recovered=True)
        recovered += 1
    return recovered


def _rename_set_aside_snapshot(turn, seq, old_name: str, new_name: str) -> bool:
    """Rename a set-aside job's kept snapshot (and its sidecars) from ``old_name`` to ``new_name``.
    True when nothing is left under the old name. A failure is loud (once per distinct error, see
    _logged_holds) and returns False; _finish_set_aside_renames retries it at the start of every drain."""
    pending = _pending_dir()
    old = pending / old_name
    try:
        for suffix in ("", "-wal", "-shm"):
            src = old.with_name(old.name + suffix)
            if src.exists():
                os.replace(str(src), str(pending / (new_name + suffix)))
        _fsync_dir(pending)
    except OSError as e:
        key = ("rename", turn, seq, str(e))
        if key not in _logged_holds:
            _logged_holds.add(key)
            _log(f"CRITICAL: set-aside of turn={turn},seq={seq} is recorded but its snapshot could not be "
                 f"renamed from {old_name} to {new_name}: {e}; retried on every wake (until it is renamed an "
                 f"older build would commit it)")
        return False
    for k in [k for k in _logged_holds if k[:3] == ("rename", turn, seq)]:
        _logged_holds.discard(k)
    return True


def _finish_set_aside_renames() -> int:
    """Rename, loudly, every kept snapshot whose key has an uncleared set_aside entry but still
    carries its snapshot-<turn>-<seq>.db name: a crash or an OSError between the entry's append and
    the rename leaves exactly that, and a downgraded build would commit the file (#4960 round 3).
    Run at the start of every drain, after the intent recovery (whose set-asides it also covers).
    A job line of the same key that FOLLOWS the entry owns the old name, and is left alone.
    Never raises. Returns the number renamed."""
    renamed = 0
    try:
        entries = _read_queue_lines()
        at = {id(e): i for i, e in enumerate(entries)}
        job_at: dict[tuple, int] = {}
        for i, e in enumerate(entries):
            if e.get("type") == "job":
                job_at[(e.get("turn"), e.get("seq"))] = i
        for e in _set_aside_entries(entries):
            turn, seq = e.get("turn"), e.get("seq")
            if job_at.get((turn, seq), -1) > at[id(e)]:
                continue
            job = next((x for x in reversed(entries[:at[id(e)]])
                        if x.get("type") == "job" and (x.get("turn"), x.get("seq")) == (turn, seq)), {})
            old_name = job.get("snapshot") or _snapshot_name(turn, seq)
            pending = _pending_dir()
            if not any((pending / (old_name + sfx)).exists() for sfx in ("", "-wal", "-shm")):
                continue
            new_name = e.get("snapshot") or f"set-aside-{turn}-{seq}.db"
            if _rename_set_aside_snapshot(turn, seq, old_name, new_name):
                renamed += 1
                _log(f"finished an interrupted set-aside: renamed {old_name} to {new_name} "
                     f"(turn={turn},seq={seq})")
    except Exception as ex:  # noqa: BLE001 - housekeeping; it must never stop a drain
        _log(f"could not finish set-aside renames: {ex}")
    return renamed


def _hold_drain(e: Exception) -> None:
    """The set-aside recovery could not finish (git cannot answer, or a set_aside write failed): no job
    is tried this wake. Retries follow the backoff schedule, and each distinct error is logged once, so a
    lasting fault is not a line every wake (#4960 round 3)."""
    text = f"{type(e).__name__}: {e}"
    key = ("hold", text)
    if key not in _logged_holds:
        _logged_holds.add(key)
        _log(f"CRITICAL: the snapshot drain is held, no job is tried until this clears (an older job must "
             f"never commit after a newer one): {text}")
    _enter_backoff(why="the set-aside recovery could not finish")


def _set_aside_job(job: dict, failure: dict, landed_by: dict, recovered: bool = False) -> None:
    """Set ``job`` aside: durable record first, then rename of the kept snapshot (and its
    sidecars) to set-aside-<turn>-<seq>.db so an older build, which looks for the old name,
    finds nothing and retires the job without committing it. Loud. ``recovered`` marks a set-aside
    finished after an interruption (see _recover_set_aside_intents)."""
    turn, seq = job.get("turn"), job.get("seq")
    pending = _pending_dir()
    new_name = f"set-aside-{turn}-{seq}.db"
    entry = {
        "type": "set_aside", "turn": turn, "seq": seq,
        "reason": failure["reason"], "failures": failure["failures"],
        "first_failed_at": failure["first_failed_at"], "last_failed_at": failure["last_failed_at"],
        "set_aside_at": _now(), "snapshot": new_name,
        "landed_by": [landed_by.get("turn"), landed_by.get("seq")],
    }
    if recovered:
        entry["recovered"] = True
    with _queue_locked():
        _append_entry(entry)
    _rename_set_aside_snapshot(turn, seq, job.get("snapshot", _snapshot_name(turn, seq)), new_name)
    _log(f"SET ASIDE job turn={turn},seq={seq} after {failure['failures']} identical failures "
         f"({failure['reason']}); the next job (turn={landed_by.get('turn')},seq={landed_by.get('seq')}) "
         f"committed, so this job alone is at fault. History has a gap at this checkpoint; "
         f"snapshot kept as {new_name}")


def _process_discard_requests() -> int:
    """Act on by-hand discard requests (.pending/discard-<turn>-<seq>.request), under the queue lock, and
    only here: the by-hand tool writes a request file and nothing else. A request for a job with
    an uncleared set_aside entry appends set_aside_cleared, removes the kept snapshot files and the
    request. A request for anything else is logged and removed. Returns the number discarded."""
    pending = _pending_dir()
    try:
        requests = sorted(pending.glob("discard-*.request"))
    except OSError:
        return 0
    discarded = 0
    for req in requests:
        with _queue_locked():
            m = re.fullmatch(r"discard-(\d+)-(\d+)\.request", req.name)
            known = None
            if m:
                key = (int(m.group(1)), int(m.group(2)))
                known = next((e for e in _set_aside_entries()
                              if (e.get("turn"), e.get("seq")) == key), None)
            if known is None:
                _log(f"discard request {req.name} names no set-aside job; removing the request")
            else:
                turn, seq = key
                # Files first, then the cleared entry (#4960 round 2): a crash in between leaves the
                # hole recorded, loud and still discardable (the request file is kept until the end),
                # never a kept snapshot file with no entry that names it. A missing file is a normal
                # case for an uncleared entry.
                # The OLD name goes too (#4960 round 5): with the rename not yet done the kept snapshot
                # still carries it, and once the entry is cleared nothing renames it any more; an older
                # build would read it as a pending job. Safe to remove: the key has an uncleared entry,
                # and no new job is recorded under it until it is cleared.
                base = pending / f"set-aside-{turn}-{seq}.db"
                old = pending / _snapshot_name(turn, seq)
                stuck = False
                for p in (base, base.with_name(base.name + "-wal"), base.with_name(base.name + "-shm"),
                          old, old.with_name(old.name + "-wal"), old.with_name(old.name + "-shm")):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError as e:
                        _log(f"could not unlink {p.name}: {e}; the discard request stays for the next wake")
                        stuck = True
                if stuck:
                    continue
                _append_entry({"type": "set_aside_cleared", "turn": turn, "seq": seq,
                               "action": "discard", "cleared_at": _now()})
                _log(f"DISCARDED set-aside job turn={turn},seq={seq} by request "
                     f"(reason was: {known.get('reason')}); the hole stays named by the "
                     f"Skips-set-aside trailer in git history")
                discarded += 1
            try:
                req.unlink(missing_ok=True)
            except OSError as e:
                _log(f"could not remove {req.name}: {e}")
    return discarded


def _drain_pending(stop: Optional[threading.Event] = None) -> int:
    """Process all currently-pending jobs FIFO. Returns count successfully done.
    Stops early on a job that stays pending (failure) to avoid a tight retry loop.
    ``stop`` is the calling worker's own token, checked before each job; the default
    is the current module token (#4833).

    #4960: when the HEAD job has failed ``SET_ASIDE_AFTER`` identical times in a row, the next
    pending job is tried ONCE, with extra commit-message lines naming the head job. If that job
    COMMITS (a benign no-commit is no proof), the fault is in the head job alone: it is set aside
    and the drain continues. Any other outcome (the next job fails the same way or differently,
    is a benign no-op, or there is none) is read as an environment fault: nothing is set aside
    and the worker backs off.

    Backoff is one schedule (#4960 round 2): once entered, EVERY failure of the head while it is
    still in force moves the schedule forward (a reason change restarts the failure count, never
    the schedule), so no retry of a still-failing head comes sooner than the current interval.

    No crash point lets an older job commit after a newer one (#4960 round 2): an intent naming head
    and probe is written BEFORE the probe runs, and any intent whose probe commit is in git is
    finished (the head set aside) before a single job is tried. If that cannot be done, the drain
    holds every job back (it returns without trying one), backs off on the same schedule as a failing
    head, and logs each distinct error once (#4960 round 3).

    At the start of every drain, a kept snapshot whose set_aside entry is uncleared but which still
    has its old name is renamed (see _finish_set_aside_renames)."""
    if stop is None:
        stop = _stop
    done = 0
    try:
        _recover_set_aside_intents()
    except Exception as e:  # noqa: BLE001 - git cannot answer, or a set_aside write failed: hold every job
        _hold_drain(e)
        return done
    else:
        for k in [k for k in _logged_holds if k[0] == "hold"]:
            _logged_holds.discard(k)  # cleared: a later recurrence is logged again
        if _head_failure is None:
            # A hold is the only place the schedule is set while no head failure is tracked
            # (_hold_drain); with the hold cleared that schedule belongs to nothing, so a head
            # that fails next starts on the normal wake (#4960 round 4). With a head failure
            # tracked, the schedule is the head's and stays.
            _reset_failure_state()
    finally:
        _finish_set_aside_renames()
    jobs = _pending_jobs()
    keys = {(j.get("turn"), j.get("seq")) for j in jobs}
    if _head_failure is not None and (_head_failure["turn"], _head_failure["seq"]) not in keys:
        _reset_failure_state()  # the failing head is gone (retired); its backoff goes with it
    elif not jobs and _next_try_at is not None:
        _reset_failure_state()
    idx = 0
    while idx < len(jobs):
        if stop.is_set():
            break
        job = jobs[idx]
        ok, out = _attempt(job)
        if ok:
            done += 1
            idx += 1
            _reset_failure_state()
            continue
        reason = out.get("reason")
        if out.get("retired") or reason is None:
            # retired (snapshot missing) or unexplained: leave the rest for the next wake. A retired
            # failing head is gone, so its schedule goes with it (the next job is a new head).
            if out.get("retired") and _head_failure is not None \
                    and (_head_failure["turn"], _head_failure["seq"]) == (job.get("turn"), job.get("seq")):
                _reset_failure_state()
            break
        count = _note_head_failure(job, reason)
        if count < SET_ASIDE_AFTER:
            if _next_try_at is not None:
                # still backing off: this failure (a new reason, say) moves the schedule forward
                _enter_backoff(why="the head job failed again while backing off")
            break  # leave the rest for the next wake / restart; don't hot-loop
        if idx + 1 < len(jobs) and not stop.is_set():
            probe = jobs[idx + 1]
            try:
                _write_set_aside_intent(job, dict(_head_failure), probe)
            except Exception as e:  # noqa: BLE001 - no intent, no probe: an intent is what makes the probe safe
                _log(f"CRITICAL: could not record the set-aside intent for turn={job.get('turn')},"
                     f"seq={job.get('seq')}: {e}; the probe is not run")
                _enter_backoff(why="the set-aside intent could not be recorded")
                break
            ok2, out2 = _attempt(probe, extra_lines=_set_aside_lines(job))
            if ok2 and out2.get("committed"):
                _set_aside_job(job, dict(_head_failure), probe)
                done += 1
                idx += 2
                _reset_failure_state()
                continue
            if ok2:
                done += 1  # a benign no-op retired it: processed, but no proof of anything
        _enter_backoff()
        break
    return done


def _loop_iteration(stop: threading.Event) -> None:
    """One wake of the worker: by-hand discard requests, the drain, the push a replay left, then queue hygiene."""
    global _drainer_skip_logged
    try:
        # Drain only while holding the drainer lock (#4970). A process that cannot get it leaves the
        # jobs to the holder and tries again at its next wake (the loop wakes every
        # WAKE_INTERVAL_SECS with or without a local enqueue).
        with _drainer_lock() as held:
            if not held:
                if not _drainer_skip_logged:
                    _drainer_skip_logged = True
                    _log("another process holds the snapshot drainer lock; leaving the queue to it")
                return
            _drainer_skip_logged = False
            _process_discard_requests()
            _drain_pending(stop)
            if _push_owed and not stop.is_set():
                import engram_core  # lazy
                # HEAD, not the replay's last commit: another process may have committed since
                head = engram_core._git("rev-parse", "HEAD")
                _push_commit(engram_core, head.stdout.strip() if head.returncode == 0 else "unknown")
            with _queue_locked():
                if len(_read_queue_lines()) > _QUEUE_COMPACT_THRESHOLD:
                    _compact_queue_locked()
    except Exception as e:  # a loop that dies silently is the failure we guard against
        _log(f"worker loop iteration error: {e}")


def _worker_loop(stop: threading.Event) -> None:
    """One worker thread's loop. ``stop`` is THIS worker's own token (#4833): only this
    token is checked, and nobody ever clears it, so the thread exits after at most the
    job it is in once the token is set."""
    while not stop.is_set():
        _work_event.wait(timeout=_wait_timeout())
        _work_event.clear()
        if stop.is_set():
            break
        _loop_iteration(stop)


def start_worker() -> None:
    """Idempotent: seed seq, clear a stale index-lock, compact + replay pending
    jobs, then start the singleton worker thread with a fresh stop token of its own.
    Call once at server startup."""
    global _worker_thread, _started, _stop
    with _lock:
        if _started and _worker_thread and _worker_thread.is_alive():
            return
        _started = True
    # A fresh token per worker (#4833); an earlier worker's token is never touched.
    token = threading.Event()
    _stop = token
    _clear_stale_index_lock()
    _seed_seq_counter()
    replayed = 0
    # Reclaim, the worker-state rewrite and the replay are the drainer's work (#4970): they run only
    # while holding the drainer lock. Without it another process is draining; compaction is safe
    # either way (queue lock), and this process's loop tries again at every wake.
    with _drainer_lock() as held:
        if held:
            # drop snapshots from a crash between capture and enqueue, but not a young one another
            # process may be about to enqueue
            _reclaim_orphan_snapshots(grace_secs=_ORPHAN_GRACE_SECS)
            # A previous process's worker-state.json describes a backoff that no longer exists (#4960
            # round 2): rewrite it from this process's state, which removes it when there is nothing
            # to report.
            _write_worker_state()
        else:
            _log("another process holds the snapshot drainer lock; startup reclaim and replay are left to it")
        with _queue_locked():
            _compact_queue_locked()
        if held:
            try:
                _replay.active = True  # the caller waits: see _push_commit
                replayed = _drain_pending(token)
            except Exception as e:  # noqa: BLE001 - a recovery that cannot finish holds the jobs; it must not stop the worker starting
                replayed = 0
                _log(f"CRITICAL: startup replay stopped: {e}; the worker retries on every wake")
            finally:
                _replay.active = False
    if replayed:
        _log(f"replayed {replayed} pending snapshot job(s) on startup")
    _worker_thread = threading.Thread(
        target=_worker_loop, args=(token,), name="engram-snapshot-worker", daemon=True
    )
    if _push_owed:
        _work_event.set()  # the thread makes that push at once, not at its first timed wake
    _worker_thread.start()


def stop_worker(timeout: float = 5.0) -> None:
    """Signal the worker to stop and join (used by tests / clean shutdown). Sets the
    current worker's token and never clears any token (#4833). A thread still alive
    after the join (a job past the bound) is logged loudly."""
    _stop.set()
    _work_event.set()
    t = _worker_thread
    if t and t.is_alive():
        t.join(timeout=timeout)
        if t.is_alive():
            _log(f"stop_worker: worker thread still alive after {timeout}s join "
                 f"(a job past the bound); it will exit after its current job")
