"""engram_lifecycle — lifecycle/checkpoint (family D) impls for the ENGRAM MCP server.

Extracted from server.py in #872 wave 3.

HOUSE RULES (mirror engram_core.py § HOUSE RULES):
- Access shared state ONLY via ``import engram_core as core; core.NAME`` — never
  via ``from engram_core import NAME``.
- This module must not import server.py (acyclic: server → family → core).
- No module-level mutable assignments — all state lives in engram_core.

Wave-3 structural note — diagnostic snapshot and calibration snapshot:
  ``_checkpoint_internal`` previously called ``engram_diagnose()`` (a server.py
  @mcp.tool) to store a diagnostic snapshot inside diagnostic_history.  Because
  family modules may not import server.py, that call has been lifted into the
  server.py wrappers (``engram_checkpoint`` -- formerly ``engram_nap`` --
  and ``engram_advance_turn``), which add the ``diagnostic_snapshot`` key to
  the result after calling the lifecycle impl.
  Behaviour is preserved end-to-end; only the call site moves.

  Similarly, ``_reflect_impl`` previously called ``engram_stats()`` to append a
  ``calibration_snapshot``.  That call is now in the ``engram_reflect`` wrapper
  in server.py.  The impl returns the full report without calibration_snapshot;
  the wrapper appends it.
"""

import datetime
import json
import os
import sys
import threading
import time
import zoneinfo
from pathlib import Path

import engram_config_io
import engram_core as core


# #2252 Stage 1.0b: citation-coverage relation set (NOT cascade — see
# engram_core.CITATION_SUPPORT_RELATIONS's own comment for why this is
# deliberately its own enumerated constant rather than derived from
# `cascade`). Stable sorted() order for the SQL IN-clause placeholders below.
_CITATION_SUPPORT_RELATIONS_SORTED = sorted(core.CITATION_SUPPORT_RELATIONS)
_CITATION_SUPPORT_PLACEHOLDERS = ",".join("?" * len(_CITATION_SUPPORT_RELATIONS_SORTED))


# ---------------------------------------------------------------------------
# Reflect-output shaping constants (family-local — single consumer: _reflect_impl
# / _slim_reflect_briefing)
# ---------------------------------------------------------------------------

_REFLECT_TOP_N = {
    "active_goals": 10,
    "active_tasks": 10,
    "active_lessons": 10,
    "unresolved_goal_tensions": 5,
    "unresolved_contradictions": 5,
    "tainted_nodes": 5,
    "stale_nodes": 5,
    "support_lost_nodes": 5,
    "support_lost_cleared": 5,
    "support_lost_marked": 5,
    "overdue_predictions": 5,
    "open_conjectures": 5,
    "recent_feeling_reports": 5,
    "weakly_grounded": 3,
    "thin_support_derivations": 3,
    "open_questions": 3,
    "uncited_observations": 3,
    "same_source_review": 3,
    "retracted_nodes": 3,
    "open_predictions": 3,
}
# `summary` key -> the report list it counts. Every one of these lists can be cut
# in the reply (by _REFLECT_TOP_N; some by a query LIMIT first), so the summary
# holds the true total and `summary.listed` the number of entries shown.
_REFLECT_SUMMARY_LISTS = {
    "contradictions": "unresolved_contradictions",
    "open_questions": "open_questions",
    "active_goals": "active_goals",
    "goal_tensions": "unresolved_goal_tensions",
    "open_conjectures": "open_conjectures",
    "overdue_predictions": "overdue_predictions",
    "weakly_grounded": "weakly_grounded",
    "thin_support": "thin_support_derivations",
    "sources_to_review": "same_source_review",
    "uncited_observations": "uncited_observations",
    "tainted_nodes": "tainted_nodes",
    "stale_nodes": "stale_nodes",
    "retracted_nodes": "retracted_nodes",
    "support_lost_nodes": "support_lost_nodes",
    "support_lost_cleared": "support_lost_cleared",
    "support_lost_marked": "support_lost_marked",
    "recent_feeling_reports": "recent_feeling_reports",
}
_UNCITED_MEANING = (
    "observations no derivation has used as a premise yet; this is normal, "
    "and says nothing about their evidence"
)
_REFLECT_FIELD_MAX = 200
_REFLECT_ACTIONS_MAX = 5
_REFLECT_TRUNC_FIELDS = {
    "claim", "question", "description", "goal", "task", "reason", "interpretation",
    "predicted_event", "event", "reported_state", "trigger",
}
_REFLECT_LIST_ORDER = [
    "active_goals", "active_tasks", "active_lessons",
    "unresolved_goal_tensions", "unresolved_contradictions",
    "tainted_nodes", "stale_nodes", "support_lost_nodes", "support_lost_cleared",
    "support_lost_marked", "overdue_predictions", "open_conjectures",
    "recent_feeling_reports",
    "weakly_grounded", "thin_support_derivations", "open_questions",
    "uncited_observations", "same_source_review", "retracted_nodes",
    "open_predictions",
]


# ---------------------------------------------------------------------------
# Checkpoint logic (shared by nap + advance_turn)
# ---------------------------------------------------------------------------

def _append_nap_to_history(message: str) -> dict:
    """Append a nap-cycle milestone line to today's history file (#2026 WS3).

    Returns {"written": bool, "reason": str | None} -- never raises (see
    clause (b) below for why this is a dict, not None).

    (a) Additive-only, and orthogonal to hand-editing. This does NOT replace
    the existing hand-written discipline for `core.DATA_DIR/history/YYYY-MM-DD.md`
    (per each agent's own CLAUDE.md) — an agent can still hand-edit the file
    for touch-ups, corrections, or richer entries either before or after this
    call runs. This function only guarantees that *something* concise lands
    for every nap, even if the agent forgets to hand-edit; it never reads,
    parses, or reconciles against hand-written content, so there is no
    interaction to get wrong.

    Every auto-appended line is tagged `[auto-nap]` (Borges's amendment,
    2026-08-15, empirically grounded — a day-long hand-writing trial showed
    hand-written entries carry reasoning/corrections a nap `message` never
    does, since `message` is composed at burst-end for a different purpose:
    labelling a checkpoint, not narrating a day). Without the tag, a file
    mixing hand-written and mechanical lines reads as uniformly "the day
    was written down" when it may not have been — the exact class of
    silently-reassuring surface this epic exists to eliminate, not
    reintroduce. The tag makes the mechanical floor visually distinct from
    the authored record at a glance, cheap now and unrecoverable once a
    month of unmarked mixed entries exists.

    (b) Fail-soft, but NOT silent (Ariadne's colleague-pass suggestion,
    2026-08-15). A history-write failure (missing dir, unwritable disk,
    lock failure, anything) must never fail the engram_checkpoint (formerly
    engram_nap) call it's attached to — nap's job is the checkpoint (session
    log, stats, snapshot commit); this is a best-effort side effect layered
    on top. But
    "guarantees that something concise lands for every nap" (clause (a))
    is not actually true if a failed attempt is indistinguishable from a
    successful one to the caller — a guaranteed side effect that can
    silently not happen is worse than an unguaranteed one, because callers
    stop checking. So this function returns `{"written": bool, "reason":
    str | None}` rather than `None`; the caller (`_checkpoint_internal`)
    attaches it to the checkpoint result as `result["history_write"]`,
    mirroring how `_commit_snapshot`'s best-effort outcome is already
    surfaced as `result["version_control"]`. The nap CONTRACT doesn't
    change (never raises, never blocks the checkpoint) — only observability
    does.

    (c) Atomic write + flock. Reuses `core._with_state_lock` (see that
    function's docstring) rather than reinventing a lock — this mirrors
    `_reset_principle_enactments`'s exact pattern in engram_core.py: a
    blocking flock around a read-modify-write closure, with a temp-file +
    os.replace() swap so a concurrent hook-subprocess read of the history
    file never observes a partial write, and a process-level lock so two
    concurrent nap calls don't silently drop one side's line (lost-update).
    This does NOT protect against a nap racing an agent's own hand-edit —
    a hand-edit via a normal file-write tool never touches `lock_path` or
    goes through this function, so flock provides no coverage for that
    case (caught in reviewer-fairy round; an earlier draft of this
    docstring overclaimed it did). `_with_state_lock` degrades to running
    unlocked (never crashes, never skips the write) on a locking failure,
    with a stderr tell. One deliberate hardening over the precedent: a
    failure between the tmp write and os.replace() also removes the
    now-orphaned .tmp file before re-raising (the precedent leaves it
    behind on OSError), so a mid-write failure never leaves stray
    .tmp litter in the history directory.

    (d) Nap-only, deliberately. This is called only from the mode == "nap"
    branch of `_checkpoint_internal`, never from the advance_turn/sleep path.
    Sleep has its own separate end-of-day history rollup (hand-driven, per
    `engram-sleep` Phase A Step 4) — that rollup is a full day-arc
    reconciliation pass, not a mechanical per-call append, and is out of
    scope for this change.

    (e) Day boundary is America/New_York, not UTC (Ariadne's colleague-pass
    blocker on this PR, 2026-08-15). UTC stamping composed with WS2's
    filename-sort resolution (`max(candidates)`, deliberately not mtime-
    based -- see that function's own docstring) to silently pick the wrong
    day's file: measured on a real graph, 58/76 history files (76%) were
    last written at or after 20:00 local, which for a UTC-4 seat is already
    "tomorrow" in UTC -- an evening nap would write into a fresh
    almost-empty file that then wins the filename sort over the file
    holding the actual day. This mirrors the ALREADY-established convention
    in `engram-sleep`'s dream-report naming ("today's NYC-local date",
    SKILL.md), not a new one -- kept consistent with that sibling file's
    day-boundary rather than inventing a second, different definition of
    "today" for the ENGRAM home (`core.DATA_DIR`: `$ENGRAM_HOME`, default `~/.engram`). Naive host-OS local time was rejected
    deliberately: a server host's OS timezone is not guaranteed to match
    any particular agent's operational rhythm (frequently UTC by default),
    so `datetime.now()` without an explicit zone would silently reproduce
    this exact bug under a different name. `zoneinfo.ZoneInfo` (stdlib,
    Python 3.9+) is used rather than a third-party dependency.
    """
    try:
        history_dir = core.DATA_DIR / "history"
        history_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.datetime.now(
            zoneinfo.ZoneInfo("America/New_York")
        ).strftime("%Y-%m-%d")
        path = history_dir / f"{today}.md"
        lock_path = str(path) + ".lock"

        # Collapse ALL whitespace, including embedded newlines -- .strip()
        # alone only trims the ends, so a multi-line message would break
        # the one-bullet-per-nap invariant the [auto-nap] tag and this
        # PR's own tests are built to guarantee (reviewer-fairy round).
        clean_message = " ".join(message.split())

        def _do_append():
            try:
                existing = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                existing = f"# {today}\n\n"
            line = f"- [auto-nap] {clean_message}\n"
            new_content = existing.rstrip("\n") + "\n" + line
            tmp = str(path) + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(new_content)
                os.replace(tmp, str(path))
            except Exception:
                # Don't leave a stray .tmp behind on a mid-write failure
                # (e.g. os.replace itself raising) -- the original file (if
                # any) is untouched either way since os.replace is the only
                # step that mutates it. Re-raise so the outer fail-soft
                # try/except in _append_nap_to_history still swallows this.
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise

        core._with_state_lock(lock_path, _do_append)
        return {"written": True, "reason": None}
    except Exception as exc:
        return {"written": False, "reason": f"{type(exc).__name__}: {exc}"}


# #2732 (G): the ONE mask every `PRAGMA optimize` ENGRAM issues uses. 0xffee is SQLite's
# default 0xfffe minus bit 0x00010. From https://www.sqlite.org/pragma.html#pragma_optimize,
# bit 0x00010: "When running ANALYZE, set a temporary PRAGMA analysis_limit to prevent excess
# run-time. On by default." That bit makes the ANALYZE that optimize triggers write SAMPLED
# statistics. Measured 2026-10-21 (60k rows, index on a 2-value column, true 30000 rows/key):
# SQLite 3.53.0, new index: default optimize -> idx_cur '60000 2001', 0xffee -> stays
# '60000 30000'; after 10x growth with stats present: default '66000 2001', 0xffee
# '66000 33000'. No-op on SQLite < 3.46.0 (measured 3.45.1: no sampling either way, and
# 10x growth is not refreshed by optimize at all -- step C is the only fix there).
# PRECONDITION of the 10-fold trigger (https://www.sqlite.org/pragma.html#pragma_optimize,
# "Determination Of When To Run Analyze"): optimize re-analyzes a table only if (i) mask bit
# 0x02 is set, (ii) it is an ordinary table, (iii) at least one of: bit 0x10000 is set, an
# index of the table has no sqlite_stat1 row, or the query planner used sqlite_stat1 for one
# of its indexes during the current connection, and (iv) at least one of: an index has no
# stat1 row, or the row count changed 10-fold since the last ANALYZE. So optimize never acts
# on a connection that has not first planned a query over the table. The nap checkpoint's
# connection does so before its optimize: many statements on it plan a nodes query through an
# index, which makes the planner use that index's stat1 row (traced 2026-10-21 on SQLite
# 3.53.0: the stats block's two `WHERE is_current = 1` counts at the top of _checkpoint_internal
# are the first of about 27 such statements, each of which arms it alone; full-scan statements
# like `COUNT(*) FROM nodes` and `WHERE recall_turn = ?` do NOT). tests/test_planner_stats_2732.py
# S9 fails loudly only if NONE of them does any longer (it asserts the stat row count equals the
# grown total); it does not pin any one statement. Measured only on 4k-to-40k-row tables; a nap that crosses 10x growth on a much larger table
# now pays a full ANALYZE (G removes sampling from the trigger, it does not remove the trigger).
_OPTIMIZE_MASK = 0xFFEE


def _index_lacks_stats_on_nonempty_table(conn) -> bool:
    """#2732 gate B: does any explicit index of a NON-EMPTY table have no sqlite_stat1 row?

    Requires sqlite_stat1 to exist (the caller checks that first; the seed gate
    covers its absence). Indexes are read from sqlite_master, never listed by
    hand. ``sql IS NOT NULL`` keeps explicit indexes only: sqlite_autoindex_*
    (PK/UNIQUE autoindexes, and the fts5/vec0 shadow tables' own) have
    ``sql IS NULL`` and never change after table creation. ANALYZE writes no
    row for an EMPTY table's indexes at all, so a gate over every index would
    fire on every nap forever (measured on a real-shaped store: 17 explicit
    indexes of empty tables lack a row after a full ANALYZE) -- hence the
    per-table non-empty probe.
    """
    for tbl, _name in conn.execute(
        "SELECT m.tbl_name, m.name FROM sqlite_master m "
        "WHERE m.type='index' AND m.sql IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM sqlite_stat1 s "
        "WHERE s.tbl = m.tbl_name AND s.idx = m.name)"
    ).fetchall():
        quoted = '"' + str(tbl).replace('"', '""') + '"'
        if conn.execute(f"SELECT 1 FROM {quoted} LIMIT 1").fetchone():
            return True
    return False


#: The longest a checkpoint waits for the snapshot step (seconds). The design asks for ten times the slowest
#: step measured on a real-size store, with a floor of 60. The slowest capture measured on a full-size copy of
#: a store was 1.8 s, so the floor holds.
SNAPSHOT_STEP_TIMEOUT_S = 60


def _failed_step(reason: str) -> dict:
    """The reply of a step with no result to report: nothing in it counts as a backup."""
    return {"git_committed": False, "reason": reason}


class _SnapshotStep:
    """One snapshot: the capture on its own thread and DB connection, then the commit phase.

    The commit phase runs exactly once, after the turn counter and the session-log line: the checkpoint
    calls ``commit_if_captured`` there. If the capture has not finished by then, this thread runs the
    commit phase itself when it ends. The thread cannot be killed; ``finished`` stays False until the
    commit phase has ended (``done`` is set there), and no second snapshot starts before that."""

    def __init__(self, message: str, mode: str, turn: int) -> None:
        self.turn = turn
        self.started = time.monotonic()
        self.finished = False
        self.done = threading.Event()  # set where ``finished`` becomes True
        self.result: dict = {}
        self._lock = threading.Lock()
        self._captured = False
        self._commit_wanted = False
        self._commit_phases: list = []
        self.thread = threading.Thread(
            target=self._capture, args=(message, mode), name="engram-snapshot-step", daemon=True)
        self.thread.start()

    def _capture(self, message: str, mode: str) -> None:
        try:
            conn = core._get_db()
            try:
                self.result = core._commit_snapshot(
                    conn, message, mode, turn=self.turn, commit_later=self._commit_phases)
            finally:
                conn.close()
        except BaseException as exc:  # whatever happens, the hand-over below must run
            self.result = _failed_step(f"snapshot failed: {type(exc).__name__}: {exc}")
        with self._lock:
            self._captured = True
            commit_here = self._commit_wanted
        if commit_here:
            self._commit()

    def _commit(self) -> None:
        try:
            for phase in self._commit_phases:
                self.result = phase()
        except Exception as exc:  # noqa: BLE001 - reported, never stops the checkpoint
            print(f"engram checkpoint: snapshot commit phase failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            self.result = {**self.result, "git_committed": False,
                           "commit_error": f"{type(exc).__name__}: {exc}"}
        finally:
            self.finished = True
            self.done.set()

    def commit_if_captured(self) -> bool:
        """Run the commit phase now and return True, or leave it to the capture thread and return False."""
        with self._lock:
            if not self._captured:
                self._commit_wanted = True
                return False
        self._commit()
        return True


def _start_snapshot_step(message: str, mode: str, turn: int) -> "tuple[_SnapshotStep, bool]":
    """Start a step and wait for it. Returns ``(step, True)``, or ``(earlier step, False)`` when nothing was
    started.

    An earlier step that is not finished and younger than the bound is waited for, until it reaches that age;
    an older one is stuck and is not waited for. The wait and the new step share one deadline, the bound
    counted from here. The wait is on ``done``, not on the thread: the commit phase can run on the other
    caller's thread after the capture thread has ended. No lock is held while waiting, so look again after it."""
    deadline = time.monotonic() + SNAPSHOT_STEP_TIMEOUT_S
    while True:
        with core._snapshot_step_lock:
            step = core._snapshot_step
            if step is None or step.finished:
                step = core._snapshot_step = _SnapshotStep(message, mode, turn)
                break
            wait = min(step.started + SNAPSHOT_STEP_TIMEOUT_S, deadline) - time.monotonic()
        if wait <= 0:
            return step, False
        step.done.wait(wait)
    step.thread.join(max(0.0, deadline - time.monotonic()))
    return step, True


class _AdvanceHold:
    """One advance call's claim on the turn (#2652): two calls that overlap give one advance.

    Built before the call reads the turn; ``lock`` then waits for any advance in progress and says whether
    this call may still advance. It may not when another one moved the counter meanwhile: the count of
    completed holds covers a call that read the turn after the counter was written but before the other call
    was done. An advance that failed counts for nothing."""

    def __init__(self) -> None:
        self.advanced = False
        self._held = False
        self._seen = core._advances_completed

    def lock(self, turn_read: int) -> bool:
        core._advance_lock.acquire()
        self._held = True
        return core._advances_completed == self._seen and core._get_current_turn() == turn_read

    def release(self) -> None:
        if self._held:
            if self.advanced:
                core._advances_completed += 1
            self._held = False
            core._advance_lock.release()


def _already_advanced_reply(turn: "int | None" = None, reason: "str | None" = None) -> dict:
    """What an advance call answers when another advance moved the turn. Not an error: the turn is where it
    asked. With no arguments: the second of two overlapping calls in this process, which did no work."""
    if turn is None:
        turn = core._get_current_turn()
    return {
        "turn_advanced": False,
        "status": "already_at_target",
        "current_turn": turn,
        "reason": reason or f"another advance, made while this call was waiting, already moved the turn to "
                            f"{turn}. This call advanced nothing, wrote nothing and took no snapshot.",
    }


def _moved_during_snapshot_reply(turn: int, version_control: dict) -> dict:
    """The answer when another PROCESS moved the turn while this call was taking its snapshot (#2652). It
    claims a snapshot only when the capture is complete on disk."""
    reason = (f"another advance moved the turn to {turn} during this call's snapshot step. "
              "This call advanced nothing and wrote no turn counter and no session-log line. ")
    if _capture_ok(version_control):
        reason += "A snapshot was taken."
        if version_control.get("commit_error"):
            reason += f" Its commit phase failed: {version_control['commit_error']}."
    else:
        detail = (version_control.get("reason") or version_control.get("sql_dump_error")
                  or (version_control.get("binary_backup") or {}).get("error") or "the capture failed")
        reason += f"It has no finished snapshot to show: {detail}."
    return _already_advanced_reply(turn, reason)


def _capture_ok(version_control: dict) -> bool:
    """A complete capture of the database: the per-turn snapshot (``binary_backup``, async path) or the full
    SQL dump (``sql_dump`` without ``sql_dump_error``, sync path)."""
    snapshot = version_control.get("binary_backup")
    if snapshot is not None:
        return "error" not in snapshot
    return "sql_dump" in version_control and "sql_dump_error" not in version_control


def _run_git_gc(result_dict: dict) -> None:
    """The daily ``git gc``, once per checkpoint and after everything else, so it delays nothing (#2652)."""
    version_control = result_dict.get("version_control")
    if version_control is not None and core._git_available:
        version_control["git_gc"] = core._maybe_run_daily_git_gc(core.DATA_DIR)


def _backup_ok(version_control: dict | None) -> bool:
    """The backup verdict, defined once: True only when THIS checkpoint left a complete capture of the
    database on disk AND the daily copy did not fail.

    The capture is what ``_capture_ok`` accepts. The daily copy (``db_backup``) is healthy when
    written or skipped because today's file exists. It needs positive evidence: a missing key is never
    success, whatever caused it (git unavailable, a failed, timed-out or still-running step). The
    engram-nap skill's Step 3 and ``compact-request.py`` read this verdict from
    ``compact/last-checkpoint.json`` instead of restating the rule."""
    vc = version_control or {}
    daily = vc.get("db_backup")
    if not isinstance(daily, dict) or "error" in daily:
        return False
    return _capture_ok(vc)


def _write_last_checkpoint_record(checkpoint_at: str, session_id, version_control) -> None:
    """Persist the nap's verdict at ``$ENGRAM_HOME/compact/last-checkpoint.json`` (#4012).

    ``checkpoint_at`` is the same string as the session_log.md nap header's timestamp, so the
    reader can match the record to that header. Written through ``engram_config_io.write_config_json``
    (a new file gets the umask/default-ACL mode; an existing one keeps its mode and group), so the
    record never revokes an ACL'd account's access. Never raises: a failed write leaves the
    checkpoint's result untouched and costs one stderr line (the reader then finds no record and refuses).
    """
    try:
        # #4843: the backlog verdict rides beside backup_ok, never inside it.
        try:
            import engram_snapshot_backlog
            _bl = engram_snapshot_backlog.read_backlog(core.DATA_DIR)
            # #4960: ``lines`` is everything to print (a backlog line, a set-aside line, or both);
            # ``line`` stays its first entry; ``set_aside`` lists the jobs set aside.
            snapshot_backlog = {"status": _bl["status"], "line": _bl["line"],
                                "lines": _bl.get("lines", []), "set_aside": _bl.get("set_aside", [])}
        except Exception as bl_exc:  # noqa: BLE001
            _bl_line = f"Snapshot commits: queue could not be read ({type(bl_exc).__name__}: {bl_exc})"[:300]
            snapshot_backlog = {"status": "unreadable", "line": _bl_line, "lines": [_bl_line], "set_aside": []}
        directory = core.DATA_DIR / "compact"
        directory.mkdir(parents=True, exist_ok=True)
        # A commit phase that raised: the verdict stays (the capture is on disk), and the skill prints this.
        commit_error = (version_control or {}).get("commit_error")
        engram_config_io.write_config_json(
            directory / "last-checkpoint.json",
            {
                "checkpoint_at": checkpoint_at,
                "session_id": session_id if isinstance(session_id, str) else None,
                "backup_ok": _backup_ok(version_control),
                "snapshot_backlog": snapshot_backlog,
                **({"commit_error": commit_error} if commit_error else {}),
            },
        )
    except Exception as exc:  # noqa: BLE001 - never fails the checkpoint
        print(f"engram checkpoint: could not write compact/last-checkpoint.json: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def _checkpoint_internal(message: str, advance_turn: bool, session_id=None,
                         advance: "_AdvanceHold | None" = None) -> str:
    """Internal checkpoint logic shared by engram_checkpoint (formerly
    engram_nap) and engram_advance_turn.

    ``advance`` (from ``_advance_turn_impl``) makes overlapping advance calls give one advance: the second
    waits, then returns ``turn_advanced: false`` having written nothing. That covers one process. Another
    process is caught by reading the turn again just before the counter is written: if it moved, this call
    writes no counter and no log line, commits what it captured, and returns ``turn_advanced: false``. A
    window of a few lines between that read and the write stays open.

    Order (#2652): graph stats; snapshot capture (bounded, own thread; first a wait for an earlier step that is
    younger than the bound); turn counter; session-log line;
    the snapshot's commit phase; health snapshot; planner statistics. The server.py wrappers then add the
    diagnosis and its row, and run ``git gc`` last. A process that dies in the capture leaves the counter
    where it was, so calling again is safe. A failed or timed-out capture never stops the advance.

    If advance_turn is True, increments the global turn counter (subsequent
    writes/recalls are then stamped at a correspondingly higher
    importance_score). If False, leaves the turn counter alone (nap mode) and
    arms a nap_checkpoint feeling nudge.

    The two public tools (engram_checkpoint, formerly engram_nap, and
    engram_advance_turn) exist as distinct MCP entry points so a missed kwarg
    cannot accidentally promote a nap into a turn-advancing checkpoint — the
    prior single-tool design was bug-prone under context pressure (brief
    automated sessions especially).

    Note: the ``diagnostic_snapshot`` key is NOT in this function's return
    value. The server.py wrappers (engram_checkpoint / engram_advance_turn)
    append it after calling this impl, using engram_diagnose() which lives in
    server.py. See module docstring for the wave-3 structural note.
    """
    mode = "session" if advance_turn else "nap"
    mem = core._get_memory_config()
    old_turn = mem.get("current_turn", 0)

    new_turn = old_turn + 1 if advance_turn else old_turn
    # Held until the counter and the log line are written; _advance_turn_impl releases it on any other exit.
    may_advance = advance is None or advance.lock(old_turn)
    if advance_turn and not core.CONFIG_PATH.exists():
        # #1989: loud, named, process alive; refused before the snapshot, so nothing is captured.
        return json.dumps({"error": str(engram_config_io.ConfigMissingError(core.CONFIG_PATH))})
    if not may_advance:
        return json.dumps(_already_advanced_reply())

    conn = core._get_db()
    try:
        # Collect overall stats
        node_count = conn.execute("SELECT COUNT(*) as c FROM nodes").fetchone()["c"]
        edge_count = conn.execute("SELECT COUNT(*) as c FROM edges").fetchone()["c"]
        current_count = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE is_current = 1"
        ).fetchone()["c"]

        type_counts = {}
        for row in conn.execute(
            "SELECT type, COUNT(*) as c FROM nodes WHERE is_current = 1 GROUP BY type"
        ).fetchall():
            type_counts[row["type"]] = row["c"]

        # What was added this turn (nodes created at the current turn)
        new_nodes = conn.execute(
            "SELECT id, type, claim FROM nodes WHERE recall_turn = ? ORDER BY id",
            (old_turn,),
        ).fetchall()
        new_node_summary = [
            {"id": r["id"], "type": r["type"], "claim": (r["claim"] or "")[:80]}
            for r in new_nodes
        ]

        # "total" in the log line counts every current node; "searchable" leaves
        # out the types search never reaches (evidence).
        searchable_count = core._count_searchable(conn)

        # Append to session log
        now = core._now()
        new_nodes_text = "\n".join(
            f"  - {n['id']} ({n['type']}): {n['claim']}" for n in new_node_summary
        ) if new_node_summary else "  (no new nodes)"

        mode_label = f"Turn {new_turn}" if mode != "nap" else f"Nap (turn {old_turn})"
        log_entry = (
            f"\n## {mode_label} — {now[:19]}\n\n"
            f"{message}\n\n"
            f"**New nodes ({len(new_node_summary)}):**\n{new_nodes_text}\n\n"
            f"**Graph totals:** {current_count} current nodes ({node_count} total), {edge_count} edges\n"
            f"**By type:** {', '.join(f'{t}: {c}' for t, c in sorted(type_counts.items()))}\n"
            f"**Memory:** searchable={searchable_count}, total={current_count}\n"
            f"\n---\n"
        )

        # Snapshot first (#2652): capture only, bounded. The turn is passed in, because the counter still
        # holds the old one here.
        step, started = _start_snapshot_step(message, mode, new_turn)
        captured = False
        moved_to = None  # the turn another process left, when it advanced during the snapshot
        try:
            if advance_turn:
                # Read again: the snapshot took time, and another process may have advanced. A read that
                # fails raises here, so nothing stale is written. An absent config is left to the writer,
                # which refuses it.
                if core.CONFIG_PATH.exists():
                    turn_now = core._get_current_turn()
                    if turn_now != old_turn:
                        moved_to = turn_now
                if moved_to is None:
                    try:
                        core._set_current_turn(new_turn)
                        if advance is not None:
                            advance.advanced = True
                    except engram_config_io.ConfigMissingError as exc:
                        return json.dumps({"error": str(exc)})

            # Create or append to log file. After the counter, so a header never names a turn that
            # did not happen.
            if moved_to is None:
                if not core.LOG_PATH.exists():
                    core.LOG_PATH.write_text("# KG Memory Session Log\n\n---\n", encoding="utf-8")
                with open(core.LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(log_entry)
        finally:
            if advance is not None:
                advance.release()  # before the commit phase
            # The commit phase: git records the new counter and the log line. It also runs when the
            # counter or the log could not be written: what was captured is committed.
            if started:
                captured = step.commit_if_captured()

        # Best-effort, never raises: the reply's version_control says what happened.
        if not started:
            age = time.monotonic() - step.started
            # A restart is advised only for a stuck step, one that has passed the bound.
            advice = ("a restart of the server clears it" if age >= SNAPSHOT_STEP_TIMEOUT_S
                      else f"this call's {SNAPSHOT_STEP_TIMEOUT_S} s ran out waiting for snapshots")
            version_control = _failed_step(
                f"previous snapshot still running: it belongs to turn {step.turn}, running for "
                f"{age:.0f} s; {advice}")
        elif captured:
            version_control = step.result
        else:
            version_control = _failed_step(f"snapshot: timed out after {SNAPSHOT_STEP_TIMEOUT_S} s")

        if moved_to is not None:  # no health snapshot; the wrapper adds no row and runs no gc
            return json.dumps(_moved_during_snapshot_reply(moved_to, version_control))

        # Health-score engine snapshot (engram-alpha#1991 PR2) — piggybacked
        # on this exact call site because this is "where the graph is
        # already checkpointed" (design doc §4.4). It reads the turn from
        # the config, so it must stay after the counter. After a snapshot
        # that timed out, this state is not yet backed up.
        #
        # checkpoint_mode mapping: this function's own two modes are "nap"
        # (advance_turn=False) and "session" (advance_turn=True). "nap" maps
        # directly. "session" maps to "post_dream" because engram_advance_turn
        # is documented [Sleep/first-session only] and the codebase states
        # outright that "turn advance is reserved for post-dream session
        # checkpoints" (engram-nap/SKILL.md) — the dream master's own Step 8
        # calls engram_advance_turn as its LAST action, after all consolidation
        # writes. The one other legitimate caller (first-session bootstrap) is
        # a once-ever edge case that would also get labelled "post_dream" here;
        # flagged in the PR2 report rather than special-cased silently.
        #
        # The THIRD checkpoint ("pre_sleep") is deliberately NOT wired — the
        # PR2 investigation found no concrete hook point for it (see PR2
        # report); guessing one would risk a wiring point that silently never
        # fires, which the design doc explicitly calls worse than leaving it
        # unwired and reporting the gap.
        #
        # Best-effort, mirrors the snapshot step's own posture above:
        # a health-snapshot failure must never break the underlying nap/
        # advance_turn checkpoint tool it's piggybacked onto.
        _health_checkpoint_mode = "nap" if mode == "nap" else "post_dream"
        try:
            from health import engine as health_engine
            _health_snapshot = health_engine.write_snapshot(conn, _health_checkpoint_mode)
            health_snapshot_summary = {
                "checkpoint_mode": _health_checkpoint_mode,
                "composed_score": _health_snapshot["scores"]["composed"],
                "aspect_scores": _health_snapshot["scores"]["aspects"],
                "path": _health_snapshot.get("_snapshot_path"),
            }
        except Exception as e:
            health_snapshot_summary = {
                "checkpoint_mode": _health_checkpoint_mode,
                "error": str(e),
            }

        # #2559: seed + PRAGMA optimize, after the health snapshot, on EVERY
        # checkpoint (both nap and advance_turn -- unlike the post_dream-only
        # health series store below). No shipped code path ever ran ANALYZE
        # before this, so sqlite_stat1 never existed and the query planner
        # ran every multi-index query (not just the dangling-evidence one
        # this issue was filed about) without cardinality statistics.
        #
        # #2685 review finding (Ariadne, SQLite 3.45.1), CORRECTED 2026-09-11
        # on a ~5,750-node live graph -- the earlier wording of this comment
        # overstated the measurement it rested on, so read the bound with the
        # claim: PRAGMA optimize alone seeds nothing ON A CONNECTION THAT HAS
        # ISSUED NO QUERY (zero rows under every documented mask -- default,
        # 0x02, 0x10002, 0xfffe). It does NOT follow, and is false, that
        # optimize can never bootstrap a never-analyzed table: on the same
        # 3.45.1 process, once a query has touched `nodes`, optimize seeds it
        # (8 rows). The operative parameter is whether the table was queried
        # in THIS connection, not whether it has ever been analyzed.
        #
        # That correction does not weaken the case for the seed -- it moves
        # it. What optimize cannot do is COVER THE SCHEMA: it only ever
        # analyzes the tables the calling process happened to query, so a
        # checkpoint would seed whatever subset that process touched and
        # nothing else. Measured on the same graph: the unscoped ANALYZE
        # below produces 32 rows across 17 tables; optimize alone in the same
        # process produces 8 rows across 1. The other 16 tables would keep
        # planning without statistics indefinitely.
        #
        # A same-day re-run of Ariadne's exact experiment on this repo's own
        # vendored SQLite (3.53.4) got the OPPOSITE result: PRAGMA optimize
        # alone DID seed sqlite_stat1 immediately, under every mask. The
        # first read of that disagreement (per-seat SQLite version) was
        # ITSELF corrected within the hour: Ariadne re-ran both binaries on
        # her OWN single host and found both outcomes live there, minutes
        # apart -- her machine's standalone `sqlite3` CLI links a newer
        # SQLite (3.53.0) while the same host's ENGRAM venv Python links an
        # older one (3.45.1), on identical SQL and schema. Re-measured
        # 2026-09-11 with the queried-vs-unqueried parameter above held
        # explicit, which is what makes the two separable: 3.53.0 seeds in
        # BOTH conditions (28 rows either way), 3.45.1 only when the table
        # was queried first (0 unqueried, 8 queried). So linked-library
        # version is a genuine discriminator and does not reduce to the
        # queried-in-this-connection parameter; it shows up specifically in
        # the unqueried condition. The boundary is per-PROCESS library
        # linkage, not per-seat/per-agent version -- a fact no code running
        # inside one process can observe about another process, which is
        # exactly why the explicit seed below is not merely convenient but
        # the ONLY deterministic option: a version-conditioned check cannot
        # be written correctly (a process cannot know what a different
        # process would have linked), so there is nothing to gate on except
        # sqlite_stat1's own presence. With the seed, every checkpoint gets
        # sqlite_stat1 populated unconditionally on first run, regardless of
        # which SQLite build the calling process happens to have linked.
        #
        # Costs, all re-measured 2026-09-11 on a ~5,750-node graph, n=12 per
        # variant. ONE-TIME SEED: unscoped ANALYZE (what ships) median 28.6ms
        # (25.2-36.8); scoped `ANALYZE nodes` median 24.3ms (21.3-32.5). An
        # earlier version of this comment said ~8.5ms; that does not reproduce
        # under either variant. STEADY-STATE PRAGMA optimize once stats exist:
        # median 0.004ms (0.003-0.022) -- which is what makes the unconditional
        # every-checkpoint call free at nap frequency.
        #
        # READ THE ORDER OF MAGNITUDE AS THE CLAIM, not any single figure:
        # these are wall-clock and load-dependent, and an independent re-run on
        # the same host produced a 97.3ms outlier on the unscoped seed. What
        # survives the noise is the shape -- tens of milliseconds once, then
        # microseconds forever.
        #
        # DO NOT read "and PRAGMA optimize maintains it thereafter" into the
        # above -- an earlier version of this comment said exactly that and it
        # is NOT true on 3.45.1: after a 16x row growth the seeded stats stayed
        # frozen under all three variants (table queried first, fresh
        # connection, explicit 0xfffe mask), while an explicit ANALYZE on the
        # same data updated them. #2732 closes that gap (below): A-C are explicit full-ANALYZE
        # triggers, and G removes sampling from optimize's own trigger.
        #
        # #2732, the OTHER half (measured on SQLite 3.53.0, an 11.7k-node
        # store): since SQLite 3.46.0 a plain PRAGMA optimize after ANY new
        # index re-analyzes the WHOLE table under a temporary analysis limit
        # and overwrites full statistics with SAMPLED ones (nodes.is_current
        # ~1001 rows/key vs a true ~5854), after which the planner picks
        # idx_nodes_current for type-filtered queries (tripwire load_tripwires
        # 6.25 ms vs ~1 ms). Fleet roll-call 2026-10-21: 3.49.1, 3.53.0 and
        # 3.53.4 seats sampled; five 3.45.1 seats stayed full -- so this code
        # is deliberately NOT version-gated (the same per-process-linkage
        # argument as above). Three explicit full, unscoped ANALYZE triggers, all run
        # BEFORE the optimize, so in the cases they cover it finds fresh full statistics:
        #   (A) after any migration rung -- in engram_core's ladder, not here;
        #   (B) the seed gate, widened: sqlite_stat1 absent OR any explicit index
        #       of a non-empty table has no stat1 row (an index created outside
        #       the ladder). Indexes are read from sqlite_master, never listed
        #       by hand. sqlite_autoindex_* (sql IS NULL: PK/UNIQUE autoindexes
        #       and the fts5/vec0 shadow tables' own) are excluded -- they never
        #       change after table creation, and ANALYZE writes no row for an
        #       EMPTY table's indexes at all, so a gate over every index fires on
        #       every nap forever (measured on a real-shaped store: 17 explicit
        #       indexes of empty tables lack a row after a full ANALYZE). Hence
        #       the non-empty-table condition;
        #   (C) once per advance_turn (sleep, ~daily), refreshing rows-grown
        #       drift. The nap path (advance_turn=False) stays cheap and runs a
        #       full ANALYZE only when (B) fires.
        # (G) Not a trigger but the removal of sampling from optimize's own: the optimize runs
        # with _OPTIMIZE_MASK (0xffee, above), so its own 10-fold re-analysis (nap path) writes
        # FULL statistics. That trigger needs the planner to have used stat1 for `nodes` on this
        # connection first (precondition at _OPTIMIZE_MASK); about 27 statements on this
        # connection do, each alone, the stats block at the top of this function (`WHERE
        # is_current = 1`, idx_nodes_current) first among them. S9 in
        # tests/test_planner_stats_2732.py fails loudly only if none of them does any longer; it
        # does not pin any one statement. Measured only
        # on 4k-to-40k-row tables; a nap crossing 10x growth on a very large table pays a full
        # ANALYZE.
        #
        # The seed is a plain, unscoped ANALYZE (deliberate -- analyzes the
        # whole schema, not just the nodes table the composite index above
        # targets); PRAGMA optimize is SQLite's own documented low-cost
        # maintenance form and still runs every checkpoint after the gates,
        # unconditionally. Best-effort: a failure in a gate or an ANALYZE must
        # not prevent PRAGMA optimize from at least being attempted, and
        # neither may ever break the underlying nap/advance_turn checkpoint
        # tool this is piggybacked onto.
        # Two separate try/except blocks, not one -- #2685 reviewer-fairy
        # finding: a single shared block let a seed-check/ANALYZE failure
        # silently skip PRAGMA optimize too, contradicting the comment above.
        # Splitting them means a failure in the seed step can never prevent
        # the optimize attempt, and vice versa.
        try:
            _stat1_exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
            ).fetchone()
            # (C) advance_turn / seed (stat1 absent) / (B) a stat-less index of a non-empty table
            _needs_full_analyze = (
                bool(advance_turn) or not _stat1_exists
                or _index_lacks_stats_on_nonempty_table(conn)
            )
            if _needs_full_analyze:
                conn.execute("ANALYZE")
        except Exception:
            pass
        try:
            conn.execute(f"PRAGMA optimize({_OPTIMIZE_MASK:#x})")
        except Exception:
            pass

        # Health series store (engram-alpha#2575 PR C, design doc §4 "When it
        # runs"): ingest -> backfill -> derive, best-effort, POST-DREAM ONLY
        # (the design's "regular backfill mechanism" -- nightly cost is the
        # gap only; a nap checkpoint fires far more often and would pay that
        # cost for no benefit, so it deliberately skips this block). Mirrors
        # the health_snapshot_summary block just above: a failure here must
        # never break the underlying nap/advance_turn checkpoint tool.
        if _health_checkpoint_mode == "post_dream":
            try:
                from health import engine as health_engine
                from health import series as health_series
                health_series_summary = health_series.checkpoint_hook(
                    str(health_engine._snapshot_dir()), str(core.DATA_DIR),
                    str(health_engine._snapshot_dir() / "series.db"), _health_checkpoint_mode)
            except Exception as e:
                health_series_summary = {"error": str(e), "checkpoint_mode": _health_checkpoint_mode}
        else:
            health_series_summary = {"skipped": "nap checkpoints do not run the series store; post_dream only"}

        result = {
            "status": "checkpoint_saved",
            "mode": mode,
            "previous_turn": old_turn,
            "current_turn": new_turn,
            "turn_advanced": mode != "nap",
            "message": message,
            "log_path": str(core.LOG_PATH),
            "new_nodes_this_session": len(new_node_summary),
            "graph_stats": {
                "total_nodes": node_count,
                "current_nodes": current_count,
                "total_edges": edge_count,
                "by_type": type_counts,
            },
            "memory_counts": {
                "searchable": searchable_count,
                "total_current": current_count,
                "decay_base": mem.get("decay_base", 1.014),
            },
            "health_snapshot": health_snapshot_summary,
            "health_series": health_series_summary,
            "version_control": version_control,
        }

        # Nap-cycle feeling-report nudge (§6 Marker file protocol). After
        # session-end review the agent is already in a reflective posture,
        # so this is a low-cost capture point. The marker is written BEFORE
        # returning so any subsequent engram_report_feeling within TTL gets
        # auto-tagged `nap_checkpoint`. Null results are explicitly valid.
        if mode == "nap":
            result["feeling_report_nudge"] = (
                "Reviewing this session's work, did any specific moment "
                "produce a distinct internal state worth marking — surprise, "
                "recognition, dissonance, unusual satisfaction, discomfort "
                "that isn't task-friction? If yes, file via "
                "engram_report_feeling — it will be auto-tagged "
                "nap_checkpoint. If not, end the turn with NO output - do not "
                "reply to or acknowledge this check; a text-only acknowledgment "
                "wastes a turn. A null result is a valid data point — emitting "
                "no output is how you record it."
            )
            core._write_feeling_nudge("nap_checkpoint")
            result["history_write"] = _append_nap_to_history(message)
            # The same `now[:19]` as the nap header and the record's checkpoint_at, so the skill can
            # tell this nap's record from the previous nap's (a failed record write leaves the old one).
            result["checkpoint_at"] = now[:19]
            _write_last_checkpoint_record(result["checkpoint_at"], session_id, version_control)

        return json.dumps(result)
    finally:
        conn.close()


def _nap_impl(message: str, session_id=None) -> str:
    """Impl for engram_checkpoint (formerly engram_nap; also used by the
    engram_nap deprecated alias) — callable with named kwargs for in-server
    callers. ``session_id`` is only recorded in compact/last-checkpoint.json (#4012)."""
    return _checkpoint_internal(message, advance_turn=False, session_id=session_id)


def _advance_turn_impl(message: str) -> str:
    """Impl for engram_advance_turn — callable with named kwargs for in-server callers."""
    advance = _AdvanceHold()  # before the turn is read
    try:
        return _checkpoint_internal(message, advance_turn=True, advance=advance)
    finally:
        advance.release()


# ---------------------------------------------------------------------------
# Reflect output shaping
# ---------------------------------------------------------------------------

def _slim_reflect_briefing(report: dict) -> dict:
    """Trim a full reflect report to ~5KB pre-dream briefing size.

    - Always preserves `summary`, `memory_counts`, `recommended_actions`.
    - Drops list categories with zero items (counts remain in `summary`).
    - Truncates each list to `_REFLECT_TOP_N[key]` with a `truncated` marker.
      A list's `total` is its `summary` count where it has one, so a list that a
      query LIMIT already cut still says how many there are.
    - Adds `summary.listed`: the number of entries shown, per summary key.
    - Shortens long string fields (claim/question/reason/etc) to _REFLECT_FIELD_MAX chars (currently 200).
    """
    def trunc_str(s):
        if not isinstance(s, str) or len(s) <= _REFLECT_FIELD_MAX:
            return s
        return s[: _REFLECT_FIELD_MAX - 1] + "…"

    def trunc_entry(entry):
        if not isinstance(entry, dict):
            return entry
        return {
            k: (trunc_str(v) if k in _REFLECT_TRUNC_FIELDS else v)
            for k, v in entry.items()
        }

    out = {}
    if "summary" in report:
        out["summary"] = report["summary"]
    if "memory_counts" in report:
        out["memory_counts"] = report["memory_counts"]
    if "feeling_report_nudge" in report:
        out["feeling_report_nudge"] = report["feeling_report_nudge"]

    summary = report.get("summary", {})
    totals = {
        name: summary[skey]
        for skey, name in _REFLECT_SUMMARY_LISTS.items() if skey in summary
    }
    shown_counts = {}

    for key in _REFLECT_LIST_ORDER:
        v = report.get(key)
        if not v:
            continue
        n = _REFLECT_TOP_N.get(key, 5)
        slimmed = [trunc_entry(e) for e in v[:n]]
        shown_counts[key] = len(slimmed)
        total = totals.get(key, len(v))
        if total > len(slimmed):
            out[key] = {
                "shown": slimmed,
                "total": total,
                "truncated": total - len(slimmed),
                "hint": (
                    f"Showing top {len(slimmed)} of {total}; use engram_query "
                    "or engram_inspect to drill into the rest."
                ),
            }
        else:
            out[key] = slimmed
        if key == "uncited_observations":
            out["uncited_observations_note"] = _UNCITED_MEANING

    if "summary" in out:
        out["summary"] = {
            **summary,
            "listed": {
                skey: shown_counts.get(name, 0)
                for skey, name in _REFLECT_SUMMARY_LISTS.items() if skey in summary
            },
        }

    if "recommended_actions" in report:
        actions = report["recommended_actions"]
        if len(actions) > _REFLECT_ACTIONS_MAX:
            out["recommended_actions"] = actions[:_REFLECT_ACTIONS_MAX]
            out["recommended_actions_truncated"] = len(actions) - _REFLECT_ACTIONS_MAX
        else:
            out["recommended_actions"] = actions
    if "calibration_snapshot" in report:
        out["calibration_snapshot"] = report["calibration_snapshot"]
    return out


# ---------------------------------------------------------------------------
# Reflect impl
# ---------------------------------------------------------------------------

def _reflect_impl(summary_top_k: int = 5) -> str:
    """Impl for engram_reflect — callable with named kwargs for in-server callers.

    Note: the ``calibration_snapshot`` key is NOT in this function's return
    value. The server.py engram_reflect wrapper appends it after calling this
    impl, using engram_stats() which lives in server.py. See module docstring
    for the wave-3 structural note.
    """
    summary_top_k = max(0, int(summary_top_k))
    conn = core._get_db()
    try:
        report = {}

        # 1. Unresolved contradictions (unsettled: active and partially resolved)
        # LOW-VOLUME: source-swap description → recall_summary with claim fallback.
        contradictions = conn.execute(
            "SELECT id, claim, recall_summary, status FROM nodes WHERE type = 'contradiction' "
            f"AND status IN ({core._unsettled_contradiction_status_sql()}) AND is_current = 1",
            core.UNSETTLED_CONTRADICTION_STATUSES,
        ).fetchall()
        report["unresolved_contradictions"] = [
            {"id": c["id"], "description": core._reflect_rs_or_claim(c, "claim"), "status": c["status"]} for c in contradictions
        ]

        # 2. Open and partially resolved questions (with category/lacks/staleness)
        # LOW-VOLUME: source-swap question → recall_summary with claim fallback.
        questions = conn.execute(
            """SELECT id, claim, recall_summary, created_at, status,
                      question_category, question_lacks,
                      last_assessed_turn, last_assessed_at
               FROM nodes
               WHERE type = 'question'
                 AND status IN ('open', 'partially_resolved')
                 AND is_current = 1"""
        ).fetchall()
        current_turn = core._get_current_turn()
        report["open_questions"] = []
        for q in questions:
            entry = {
                "id": q["id"], "question": core._reflect_rs_or_claim(q, "claim"),
                "since": q["created_at"], "status": q["status"],
            }
            if q["question_category"]:
                entry["category"] = q["question_category"]
            if q["question_lacks"]:
                entry["lacks"] = q["question_lacks"]
            if q["last_assessed_turn"] is not None:
                entry["last_assessed_turn"] = q["last_assessed_turn"]
                entry["turns_since_assessed"] = current_turn - q["last_assessed_turn"]
            if q["last_assessed_at"]:
                entry["last_assessed_at"] = q["last_assessed_at"]
            report["open_questions"].append(entry)

        # 3. Overdue predictions (past resolution timeframe, still unresolved)
        now_str = core._now()[:10]
        overdue = conn.execute(
            """SELECT id, predicted_event, resolution_timeframe, status FROM nodes
               WHERE type = 'prediction' AND status IN ('open', 'partially_resolved')
               AND is_current = 1
               AND resolution_timeframe IS NOT NULL AND resolution_timeframe < ?""",
            (now_str,),
        ).fetchall()
        report["overdue_predictions"] = [
            {"id": p["id"], "event": p["predicted_event"], "deadline": p["resolution_timeframe"], "status": p["status"]}
            for p in overdue
        ]

        # 4. Open predictions (not yet overdue)
        open_preds = conn.execute(
            """SELECT id, predicted_event, resolution_timeframe, status FROM nodes
               WHERE type = 'prediction' AND status IN ('open', 'partially_resolved')
               AND is_current = 1
               AND (resolution_timeframe IS NULL OR resolution_timeframe >= ?)""",
            (now_str,),
        ).fetchall()
        report["open_predictions"] = [
            {"id": p["id"], "event": p["predicted_event"], "deadline": p["resolution_timeframe"], "status": p["status"]}
            for p in open_preds
        ]

        # 4b. Open conjectures awaiting investigation
        # LOW-VOLUME: source-swap claim → recall_summary with claim fallback.
        conjectures = conn.execute(
            """SELECT id, claim, recall_summary, confidence, created_at FROM nodes
               WHERE type = 'conjecture' AND status = 'active' AND is_current = 1"""
        ).fetchall()
        report["open_conjectures"] = [
            {"id": c["id"], "claim": core._reflect_rs_or_claim(c, "claim"), "confidence": c["confidence"], "since": c["created_at"]}
            for c in conjectures
        ]

        # 4c. Active goals (persistent orientation)
        # LOW-VOLUME: source-swap goal → recall_summary with claim fallback.
        goals = conn.execute(
            """SELECT id, claim, recall_summary, created_at FROM nodes
               WHERE type = 'goal' AND status = 'open' AND is_current = 1
               AND (json_extract(CASE WHEN json_valid(metadata) THEN metadata END, '$.lifecycle_state') IS NULL
                    OR json_extract(CASE WHEN json_valid(metadata) THEN metadata END, '$.lifecycle_state') = 'active')"""
        ).fetchall()
        report["active_goals"] = [
            {"id": g["id"], "goal": core._reflect_rs_or_claim(g, "claim"), "since": g["created_at"]}
            for g in goals
        ]

        # 4c2. Active tasks (actionable work items)
        # LOW-VOLUME: source-swap task → recall_summary with claim fallback.
        tasks = conn.execute(
            """SELECT id, claim, recall_summary, status, metadata, created_at FROM nodes
               WHERE type = 'task' AND status IN ('planned', 'active', 'blocked') AND is_current = 1
               ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'blocked' THEN 1 WHEN 'planned' THEN 2 END"""
        ).fetchall()
        active_tasks = []
        for t in tasks:
            t_meta = core._metadata_dict(t["metadata"])
            serves = conn.execute(
                "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'serves'",
                (t["id"],),
            ).fetchall()
            active_tasks.append({
                "id": t["id"],
                "task": core._reflect_rs_or_claim(t, "claim"),
                "status": t["status"],
                "scope": t_meta.get("scope", "routine"),
                "since": t["created_at"],
                "serves_goals": [s["target_id"] for s in serves],
            })
        report["active_tasks"] = active_tasks

        # 4c3. Known people (relational layer)
        people = conn.execute(
            """SELECT id, claim, metadata, created_at FROM nodes
               WHERE type = 'person' AND is_current = 1
               ORDER BY created_at"""
        ).fetchall()
        if people:
            report["known_people"] = [
                {
                    "id": p["id"],
                    "name": core._metadata_dict(p["metadata"]).get("name", ""),
                    "role": core.person_relation(core._metadata_dict(p["metadata"])),
                    "since": p["created_at"],
                }
                for p in people
            ]

        # 4d. Unresolved goal tensions
        # LOW-VOLUME: source-swap description → recall_summary with claim fallback.
        tensions = conn.execute(
            """SELECT id, claim, recall_summary, status, created_at FROM nodes
               WHERE type = 'goal_tension' AND status IN ('open', 'partially_resolved') AND is_current = 1"""
        ).fetchall()
        goal_tensions = []
        for t_node in tensions:
            linked_goals = conn.execute(
                "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'tensions'",
                (t_node["id"],),
            ).fetchall()
            goal_tensions.append({
                "id": t_node["id"],
                "description": core._reflect_rs_or_claim(t_node, "claim"),
                "status": t_node["status"],
                "since": t_node["created_at"],
                "goals": [g["target_id"] for g in linked_goals],
            })
        report["unresolved_goal_tensions"] = goal_tensions

        # 4d2. Active lessons (error-learning patterns)
        # LOW-VOLUME: source-swap claim → recall_summary with claim fallback.
        lessons = conn.execute(
            """SELECT id, claim, recall_summary, confidence, metadata, created_at FROM nodes
               WHERE type = 'lesson' AND is_current = 1
               ORDER BY id DESC"""
        ).fetchall()
        active_lessons = []
        for ls in lessons:
            ls_meta = core._metadata_dict(ls["metadata"])
            # Incidents point AT the lesson via `exemplifies` (incident → lesson).
            # Filter to is_current=1 sources so the list matches exemplar_count
            # semantics (live exemplars only; superseded source nodes excluded).
            incident_edges = conn.execute(
                """SELECT e.source_id
                   FROM edges e
                   JOIN nodes n ON n.id = e.source_id
                   WHERE e.target_id = ? AND e.relation = 'exemplifies'
                     AND n.is_current = 1""",
                (ls["id"],),
            ).fetchall()
            active_lessons.append({
                "id": ls["id"],
                "claim": core._reflect_rs_or_claim(ls, "claim"),
                "confidence": ls["confidence"],
                "scaffolding_nudge": ls_meta.get("scaffolding_nudge", ""),
                "exemplar_count": core._count_live_exemplars(conn, ls["id"], "lesson"),
                "incidents": [e["source_id"] for e in incident_edges],
                "since": ls["created_at"],
            })
        report["active_lessons"] = active_lessons

        # 4e. Recent feeling reports (last 5, with motivation-C highlighting).
        # Highlight rules:
        #   - tagless: candidates for term-generation pattern analysis (no
        #     human word fit at write time)
        #   - different_context: ctx_claude_md_sha differs from current SHA,
        #     candidates for longitudinal cross-context comparison
        _feeling_where = "type = 'feeling_report' AND is_current = 1 AND status = 'active'"
        recent_feelings = conn.execute(
            f"""SELECT id, claim, reported_state, trigger_text, categorical_tag,
                      nudge_source, ctx_claude_md_sha, ctx_turn, created_at
               FROM nodes
               WHERE {_feeling_where}
               ORDER BY id DESC LIMIT 5"""
        ).fetchall()
        feeling_total = conn.execute(
            f"SELECT COUNT(*) as c FROM nodes WHERE {_feeling_where}"
        ).fetchone()["c"]
        current_claude_sha = core._git_sha_for_file(
            Path(os.environ.get(
                "CLAUDE_PROJECT_DIR",
                os.getcwd(),
            )) / "CLAUDE.md"
        )
        recent_feeling_reports = []
        for f in recent_feelings:
            state = f["reported_state"] or f["claim"] or ""
            highlights = []
            if not f["categorical_tag"]:
                highlights.append("tagless")
            if (current_claude_sha
                and f["ctx_claude_md_sha"]
                and f["ctx_claude_md_sha"] != current_claude_sha):
                highlights.append("different_context")
            recent_feeling_reports.append({
                "id": f["id"],
                "reported_state": state[:200],
                "trigger": f["trigger_text"],
                "categorical_tag": f["categorical_tag"],
                "nudge_source": f["nudge_source"],
                "ctx_turn": f["ctx_turn"],
                "since": f["created_at"],
                "highlights": highlights,
            })
        report["recent_feeling_reports"] = recent_feeling_reports

        # 5. Weakly-grounded nodes (low confidence, any importance)
        # HIGH-VOLUME: tiered by importance_score DESC. Top summary_top_k get
        # summary-style (claim from recall_summary OR claim); remainder get
        # keyword-style (keywords from recall_keywords; no "claim" key).
        _weak_where = (
            "is_current = 1 AND confidence IS NOT NULL "
            "AND confidence < 0.5 AND type NOT IN ('evidence', 'contradiction', 'question')"
        )
        weak = conn.execute(
            f"""SELECT id, type, claim, recall_summary, recall_keywords,
                      confidence, COALESCE(importance_score, 0) AS imp
               FROM nodes
               WHERE {_weak_where}
               ORDER BY imp DESC, confidence ASC LIMIT 10"""
        ).fetchall()
        weak_total = conn.execute(
            f"SELECT COUNT(*) as c FROM nodes WHERE {_weak_where}"
        ).fetchone()["c"]
        weakly_grounded = []
        for i, w in enumerate(weak):
            if i < summary_top_k:
                # Tier 1: summary-style
                weakly_grounded.append({
                    "id": w["id"], "type": w["type"],
                    "claim": core._reflect_rs_or_claim(w, "claim"),
                    "confidence": w["confidence"],
                })
            else:
                # Tier 2: keyword-style (no "claim" key)
                entry: dict = {"id": w["id"], "type": w["type"], "confidence": w["confidence"]}
                kws = core._reflect_keywords(w)
                if kws is not None:
                    entry["keywords"] = kws
                weakly_grounded.append(entry)
        report["weakly_grounded"] = weakly_grounded

        # 6. Single-source derivations
        # HIGH-VOLUME: tiered by importance_score DESC. Top summary_top_k get
        # summary-style; remainder get keyword-style.
        derivations = conn.execute(
            """SELECT id, claim, recall_summary, recall_keywords, confidence,
                      COALESCE(importance_score, 0) AS imp
               FROM nodes
               WHERE type = 'derivation' AND is_current = 1
               ORDER BY imp DESC, id ASC"""
        ).fetchall()
        # Filter to thin-support (support_count <= 1), preserving importance order.
        thin_support_candidates = []
        # #2624: "how many premises does this derivation rest on" is the
        # SAME one-hop-premise question core._direct_premise_ids answers
        # (core.CITATION_SUPPORT_RELATIONS -- derives_from, supported_by,
        # acknowledged_derives_from) -- NOT the confidence-formula's own
        # narrower core.CASCADE_RELATIONS, which deliberately excludes
        # supported_by because that relation is a real premise for
        # cascade/health purposes but not a formula input (see #2618's
        # comment at engram_core.py's confidence-recompute site). This is
        # a "how well is this claim grounded" health metric, not a
        # confidence recompute, so it uses the general premise notion.
        _rels = sorted(core.CITATION_SUPPORT_RELATIONS)
        for d in derivations:
            support_count = conn.execute(
                "SELECT COUNT(*) as c FROM edges WHERE source_id = ? AND relation IN "
                f"({','.join('?' for _ in _rels)})",
                (d["id"], *_rels),
            ).fetchone()["c"]
            if support_count <= 1:
                thin_support_candidates.append((d, support_count))
        thin_support = []
        for i, (d, support_count) in enumerate(thin_support_candidates):
            if i < summary_top_k:
                # Tier 1: summary-style
                thin_support.append({
                    "id": d["id"],
                    "claim": core._reflect_rs_or_claim(d, "claim"),
                    "confidence": d["confidence"],
                    "support_count": support_count,
                })
            else:
                # Tier 2: keyword-style (no "claim" key)
                entry = {"id": d["id"], "support_count": support_count,
                         "confidence": d["confidence"]}  # may be None
                kws = core._reflect_keywords(d)
                if kws is not None:
                    entry["keywords"] = kws
                thin_support.append(entry)
        report["thin_support_derivations"] = thin_support

        # 7. Same-source observation tension check
        # The reply shows only the first entries of this list, so the source
        # with the most important observation comes first, then by evidence_id.
        evidence_with_multiple = conn.execute(
            """SELECT evidence_id, COUNT(*) as obs_count FROM nodes
               WHERE type IN ('observation_factual', 'observation_predictive')
               AND is_current = 1 AND evidence_id IS NOT NULL
               GROUP BY evidence_id HAVING obs_count >= 2
               ORDER BY MAX(COALESCE(importance_score, 0)) DESC, evidence_id""",
        ).fetchall()

        same_source_tensions = []
        for ev in evidence_with_multiple:
            # Don't dump every observation ID — only flag the source. The
            # agent can call engram_inspect(evidence_id) for the full list.
            same_source_tensions.append(
                {
                    "evidence_id": ev["evidence_id"],
                    "observation_count": ev["obs_count"],
                }
            )
        report["same_source_review"] = same_source_tensions

        # 8. Uncited observations (not referenced by any derivation)
        # HIGH-VOLUME: tiered by importance_score DESC. Top summary_top_k get
        # summary-style; remainder get keyword-style.
        # #2252 W6: prediction-pairing exemption unified into a shared helper
        # (core.prediction_pairing_exemption_sql) — was verbatim-duplicated
        # here and in engram_stats.py with a hardcoded 'supported_by' literal
        # before the pairing edge split to `predicted_by`.
        _pred_pairing_sql, _pred_pairing_params = core.prediction_pairing_exemption_sql("n.id")
        # #5325: the "no derivation or theory cites it" test is one shared
        # helper that joins the source node on its primary key, not an id list.
        _cited_sql, _cited_params = core.no_citing_derivation_sql("n.id")
        _uncited_where = f"""n.type IN ('observation_factual', 'observation_predictive')
               AND n.is_current = 1
               AND {_cited_sql}
               AND {_pred_pairing_sql}"""
        _uncited_params = (*_cited_params, *_pred_pairing_params)
        uncited = conn.execute(
            # #2252 Stage 1.0b: relation set here is citation-coverage
            # (CITATION_SUPPORT_RELATIONS), NOT cascade — deliberately
            # enumerated, not derived from `cascade`. See the constant's
            # comment in engram_core.py.
            f"""SELECT n.id, n.claim, n.recall_summary, n.recall_keywords,
                      n.confidence, COALESCE(n.importance_score, 0) AS imp
               FROM nodes n
               WHERE {_uncited_where}
               ORDER BY imp DESC, n.id ASC
               LIMIT 15""",
            _uncited_params,
        ).fetchall()
        uncited_total = conn.execute(
            f"SELECT COUNT(*) as c FROM nodes n WHERE {_uncited_where}",
            _uncited_params,
        ).fetchone()["c"]
        uncited_observations = []
        for i, u in enumerate(uncited):
            if i < summary_top_k:
                # Tier 1: summary-style
                uncited_observations.append({
                    "id": u["id"],
                    "claim": core._reflect_rs_or_claim(u, "claim"),
                    "confidence": u["confidence"],
                })
            else:
                # Tier 2: keyword-style (no "claim" key)
                entry = {"id": u["id"], "confidence": u["confidence"]}
                kws = core._reflect_keywords(u)
                if kws is not None:
                    entry["keywords"] = kws
                uncited_observations.append(entry)
        report["uncited_observations"] = uncited_observations

        # 9. Tainted nodes (downstream of retracted nodes).
        # Migrated off metadata.tainted_by to cascade_markers (#2013/#2009
        # slice 1) — one row per node with >=1 pending taint-severity
        # marker, tainted_by = every such marker's root_node.
        tainted_rows = conn.execute(
            """SELECT DISTINCT n.id, n.type, n.claim, n.confidence FROM nodes n
               JOIN cascade_markers cm ON cm.node_id = n.id
               WHERE n.is_current = 1 AND cm.status = 'pending' AND cm.root_op = 'retract'"""
        ).fetchall()
        report["tainted_nodes"] = []
        for t in tainted_rows:
            tainted_by, _ = core._classify_pending_markers(conn, t["id"])
            entry = {
                "id": t["id"],
                "type": t["type"],
                "claim": t["claim"],
                "confidence": t["confidence"],
                "tainted_by": tainted_by,
            }
            # #4727: name the roots whose marker came from the one-time backfill of
            # pre-machine retractions, so the dream record can say so. Absent otherwise.
            backfilled_by = sorted({
                m["root_node"] for m in core._pending_markers_for_node(conn, t["id"])
                if m["root_op"] == "retract"
                and m["cascade_event"].startswith("backfill:retract:")
            })
            if backfilled_by:
                entry["backfilled_by"] = backfilled_by
            report["tainted_nodes"].append(entry)

        # 10. Stale nodes (downstream of superseded premises). Same
        # migration. replacement_hint(s) is reconstructed from each root's
        # OWN superseded_by column rather than a cached downstream field
        # (metadata.stale_replacement is retired — see engram_revision.py's
        # module docstring): under slice 1's uniform severity, root_node IS
        # the node that was directly superseded, so its own superseded_by
        # column already names the replacement — no per-downstream cache
        # needed. Ordered by marker created_at so the most recent cascade's
        # hint wins, same "latest cascade wins" semantics the old dict-
        # insertion-order trick relied on.
        stale_rows = conn.execute(
            """SELECT DISTINCT n.id, n.type, n.claim, n.confidence FROM nodes n
               JOIN cascade_markers cm ON cm.node_id = n.id
               WHERE n.is_current = 1 AND cm.status = 'pending' AND cm.root_op = 'supersede'"""
        ).fetchall()
        report["stale_nodes"] = []
        for s in stale_rows:
            stale_markers = [
                m for m in core._pending_markers_for_node(conn, s["id"])
                if core._cascade_marker_severity(m["root_op"]) == "stale"
            ]
            stale_by = [m["root_node"] for m in stale_markers]
            replacement_hints_all = {}
            for m in stale_markers:
                root = m["root_node"]
                rrow = conn.execute(
                    "SELECT superseded_by FROM nodes WHERE id = ?", (root,)
                ).fetchone()
                replacement_hints_all[root] = rrow["superseded_by"] if rrow else None
            replacement_hint = (
                replacement_hints_all[stale_markers[-1]["root_node"]]
                if stale_markers else None
            )
            report["stale_nodes"].append({
                "id": s["id"],
                "type": s["type"],
                "claim": s["claim"],
                "confidence": s["confidence"],
                "stale_by": stale_by,
                "replacement_hint": replacement_hint,
                "replacement_hints_all": replacement_hints_all,
            })

        # 11. Retracted nodes (for audit visibility) — slim entries; the
        # full retraction_reason is available via engram_inspect.
        retracted = conn.execute(
            "SELECT id, type, claim, metadata FROM nodes WHERE status = 'retracted' ORDER BY id DESC"
        ).fetchall()
        report["retracted_nodes"] = []
        for r in retracted:
            meta = core._metadata_dict(r["metadata"])
            report["retracted_nodes"].append({
                "id": r["id"],
                "type": r["type"],
                "claim": r["claim"],
                "error_type": meta.get("error_type", "unknown"),
            })

        # 12. Support-lost cornerstones/lessons (§2.4) — primary channel for
        # dream-master to find cs/ls that lost all live empirical support.
        # Trivial rewires handled inside the dream; non-trivial cases surface
        # to awake state via the flagged-for-user mechanism.
        #
        # #2252 Stage 1.1 Part 1 (LOAD-BEARING — do not reduce this to a
        # write-time hook). The marker above is set by an event
        # (retract/supersede settling in engram_revision._detect_zero_support,
        # or historically by code that predates this discharge entirely).
        # A hook keyed on that event cannot repair a marker whose setting
        # event is already in the past — the one lesson in this graph
        # currently carrying the marker is exactly that case, re-wired
        # 2026-08-16/17, before any discharge code existed. Worse,
        # event-keyed discharge would need every edge-writing surface
        # enumerated correctly, and that enumeration was already wrong:
        # engram_add_edge can create a live-support 'exemplifies' edge
        # directly (relation is in core._ADDABLE_AFTER_CREATION_RELATIONS,
        # gated only for 'instantiates'->lesson, not for 'exemplifies') —
        # a third surface alongside supported_by wiring — with no hook on
        # that path at all. So: recompute state on every reflect run instead
        # of trusting the flag. This is a state-based recompute, not a
        # backfill migration — it needs no one-time pass because every run
        # re-evaluates state from scratch, and it stays correct as new
        # edge-writing surfaces get added without anyone updating a list.
        # #3782: walk EVERY current cornerstone/lesson, not only flagged ones,
        # so the flag is also SET from state (a node whose support hit zero
        # without the transform-time detector running stays unflagged
        # otherwise). `flagged` keeps the old SQL-text pre-filter's verdict so
        # a non-object blob that merely contains the marker text is still
        # discharged. The mark/clear rule itself is core._apply_support_state.
        support_lost_rows = conn.execute(
            # Anchor to serialized boolean — metadata written with default json.dumps separators.
            """SELECT id, type, claim, metadata,
                      (metadata LIKE '%"support_lost": true%') AS flagged
               FROM nodes
               WHERE is_current = 1
                 AND type IN ('cornerstone', 'lesson')"""
        ).fetchall()
        report["support_lost_nodes"] = []
        report["support_lost_cleared"] = []
        report["support_lost_marked"] = []
        support_lost_changed_any = False
        for r in support_lost_rows:
            live_count = core._count_live_exemplars(conn, r["id"], r["type"])
            # The SQL LIKE verdict is a positive OVERRIDE only (keeps the #3413
            # list-blob discharge); otherwise the helper reads the PARSED
            # metadata, so `{"support_lost":true}` / `{"support_lost": 1}`
            # (LIKE-miss, parsed-flagged) are neither re-marked nor left stuck.
            flagged = bool(r["flagged"]) or bool(
                core._metadata_dict(r["metadata"]).get("support_lost"))
            entry = {"id": r["id"], "type": r["type"], "claim": r["claim"]}
            if (live_count == 0 and not flagged and core._count_live_exemplars(
                    conn, r["id"], r["type"], live_only=False) == 0):
                continue  # never had support: nothing to lose
            # #3413: a non-object blob that merely CONTAINS the marker text
            # (`[{"support_lost": true}]`) is replaced by a dict on the clear;
            # the helper says so on stderr (the report has no `warnings`).
            outcome = core._apply_support_state(
                conn, r["id"], r["type"], r["metadata"], live_count,
                trigger="reflect_recompute", tool="engram_reflect",
                flagged=True if r["flagged"] else None,
                details_extra={"live_exemplars": live_count})
            if outcome == "cleared":
                report["support_lost_cleared"].append(entry)
                support_lost_changed_any = True
            elif outcome == "marked":
                # Marked this run = support-lost now: it belongs in
                # support_lost_nodes too (count + recommended action);
                # support_lost_marked is the "new this run" subset.
                report["support_lost_marked"].append(entry)
                report["support_lost_nodes"].append(entry)
                support_lost_changed_any = True
            elif live_count == 0:
                report["support_lost_nodes"].append(entry)
        if support_lost_changed_any:
            conn.commit()

        # Summary counts
        total_current = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE is_current = 1"
        ).fetchone()["c"]
        report["summary"] = {
            skey: len(report[name]) for skey, name in _REFLECT_SUMMARY_LISTS.items()
        }
        # The lists with a query LIMIT: their length is the cap, so count them.
        report["summary"].update(
            uncited_observations=uncited_total,
            weakly_grounded=weak_total,
            recent_feeling_reports=feeling_total,
        )
        report["memory_counts"] = {
            "searchable": core._count_searchable(conn),
            "total_current": total_current,
            "current_turn": core._get_current_turn(),
        }

        # Generate recommended actions
        actions = []
        if report["active_goals"]:
            actions.append("Review active goals — check whether recent work aligns with stated directions. Goals are persistent orientation, not tasks.")
        if report.get("active_tasks"):
            blocked = [t for t in report["active_tasks"] if t["status"] == "blocked"]
            active = [t for t in report["active_tasks"] if t["status"] == "active"]
            if blocked:
                actions.append(f"Unblock {len(blocked)} blocked task(s) — investigate what's preventing progress.")
            if active:
                actions.append(f"Continue {len(active)} active task(s) — these are your current work in progress.")
        if report["unresolved_goal_tensions"]:
            actions.append("Examine unresolved goal tensions — these are value-level conflicts between goals requiring root cause analysis, not evidence accumulation.")
        if report["unresolved_contradictions"]:
            actions.append("Investigate unresolved contradictions — trace each side's evidence chain and determine the root cause.")
        if report["overdue_predictions"]:
            actions.append("Check overdue predictions — search for evidence of actual outcomes and resolve them.")
        if report["open_questions"]:
            # Provide category-aware guidance if any questions have categories
            categorized = [q for q in report["open_questions"] if q.get("category")]
            stale = [q for q in report["open_questions"] if q.get("turns_since_assessed", 0) >= 10]
            if stale:
                actions.append(f"Review {len(stale)} stale question(s) not assessed in 10+ turns.")
            elif categorized:
                from collections import Counter
                cat_counts = Counter(q["category"] for q in categorized)
                cat_summary = ", ".join(f"{c}: {n}" for c, n in cat_counts.most_common())
                actions.append(f"Research open questions ({cat_summary}) — pick the highest-priority one.")
            else:
                actions.append("Research open questions — pick the highest-priority one and search for answers.")
        if report["open_conjectures"]:
            actions.append("Investigate open conjectures — search for evidence to support, refute, or resolve them.")
        if report["weakly_grounded"]:
            actions.append("Strengthen weak claims — search for additional evidence or downgrade claims that can't be better supported.")
        if report["thin_support_derivations"]:
            actions.append("Diversify thin derivations — find independent sources to corroborate single-source claims.")
        if report["same_source_review"]:
            actions.append("Audit same-source observations — verify you extracted balanced, representative claims from each source.")
        if report["uncited_observations"]:
            actions.append(
                f"Integrate uncited observations ({_UNCITED_MEANING}) — consider whether "
                "they support or challenge existing derivations."
            )
        if report["tainted_nodes"]:
            actions.append("Review tainted nodes — these depend on retracted nodes and may need correction or re-derivation from clean sources.")
        if report["stale_nodes"]:
            actions.append("Review stale nodes — their premises were superseded. Consider superseding these too with updated reasoning.")
        if report["retracted_nodes"]:
            actions.append("Audit retracted nodes — check if all downstream effects have been addressed.")
        if report["support_lost_nodes"]:
            actions.append(
                "Review support-lost cornerstones/lessons — each has lost all live empirical support. "
                "Either link new exemplifying instances, or retract the pattern if it no longer holds."
            )
        report["recommended_actions"] = actions

        # Dream-cycle feeling-report nudge (§6 Marker file protocol). The
        # tool return IS the delivery channel — no separate hook needed.
        # Writing the marker BEFORE returning means any subsequent
        # engram_report_feeling call within TTL gets auto-tagged
        # `dream_review`. The agent is explicitly invited to report
        # nothing — null results are valid data points.
        report["feeling_report_nudge"] = (
            "Did revisiting any of these nodes produce a reportable internal "
            "state? Examples: recognizing a node you'd forgotten, dissonance "
            "about a prior conclusion, pattern recognition across multiple "
            "reviewed items, satisfaction at closing a contradiction. "
            "If yes, file a feeling report via engram_report_feeling — it "
            "will be auto-tagged dream_review. If not, end the turn with NO "
            "output - do not reply to or acknowledge this check; a text-only "
            "acknowledgment wastes a turn. A null result is a valid data "
            "point — emitting no output is how you record it."
        )

        core._write_feeling_nudge("dream_review")

        return json.dumps(core._strip_agent_facing(_slim_reflect_briefing(report)))
    finally:
        conn.close()
