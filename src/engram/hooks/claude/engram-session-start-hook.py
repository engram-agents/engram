#!/usr/bin/env python3
"""Session start: record per-session marker, reset context-tracker baseline,
clear sticky user identity, and inject session info into the conversation.

Reading-reminder injection is source-conditional:
  - source=="startup" (fresh terminal): warm-briefing + newest history file
    (the agent's own reading-list discipline resolves "newest", unchanged
    and out of scope for this hook) + Piece C git log (last 2 days of
    commits from both repos).
  - source=="compact"/"resume" (or anything else): warm-briefing +
    newest-BY-FILENAME history file, injected directly by this hook
    (#2026 WS2), NOT skipped. Two reasons originally justified skipping
    this file post-compact; only one survives:
      1. "the compaction summary carries work-thread continuity" —
         MEASURED FALSE (16/135 sessions, ~12%, gh#2026). No longer live
         rationale for anything in this hook.
      2. "re-reading today's active-day log mid-day introduces
         yesterday/today framing confusion" (ob_NNNN, 2026-04-24) — STILL
         TRUE, and the reason WS2 injects with explicit framing rather than
         merely un-skipping: the same file read fresh (source=="startup",
         newest file is YESTERDAY's — a handover) and read mid-day
         (source=="compact", newest file is TODAY's — an already-lived
         arc) means opposite things, and nothing in the file itself says
         which. history_arc_block() discharges this by building the
         "already lived, not a to-do list" framing into the injected block
         itself, rather than leaving the reading agent to infer the speech
         act — see that function's docstring for the full design,
         including why "today" is resolved by filename (not mtime) on this
         path specifically, and why the rendered label never asserts a day.

The history/git-log bundle is Piece C of the three-piece session-handover
fix: on startup the agent cross-checks pending-status claims
("MECH-N deferred", "still uncommitted") against the git log before
reporting to the user.

The per-session marker (~/.engram/sessions/<session_id>.json, under $ENGRAM_HOME) is written
on every SessionStart and carries session_id + transcript_path + cwd +
started_at + role. Concurrent sessions own their own files — no clobber.
Issue #140 retired the single shared ~/.engram/active-session.json (under $ENGRAM_HOME) marker
that this replaces; agents and hooks read transcript_path either from
SessionStart's injected additionalContext (preferred) or from the
per-session file by session_id.

A compact [ENGRAM Calibration] block is injected on every SessionStart
(both startup and compact/resume) so fresh-wake context has actual
distribution anchors present — not just semantic labels. Closes the
access≠presence gap. Sourced from engram_stats(sections=
["confidence"]) + engram_stats(mode="7-turn", sections=["confidence"]).
Silent skip on any stats failure: hook never blocks session start.

The live focus list (the deterministic focus channel, #1732) is also
rendered verbatim on every SessionStart, regardless of source. It
originally shipped at PostCompact (#1655/#1710), but PostCompact is a
side-effects-only Claude Code hook event that cannot inject
additionalContext at all — so that render never actually reached the
model. SessionStart fires for source=="compact" too, so this is the
correct render point; Lei's 2026-07-09 scope call additionally extended
it to fresh/resumed sessions, not just post-compact ones.
"""
import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from context_tracker import write_baseline
from _hooklib import pick_checkout
from _hooklib import atomic_write_json, atomic_write_text, resolve_runtime_dir, emit_context, _trim_to_line_boundary
from _hooklib import _open_regular_fd
from _hooklib import prune_shown_records
# #3591: every other open() in this hook is non-blocking and regular-file-only.
from _hooklib import open_regular_text, open_regular_text_write, read_regular_text
# #3628: every mode=ro sqlite connect refuses a FIFO / directory (raising a
# sqlite3.OperationalError + OSError) instead of hanging.
from _hooklib import connect_regular_ro, owner_bound_elapsed_text
# #3521: shared advisory-probe `unknown` rendering (once per session here, so
# only the stderr line + the one injected line are used; no rate-limit stamp).
from _hooklib import probe_unknown_line, write_probe_unknown_stderr
# #3735 (U9): the owner-failure notice shares the probe-notice rate-limit stamp, and the
# flag helper is imported through the one shared resolver (never a fixed parents[N]).
from _hooklib import mark_probe_notice, probe_notice_due
from _hooklib import import_owner_flags as _hooklib_import_owner_flags
from _hooklib import engram_home_or_exit
from _harness import detect_harness, get_harness_budgets
import _session_probe

ENGRAM_HOME = str(engram_home_or_exit())

# ---------------------------------------------------------------------------
# U9 (#3735, part of #2652) -- the flagged read through the engramd owner
# ---------------------------------------------------------------------------
# With `engramd.session_start_reads_via_owner` true in $ENGRAM_HOME/config.json (read ONLY
# through engramd_owner_flags.flag_on), the six functions that read the store -- the
# `count(*)` sub-read of _check_backup_staleness, _check_embedding_restore_flag, focus_block,
# saved_focus_sets_block, session_checkpoint_block and sleep_status_block -- read through
# ONE engramd_client.OwnerReadConnection shared by the whole fire and never open
# knowledge.db. Flag OFF is the direct path. Modelled on U6b (engram-lesson-tripwire-hook.py).
#
# The calibration block in main() is migrated by #3741: flag ON, it asks the owner ONE typed
# `confidence_by_type` request (modes ["all", "7-turn"]) through the same shared connection and
# renders it with the unchanged `format_calibration_block`; it never opens the store, never
# imports engram_client / server / engram_core, and has NO fallback to the old EngramClient
# path -- an owner failure (down, an older owner answering `unknown_operation`, budget spent)
# renders no block and is recorded like any other owner failure. Flag OFF keeps the EngramClient
# path unchanged (its writes included), behind a read-only `PRAGMA user_version > 0` guard so it
# can no longer build a store that is absent or empty. A flag-ON fire is therefore zero-open.
#
# Owner failure (any OwnerReadError, or the client failing to import): the failing function
# returns the degraded result it returns for a failed direct read (never a fallback to a direct
# open), the failure is recorded, and main() adds ONE line to the substrate-health block,
# rate-limited through the shared probe-notice stamp under kind `session-start-owner`.
#
# COLD START. SessionStart hooks of one block run in parallel, and on a cold start this hook's
# first reads reach the owner socket before the owner listens (measured: the reads at +44..55 ms,
# the owner answering ~115..140 ms after its launcher starts). So the FIRST read of a fire that
# gets Unavailable(reason "down"), before any owner read has succeeded, waits (once per fire,
# bounded) for the socket to answer `ping`, retries that statement once, and continues; when the
# bound runs out the owner is marked DOWN for the rest of the fire (no further sockets, no
# further waits). The wait lives here, not in engramd_client.py: that shim is shared with the
# tripwire hook (a 3 s PreToolUse hot path) and must not gain a wait.

# The hook is registered with a 5 s timeout (hooks/hooks.json). Owner time is bounded at 3.0 s
# for the whole fire, each read at 1.0 s, and the cold-start wait at 0.5 s: wait + budget <= 4.0,
# leaving a 1.0 s reserve for the rest of the fire (~0.75 s measured on the direct path, with
# the calibration block).
OWNER_FIRE_BUDGET_S = 3.0
OWNER_READ_TIMEOUT_S = 1.0
OWNER_COLD_START_WAIT_S = 0.5
OWNER_COLD_START_POLL_S = 0.025
OWNER_PING_TIMEOUT_S = 0.2

_OWNER_FLAG_KEY = "session_start_reads_via_owner"
OWNER_NOTICE_KEY = "session-start-owner"
_OWNER_NOTICE_CAP = 480

# Set by main() for ONE run (None outside main(): standalone callers of the six functions
# stay on the direct path). See _fresh_owner_run for the keys.
_OWNER_RUN = None

# Set by _owner_reads_enabled() when the flag helper fails at import or at `flag_on`
# (class NAME only, never the message); reset at the top of every call.
_OWNER_FLAGS_FAILURE = None

# Module-level so tests can drive the clock.
_mono = time.monotonic
_sleep = time.sleep

# The block each function's failure takes out of this fire, as the notice names it.
_OWNER_BLOCK_NAMES = {
    "_check_backup_staleness": "git backup check",
    "_check_embedding_restore_flag": "embedding restore check",
    "focus_block": "focus list",
    "saved_focus_sets_block": "saved focus-sets",
    "session_checkpoint_block": "session checkpoint",
    "sleep_status_block": "sleep status",
    "calibration": "calibration block",
}
_OWNER_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class _ClientImportFailure(Exception):
    """engramd_client could not be imported. args = (cause class name,)."""


def _fresh_owner_run(on: bool) -> dict:
    """The owner state of one fire. `conn`/`ec`/`t0`: the shared shim, the client module and
    the monotonic start of the fire's owner budget (lazy); `failure`: the FIRST owner failure
    {site, kind, result, cause}; `degraded`: every site that hit an owner failure, in order;
    `served`: some owner read succeeded; `wait`: {"ms", "outcome": served|still_down} once the
    cold-start wait ran; `down`: the failure to replay once the wait bound ran out."""
    return {"on": bool(on), "conn": None, "ec": None, "t0": None, "failure": None,
            "degraded": [], "served": False, "wait": None, "down": None}


def _import_owner_flags():
    """Thin alias (#3665): the body lives once in `_hooklib.import_owner_flags`; the name
    stays a module attribute because callers and tests patch it."""
    return _hooklib_import_owner_flags(ENGRAM_HOME)


def _owner_flags_failure_line():
    """The one stderr line for a failed flag helper, or None. Class name only."""
    if _OWNER_FLAGS_FAILURE is None:
        return None
    try:
        cls = "".join(ch if ch.isprintable() else "?" for ch in str(_OWNER_FLAGS_FAILURE))[:80]
        return f"engram-session-start-hook: owner flag helper failed: {cls}"
    except Exception:
        return None


def _owner_reads_enabled() -> bool:
    """`engramd.session_start_reads_via_owner`, read ONLY through
    engramd_owner_flags.flag_on (one definition shared with the owner launcher); anything
    but the boolean `true` is OFF, the direct path. ANY exception (and a SystemExit)
    importing the helper or calling `flag_on` reads OFF -- the hook cannot know the flag is
    ON -- and its CLASS NAME (never the message) is recorded in `_OWNER_FLAGS_FAILURE`
    (reset on every call) for the stderr report. KeyboardInterrupt is not caught."""
    global _OWNER_FLAGS_FAILURE
    _OWNER_FLAGS_FAILURE = None
    try:
        engramd_owner_flags = _import_owner_flags()
        # `is True`: only the JSON boolean true is ON; a truthy non-bool must not read as ON.
        return engramd_owner_flags.flag_on(
            _OWNER_FLAG_KEY, os.path.join(ENGRAM_HOME, "config.json")) is True
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- see docstring
        try:
            _OWNER_FLAGS_FAILURE = type(exc).__name__
        except Exception:
            _OWNER_FLAGS_FAILURE = "unknown"
        return False


def _import_engramd_client():
    """Lazy import (the owner-backed readers import it only with their flag ON; the #5318 probe
    whenever an owner socket exists), resolved layout-agnostically via the
    shared resolver -- plugin root first, then a walk-parents search; never a fixed
    parents[N] (project CLAUDE.md, "Plugin build restructures code paths")."""
    runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engramd_client.py")
    # Position 0 even if already present further down: an earlier insertion must not let
    # another directory win this import.
    sys.path[:] = [runtime_dir] + [p for p in sys.path if p != runtime_dir]
    import engramd_client
    return engramd_client


def _owner_active() -> bool:
    return _OWNER_RUN is not None and bool(_OWNER_RUN.get("on"))


def _owner_conn():
    """The ONE OwnerReadConnection of this fire, created lazily at first use and shared by
    all six functions (none of them closes it). Raises _ClientImportFailure when the client
    cannot be imported, and replays the recorded failure at once when the cold-start wait
    already ran out (the owner is DOWN for the rest of this fire: no more sockets)."""
    run = _OWNER_RUN
    down = run["down"]
    if down is not None:
        raise type(down)(down.kind, down.result)
    if run["conn"] is None:
        try:
            ec = _import_engramd_client()
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- any import failure is an owner failure; KeyboardInterrupt is not caught
            raise _ClientImportFailure(type(exc).__name__) from exc
        run["ec"] = ec
        run["t0"] = _mono()
        run["conn"] = ec.OwnerReadConnection(
            total_budget=OWNER_FIRE_BUDGET_S, per_call_timeout=OWNER_READ_TIMEOUT_S)
    return run["conn"]


def _is_owner_exc(exc: BaseException) -> bool:
    return isinstance(exc, _ClientImportFailure) or (
        type(exc).__name__ == "OwnerReadError" and hasattr(exc, "kind"))


def _record_owner_failure(site: str, exc: BaseException) -> bool:
    """Record an owner failure of this run: the site joins `degraded`, and the FIRST failure is
    kept whole (kind, the typed Unavailable/Rejected result, the cause CLASS name only).
    Returns True when `exc` was an owner failure; False leaves the caller to treat it as it
    always did (a sqlite3 error, a bug)."""
    if not _owner_active() or not _is_owner_exc(exc):
        return False
    run = _OWNER_RUN
    if site not in run["degraded"]:
        run["degraded"].append(site)
    if run["failure"] is None:
        if isinstance(exc, _ClientImportFailure):
            kind, result, cause = "client_import", None, (exc.args[0] if exc.args else "unknown")
        else:
            kind, result = exc.kind, getattr(exc, "result", None)
            cause = type(exc.__cause__).__name__ if exc.__cause__ is not None else None
        # #4271: the fire's owner time when the FIRST failure was recorded (None: no start time).
        elapsed_ms = None
        try:
            if run.get("t0") is not None:
                elapsed_ms = int(round((_mono() - run["t0"]) * 1000))
        except Exception:
            elapsed_ms = None
        run["failure"] = {"site": site, "kind": kind, "result": result, "cause": cause,
                          "elapsed_ms": elapsed_ms}
    return True


def _owner_note_served() -> None:
    """An owner read succeeded: from here on there is no cold-start wait."""
    if _owner_active():
        _OWNER_RUN["served"] = True


def _owner_wait_outcome(outcome: str) -> None:
    run = _OWNER_RUN
    if run is not None and run.get("wait") is not None:
        run["wait"]["outcome"] = outcome


def _owner_cold_start_wait(exc: BaseException) -> bool:
    """True iff the failed read should be retried ONCE (the owner answered `ping` within the
    bound). The wait applies only when ALL hold: the flag is ON; no owner read of this fire has
    succeeded yet; no wait ran yet; `exc` is an OwnerReadError of kind `unavailable` whose
    result carries reason "down" (nothing was listening). `Rejected` (the owner is up and
    refuses) and every other Unavailable reason (timeout, protocol, busy, ...) never wait.
    It polls `ping` every OWNER_COLD_START_POLL_S until the owner answers, OWNER_COLD_START_WAIT_S
    (or the rest of the fire budget) is spent, or the ping is refused outright; an exhausted
    bound marks the owner DOWN for the rest of the fire. OWNER_COLD_START_WAIT_S <= 0 turns the
    wait off. Never raises."""
    try:
        run = _OWNER_RUN
        if run is None or not run.get("on") or run["served"] or run["wait"] is not None:
            return False
        if not (type(exc).__name__ == "OwnerReadError" and getattr(exc, "kind", None) == "unavailable"):
            return False
        if getattr(getattr(exc, "result", None), "reason", None) != "down":
            return False
        bound = OWNER_COLD_START_WAIT_S
        ec = run["ec"]
        if not bound or bound <= 0 or ec is None:
            return False
        start = _mono()
        remaining = OWNER_FIRE_BUDGET_S - (start - run["t0"])
        deadline = start + max(0.0, min(bound, remaining))
        ready = False
        while True:
            left = OWNER_FIRE_BUDGET_S - (_mono() - run["t0"])
            if left <= 0:
                break
            until_deadline = deadline - _mono()
            if until_deadline <= 0:
                break  # the wait bound is spent: never ping past it
            try:
                res = ec.read("ping", {}, timeout=min(OWNER_PING_TIMEOUT_S, left, until_deadline),
                              socket_path=None)
            except Exception:  # noqa: BLE001 -- the wait is advisory
                break
            if isinstance(res, ec.Ok):
                ready = True
                break
            if isinstance(res, ec.Rejected):
                break  # the owner is up and refuses: waiting cannot help
            now = _mono()
            if now >= deadline:
                break
            _sleep(min(OWNER_COLD_START_POLL_S, deadline - now))
        run["wait"] = {"ms": int(round((_mono() - start) * 1000)),
                       "outcome": "served" if ready else "still_down"}
        if not ready:
            run["down"] = exc
        return ready
    except Exception:  # noqa: BLE001 -- never raises
        return False


def _owner_read(read, conn):
    """`read(conn)`: one read of the fire. The statement itself stays a literal at its call
    site (the read-template scan keys it to the calling function); this only adds the
    cold-start rule around it. On the direct path (a sqlite3 connection, no fire state) it is
    a plain call."""
    try:
        result = read(conn)
    except Exception as exc:  # noqa: BLE001 -- re-raised unless the cold-start rule retries it
        if not _owner_cold_start_wait(exc):
            raise
        try:
            result = read(conn)  # exactly ONE retry of the same statement
        except Exception:
            _owner_wait_outcome("still_down")
            raise
    _owner_note_served()
    return result


def _sanitize_owner_text(text, limit: int) -> str:
    """Each control character -> one space, then cut to `limit` characters."""
    try:
        return _OWNER_CONTROL_RE.sub(" ", str(text))[:limit]
    except Exception:
        return "<unprintable>"[:limit]


def _owner_bound_elapsed_text(f: dict) -> str:
    """#4271: thin call into the one shared formatter, with this hook's own fire budget."""
    return owner_bound_elapsed_text(f.get("result"), f.get("elapsed_ms"), OWNER_FIRE_BUDGET_S)


def _owner_failure_text(run: dict) -> str:
    """The ONE health line for a recorded owner failure: failing site, failure kind (and the
    Unavailable/Rejected reason code, the read's bound and the fire elapsed), the wait in ms when one ran, and every degraded block.
    Bounded; dynamic text is control-character-free; never SQL text, row data or a message."""
    f = run["failure"]
    detail = ""
    result = f.get("result")
    reason = getattr(result, "reason", None) if result is not None else None
    if reason:
        detail = f", reason: {_sanitize_owner_text(reason, 40)}"
    elif f["kind"] == "client_import" and f.get("cause"):
        detail = f", cause: {_sanitize_owner_text(f['cause'], 40)}"
    waited = ""
    if run.get("wait") is not None:
        waited = f"; waited {int(run['wait']['ms'])} ms for the owner socket"
    blocks = ", ".join(_OWNER_BLOCK_NAMES.get(s, s) for s in run["degraded"])
    # #3741: an owner that predates the `confidence_by_type` op answers `unknown_operation`. Decided
    # by TYPE (kind "rejected", a client `Rejected` result, its `.reason`), never by message text.
    remedy = (
        "To read the store directly meanwhile, set engramd.session_start_reads_via_owner "
        "to false in $ENGRAM_HOME/config.json."
    )
    rejected_cls = getattr(run.get("ec"), "Rejected", None)
    if (f["kind"] == "rejected" and rejected_cls is not None and isinstance(result, rejected_cls)
            and result.reason == "unknown_operation" and f["site"] == "calibration"):
        remedy = "The owner predates confidence_by_type; restart the owner."
    line = (
        f"⚠️  ENGRAM substrate health: engramd owner read failed at "
        f"{_sanitize_owner_text(f['site'], 60)} ({_sanitize_owner_text(f['kind'], 40)}{detail}{_owner_bound_elapsed_text(f)}){waited}. "
        f"Missing this fire (the read failed; it is NOT empty): {blocks}. "
        + remedy
    )
    return line[:_OWNER_NOTICE_CAP]


def _owner_wait_text(wait: dict) -> str:
    return (
        "ℹ️  ENGRAM substrate health: engramd owner was not ready at the first read; "
        f"waited {int(wait['ms'])} ms, then served"
    )


def _pending_owner_health():
    """-> (lines, stamp_key): the owner line(s) for this fire's substrate-health block.
    A recorded failure -> the failure line, shown at most once per window (the shared
    probe-notice stamp, kind `session-start-owner`), the caller stamping only AFTER the
    response was written. A wait that was served and no failure -> one informational line,
    NOT rate-limited (it happens only on a real cold start). Never raises."""
    try:
        run = _OWNER_RUN
        if run is None or not run.get("on"):
            return [], None
        if run["failure"] is not None:
            if probe_notice_due(ENGRAM_HOME, OWNER_NOTICE_KEY):
                return [_owner_failure_text(run)], OWNER_NOTICE_KEY
            return [], None
        wait = run.get("wait")
        if wait is not None and wait.get("outcome") == "served":
            return [_owner_wait_text(wait)], None
        return [], None
    except Exception:
        return [], None


def _run_session_probe(deadline: float):
    """-> (lines, restart count to store): the #5318 probe (_session_probe.py). Never raises."""
    try:
        try:
            any_flag = _import_owner_flags().any_owner_flag_on(os.path.join(ENGRAM_HOME, "config.json")) is True
        except (Exception, SystemExit):  # noqa: BLE001 -- unreadable flags read OFF, as elsewhere
            any_flag = False
        return _session_probe.probe(
            ENGRAM_HOME, deadline=deadline, mono=_mono,
            load_client=_import_engramd_client, any_owner_flag_on=any_flag)
    except Exception as exc:  # noqa: BLE001 -- advisory: never block session start
        sys.stderr.write(f"engram-session-start-hook: build probe failed: {type(exc).__name__}\n")
        return [], None


def _write_owner_stderr_lines() -> None:
    """The per-run stderr lines (every run, class/kind and site only): a failed flag helper,
    and the first owner failure. Never raises."""
    try:
        line = _owner_flags_failure_line()
        if line is not None:
            sys.stderr.write(line + "\n")
        run = _OWNER_RUN
        if run is not None and run.get("failure") is not None:
            f = run["failure"]
            sys.stderr.write(
                f"engram-session-start-hook: owner read failed: "
                f"{_sanitize_owner_text(f['kind'], 40)} at {_sanitize_owner_text(f['site'], 60)}"
                f"{_owner_bound_elapsed_text(f)}\n"[:300])
        sys.stderr.flush()
    except Exception:
        pass


# Module-scope emitter resolve+insert (gh#2570 §1): probes for
# engram_log_emitter.py specifically, distinct from the engram_client.py
# sentinel the resolve_runtime_dir calls below use for the stats-import call sites --
# one call per module actually imported. Replaces the bare
# sys.path.insert(0, ENGRAM_HOME) this hook's emit site used to do (same
# shadowing risk #2570 documents for the sibling hooks: a stale scatter copy
# of engram_log_emitter.py in ENGRAM_HOME would otherwise be imported ahead
# of the plugin's live copy).
_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_log_emitter.py")
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

# alpha #2574 WS3: separate resolver for engram_telemetry_store.py -- per
# _hooklib.resolve_runtime_dir's own docstring, "one call per module you
# actually import; do not collapse two different imports onto one sentinel
# just because they happen to live in the same directory today" (gh#2570).
_TELEMETRY_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_telemetry_store.py")
if _TELEMETRY_RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _TELEMETRY_RUNTIME_DIR)
try:
    from engram_telemetry_store import write_telemetry_record
except Exception:
    def write_telemetry_record(manifest_id, event_type, fields=None):  # pragma: no cover -- import-failure fallback
        return False

# #4843: own resolver call for engram_snapshot_backlog.py (gh#2570: one call per module
# imported; never a fixed parents[N] path -- the plugin build flattens hooks/claude/* to
# hooks/*). An import failure is kept and reported as an "unreadable" line, never silent.
_BACKLOG_IMPORT_ERROR = None
try:
    _BACKLOG_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_snapshot_backlog.py")
    if _BACKLOG_RUNTIME_DIR not in sys.path:
        sys.path.insert(0, _BACKLOG_RUNTIME_DIR)
    from engram_snapshot_backlog import read_backlog as _read_snapshot_backlog
except Exception as _backlog_exc:  # noqa: BLE001
    _read_snapshot_backlog = None
    _BACKLOG_IMPORT_ERROR = _backlog_exc

# #3142: own resolver call for engram_vec_probe.py (gh#2570). A tree without the module
# must still start; _check_vec then reports "unknown".
try:
    _VEC_PROBE_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_vec_probe.py")
    if _VEC_PROBE_RUNTIME_DIR not in sys.path:
        sys.path.insert(0, _VEC_PROBE_RUNTIME_DIR)
    from engram_vec_probe import probe_vec as _probe_vec
except Exception:  # noqa: BLE001
    _probe_vec = None

# alpha #2574 WS3: this hook's TRIGGER-ENTRY site literal (participation
# manifest_id) for engram.telemetry.reached -- see main()'s first line.
_MAIN_MANIFEST_ID = "hooks/claude/engram-session-start-hook.py:main"
_HOOK_FIRE_SITE = "session-start-hook.hook_fire"

try:
    from _hooklib import is_own_server_py_running as _is_own_server_py_running_impl
    _HOOKLIB_OK = True
except Exception:
    _HOOKLIB_OK = False


def _record_engram_home() -> None:
    """#3863 PR 5 (R3): record this seat's resolved ENGRAM home in its login-home
    registry entry so viz discovery and the ACL tool find a non-default home.
    Prints nothing (hook stdout is the context channel) and never raises."""
    try:
        _dir = resolve_runtime_dir(ENGRAM_HOME, "engram_home_registry.py")
        if _dir not in sys.path:
            sys.path.insert(0, _dir)
        from engram_home_registry import write_entry
        write_entry(ENGRAM_HOME)
    except Exception:
        pass


def _tighten_engram_home() -> None:
    """#4445: make the ENGRAM data home owner-only (ACL-aware), once per session, so a
    loose child created since the last session is caught. Never raises. Hook stdout is
    the context channel, so it writes ONE bounded line to stderr (counts only, never paths),
    only when something changed or a path could not be tightened (so a loose home is visible)."""
    try:
        _dir = resolve_runtime_dir(ENGRAM_HOME, "engram_home_perms.py")
        if _dir not in sys.path:
            sys.path.insert(0, _dir)
        from engram_home_perms import tighten_data_home
        res = tighten_data_home(ENGRAM_HOME)
        if res.changed and res.errors:
            print(
                f"[engram] data home permissions: {len(res.changed)} path(s) tightened, "
                f"{len(res.errors)} could not be tightened",
                file=sys.stderr,
            )
        elif res.changed:
            print(
                f"[engram] data home permissions tightened: {len(res.changed)} path(s)",
                file=sys.stderr,
            )
        elif res.errors:
            print(
                f"[engram] data home permissions: {len(res.errors)} path(s) could not be tightened",
                file=sys.stderr,
            )
    except Exception:
        pass


def _runtime_platform() -> str | None:
    """Return the baked plugin platform name when available.

    Plugin builds write platform.json at the runtime root. Source-tree/dev
    execution generally has no platform.json, so return None there. The
    probe is advisory; malformed or unreadable files are treated as unknown.
    """
    try:
        hook_dir = os.path.dirname(os.path.abspath(__file__))
        runtime_dir = os.path.dirname(hook_dir)
        platform_path = os.path.join(runtime_dir, "platform.json")
        with open_regular_text(platform_path, encoding="utf-8") as f:
            data = json.load(f)
        platform = data.get("platform")
        return platform if isinstance(platform, str) else None
    except Exception:
        return None


def _startup_mcp_health_probe_allowed() -> bool:
    """Whether SessionStart can run a reliable process-level MCP probe.

    Claude plugin installs run hooks and the MCP server from the same plugin
    runtime, so the historical pgrep-by-server.py-path check remains useful.

    Codex is different: hooks can execute from a plugin cache while MCP starts
    from the marketplace plugin path, and Codex may lazily start MCP only on
    first tool use. At SessionStart that makes "no matching process" ambiguous
    rather than evidence of failure. Match the #344 surface-daemon precedent:
    do not emit startup false alarms; let use-time MCP failure surface if it
    actually occurs.
    """
    platform = _runtime_platform()
    if platform == "codex":
        return False

    # A baked non-Codex platform profile is stronger evidence than ambient
    # environment variables. Preserve Claude's same-runtime pgrep warning even
    # if a user shell happens to export CODEX_PLUGIN_ROOT.
    if platform is not None:
        return True

    # When the Codex plugin-root variable is present but platform.json is absent
    # (older/dev bundles), the hook/runtime relationship is still ambiguous.
    if os.environ.get("CODEX_PLUGIN_ROOT"):
        return False

    return True


def _resolve_mcp_server_path(engram_home: str) -> str:
    """Resolve the MCP server.py path for process-existence check.

    Priority order:
      1. Hook-colocated server.py (works for BOTH install paths —
         scatter copies bootstrap.py + server.py + hooks together into
         ~/.engram/ (under $ENGRAM_HOME); plugin assembles them together at <plugin>/).
         This is the only candidate that works in plugin install — the
         MCP server runs from the plugin tree, not from ENGRAM_HOME.
      2. $ENGRAM_HOME/server.py (legacy scatter-install pattern in case
         hooks were copied separately or the colocation is unusual)
      3. ~/engram/src/engram/server.py, else ~/engram-alpha/src/engram/server.py (live-source
         dev fallback; engram is the default name, engram-alpha the accepted old one)
    """
    # Hook lives at <runtime-dir>/hooks/engram-session-start-hook.py,
    # server.py lives at <runtime-dir>/server.py.
    hook_dir = os.path.dirname(os.path.abspath(__file__))
    runtime_dir = os.path.dirname(hook_dir)
    colocated = os.path.join(runtime_dir, "server.py")
    if os.path.exists(colocated):
        return colocated
    candidate = os.path.join(engram_home, "server.py")
    if os.path.exists(candidate):
        return candidate
    return pick_checkout("/src/engram/server.py") or os.path.expanduser("~/engram/src/engram/server.py")


def _check_mcp_health(engram_home: str) -> tuple[bool | None, str | None]:
    """Check whether the ENGRAM MCP server process is running.

    Uses pgrep -f to search for the resolved server.py path in process
    command lines only when the current platform has a reliable hook/server
    path relationship. Hard timeout of 1s. This is a pure function of the
    pgrep outcome; the source-dependent downgrade of a miss and the
    stale-marker note live in main() (#3202).

    Tri-state result (see #1754, #3202):
        True  — server process found (pgrep rc 0), or the platform defers
                startup probing.
        False — pgrep completed with rc 1 (no match). The caller decides
                whether that is evidence (compact/clear) or a launch race
                (startup/resume).
        None  — the probe was INDETERMINATE and is never evidence of
                absence: pgrep timed out ("pgrep timed out"), exited with
                an error rc >= 2 ("pgrep error (exit N)"), or the probe
                itself raised ("probe error (<ExceptionTypeName>)"). The
                per-prompt write-tool marker check confirms real liveness
                on the first prompt.

    Returns:
        (status, reason): status per the tri-state above; reason is a
                          human string for the False / None cases, else None.
    """
    if not _startup_mcp_health_probe_allowed():
        return True, None

    try:
        server_path = _resolve_mcp_server_path(engram_home)
        # #2029 inventory: could this match the invoking process? No -- a
        # SessionStart hook's own argv never contains a "server.py" path.
        # Could it match a co-tenant's process? No -- server_path is this
        # agent's own resolved absolute path (per-home), so a co-tenant's
        # equivalent process carries a different absolute-path string.
        result = subprocess.run(
            ["pgrep", "-f", server_path],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.returncode == 0:
            return True, None
        if result.returncode == 1:
            return False, "no engram server process found"
        # rc >= 2 (or negative): pgrep itself failed -- not a "no match".
        return None, f"pgrep error (exit {result.returncode})"
    except subprocess.TimeoutExpired:
        # Indeterminate, NOT absent: the probe never completed (busy box at
        # cold start). Signal the third state so the caller renders a soft
        # informational "unknown" line instead of a false OFFLINE alarm
        # (#1754, #3202).
        return None, "pgrep timed out"
    except Exception as exc:
        # #3202: a probe that raised is unknown, not up -- fail-open to True
        # hid real probe failures. Still never blocks session start.
        return None, f"probe error ({type(exc).__name__})"


def _dead_marker_pid(engram_home: str) -> int | None:
    """Return the PID named by mcp-tools-ready.json iff that PID is dead.

    Best-effort, no subprocess (the hook runs under a tight harness kill).
    Any problem -- absent/unreadable/invalid marker, pid <= 0, a live PID,
    EPERM (exists, not ours) -- returns None.
    """
    try:
        with open_regular_text(os.path.join(engram_home, "mcp-tools-ready.json")) as f:
            pid = json.load(f).get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            return None
        return None
    except Exception:
        return None


def _is_any_server_py_running() -> bool:
    """Return True if THIS agent's own server.py process is running (pgrep
    secondary check) -- scoped, not a bare "server.py" substring match.

    Used by _check_mcp_write_tool_marker to distinguish a truly dead server
    from a post-restart race where the marker PID is stale but the server is
    alive. Delegates to the shared, path-scoped _hooklib.is_own_server_py_running
    (see its docstring for the unscoped-pgrep regression this replaced --
    PR #1839's colleague review) -- an unscoped `pgrep -f server.py`
    matches every agent's own server process on a host shared by several agents,
    permanently reporting healthy. Best-effort: returns False on any error,
    including a failed _hooklib import, so the caller degrades to the
    conservative (unhealthy) path rather than a false positive.
    """
    if not _HOOKLIB_OK:
        return False
    return _is_own_server_py_running_impl(ENGRAM_HOME)


def _check_mcp_write_tool_marker(engram_home: str) -> tuple[bool, str | None]:
    """Check whether the MCP server wrote its initialization-complete marker.

    Two-signal check: process existence (pgrep, done by _check_mcp_health) PLUS
    initialization-complete evidence (marker file with PID that's still running).
    Only call this when _check_mcp_health already returned ok=True.

    Known ceiling: the marker attests "init complete + about to serve," not
    "serving." A hang inside mcp.run()'s serve-setup would still false-confirm.
    The probe cleanly detects the slow-import blocking class (server started
    but blocked before mcp.run(), causing a connect-timeout in the client).

    Uses os.kill(pid, 0) — zero-signal, just tests whether the PID is alive.
    EPERM means the process exists (we lack signal permission) — treat as ok.

    Returns:
        (True, None) if marker exists and its PID is still running, or if
                     the probe is deferred on this platform, or on any error.
        (True, note) if a dead marker PID is offset by a live server.py found
                     via the secondary check -- healthy, but not silent (see
                     _check_mcp_write_tool_marker's sibling in
                     engram-surface-hook.py, the version actually called at
                     runtime, for why: PR #1839's colleague review).
        (False, reason) if marker is absent or its PID is no longer running
                     AND no other server.py process is found.
    """
    if not _startup_mcp_health_probe_allowed():
        return True, None
    import errno as _errno
    try:
        marker_path = os.path.join(engram_home, "mcp-tools-ready.json")
        if not os.path.exists(marker_path):
            return False, "mcp-tools-ready.json absent (server may not have completed initialization)"
        with open_regular_text(marker_path) as f:
            data = json.load(f)
        pid = int(data.get("pid", 0))
        if not pid:
            return False, "mcp-tools-ready.json has no valid pid field"
        try:
            os.kill(pid, 0)
            return True, None  # PID is running
        except OSError as e:
            if e.errno == _errno.EPERM:
                return True, None  # exists, no permission to signal — still running
            # Marker PID is dead — server may have restarted and not yet refreshed
            # the marker (race between restart and this hook). Secondary check: is
            # any server.py actually running right now?
            if _is_any_server_py_running():
                # A live server.py found — stale marker, not a dead server.
                # Return healthy WITH a note (not silent — see docstring).
                return True, f"marker stale (PID {pid} no longer running); live server found"
            return False, f"mcp-tools-ready.json stale (server PID {pid} no longer running)"
    except Exception:
        return True, None  # advisory — never block session start


def _backup_push_health_line(engram_home: str):
    """One bounded line when the snapshot worker's last off-disk push was not ok (#4205).

    Reads $ENGRAM_HOME/backup-push-status.json. Missing file or result "ok" -> None
    (a pre-fix seat is not a false alarm). A malformed file is loud, not fatal."""
    path = os.path.join(engram_home, "backup-push-status.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        return "⚠️  ENGRAM off-disk backup: status file unreadable"
    result = st.get("result")
    if result in ("ok", "no-remote"):  # no remote is a configuration state, not a failure
        return None
    since = st.get("last_success_utc") or "never"
    tail = " ".join(str(st.get("stderr_tail") or "").split())[-120:]
    return (
        f"⚠️  ENGRAM off-disk backup: {str(result)[:20]} since {str(since)[:30]}; "
        f"ahead {st.get('ahead')} behind {st.get('behind')}; {tail}"
    )


_CONFIG_MISSING_LINE = (
    "⚠️  ENGRAM substrate health: config.json is missing while knowledge.db exists; "
    "ENGRAM tools refuse until it is restored from a backup you choose "
    "(see the tool error for candidates)."
)


def _config_missing_health_line(engram_home: str):
    """One loud line when knowledge.db exists and config.json does not (#4705, C9).

    Two existence checks, no store open: the hook only reports, it never writes and never exits
    non-zero for this. The tools refuse in that state (the tool error names the backup candidates)
    and auto-surface returns nothing, so without this line the user would only meet it as a failing
    tool call. An OSError on either check reads as "nothing to report" (advisory probe)."""
    try:
        if os.path.lexists(os.path.join(engram_home, "knowledge.db")) and not os.path.lexists(
            os.path.join(engram_home, "config.json")
        ):
            return _CONFIG_MISSING_LINE
    except OSError:
        pass
    return None


def _check_snapshot_backlog(engram_home: str) -> tuple[str, str | None]:
    """#4843: (status, line) for the snapshot worker's pending queue.

    status is "ok" | "backlog" | "set_aside" | "unreadable" (#4960 added set_aside). The returned
    text is every line the reader gives, newline-joined (a backlog line and a set-aside line can
    both be present); the caller indents each. An unavailable reader or any exception
    is "unreadable" with its class named: a failed read is never reported as healthy.
    """
    if _read_snapshot_backlog is None:
        _cls = type(_BACKLOG_IMPORT_ERROR).__name__
        return "unreadable", (
            "Snapshot commits: queue could not be read "
            f"(reader unavailable: {_cls})")
    try:
        _r = _read_snapshot_backlog(engram_home)
        _lines = _r.get("lines") or ([_r["line"]] if _r.get("line") else [])
        return _r["status"], ("\n".join(_lines) if _lines else None)
    except Exception as _exc:  # noqa: BLE001
        return "unreadable", (
            "Snapshot commits: queue could not be read "
            f"({type(_exc).__name__}: {_exc})")[:300]


def _check_backup_staleness(engram_home: str) -> tuple[bool, str | None]:
    """Check whether knowledge.sql is reasonably current relative to knowledge.db.

    Compares mtime of knowledge.db against mtime of knowledge.sql.  When the
    DB has been written more recently than the SQL dump by more than the
    configured threshold, the git backup is stale and the agent should be
    nudged to run engram-nap or engram-sleep.

    Returns:
        (True, None) if the backup is current, knowledge.db is absent (nothing
                     to back up yet), or any OSError is encountered (fail-open
                     — advisory probe, must never block session start).
        (False, reason) if knowledge.sql is absent or the gap exceeds the
                        configured threshold.
    """
    try:
        db_path = os.path.join(engram_home, "knowledge.db")
        sql_path = os.path.join(engram_home, "knowledge.sql")

        if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
            # No DB yet (or an empty shell left by sqlite3.connect) — nothing to back up.
            return True, None

        if not os.path.exists(sql_path):
            # sql absent — only meaningful if the DB has actual nodes to back up.
            # A freshly bootstrapped empty schema (no nodes) doesn't need a backup yet.
            # #3735: with the owner flag ON this count -- the only store read of this
            # function; the mtime comparison below is a file stat -- goes through the fire's
            # owner connection (never closed here). #3735 fix B: the direct path opens through
            # connect_regular_ro (read-only, FIFO-safe) like every other opener in this hook.
            _owner = _owner_active()
            try:
                _conn = _owner_conn() if _owner else connect_regular_ro(db_path, timeout=1.0)
                try:
                    _count = _owner_read(
                        lambda c: c.execute("SELECT count(*) FROM nodes").fetchone()[0], _conn)
                finally:
                    if not _owner:
                        _conn.close()
            except Exception as _exc:
                _record_owner_failure("_check_backup_staleness", _exc)
                _count = 0
            if _count == 0:
                return True, None
            return False, "knowledge.sql not found — git backup not initialized"

        db_mtime = os.path.getmtime(db_path)
        sql_mtime = os.path.getmtime(sql_path)
        stale_seconds = db_mtime - sql_mtime

        # Read threshold from config; default 2 hours.
        threshold_hours = 2.0
        try:
            config_path = os.path.join(engram_home, "config.json")
            with open_regular_text(config_path) as _f:
                _cfg = json.load(_f)
            threshold_hours = float(
                _cfg.get("backup", {}).get("stale_threshold_hours", 2.0)
            )
        except Exception:
            pass  # use default

        if stale_seconds > threshold_hours * 3600:
            stale_hours = stale_seconds / 3600
            return (
                False,
                f"knowledge.sql is {stale_hours:.0f}h stale "
                f"(knowledge.db newer than last backup)",
            )

        return True, None
    except OSError:
        return True, None  # advisory — never block session start


def _check_embedding_restore_flag(engram_home: str) -> tuple[bool | None, str | None]:
    """Check the embedding restore-completeness flag (#3075 C5 round 2,
    Borges's design ruling).

    Reads the embedding_restore_state singleton row directly via a
    read-only SQLite connection — this hook process never imports
    engram_core; duplicated by value from engram-surface-hook.py's own
    identically-named function (same cross-process-boundary precedent this
    file's sibling hook already follows — see that function's docstring for
    the full rationale) and from engram_core.py's server-side
    _get_embedding_restore_flag.

    Owner flag OFF (the direct read): returns (True, None) when the restore
    flag is unset/clear, the DB is absent, or the table doesn't exist yet (a
    DB that predates this feature) — the latter two healthy BY DESIGN
    (nothing to restore). That "healthy by design" is flag-OFF ONLY.

    Owner flag ON (#3735, Borges's ruling on PR #3746): a table the owner
    dropped at startup is refused as `refused_at_load` (detail: the original
    reason; since #3753 -- before that it was `unregistered_template`), and the
    result is UNKNOWN — (None, "OwnerReadError: ...refused_at_load...") — by
    design, NOT healthy: this hook does not branch on the reason, and an empty
    registry (`unregistered_template`, a real outage) is UNKNOWN too, so a
    merely absent table is still not reported healthy. The ON/OFF divergence is
    accepted and pinned by tests/test_session_start_owner_read_3735.py.

    Returns (None, "<ExcType>: <message>") — UNKNOWN (#3521) — on any other
    read failure (not a database, locked, a queried column missing, any other
    exception). Still never raises and never blocks session start, but no
    longer reports healthy for a state it could not read; the caller renders
    one bounded line (once per session, so no rate limit is needed).

    Returns (False, message) when the flag IS SET — message names the
    count, cause, and remedy.
    """
    db_path = os.path.join(engram_home, "knowledge.db")
    # #3735 (D10): with the owner flag ON the local store file is NOT consulted -- the store
    # belongs to the owner, and a store this process cannot see is still read through it.
    owner = _owner_active()
    if not owner and not os.path.exists(db_path):
        return True, None
    conn = None
    try:
        conn = _owner_conn() if owner else connect_regular_ro(db_path, timeout=1.0)
        row = _owner_read(lambda c: c.execute(
            "SELECT not_fully_restored, null_count, cause FROM "
            "embedding_restore_state WHERE singleton_key = 1"
        ).fetchone(), conn)
        if not row or not row[0]:
            return True, None
        null_count, cause = row[1], row[2]
        if cause and cause.startswith("detection-failed"):
            # ROUND 4 (Borges's colleague pass, PR#3076 finding A):
            # null_count=-1 here is a SENTINEL — detection itself raised,
            # so the real count is unknown, not zero. A distinct message
            # avoids a nonsensical "-1 node(s) lack embeddings" line.
            return False, (
                f"restore-completeness state UNKNOWN ({cause}) — recall "
                f"may be degraded"
            )
        return False, (
            f"{null_count} node(s) lack embeddings (cause: {cause}) — "
            f"recall degraded/blocked for these nodes"
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return True, None  # table doesn't exist yet (pre-feature DB) — healthy by design (flag OFF; under flag ON the owner refuses the dropped template -> UNKNOWN)
        # #3521: locked database / missing queried column / I/O error are also
        # OperationalError but are NOT "nothing to restore" — UNKNOWN.
        return None, f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        # #3521: never raises, never blocks session start, but cannot report
        # healthy for a state it could not read. #3735: an OWNER failure to serve the
        # statement is this same UNKNOWN (never "healthy": it is not a sqlite3 "no such
        # table"), and is recorded for the one owner notice.
        _record_owner_failure("_check_embedding_restore_flag", exc)
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None and not owner:
            try:
                conn.close()
            except Exception:
                pass


def _check_json1(connect=None) -> tuple[str, str | None]:
    """Probe SQLite JSON1 (`json_each`) on a FRESH in-memory connection (#3327).

    After #3326, `engram_core.generalization_chain` hydrates through
    `IN (SELECT value FROM json_each(?))`. On a SQLite built without JSON1 it
    raises, and the lesson tripwire hook (never-blocks contract) turns that
    into a silently absent "[triggered principles]" section -- and the
    tripwire's own query (`load_tripwires`, json_extract) is JSON1 too, so on
    such a build ALL lesson tripwires go silent, not only that section. This
    probe makes that case a NAMED health line.

    Three-state result (same shape as _check_viz_server_health):
        ("ok", None)          -- `SELECT count(*) FROM json_each('[1,2]')`
                                 returned exactly 2 (a positive control: the
                                 probe saw rows, not merely "did not raise").
                                 Silent.
        ("missing", reason)   -- the query raised sqlite3.OperationalError
                                 whose text says json_each / a JSON function
                                 is unavailable ("no such table: json_each",
                                 "no such function: json_..."). `reason`
                                 names the Python and SQLite versions probed.
        ("unknown", reason)   -- ANY other outcome: another exception, a
                                 connect failure, an unexpected row. Never
                                 reported as ok.

    Coverage bound: this probes the SQLite of the interpreter running THIS
    hook, not necessarily the MCP server's or the surface hook's.

    Never touches knowledge.db or ENGRAM_HOME; never raises (advisory).
    `connect` is an injectable connection factory for tests.
    """
    versions = (
        f"Python {sys.version_info.major}.{sys.version_info.minor}"
        f".{sys.version_info.micro}, SQLite {sqlite3.sqlite_version}"
    )
    conn = None
    try:
        if connect is None:
            connect = sqlite3.connect
        conn = connect(":memory:")
        try:
            row = conn.execute("SELECT count(*) FROM json_each('[1,2]')").fetchone()
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "json" in text and (
                "no such table" in text or "no such function" in text
            ):
                return "missing", f"{versions}: {str(exc)[:80]}"
            return "unknown", f"probe error: {str(exc)[:80]}"
        count = row[0] if row else None
        if count == 2:
            return "ok", None
        return "unknown", f"unexpected json_each row count: {str(count)[:40]}"
    except Exception as exc:  # advisory -- must never break session start
        return "unknown", f"{type(exc).__name__}: {str(exc)[:80]}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _check_vec() -> tuple[str, str | None]:
    """Can the sqlite-vec backend load in this interpreter (#3142)?

    This hook runs under the same venv Python as the MCP server. Returns
    ("ok", None), ("off", cause) or ("unknown", reason); never raises and
    never touches knowledge.db.
    """
    if _probe_vec is None:
        return "unknown", "probe module not available"
    try:
        status, reason = _probe_vec()
    except Exception as exc:  # advisory -- must never break session start
        return "unknown", type(exc).__name__
    if status == "ok":
        return "ok", None
    if status in ("no_loader", "no_module", "load_failed"):
        return "off", reason
    return "unknown", reason


# ── Viz-server health probe (#2783) ─────────────────────────────────────────
# The MCP probe above is deliberately tri-state (#1754); the viz server needs
# a REQUIRED fourth state -- see _check_viz_server_health's docstring for why
# "not-configured" is a correct, common-case verdict rather than a degraded
# one, and must not be folded into "down" or omitted.

_VIZ_LAUNCHD_LABEL = "com.engram.viz-server"
_VIZ_SYSTEMD_UNIT = "engram-viz-user.service"


def _viz_supervision_layer() -> str:
    """Which OS-level service supervisor (if any) this platform offers for
    reading per-account viz-server registration state.

    Analogous in STYLE to _startup_mcp_health_probe_allowed (short, commented,
    returns a simple discriminator) but a genuinely different AXIS: that
    function distinguishes Claude-plugin vs Codex runtime relationships (does
    this hook's own runtime share a process boundary with the MCP server?);
    this one distinguishes which OS this seat runs on, because the viz
    server's supervision layer is macOS-launchd vs Linux-systemd -- not a
    Claude-vs-Codex question at all (#2783).

    Returns "launchd" (macOS), "systemd" (Linux -- systemd-user-bus
    availability itself is re-checked inside _check_viz_health_systemd,
    since a Linux box can have the binary but no usable user bus), or "none"
    (anything else, e.g. Windows). A platform this function cannot place
    NEVER escalates to "indeterminate": no supervision layer to ask is
    exactly what "not-configured" means, not an unexpected error.
    """
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform.startswith("linux"):
        return "systemd"
    return "none"


def _viz_plist_stale_reason() -> str | None:
    """Best-effort enrichment for the "down" reason: does the installed
    LaunchAgent plist still reference the pre-#2555 `viz_server.py` script
    entrypoint (removed by e69ba53a, #2562) instead of the current
    `-m viz.server` module invocation?

    This is facet-2 territory (#2783's own secondary facet) and deliberately
    NOT a detection path of its own -- a stale plist already shows up as
    "down" via the launchctl registered-but-not-running signal in
    _check_viz_health_launchd; this helper only makes that "down" reason
    LOUD and actionable, per the issue's own observation that facet 1 can
    close facet 2 simply by reporting the stale state loudly. It never
    repairs anything (no write to the plist, no launchctl mutation) --
    matches the probe-only posture of #198 and every other _check_* helper
    in this file.

    Returns None on any error, missing plutil, or a missing/non-stale plist
    -- silently omits the hint rather than raising or changing the caller's
    state.
    """
    try:
        plist_path = os.path.expanduser(
            f"~/Library/LaunchAgents/{_VIZ_LAUNCHD_LABEL}.plist"
        )
        if not os.path.exists(plist_path):
            return None
        result = subprocess.run(
            ["plutil", "-p", plist_path],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.returncode != 0:
            return None
        if "viz_server.py" in result.stdout and "viz.server" not in result.stdout:
            return (
                "plist references removed viz_server.py entrypoint — "
                "run tools/operator-setup-viz.sh to refresh"
            )
        return None
    except Exception:
        return None


def _check_viz_health_launchd() -> tuple[str, str | None]:
    """macOS supervision-layer probe for the viz server.

    Never probes the network port (see _check_viz_server_health's docstring
    for why); asks launchd directly whether THIS account has a
    "com.engram.viz-server" job registered, and whether it is currently
    running. `launchctl list <label>` (the single-label form, not the bare
    `launchctl list | grep` pipe) is used deliberately: it exits nonzero when
    no such label is registered for this account (measured live: exit 113,
    "Could not find service ... in domain for port"), so "registered" vs
    "not registered" is a return-code check rather than a grep-match check,
    and when registered it prints a structured (NeXTSTEP-plist-style, not
    JSON) key/value block with a "PID" key present only while the job is
    actually running (measured live against a real, currently-not-running
    com.engram.* LaunchAgent).

    Returns:
        ("up", None) — label registered AND a PID key is present (running).
        ("down", reason) — label registered but no PID key (not currently
            running); reason includes LastExitStatus when parseable, plus a
            facet-2 stale-plist hint when detected (see
            _viz_plist_stale_reason).
        ("not-configured", None) — launchctl returned nonzero: no
            LaunchAgent registered under this label for this account. The
            common, correct verdict for most of the fleet (#2783) -- NOT an
            error.
        ("indeterminate", reason) — the probe itself timed out or raised an
            unexpected exception. Never silently "up" -- see
            _check_viz_server_health's docstring for why this probe's
            exception-handling posture deliberately differs from
            _check_mcp_health's.
    """
    try:
        result = subprocess.run(
            ["launchctl", "list", _VIZ_LAUNCHD_LABEL],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.returncode != 0:
            return "not-configured", None

        stdout = result.stdout
        if re.search(r'"PID"\s*=\s*\d+;', stdout):
            return "up", None

        exit_match = re.search(r'"LastExitStatus"\s*=\s*(-?\d+);', stdout)
        reason = (
            f"launchd job registered but not running (last exit status {exit_match.group(1)})"
            if exit_match
            else "launchd job registered but not running"
        )
        stale_hint = _viz_plist_stale_reason()
        if stale_hint:
            reason = f"{reason}; {stale_hint}"
        return "down", reason
    except subprocess.TimeoutExpired:
        return "indeterminate", "launchctl list timed out"
    except Exception as exc:
        return "indeterminate", f"launchctl probe failed unexpectedly: {exc}"


def _check_viz_health_systemd() -> tuple[str, str | None]:
    """Linux supervision-layer probe for the viz server.

    Checks the ONE per-seat systemd-user unit this repo actually ships
    (templates/engram-viz-user.service.template, installed by
    tools/operator-setup-viz.sh to
    ~/.config/systemd/user/engram-viz-user.service) -- not an invented name.

    Three-step, so "no unit installed" and "bus unreachable" are never
    conflated into the same silent verdict (#2795 colleague review,
    demonstrated live on a real fleet seat rather than reasoned): first
    confirm systemd exists on this box at all (_shutil.which -- unchanged
    from before); then check the unit FILE's existence directly on disk --
    this needs no bus round-trip at all, mirroring how the launchd branch's
    stale-plist enrichment already checks a plist file's existence rather
    than a launchctl round-trip (see _viz_plist_stale_reason); only once the
    file is confirmed present do we ask whether this account has a usable
    systemd-user bus. A Linux account can have the unit file on disk
    (installed in a richer, interactive session at operator-setup-viz.sh
    time) and still have no reachable user bus at hook-invocation time --
    measured live on a real seat: XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS
    both unset, both bus-availability calls below exit 1 with "Failed to
    connect to bus: No medium found", while the SYSTEM bus (no --user) on
    that same seat works fine, and genuine per-seat units sat on disk under
    ~/.config/systemd/user/ needing no bus to see. That case used to
    collapse into "not-configured" (silent) when the true state was "cannot
    tell" -- exactly the failure mode this probe exists to prevent, one
    layer down from where #2783 first drew the up/down/indeterminate/
    not-configured line.

    Returns:
        ("up", None) — unit file present, user bus reachable, unit loaded
            and ActiveState=active.
        ("down", reason) — unit file present, user bus reachable, unit
            loaded (LoadState != "not-found") but not active.
        ("not-configured", None) — no systemd on this box at all, OR no
            engram-viz-user.service unit FILE installed at
            ~/.config/systemd/user/. The common, correct verdict for most
            of the fleet (#2783) -- NOT an error.
        ("indeterminate", reason) — the unit FILE is present but the
            systemd-user bus is unreachable (reason names
            XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS as the likely cause --
            the actionable diagnostic that surfaced this fix), or the probe
            timed out, or an unexpected exception occurred while the bus
            itself was confirmed usable. Never "not-configured" once a unit
            file genuinely exists -- an inconclusive probe is not evidence
            of absence.
    """
    import shutil as _shutil

    if not _shutil.which("systemctl"):
        # No systemd on this Linux box at all -- no supervision layer to
        # probe, not an error.
        return "not-configured", None

    unit_path = os.path.expanduser(f"~/.config/systemd/user/{_VIZ_SYSTEMD_UNIT}")
    if not os.path.exists(unit_path):
        # No per-seat unit FILE installed for this account -- genuinely
        # nothing to check. This needs no bus round-trip, unlike everything
        # below; deciding "not-configured" here never depends on whether the
        # user bus happens to be reachable right now.
        return "not-configured", None

    try:
        bus_check = subprocess.run(
            ["systemctl", "--user", "--quiet", "is-system-running"],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if bus_check.returncode != 0:
            bus_check = subprocess.run(
                ["systemctl", "--user", "--quiet", "status", "default.target"],
                capture_output=True,
                text=True,
                timeout=1,
            )
        if bus_check.returncode != 0:
            # The unit FILE exists but we cannot reach the user bus to ask
            # systemd about its state -- "cannot tell", never "nothing
            # installed". See the docstring above for the measured
            # XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS root cause.
            return (
                "indeterminate",
                "systemd user bus unreachable — XDG_RUNTIME_DIR/"
                "DBUS_SESSION_BUS_ADDRESS unset?",
            )

        result = subprocess.run(
            [
                "systemctl", "--user", "show",
                "-p", "LoadState,ActiveState",
                "--no-pager", _VIZ_SYSTEMD_UNIT,
            ],
            capture_output=True,
            text=True,
            timeout=1,
        )
        if result.returncode != 0:
            return "indeterminate", "systemctl --user show failed unexpectedly"

        props = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        load_state = props.get("LoadState", "")
        active_state = props.get("ActiveState", "")

        if load_state == "not-found":
            return "not-configured", None
        if active_state == "active":
            return "up", None
        return (
            "down",
            f"systemd unit {_VIZ_SYSTEMD_UNIT} loaded but {active_state or 'inactive'}",
        )
    except subprocess.TimeoutExpired:
        return "indeterminate", "systemctl --user probe timed out"
    except Exception as exc:
        return "indeterminate", f"systemctl probe failed unexpectedly: {exc}"


def _check_viz_server_health(engram_home: str) -> tuple[str, str | None]:
    """Check whether the ENGRAM viz server (health dashboard, canonically
    port 5001) is actually running -- mirrors _check_mcp_health's tri-state
    pattern (#1754) but with a REQUIRED fourth state (#2783).

    Four-state result:
        "up"             — a per-seat service definition exists for this
                            account AND the job is currently running. Silent
                            (matches #198's silent-when-healthy convention).
        "down"           — a per-seat service definition exists for this
                            account but the job is confirmed NOT running.
                            Hard alarm, same posture as the MCP OFFLINE case
                            -- this seat expects viz and it silently isn't
                            there.
        "indeterminate"  — the probe itself could not get a clear answer
                            (unexpected error, timeout). Soft note, never a
                            hard alarm -- same reasoning as the MCP `None`
                            case (#1754): an inconclusive probe is not
                            evidence of absence.
        "not-configured" — no per-seat service definition exists for this
                            account. Silent, same as "up" -- and this is NOT
                            a degenerate/error case, it is the CORRECT,
                            common-case verdict for the MAJORITY of the
                            fleet: a shared multi-tenant viz server with no
                            per-seat unit, or a seat riding another
                            account's live process with no LaunchAgent/
                            systemd unit of its own. Measured 2026-09-09
                            across 3 real seats: 1 macOS per-seat-LaunchAgent
                            seat (up/down applies), 2 seats with no per-seat
                            unit at all (not-configured, correctly silent).
                            Collapsing this into "down", or omitting it
                            entirely, makes the probe cry wolf on most of the
                            fleet -- exactly the failure mode #2783 exists to
                            prevent.

    NEVER probes the network port (127.0.0.1:5001) directly: loopback is not
    per-user namespaced, so on a host where ANY account runs a viz server,
    every other account's curl reaches THAT instance and gets 200 --
    indistinguishable from "my own service is healthy" (measured directly on
    the filing agent's host: two different accounts' curls returned 200 from
    the SAME process, and one of those accounts has no viz service of its
    own at all). Always probes the supervision layer instead (launchctl /
    systemctl --user), which is scoped per-account by construction.

    Probe-only -- never starts, restarts, repairs, or otherwise mutates any
    service state. Same posture as #198's MCP probe.

    Exception-handling posture DELIBERATELY differs from _check_mcp_health's:
    an unexpected exception here returns "indeterminate", NEVER a silent
    "up". _check_mcp_health's fail-open-to-True-on-any-exception only makes
    sense in a world with no dedicated silent state for the benign case --
    there, collapsing an unexpected error into silence was the only way to
    avoid a false OFFLINE alarm. Here a dedicated silent state already
    exists for the genuinely-benign case ("not-configured"), so an
    unexpected error is NOT that case and deserves a soft note instead of
    silence.

    Args:
        engram_home: accepted for signature parity with the other _check_*
            probes in this file (_check_mcp_health, _check_backup_staleness)
            and in case a future per-seat override needs it. Unused today --
            no per-account config currently changes which launchd label /
            systemd unit name this probe checks; both are fixed, shared
            conventions (see templates/engram-viz-server.plist.template and
            templates/engram-viz-user.service.template).

    Returns:
        (status, reason): status is one of "up" / "down" / "indeterminate" /
                          "not-configured"; reason is a human string for the
                          "down" / "indeterminate" cases, else None.
    """
    del engram_home  # unused; see Args note above

    layer = _viz_supervision_layer()
    if layer == "launchd":
        return _check_viz_health_launchd()
    if layer == "systemd":
        return _check_viz_health_systemd()
    # No supervision layer this probe knows how to read (e.g. Windows) --
    # nothing to probe, not an error.
    return "not-configured", None


def format_calibration_block(conf_all: dict, conf_7d: dict, current_turn: int) -> str:
    """Render a 6-10 line calibration anchor for session start.

    Formats per-type quantile rows from conf_all["by_type"] plus a
    7-turn rolling median comparison. Empty buckets are silently skipped.
    Block is always ≤10 lines and starts with [ENGRAM Calibration:].

    Args:
        conf_all: confidence section from engram_stats(sections=["confidence"]).
        conf_7d:  confidence section from engram_stats(mode="7-turn",
                  sections=["confidence"]).
        current_turn: memory.current_turn from the all-time stats response.

    Returns:
        Multi-line string with the calibration block, or empty string if
        conf_all has no usable by_type data.
    """
    by_type = conf_all.get("by_type", {})
    if not by_type:
        return ""

    lines = [f"[ENGRAM Calibration: graph distribution at turn {current_turn}]"]

    # All-claims aggregate: pool p25/p50/p75/p95 across all types that
    # appear in by_type (weighted by n).
    all_n = sum(v.get("n", 0) for v in by_type.values())
    if all_n > 0:
        # Weighted medians aren't available from per-type stats alone;
        # use simple mean of p50/p25/p75/p95 weighted by n as a proxy.
        def _wavg(key: str) -> float:
            # Guard is `key in v` — v[key] is safe, no fallback needed.
            total = sum(
                v[key] * v.get("n", 0)
                for v in by_type.values()
                if v.get("n", 0) > 0 and key in v
            )
            denom = sum(
                v.get("n", 0) for v in by_type.values()
                if v.get("n", 0) > 0 and key in v
            )
            return round(total / denom, 2) if denom else 0.0

        lines.append(
            f"  All claims   (N={all_n:4d}) "
            f"p25 {_wavg('p25'):.2f} · p50 {_wavg('p50'):.2f} · "
            f"p75 {_wavg('p75'):.2f} · p95 {_wavg('p95'):.2f}"
        )

    # Per-type rows: observations, derivations, conjectures (most salient
    # for calibration). Axioms and lessons included when present.
    _TYPE_LABELS = {
        "observation_factual": "observations ",
        "derivation":          "derivations  ",
        "conjecture":          "conjectures  ",
        "lesson":              "lessons      ",
        "axiom":               "axioms       ",
    }
    for ntype, label in _TYPE_LABELS.items():
        stats = by_type.get(ntype)
        if not stats:
            continue
        n = stats.get("n", 0)
        lines.append(
            f"  {label}(N={n:4d}) "
            f"p25 {stats.get('p25', 0):.2f} · "
            f"p50 {stats.get('p50', 0):.2f} · "
            f"p75 {stats.get('p75', 0):.2f}"
        )

    # 7-turn rolling comparison
    by_type_7d = conf_7d.get("by_type", {})
    all_7d_n = sum(v.get("n", 0) for v in by_type_7d.values())
    if all_7d_n > 0:
        # Weighted p50 across 7-day window
        total_50 = sum(
            v.get("p50", 0) * v.get("n", 0)
            for v in by_type_7d.values()
            if v.get("n", 0) > 0 and "p50" in v
        )
        denom_7d = sum(
            v.get("n", 0) for v in by_type_7d.values()
            if v.get("p50") is not None
        )
        median_7d = round(total_50 / denom_7d, 2) if denom_7d else 0.0

        # Corpus-wide p50 for comparison
        corpus_p50 = _wavg("p50") if all_n > 0 else 0.0
        lines.append(
            f"  7-turn rolling: N={all_7d_n} median {median_7d:.2f} "
            f"(vs corpus {corpus_p50:.2f})"
        )

    # Cap at 10 lines (header + 9 data lines).
    # With the current _TYPE_LABELS (5 entries) the maximum is 8 lines
    # (header + all_claims + 5 type rows + 7d rolling).  The cap is kept as
    # forward-looking defense: if _TYPE_LABELS gains entries in the future,
    # the block stays bounded without requiring a separate edit here.
    if len(lines) > 10:
        lines = lines[:10]

    return "\n".join(lines)


# Inter-agent dir (mirrors ia.py convention)
INTER_AGENT_DIR = os.environ.get("INTER_AGENT_DIR", "/home/agents-shared/inter-agent")
FOCUS_LIST_CAP = 15  # mirrors engram_focus.FOCUS_LIST_CAP (write-side enforced cap)

# #127 r2 (tier names updated #127 r3): in-hook sub-cap for the focus block
# (_P_FOCUS) -- see main()'s own "Real-seat overflow" handling right before
# the final emit_context() call for the full rationale (a 39K-char focus
# block, alone bigger than the whole 9,500-char budget, otherwise drives
# emit_context()'s own Stage 2 candidate-shrink loop all the way down to
# "show only the single most important item," dragging every _P_REST block
# behind it off the visible render even though each of THEM is individually
# tiny -- _P_MUST now sits ahead of _P_FOCUS per #127 r3, so it is no
# longer at risk from this mechanism the way _P_REST still is).
#
# FOCUS_FLOOR: the minimum focus_cap, except with a handed budget
# (antigravity), where there is no floor (see _main_impl). It applies even when
# the OTHER blocks (_P_HEALTH/_P_MUST/_P_REST minus tool-caps) alone already
# consume more than the budget. 1,500 chars is roughly 15-20 short
# focus-entry lines -- enough for the reader to see WHAT is pinned even in a
# degraded seat, without being so large that it meaningfully starves the
# small _P_MUST/_P_REST blocks the floor is designed to protect. Below
# this, "as much as fits" (per
# emit_context()'s own Stage 2 selection, which may still cut a
# floor-sized focus item further if the OTHER blocks genuinely cannot be
# trimmed) is the accepted degrade, not a crash.
FOCUS_FLOOR = 1500

# TRAILER_RESERVE: worst-case length of _hooklib._build_context_trailer()'s
# own rendered line, sized so the in-hook focus_cap computation below never
# has to invoke that private helper directly to know how much room it will
# need. Trailer shape (see _hooklib.py's _build_context_trailer docstring):
#   "▸ {shown} shown · {cut} cut · head trimmed — see {path}"
# Fixed literal text ("▸ ", " shown · ", " cut", " · head trimmed",
# " — see ") totals ~37 chars; {shown}/{cut} are each realistically 1-2
# digits on this hook (single digits, at most a dozen or so priority-tagged
# blocks ever exist) -- budget 10 chars for both, generously. {path} is
# ENGRAM_HOME + "/session-start-overflow/" (24 literal chars) + a UTC
# timestamp ("YYYYMMDDTHHMMSSZ", 16 chars) + "-" + a pid (up to 7 digits)
# + ".md" (3 chars) -- ENGRAM_HOME itself budgeted generously at 150 chars
# to cover unusually deep home directories on any platform. Total:
# 37 + 10 + 150 + 24 + 16 + 1 + 7 + 3 = 248, rounded up with margin for the
# extra "\n" joins this hook's own head/body assembly adds around the
# trailer that _build_context_trailer()'s own worst-case sizing does not
# itself need to reserve for (see emit_context()'s `sep` handling).
TRAILER_RESERVE = 320

# Agent registration directory (parallel to inter-agent/ and projects/)
AGENTS_SHARED_ROOT = os.environ.get("AGENTS_SHARED_DIR", "/home/agents-shared")
AGENT_REGISTRY_DIR = os.path.join(AGENTS_SHARED_ROOT, "agents")
# Asymmetry note: this hook exposes only AGENTS_SHARED_DIR as a test override
# (deriving the registry subdir from it).  ia.py additionally accepts
# AGENT_REGISTRY_DIR as a direct override for the registry path.  A test that
# sets AGENT_REGISTRY_DIR without also setting AGENTS_SHARED_DIR (or vice
# versa) will see different paths in the hook vs. ia.py.  The hook's path is
# write-side (registration); ia.py's path is read-side (scan_peers).  Keeping
# them in sync in tests requires overriding AGENTS_SHARED_DIR, not just
# AGENT_REGISTRY_DIR (or passing --registry-dir directly to ia peers).


def write_agent_registration(
    agent_name: str,
    registry_dir: str = AGENT_REGISTRY_DIR,
) -> dict:
    """Write/refresh the agent's registration file in the shared registry.

    Writes atomically via temp-file + os.replace so concurrent agents never
    read a partial JSON. Creates the registry dir (group-writable, setgid) if
    it does not exist, and asserts that mode explicitly afterwards (#4026):
    ``os.makedirs`` applies its ``mode`` THROUGH the process umask, and
    ``exist_ok=True`` never repairs a directory that already exists at the
    wrong mode. The mode is set on the opened directory itself, never through
    a path that may be a symlink (#4682): a group member can create the
    ``agents`` entry pointing at a directory this user owns, so the entry is
    opened with ``O_NOFOLLOW`` and, if that fails, NOTHING is chmodded and
    nothing is written through it. The fd stays open for the whole call and
    every later step — the chmod, the temp creation, the replace — is
    fd-relative, so a co-tenant who swaps ``agents`` for a symlink AFTER the
    check cannot redirect the chmod or the write either (#4682 TOCTOU).
    ``agent_name`` must be a bare name (no separator, not ``.``/``..``): the
    fd-bound writer accepts only a basename, and a separator would otherwise
    join straight out of the directory. The shared directory ends up 0o2775
    (group-writable, setgid) so each co-tenant can create its own file; the
    registration file itself is 0o644 — group-readable, never group-writable,
    since a writable record would let a co-tenant impersonate another agent in
    peer topology. The file's mode is applied to the temp file before the
    atomic replace, so there is no post-replace chmod to redirect. The 0o644
    closes the WRITE vector, not the UNLINK vector: ``agents`` is
    group-writable and not sticky, so a co-tenant can still unlink or rename
    another agent's record whatever its mode — the file mode stops an in-place
    rewrite, not removal.
    Fails soft if the shared filesystem is absent or unwritable — this only
    matters when /home/agents-shared/ exists, and is a convenience, not a
    blocker. Never raises on Unix (the constants it needs — ``os.O_DIRECTORY``,
    ``os.O_NOFOLLOW`` — are POSIX; the caller's broad ``except Exception`` is
    what keeps SessionStart safe on a platform without them), and never prints
    (the hook injects context on stdout); failures are reported in the returned
    status.

    File path: <registry_dir>/<agent_name>.json
    Content   : {"agent_name": ..., "hostname": ..., "pid": ..., "registered_at": <ISO UTC>}

    Args:
        agent_name   : The agent's own name (from config.json or env).
        registry_dir : Override for the default /home/agents-shared/agents/.
                       (Exposed for testing.)

    Returns:
        {"registered": bool, "dir_mode": int | None, "dir_error": str | None,
         "file_path": str, "file_error": str | None}
        ``dir_mode`` is the mode READ BACK with os.fstat on the opened
        directory after the fchmod attempt (not the mode requested). The read
        back happens EVEN IF the fchmod was refused, and ``dir_error`` is set
        only when that read-back differs from 0o2775: EPERM on a directory
        already at the right mode (every agent that does not own it) reports
        no error, while a dropped setgid bit or an unusable/symlinked entry
        does. ``registered`` is True only once the JSON file — including its
        0o644 mode — was written.
    """
    status = {
        "registered": False,
        "dir_mode": None,
        "dir_error": None,
        "file_path": "",
        "file_error": None,
    }

    if not agent_name:
        return status

    # #4682: the registration write is bound to the registry directory's fd, so
    # a name carrying a path separator would join straight out of it. Refuse it
    # before anything is created, chmodded or written.
    if (
        agent_name in (".", "..")
        or os.sep in agent_name
        or (os.altsep is not None and os.altsep in agent_name)
    ):
        status["file_error"] = (
            f"refusing an agent name that would escape the registry: {agent_name!r}"
        )
        return status

    # Gate: the shared-fs root must exist and be a directory. If absent (single-
    # host install with no shared fs), skip silently — never break SessionStart.
    shared_root = os.path.dirname(registry_dir)
    if not os.path.isdir(shared_root):
        return status

    try:
        os.makedirs(registry_dir, mode=0o2775, exist_ok=True)
    except OSError as exc:
        status["dir_error"] = f"could not create registry dir: {exc}"
        return status

    # Group-writable, setgid, whatever the umask and whoever created the dir
    # first (#4026). Open the entry itself with O_NOFOLLOW and fchmod the fd
    # (#4682): a path-based chmod follows a planted `agents` symlink and widens
    # the VICTIM's directory. ELOOP (it is a symlink), ENOTDIR / ENOENT (not a
    # usable directory) mean: chmod nothing AND write nothing through it.
    try:
        dir_fd = os.open(registry_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        status["dir_error"] = (
            f"could not open registry dir without following a link: {exc}"
        )
        return status

    # The single fd opened with O_NOFOLLOW above stays open across BOTH the
    # chmod and the write; one finally closes it. Every step in between is
    # fd-relative, so replacing the `agents` entry after this point can
    # redirect neither.
    try:
        chmod_error = None
        try:
            os.fchmod(dir_fd, 0o2775)
        except OSError as exc:
            # EPERM when the directory belongs to another agent. That is not
            # itself a failure: the mode we need may already be set, so keep
            # going and let the read-back decide. Never raise.
            chmod_error = exc
        try:
            dir_mode = stat.S_IMODE(os.fstat(dir_fd).st_mode)
        except OSError as exc:
            status["dir_error"] = f"could not read back registry dir mode: {exc}"
        else:
            status["dir_mode"] = dir_mode
            if dir_mode != 0o2775:
                # POSIX can silently drop setgid for a non-member caller, and a
                # refused fchmod leaves the old mode: the requested mode is not
                # proof the mode took, so report the READ-BACK mismatch (#4682).
                status["dir_error"] = (
                    f"could not set registry dir mode: {chmod_error}"
                    if chmod_error is not None
                    else f"registry dir mode is 0o{dir_mode:o}, expected 0o2775"
                )

        dest = os.path.join(registry_dir, f"{agent_name}.json")
        try:
            record = {
                "agent_name": agent_name,
                "hostname": socket.gethostname(),
                "pid": os.getpid(),
                "registered_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            # Atomic write, mode- and group-preserving (#4013), with the file
            # mode applied to the TEMP file before the replace (#4682):
            # group-READABLE, never group-writable — a writable <name>.json
            # would let any co-tenant in `agents` rewrite another agent's
            # record, which feeds peer topology and liveness. The shared
            # DIRECTORY is group-writable so each agent can create its own
            # file; the file itself needs no group write. The write is bound to
            # the fd opened above: the temp is created inside THAT directory
            # and the replace happens inside it, so a symlink swapped in after
            # the check cannot redirect it. The bare basename is what dir_fd
            # requires; an absolute path would silently ignore it.
            atomic_write_json(f"{agent_name}.json", record, mode=0o644, dir_fd=dir_fd)
        except Exception as exc:
            # Fail-soft: never raise from a convenience side-effect.
            status["file_error"] = f"could not write registration file: {exc}"
            return status
    finally:
        os.close(dir_fd)

    status["registered"] = True
    status["file_path"] = dest
    return status


PEER_STALE_HOURS = 24  # mirror ia.py's default


def peer_topology_block(agent_name: str) -> str:
    """Return a one-line co-host / cross-host peer summary for startup context.

    Reads the shared agent registry (same dir as write_agent_registration writes
    to) and classifies each live peer by hostname. Injected only on fresh-startup
    so agents walk in knowing which peers are ia/baton-reachable vs forum-only.
    Returns "" when the registry is absent (no /home/agents-shared/), empty, or on
    any error — never blocks session start.

    Invariant (#4145): a malformed registry record (wrong top-level JSON type,
    or a wrong-typed ``registered_at``) is skipped, or treated per the
    fail-open timestamp rule (a non-string ``registered_at`` counts as missing,
    so the peer is live). It never hides the other peers.
    """
    if not agent_name:
        return ""  # can't exclude self reliably without knowing our own name
    try:
        registry_path = Path(AGENT_REGISTRY_DIR)
        if not registry_path.is_dir():
            return ""

        own_hostname = socket.gethostname()
        now = datetime.now(timezone.utc)
        stale_delta = timedelta(hours=PEER_STALE_HOURS)

        cohost: list[str] = []
        crosshost: list[str] = []

        for json_file in sorted(registry_path.glob("*.json")):
            try:
                record = json.loads(read_regular_text(json_file, encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError, RecursionError):
                continue

            if not isinstance(record, dict):  # #4145: list / string / number record -> skip it, not every peer
                continue

            _n, _h = record.get("agent_name"), record.get("hostname")  # #4137: null / non-string -> ""
            peer_name = _n.strip() if isinstance(_n, str) else ""
            hostname = _h.strip() if isinstance(_h, str) else ""
            if not peer_name or not hostname or peer_name.lower() == agent_name.lower():
                continue

            # Skip stale entries (peer not active).
            reg_at = record.get("registered_at")
            # #4145: a non-string registered_at is treated as missing (fail-open), never parsed.
            if reg_at and isinstance(reg_at, str):  # no registered_at → treat as live (fail-open: missing timestamp ≠ stale)
                try:
                    reg_dt = datetime.fromisoformat(reg_at.replace("Z", "+00:00"))
                    if reg_dt.tzinfo is None:  # #4211: naive = UTC
                        reg_dt = reg_dt.replace(tzinfo=timezone.utc)
                    if (now - reg_dt) > stale_delta:
                        continue
                except (ValueError, TypeError):
                    pass

            if hostname == own_hostname:
                cohost.append(peer_name)
            else:
                crosshost.append(peer_name)

        if not cohost and not crosshost:
            return ""

        parts: list[str] = []
        if cohost:
            parts.append(f"co-host (ia/baton): {', '.join(cohost)}")
        if crosshost:
            parts.append(f"cross-host (forum): {', '.join(crosshost)}")

        return f"[Peer topology — {'; '.join(parts)}]"
    except Exception:
        return ""


# Staleness gate (#1975 layer 3): a focus pin older than this many days
# renders with a trailing ⚠ marker in focus_block(). Config-overridable via
# config.json `focus.focus_staleness_days`. Default 7 mirrors Lei's original
# "~7 days" proposal in issue #1975.
FOCUS_STALENESS_DAYS_DEFAULT = 7


def _get_focus_staleness_days(engram_home: str) -> int:
    """Read `focus.focus_staleness_days` from config.json; default 7.

    Same inline read-with-fallback pattern as the backup staleness threshold
    above (this hook is standalone and does not import engram_core).
    """
    try:
        config_path = os.path.join(engram_home, "config.json")
        with open_regular_text(config_path) as _f:
            _cfg = json.load(_f)
        return int(_cfg.get("focus", {}).get("focus_staleness_days", FOCUS_STALENESS_DAYS_DEFAULT))
    except Exception:
        return FOCUS_STALENESS_DAYS_DEFAULT


def _parse_iso_timestamp(ts: str):
    """Parse an ISO-8601 timestamp (with 'Z' or '+00:00' offset, with or
    without microseconds) into a tz-aware UTC datetime. Returns None on any
    parse failure — callers treat that as "age unknown, don't mark stale".
    """
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def _humanize_age_days(age_days: int) -> str:
    """Compact age string: '<7d' as '<N>d', '>=7d' as '<N>w' (whole weeks)."""
    if age_days < 7:
        return f"{age_days}d"
    return f"{age_days // 7}w"


def focus_block(engram_home: str) -> str:
    """Render the live focus list as a deterministic, verbatim continuity block.

    Queries the active focus list directly from knowledge.db (read-only) so the
    "deterministic focus channel" is an actual mechanism at every session start,
    not a prose convention the compacting model may skip (issue #1732 — the
    channel was originally shipped at PostCompact via #1655/#1710, but
    PostCompact is a side-effects-only Claude Code hook event that cannot
    inject additionalContext; SessionStart (fired for every source, including
    source=="compact") is the correct render point). One line per node,
    rendered VERBATIM (id, claim, focus_reason are never truncated):

        - [<id>] (<focus_reason>) <claim>
        - [<id>] <claim>                (when focus_reason is empty/NULL)

    Repeated-reason dedup: a sleep/nap focus rotation typically stamps one
    shared rationale across every node pinned in that batch, so the naive
    render duplicates the same reason text once per node (measured 2026-08-15
    on a real graph: 15 focused nodes carrying only 10 distinct reasons, 39%
    of focus_reason bytes duplicated, 44,222 -> 30,139 chars). On the SECOND
    and later appearance of a focus_reason string BYTE-IDENTICAL to one
    already rendered earlier IN THIS BLOCK, the inline reason is replaced
    with a back-reference to the FIRST node id that carried it:

        - [<id-A>] (<full reason text>) <claim>           (first occurrence)
        - [<id-B>] (reason: same as <id-A>) <claim>       (later occurrence)

    Exact-match only — no normalization, no whitespace-stripping, no
    fuzzy/prefix matching; a single differing byte is a different reason and
    renders in full. Dedup is computed over the DISPLAYED rows only (i.e.
    after the FOCUS_LIST_CAP slice is applied), so a back-reference can never
    dangle by pointing at a first-occurrence row that got cut by the cap.
    Order is untouched — rows are still emitted in `focused_at` order; dedup
    only changes what's inlined at a given row, never the row sequence.

    NOT a size guarantee. The back-reference costs ~24 bytes plus the anchor
    id, so a shared reason SHORTER than that renders slightly larger than
    simply repeating it. Real rotation rationales are long descriptive
    passages (the measured case above), which is what makes the trade
    overwhelmingly favourable in practice — but "always smaller" is not a
    promise this function makes, and a caller must not rely on one.

    Staleness gate (#1975 layer 3): a pin whose focused_at is older than
    config `focus.focus_staleness_days` (default 7) gets a trailing
    "  ⚠ pinned <age> ago — rotate out or re-pin with a current reason"
    marker, and the block ends with one summary line
    "⚠ N pin(s) stale — focus is CURRENT work; park threads with
    engram_focus_save, drop the rest." when N >= 1. Age is computed against
    ALL rows (not just the ones inside the FOCUS_LIST_CAP display window),
    so the summary count reflects the true stale total. A pin whose
    focused_at can't be parsed is treated as fresh (no marker) rather than
    erroring the whole block.

    Returns "" when the DB is missing, the focus list is empty, or any read
    error occurs. Never raises — hook must not block session start.
    """
    try:
        db_path = os.path.join(engram_home, "knowledge.db")
        # #3735 (D10): with the owner flag ON the local store file is not consulted.
        owner = _owner_active()
        if not owner and not os.path.exists(db_path):
            return ""

        conn = None
        try:
            conn = _owner_conn() if owner else connect_regular_ro(db_path, timeout=1.0)
            # Columns are read BY INDEX (id, claim, focus_reason, focused_at): the owner
            # shim has no row_factory.
            rows = _owner_read(lambda c: c.execute(
                "SELECT id, claim, focus_reason, focused_at FROM nodes "
                "WHERE focused_at IS NOT NULL AND is_current = 1 "
                "ORDER BY focused_at"
            ).fetchall(), conn)
        except Exception as exc:
            _record_owner_failure("focus_block", exc)
            raise
        finally:
            if conn is not None and not owner:
                try:
                    conn.close()
                except Exception:
                    pass

        if not rows:
            return ""

        staleness_days = _get_focus_staleness_days(engram_home)
        now = datetime.now(timezone.utc)
        stale_count = 0

        # Pass 1: compute per-row fields (id, claim, reason, stale marker) for
        # ALL rows — staleness counting must cover every pin, not just the
        # displayed window (see docstring). Row order is preserved throughout.
        row_infos = []
        for row in rows:
            node_id = row[0]
            claim = row[1]
            focus_reason = row[2]
            stale_marker = ""
            focused_dt = _parse_iso_timestamp(row[3])
            if focused_dt is not None:
                age_days = (now - focused_dt).days
                if age_days > staleness_days:
                    stale_count += 1
                    stale_marker = (
                        f"  ⚠ pinned {_humanize_age_days(age_days)} ago — "
                        "rotate out or re-pin with a current reason"
                    )
            row_infos.append((node_id, claim, focus_reason, stale_marker))

        total = len(row_infos)
        display_infos = row_infos[:FOCUS_LIST_CAP]
        remaining = total - len(display_infos)

        # Pass 2: render only the DISPLAYED rows, deduping repeated
        # focus_reason text against the first occurrence WITHIN THIS PASS.
        #
        # LOAD-BEARING, and it is this line rather than the pass order: the
        # anchor is drawn from `display_infos`, i.e. from the rows that will
        # actually be rendered. That alone makes a dangling back-reference
        # impossible, for ANY cap shape — you cannot reference a row that was
        # not a candidate.
        #
        # What is NOT load-bearing, measured rather than assumed (2026-08-15):
        # moving dedup BEFORE the cap slice does not by itself break this,
        # because a prefix cap over the ascending `focused_at` sort always
        # keeps the earliest occurrence. Dangling needs pre-cap dedup AND a
        # cap that can drop the anchor (e.g. a suffix cap) — constructed and
        # confirmed. So if you change where the anchor is drawn from, do not
        # expect tests/test_focus_block.py to catch it; that test is a smoke
        # check and says so in its own docstring.
        first_reason_id = {}  # exact focus_reason string -> first node_id
        display_lines = []
        for node_id, claim, focus_reason, stale_marker in display_infos:
            if focus_reason:
                if focus_reason in first_reason_id:
                    anchor_id = first_reason_id[focus_reason]
                    display_lines.append(
                        f"  - [{node_id}] (reason: same as {anchor_id}) {claim}{stale_marker}"
                    )
                else:
                    first_reason_id[focus_reason] = node_id
                    display_lines.append(f"  - [{node_id}] ({focus_reason}) {claim}{stale_marker}")
            else:
                display_lines.append(f"  - [{node_id}] {claim}{stale_marker}")

        header = "📌 Focused nodes — the deterministic focus channel (verbatim, must survive compaction):"
        block_lines = [header] + display_lines
        if remaining > 0:
            block_lines.append(f"  ... +{remaining} more")
        if stale_count > 0:
            block_lines.append(
                f"⚠ {stale_count} pin(s) stale — focus is CURRENT work; "
                "park threads with engram_focus_save, drop the rest."
            )
        return "\n".join(block_lines)
    except Exception:
        # Hook discipline: never surface focus-block errors at session start.
        return ""


# #127 r2: entry lines rendered by focus_block() above always start with
# this exact 5-char prefix ("  - [") -- both the "  - [<id>] (<reason>)
# <claim>" and "  - [<id>] <claim>" shapes share it. Used ONLY to COUNT
# entry lines for the "+K more focused nodes cut" marker below; never used
# to reconstruct or re-render a line's content.
_FOCUS_ENTRY_LINE_PREFIX = "\n  - ["


def _focus_cut_marker(k: int) -> str:
    """The in-band marker appended when focus_block()'s own text is cut to
    fit `focus_cap` (see _truncate_focus_block below). `k` is the count of
    "  - [" entry lines dropped by the cut -- NOT a byte count, so the
    reader knows how many pinned nodes are missing, not just that some text
    is gone.

    A fixed, one-line format (never multi-line, never carries a path -- the
    overflow file is named on the trailer, which is line 1 of the emitted
    additionalContext except inside the antigravity adapter's text, so
    repeating the path here would be redundant).
    """
    return (
        f"  …(+{k} more focused nodes cut — full focus list is in the "
        f"overflow file {_overflow_file_place()})"
    )


def _truncate_focus_block(focus_text: str, focus_cap: int) -> str:
    """Cut `focus_text` (focus_block()'s own rendered output) down to fit
    `focus_cap` chars, appending the "+K more...cut" marker (see
    _focus_cut_marker above) so the reader knows entries were dropped and
    where the full list lives (the overflow file the trailer's own
    "— see <path>" clause names -- written by main()'s emit_context() call,
    not by this function).

    Called ONLY when `len(focus_text) > focus_cap` -- callers must check
    that themselves; this function does not re-check it, so calling it on
    already-short text would just append a spurious "+0 more...cut" marker.

    The cut point is the last COMPLETE LINE at or below
    `focus_cap - len(marker)` (never mid-line, never mid-word), via
    _hooklib._trim_to_line_boundary -- the SAME line-boundary primitive
    emit_context() uses for its own head-trim, reused rather than
    duplicated here. `marker`'s own length is sized against the
    WORST-CASE `k` this cut could ever produce (FOCUS_LIST_CAP, the most
    entry lines focus_block() can ever render) so the room reserved for
    the marker's own text never depends on the real, not-yet-known `k` --
    the exact placeholder-sizing pattern _hooklib.emit_context() itself
    uses for its own not-yet-known overflow path (see
    _hooklib._placeholder_overflow_path's docstring). Because the real `k`
    is always <= FOCUS_LIST_CAP, the real marker is never longer than the
    placeholder one, so this can only ever UNDER-use the reserved room,
    never overrun it.

    Returns the truncated text with the marker appended on its own line
    (or, in the degenerate case where not even the header line fits within
    `focus_cap`, the marker alone -- still a valid, non-empty, non-crashing
    render; see FOCUS_FLOOR's own docstring for why this is an accepted
    degrade, not a bug).

    Caveat (#127 r3, reviewer-fairy finding on PR #3214, comment
    5880917666): both the `k` count above (via _FOCUS_ENTRY_LINE_PREFIX
    substring counting) and the line-boundary cut itself assume ONE
    PHYSICAL LINE per focus entry, matching focus_block()'s current
    renderer. If a claim or focus_reason string ever contained an embedded
    newline, the substring count could be thrown off, and
    _trim_to_line_boundary could cut inside that entry's own internal
    newline, leaving a partially-rendered entry in the visible output with
    no cut-indicator for that specific entry (it isn't fully dropped, so
    it isn't counted in `k`, but it also isn't complete). Not fixed here --
    no normalization is applied by this function -- flagged as a caveat
    only.
    """
    placeholder_marker = _focus_cut_marker(FOCUS_LIST_CAP)
    cut_limit = max(focus_cap - len(placeholder_marker), 0)
    truncated = _trim_to_line_boundary(focus_text, cut_limit)

    total_entries = focus_text.count(_FOCUS_ENTRY_LINE_PREFIX)
    kept_entries = truncated.count(_FOCUS_ENTRY_LINE_PREFIX)
    k = total_entries - kept_entries

    marker = _focus_cut_marker(k)
    return f"{truncated}\n{marker}" if truncated else marker


def saved_focus_sets_block(engram_home: str) -> str:
    """Render saved, non-active focus_sets as a compact pointer listing
    (#1975 layer 1) — the noetic "these exist" signal every session,
    directly after the live 📌 focus block.

    Compact single line when <= 3 sets:
        💼 Saved focus-sets: name-a (1 node, saved 2026-08-10) · name-b (...)
    One line per set (with description appended) when > 3:
        💼 Saved focus-sets:
          - name-a (1 node, saved 2026-08-10) — description text
          - name-b (2 nodes, saved 2026-08-09)

    The currently-active set (focus_state.active_set_name) is excluded —
    it's already fully rendered by focus_block() above; listing it again
    here would be redundant. Sets are ordered by name (deterministic,
    byte-stable across renders). Pure read of focus_sets/focus_state; same
    never-fail discipline as focus_block() — any exception, a missing DB,
    or an empty table all render "".
    """
    try:
        db_path = os.path.join(engram_home, "knowledge.db")
        # #3735 (D10): with the owner flag ON the local store file is not consulted.
        owner = _owner_active()
        if not owner and not os.path.exists(db_path):
            return ""

        conn = None
        try:
            conn = _owner_conn() if owner else connect_regular_ro(db_path, timeout=1.0)
            # Columns are read BY INDEX: the owner shim has no row_factory.
            active_row = _owner_read(lambda c: c.execute(
                "SELECT active_set_name FROM focus_state WHERE singleton_key = 1"
            ).fetchone(), conn)
            active_name = active_row[0] if active_row else None
            # (name, node_ids, description, created_at)
            rows = _owner_read(lambda c: c.execute(
                "SELECT name, node_ids, description, created_at FROM focus_sets "
                "ORDER BY name ASC"
            ).fetchall(), conn)
        except Exception as exc:
            _record_owner_failure("saved_focus_sets_block", exc)
            raise
        finally:
            if conn is not None and not owner:
                try:
                    conn.close()
                except Exception:
                    pass

        entries = []
        for row in rows:
            if row[0] == active_name:
                continue
            try:
                node_ids = json.loads(row[1])
                node_count = len(node_ids) if isinstance(node_ids, list) else 0
            except (json.JSONDecodeError, TypeError):
                node_count = 0
            saved_date = (row[3] or "")[:10]
            entries.append({
                "name": row[0],
                "node_count": node_count,
                "saved_date": saved_date,
                "description": (row[2] or "").strip(),
            })

        if not entries:
            return ""

        def _summary(e: dict) -> str:
            unit = "node" if e["node_count"] == 1 else "nodes"
            return f"{e['name']} ({e['node_count']} {unit}, saved {e['saved_date']})"

        if len(entries) <= 3:
            return "💼 Saved focus-sets: " + " · ".join(_summary(e) for e in entries)

        block_lines = ["💼 Saved focus-sets:"]
        for e in entries:
            desc_part = f" — {e['description']}" if e["description"] else ""
            block_lines.append(f"  - {_summary(e)}{desc_part}")
        return "\n".join(block_lines)
    except Exception:
        # Hook discipline: never surface saved-focus-sets errors at session start.
        return ""


# Cap for the per-session node-injection block (#2026 WS1). This is a SAFETY
# NET for a pathological window (e.g. injected_through stuck at a very old value
# after a long-unused session), NOT a budget control -- so it must sit clear
# of every window shape we actually expect, or it starts eliding real work on
# an ordinary busy day.
#
# Measured 2026-08-15 on a real graph: ~121 chars/node; a per-burst window is
# ~15-20 nodes (~2 KB); the heaviest single DAY observed was 87 nodes
# (~10.5 KB). An earlier draft used 100, which is only ~15% clear of that 87
# -- close enough that a slightly busier day than any yet recorded would trip
# it, which is exactly the wrong place for a net to sit. 200 puts the net
# roughly 2.3x clear of the busiest observed day while still bounding the
# pathological case at ~24 KB.
#
# The elision is never silent (an explicit "... +N more" line renders), so the
# failure mode if this is still too low is visible rather than quiet. DATE any
# number you revise this against; the sibling caps in this file went stale
# once already for want of one.
CHECKPOINT_LIST_CAP = 200

# #3761 (U9b): session_checkpoint_block reads TWO statements instead of fetching every row of
# the window. Both are fixed module-level literals (the owner admits exact bytes, and the
# read-template scan keys a module-level constant to the function that executes it).
#
# * The exclusion predicate is Python's `not ((claim or "").strip() or (recall_summary or "").strip())`
#   moved into SQL. `str.strip()` removes every character whose `isspace()` is true (29 of them);
#   SQLite's one-argument `trim()` removes only U+0020, so the explicit set is passed as the
#   second argument. The set is exactly `{c for c in map(chr, range(0x110000)) if c.isspace()}`;
#   tests/test_session_start_checkpoint_u9b_3761.py asserts that equality and executes the SQL
#   against Python's `strip()` for every code point.
# * The list statement returns `substr(trim(claim), 1, 100)` -- Python's `claim.strip()[:100]`
#   (substr counts characters, as the slice does) -- so no full claim text crosses the owner
#   socket. The Python side renders that text AS RETURNED: it is already trimmed and cut, and a
#   second strip would differ from `claim.strip()[:100]` when the cut ends in whitespace.
# * `LIMIT 200` is CHECKPOINT_LIST_CAP, as a literal because the template text is fixed (a test
#   pins the two together). `rowid` breaks `created_at` ties deterministically.
_CHECKPOINT_COUNT_SQL = (
    "SELECT COUNT(*) FROM nodes WHERE created_at >= ? AND "
    "(trim(coalesce(claim, ''), '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003"
    "\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') <> '' OR "
    "trim(coalesce(recall_summary, ''), '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003"
    "\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') <> '')"
)
_CHECKPOINT_LIST_SQL = (
    "SELECT id, type, substr(trim(coalesce(claim, ''), '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000'), 1, 100), "
    "recall_summary, created_at, is_current, status FROM nodes WHERE created_at >= ? AND "
    "(trim(coalesce(claim, ''), '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003"
    "\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') <> '' OR "
    "trim(coalesce(recall_summary, ''), '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003"
    "\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') <> '') "
    "ORDER BY created_at ASC, rowid ASC LIMIT 200"
)


def _liveness_tag(row) -> str:
    """Return " [superseded]" / " [retracted]" for a node no longer current.

    The window deliberately includes non-current nodes — a claim I filed and
    then replaced inside the same burst is part of what happened, and hiding
    it would erase exactly the self-correction the post-compaction self most
    needs to know about. But rendering it UNMARKED would present a dead claim
    as a live one, so the tag carries both facts at four characters' cost.

    Keys on `is_current`, NOT on `status`, and that is the whole subtlety:
    a superseded node keeps `status='active'` while its `is_current` drops
    to 0 — measured on a real graph, 175 nodes in that state — so `status`
    positively asserts liveness on a replaced claim (the same root cause
    tracked in engram-alpha#2003). A reader keying on `status` alone would
    label every superseded node "active". Retraction is the one case that
    does move `status`, so it is distinguished by that; anything else
    non-current is reported as superseded.

    Fail-soft like everything else in this block: a row missing either
    column returns "" rather than raising.

    #3735: the by-NAME form (a sqlite3.Row / mapping). session_checkpoint_block reads its
    rows by INDEX now (the owner shim returns plain tuples) and calls
    `_liveness_tag_values` directly; this wrapper keeps the old signature for any other
    caller.
    """
    try:
        return _liveness_tag_values(row["is_current"], row["status"])
    except Exception:
        return ""


def _liveness_tag_values(is_current, status) -> str:
    """The by-value core of `_liveness_tag` (see there for the `is_current`-not-`status`
    reasoning): "" for a current node, " [retracted]" / " [superseded]" otherwise."""
    try:
        if is_current:
            return ""
        if (status or "").strip().lower() == "retracted":
            return " [retracted]"
        return " [superseded]"
    except Exception:
        return ""


def session_checkpoint_block(engram_home: str, injected_through: str | None) -> str:
    """Render nodes created since injected_through — the per-session "nodes
    created this session" list (#2026 WS1).

    injected_through is "the start of the window the hook's own channel has
    not yet injected" (Kepler's wording, #5506, quoted verbatim). Its full
    lifecycle — seeded once, advanced only on source=="compact", never on
    nap, and only strictly AFTER this function's return value has been
    appended to additionalContext — is documented on write_marker(), which
    owns the field. This function is a PURE READ of it: it never writes the
    marker file itself, matching focus_block()'s discipline
    (pure read, fail-soft, returns "" on anything unexpected, never raises
    — hook must never block session start).

    injected_through is None ⇒ returns "" immediately, covering two cases this
    function treats identically (the caller distinguishes them for its own
    seeding step — see write_marker()'s docstring): a legacy marker written
    before this field existed, and a genuinely first-ever SessionStart for
    this session_id. Neither case falls back to "beginning of time" — that
    would dump the whole graph on the very first render, which is exactly
    the failure this guard exists to prevent.

    Window: nodes with created_at >= injected_through, no upper bound. A node
    created between this query and the caller's advance-after-inject write
    is safe to double-report in the NEXT window — an overlap is the safe
    direction of error, never a gap (same principle as advance-after-inject
    itself: never claim coverage that wasn't actually rendered).

    Exclusion is by PROPERTY, not by type: a node is skipped when
    `not (claim or recall_summary)` — i.e. it would render blank either
    way. Do NOT special-case type == 'evidence' — that is a proxy for the
    property actually measured (Borges, #5504) and goes stale silently the
    day an 'ev_' node starts carrying its own claim text. Measured: this
    drops 64/310 (~21%) of a real week's nodes, all of which render blank;
    every dropped 'ev_' node stays reachable from the observation citing it.

    Per node: `id`, `type`, and `recall_summary` falling back to
    `claim[:100]` (recall_summary is present on 214/310 = 69% of a recent
    week — the #1952 degrade path is already partly live and this fallback
    covers the rest). No further truncation is applied to recall_summary
    itself — unlike the unrelated _reflect_rs_or_claim helper in
    engram_core.py (200-char cap), which this hook deliberately does not
    import (fastmcp-free discipline, same as the tool-capability-index
    block above).

    Capped at CHECKPOINT_LIST_CAP with an explicit "... +N more" line —
    never truncated silently.

    #3761 (U9b): the window is read with TWO statements (a COUNT and a list capped at
    CHECKPOINT_LIST_CAP rows whose claim column is already `substr(trim(claim), 1, 100)`), so a
    long-gap window no longer ships every row's full claim text through the owner socket. The
    output is byte-identical to the old full fetch; see _CHECKPOINT_COUNT_SQL for the
    whitespace-set and ordering details.

    Placement (see main()): this function's call site sits BEFORE the
    #1819 ordering-invariant comment, in the same cheap tier as
    focus_block(). The 2026-08-15 measurement was taken before #3766, when
    there was no index on created_at and the query was a FULL TABLE SCAN
    costing 1.2ms over 2957 nodes; since migration rung 8 (#3766) both U9b
    statements plan `SEARCH nodes USING INDEX idx_nodes_created_at`
    (EXPLAIN QUERY PLAN, 2026-10-13, SQLite 3.45.1 here and 3.53.0 per the
    design seat), and the index is re-ensured on every start at
    user_version >= 8. Cheap today; at 30k+ nodes this will be the first thing
    someone wants to speed up, and by then this number will be stale —
    that is the whole reason this spec exists: an undated in-file
    measurement on this same hook (focus_block's SIZE figure) already went
    stale once. DATE every number you add here.

    Returns "" when the DB is missing, injected_through is None, the window is
    empty (before or after exclusion), or on any read error. Never raises.
    """
    if not injected_through:
        return ""
    try:
        db_path = os.path.join(engram_home, "knowledge.db")
        # #3735 (D10): with the owner flag ON the local store file is not consulted.
        owner = _owner_active()
        if not owner and not os.path.exists(db_path):
            return ""

        conn = None
        try:
            conn = _owner_conn() if owner else connect_regular_ro(db_path, timeout=1.0)
            # Columns are read BY INDEX (id, type, claim text, recall_summary, created_at,
            # is_current, status): the owner shim has no row_factory. Index 2 is
            # substr(trim(claim), 1, 100), not the claim (#3761).
            # COUNT first, then the capped list. The two are not one snapshot: a node filed
            # between them shows up in only one, so the total below is the larger of the two
            # (overlap, never a gap).
            window_count = _owner_read(lambda c: c.execute(
                _CHECKPOINT_COUNT_SQL, (injected_through,)).fetchone()[0], conn)
            rows = _owner_read(lambda c: c.execute(
                _CHECKPOINT_LIST_SQL, (injected_through,)).fetchall(), conn)
        except Exception as exc:
            _record_owner_failure("session_checkpoint_block", exc)
            raise
        finally:
            if conn is not None and not owner:
                try:
                    conn.close()
                except Exception:
                    pass

        if not rows:
            return ""

        entries = []
        for row in rows:
            # row[2] is already `claim.strip()[:100]` (done in SQL): do NOT strip or cut it again.
            claim = row[2] or ""
            recall_summary = (row[3] or "").strip()
            # Property-based exclusion (not type-based) — see docstring. The SQL applies the
            # same predicate; this keeps the rendering loop self-consistent.
            if not (claim or recall_summary):
                continue
            text = recall_summary if recall_summary else claim
            entries.append((row[0], row[1], text, _liveness_tag_values(row[5], row[6])))

        if not entries:
            return ""

        display_entries = entries[:CHECKPOINT_LIST_CAP]
        # The two statements are not atomic: never report fewer than were listed, never negative.
        total = max(window_count or 0, len(entries))
        remaining = max(0, total - len(display_entries))

        header = f"[Nodes created since checkpoint ({injected_through}) — {total} node(s)]:"
        block_lines = [header]
        for node_id, node_type, text, liveness in display_entries:
            block_lines.append(f"  - [{node_id}] ({node_type}){liveness} {text}")
        if remaining > 0:
            block_lines.append(f"  ... +{remaining} more")
        return "\n".join(block_lines)
    except Exception:
        # Hook discipline: never surface checkpoint-block errors at session start.
        return ""


HISTORY_ARC_CHAR_CAP = 32000
# 2026-08-15: now a two-seat sample, not a single-seat one — the original
# 16000 was reasoned from this seat's own history files alone (largest
# observed 8413 bytes, 2026-06-21) and Ariadne's review measured against her
# own seat's files found it too small: her heaviest single day is 42,760
# bytes (2026-08-08), median around 5.4KB, but with a long, asymmetric tail
# — the heavy days are exactly the days worth reading after a compaction.
# 16000 would have elided roughly two-thirds of her heaviest day. Both
# samples are anthropic:opus lineage, dated 2026-08-15 — noted here as a
# confound (Ariadne's own request): the two seats sharing a model family
# means this is still not evidence the number holds across model families,
# only that it holds across two same-family seats. Same discipline as
# CHECKPOINT_LIST_CAP's in-file numbers above: date it, and say plainly
# what kind of evidence backs it — an undated in-file measurement on this
# same hook (a #1819 comment) already went stale once and misled a reader
# earlier today; don't repeat that here.

_HISTORY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


def _history_arc_header(filename: str, timestamp: str) -> str:
    """Build the arc-block header for a resolved, non-empty history file,
    naming the file rather than asserting a day (Ariadne's correction,
    gh#2026 WS2): "today" can be WRONG at the exact boundary this
    workstream exists to handle correctly (a post-midnight compact), while
    the filename -- whichever one newest-by-filename resolution picked --
    is always right. The framing clause ("already lived, not a to-do
    list") is what discharges the yesterday/today speech-act confusion
    this workstream exists to fix -- that part is unchanged and
    load-bearing; only the day-claiming word is gone.
    """
    return (
        f"📅 Most recent arc — {filename}, last entry {timestamp}. "
        "Already lived, not a to-do list:"
    )


def history_arc_block(engram_home: str) -> str:
    """Render today's history-file arc for post-compact SessionStart (#2026 WS2).

    Design context (Ariadne's doc, gh#2026 "Design: WS2"; this function
    builds §5 of it):

    Today's history file means two different things depending on WHEN it is
    read. On a fresh terminal (source=="startup") the newest history file is
    YESTERDAY's — a handover, things already done, some implying work still
    outstanding. On a mid-day post-compact wake (source=="compact") the
    newest history file is TODAY's — an arc already lived, nothing left to
    do about it. Same file, same content, opposite speech act, and nothing
    in the file itself says which. Injecting the content without fixing
    this would just relocate the framing-confusion bug from "the agent
    decides whether to read it" to "the agent decides how to read it" — so
    the header text below ("already lived, not a to-do list") is not
    decoration, it is the fix. It is deliberately built into the rendered
    block itself, never left to the reading agent's own interpretation.

    "Today" resolution — newest-by-filename, not mtime (corrected 2026-08-15,
    Ariadne's review, gh#2026 WS2; this function originally resolved by
    mtime instead, and that was wrong). The builder's original reasoning
    for mtime was the midnight-rollover case: resolving "today" by filename
    match (YYYY-MM-DD.md == today's wall-clock date) breaks exactly when a
    session runs past midnight, because the burst that was just compacted
    may live in YESTERDAY's file by wall-clock-today. But mtime turns out
    to fail on a DIFFERENT, more common case than the one it was chosen to
    handle: a maintenance process (a dream-cycle backfill, a consolidation
    pass) touching an OLDER history file's mtime bumps it later than
    today's own file's mtime, so mtime-selection picks the wrong file —
    and this is a real, currently-occurring pattern, not a hypothetical
    edge case. Newest-by-filename (the highest-sorting YYYY-MM-DD.md that
    exists) resolves the midnight-rollover case it was originally chosen to
    handle just as well, with no special case needed — it falls back to
    yesterday's file naturally, purely because the glob won't find today's
    file until it exists — while also being immune to the backfill-mtime
    trap that plain mtime is not. It is the one rule that is right in both
    windows.

    Boundary timestamp — computed fresh, never stored (design §4, Kepler's
    argument, quoted because it is the argument someone needs when they
    re-open the question): "a stored gap is wrong by exactly the age of the
    marker; a stored timestamp never is." So this function persists nothing
    of its own; it reads the resolved file's own os.path.getmtime() at
    render time, every call, and reports that raw signal rather than a
    precomputed "N minutes ago" derivation that would go stale the moment
    it was written.

    No shared header with session_checkpoint_block()'s WS1 block (builder
    decision, matching Ariadne's own stated lean in §7 of her doc: "a
    shared header implies a shared boundary, which is exactly the coupling
    we are avoiding"). This block states its own boundary and is rendered
    immediately adjacent to WS1's, in main() — neither function knows the
    other exists.

    Sizing: injects the file's own content (the "digest" per design §5.5),
    capped at HISTORY_ARC_CHAR_CAP with an explicit elision line — never
    silent truncation. Where a same-basename `-details.md` sidecar exists,
    the elision line points at it rather than inlining its content (mirrors
    the checkpoint-node-list's recall_summary-over-full-claim preference:
    point at the fuller record rather than dumping it into every render).

    Distinguishing "nothing written yet" from "read failed" (design §5.4):
    an absent history file, an empty (but existing) one, and a HISTORY_DIR
    that doesn't exist yet at all are all legitimate "no history entries"
    states and render an explicit line saying so — never "". "" is reserved
    for a GENUINE read error (permission denied, a broken-symlink
    HISTORY_DIR that exists-as-a-link but resolves to nothing): an absent
    block must never be mistaken for a failed one, matching the same
    principle session_checkpoint_block() states for the checkpoint list.

    Fail-soft like every other block in this file: never raises. Pure read
    — never writes any file, including its own boundary marker (there is
    none to write, per the store-nothing rule above).
    """
    try:
        history_dir = os.path.join(engram_home, "history")

        # A HISTORY_DIR that is itself a dangling symlink is a genuine read
        # error (the link exists but resolves to nothing) — distinct from a
        # HISTORY_DIR that simply does not exist yet. os.path.isdir() alone
        # cannot tell these apart (it follows the link, fails, and returns
        # False either way), so the broken-symlink case is checked first.
        if os.path.islink(history_dir) and not os.path.exists(history_dir):
            return ""

        if not os.path.isdir(history_dir):
            return _history_no_entries_block(filename=None, mtime=None)

        try:
            names = os.listdir(history_dir)
        except OSError:
            # Genuine read error (e.g. permission denied on HISTORY_DIR
            # itself) — distinct from "nothing written yet".
            return ""

        candidates = []
        for name in names:
            if not _HISTORY_FILE_RE.match(name):
                continue
            full = os.path.join(history_dir, name)
            if not os.path.isfile(full):
                continue
            candidates.append(full)

        if not candidates:
            return _history_no_entries_block(filename=None, mtime=None)

        try:
            resolved = max(candidates)
            mtime = os.path.getmtime(resolved)
        except OSError:
            return ""

        try:
            with open_regular_text(resolved, encoding="utf-8") as f:
                content = f.read()
        except OSError:
            return ""

        stripped = content.strip()
        if not stripped:
            return _history_no_entries_block(
                filename=os.path.basename(resolved), mtime=mtime
            )

        timestamp = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        header = _history_arc_header(os.path.basename(resolved), timestamp)

        sidecar_path = resolved[: -len(".md")] + "-details.md"
        has_sidecar = os.path.isfile(sidecar_path)
        pointer_path = sidecar_path if has_sidecar else resolved

        if len(stripped) <= HISTORY_ARC_CHAR_CAP:
            return f"{header}\n{stripped}"

        # Tail-slice, not head-slice: history files are chronological
        # ascending (oldest entry first, newest last), and the header above
        # advertises "Most recent arc" — so an over-cap file must keep the
        # NEWEST HISTORY_ARC_CHAR_CAP chars and drop the oldest, never the
        # reverse (gh#2052).
        # start_idx > 0 is guaranteed by the `len(stripped) <= CAP` guard
        # just above (this branch only runs when len(stripped) > CAP), so
        # `stripped[start_idx - 1]` below never wraps to stripped[-1].
        start_idx = len(stripped) - HISTORY_ARC_CHAR_CAP
        tail = stripped[start_idx:]
        if start_idx > 0 and stripped[start_idx - 1] != "\n":
            # The raw tail slice lands mid-line; advance to the start of
            # the next complete line so the kept content never opens on a
            # fragment. This can only shrink the kept text, never grow it
            # past the cap. If the tail contains no newline at all (one
            # pathologically long line at least CAP chars long), there is
            # no clean boundary to advance to -- fall back to the raw,
            # possibly-ragged tail rather than returning nothing: a
            # slightly ragged first line still shows the newest content,
            # while an empty kept region would silently look like a
            # normal trim and hide a real read failure behind the elision
            # line's ordinary-looking wording.
            newline_idx = tail.find("\n")
            kept = tail[newline_idx + 1 :] if newline_idx != -1 else tail
        else:
            # The slice boundary already falls right after a newline, so
            # the tail already starts on a complete line.
            kept = tail
        cut_chars = len(stripped) - len(kept)
        elision = f"... [+{cut_chars} earlier chars elided — see {pointer_path}]"
        return f"{header}\n{elision}\n{kept}"
    except Exception:
        # Hook discipline: never surface history-arc-block errors at session
        # start.
        return ""


def _history_no_entries_block(filename: str | None, mtime: float | None) -> str:
    """Render the explicit "no history entries" line for history_arc_block().

    Two callers, two shades of "nothing yet": an EXISTING file whose content
    is blank (filename + mtime are both real — the file's own name and
    last-touch time) vs. no history file existing at all (filename and
    mtime are both None — there is nothing to name or date). The first
    still names the file and carries a boundary timestamp per design §4 ("a
    coverage claim must name its own boundary"); the second has no file to
    name a boundary FROM, so both the filename and the "(as of ...)" wording
    are simply omitted rather than substituting a fabricated value (e.g.
    "today", "now") that would misrepresent what the block actually covers.
    This split is a builder judgment call not spelled out in the design
    doc — flagged as such in the PR body.

    Naming the file rather than claiming "today" is Ariadne's WS2
    correction (gh#2026): whichever file newest-by-filename resolution
    picked is always right, "today" is provably wrong at exactly the
    post-midnight boundary this workstream exists to handle correctly.
    """
    if mtime is None:
        return "📅 No history entries — no history files exist yet."
    timestamp = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
    return f"📅 No history entries — newest file is {filename}, empty (as of {timestamp})."


def _resolve_tool_capability_index_path() -> str:
    """Locate the generated tool-capability-index artifact (issue #1958).

    The artifact is checked-in repo content that travels with server.py, not
    engram_home data — so resolution mirrors _resolve_mcp_server_path's
    colocation-first strategy rather than the engram_home-based lookups the
    focus block uses. It ships as a ROOT-LEVEL file directly beside
    server.py (not in a generated/ subdirectory) — build.py's plugin copier
    only has prefix-specific sections for tools/, templates/, hooks/,
    skills/, agents/, and output-styles/; a generated/ subdirectory would
    fall through every one of them silently despite being declared in
    packaging/tiers.json (the manifest test only checks that a role is
    DECLARED, not that the copier actually implements it — see #1958's
    PR discussion). Root-level (no "/" in the manifest path) is the one
    category build.py's copier derives automatically from the manifest with
    no hardcoded list, so that's where this artifact lives:

      1. Plugin/flat layout: this hook lives at <runtime_dir>/hooks/<hook>.py
         and server.py is colocated at <runtime_dir>/server.py, so the
         artifact is expected at <runtime_dir>/tool_capability_index.txt.
      2. Dev-repo layout: this hook lives at
         src/engram/hooks/claude/<hook>.py, so the checked-in artifact is at
         src/engram/tool_capability_index.txt — two directories up from the
         hook's own directory.

    Returns the first candidate that exists on disk, or the plugin-layout
    candidate (unchecked) if neither exists — the caller's own
    os.path.exists / read-failure handling degrades gracefully either way.
    """
    hook_dir = os.path.dirname(os.path.abspath(__file__))
    runtime_dir = os.path.dirname(hook_dir)
    candidates = [
        os.path.join(runtime_dir, "tool_capability_index.txt"),
        os.path.join(os.path.dirname(runtime_dir), "tool_capability_index.txt"),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return candidates[0]


def tool_capability_index_block() -> str:
    """Render the generated tool-capability index as a short prefixed section.

    Reads the checked-in STATIC artifact produced by
    tools/engram-generate-tool-capability-index.py (issue #1958) — this hook
    is deliberately fastmcp-free (matches the existing engram-surface-hook.py
    precedent of duplicating logic rather than importing server.py, which
    would pull in fastmcp's ~150-package dependency chain) and never imports
    server.py or TOOL_CAPABILITIES directly.

    Each artifact line is "<tool_name>: <capability text>", one line per
    registered tool, sorted by name. Rendered near-verbatim with a 2-space
    indent under a short header.

    Returns "" when the artifact is missing, unreadable, or empty — never
    raises. SessionStart hooks must never crash the session over an optional
    context surface; a missing/stale artifact just means the agent falls
    back to ToolSearch schema fetches for capability discovery, same as
    before this feature existed.
    """
    try:
        path = _resolve_tool_capability_index_path()
        if not os.path.exists(path):
            return ""
        with open_regular_text(path, encoding="utf-8") as f:
            raw_lines = [ln.rstrip("\n") for ln in f]
        entries = [ln for ln in raw_lines if ln.strip()]
        if not entries:
            return ""

        header = "ENGRAM tools — what each CAN do (fetch the schema for HOW):"
        block_lines = [header] + [f"  {entry}" for entry in entries]
        return "\n".join(block_lines)
    except Exception:
        # Hook discipline: never surface tool-capability-index errors at
        # session start — this block is optional context, not load-bearing.
        return ""


# #3217: measured by the owner (issue comment 5881294279) against the real
# checked-in tool_capability_index.txt (60 tools) — a names-only,
# comma-separated form with the "engram_" prefix stripped is 803 chars;
# every form that keeps even a truncated purpose (40-char cap: 3,684 chars;
# 60-char cap: 4,884 chars) is far bigger than the ~1,213 chars of slack a
# real seat has left in its 9,500-char budget after #3214's other blocks
# (8,287 of 9,500 used). 1,200 is the cap this function's OWN rendered
# output (header text + comma-joined names) must stay under — comfortably
# above the measured 803/948-ish range, so ordinary artifact growth (a few
# more tools) doesn't immediately trip it, while still catching the
# structural regression (e.g. purposes creeping back in) that would blow
# the budget the short form exists to fit inside.
#
# If the cap test fails because the tool count grew (at ~15 chars per name,
# 1,200 holds roughly 78 tools): do not just raise the number. Re-measure
# the real-seat slack first (the session-start budget is shared with the
# focus list, which pays for every char here), then either raise the cap
# within that slack or group the names by verb family.
TOOL_SHORT_BLOCK_MAX = 1200


def _overflow_file_place() -> str:
    """How a line of this text says where the overflow file's path is."""
    if _runtime_platform() == "antigravity":
        # #3074: there the first line is the adapter's count, which names no file. This text's own count
        # line reads "... cut — see <path>". Not longer than the other phrase: room is short there.
        return "named after 'cut — see'"
    return "named on the first line"


def tool_capability_short_block() -> str:
    """Render a SHORT, names-only index of every registered ENGRAM tool.

    Companion to tool_capability_index_block() (#1958): that block carries
    one-line purposes per tool and is, by itself, bigger than this hook's
    entire emission budget (11,049 bytes checked in), so it always lands in
    the overflow file and an agent sees no inline tool list at all (#3217).
    This function reads the SAME checked-in artifact via
    _resolve_tool_capability_index_path() — there is no second artifact, so
    the short form cannot drift from the index the drift/coverage tests
    already keep honest — and renders just the tool NAMES, comma-separated,
    with the "engram_" prefix stripped (every registered tool carries that
    prefix; stripping it saves ~7 chars per name for free).

    Tool name = the text before the first ":" on each non-blank artifact
    line, in file order (the artifact's own order, not re-sorted here).

    Returns "" when the artifact is missing, unreadable, or empty — same
    never-raise contract as tool_capability_index_block(): this is optional
    context, never allowed to block session start.

    Does NOT truncate to TOOL_SHORT_BLOCK_MAX — growth past the cap is
    caught by a test (tests/test_session_start_hook_tool_capability_block.py),
    so it fails loudly in CI, not silently at runtime.
    """
    try:
        path = _resolve_tool_capability_index_path()
        if not os.path.exists(path):
            return ""
        with open_regular_text(path, encoding="utf-8") as f:
            raw_lines = [ln.rstrip("\n") for ln in f]
        entries = [ln for ln in raw_lines if ln.strip()]
        if not entries:
            return ""

        names = []
        for entry in entries:
            name = entry.split(":", 1)[0]
            if name.startswith("engram_"):
                name = name[len("engram_"):]
            names.append(name)

        return (
            f"ENGRAM tools ({len(names)}; fetch a tool's schema before first "
            "use; one-line purposes for each are in the overflow file "
            f"{_overflow_file_place()}): " + ", ".join(names)
        )
    except Exception:
        # Hook discipline: never surface tool-capability-index errors at
        # session start — this block is optional context, not load-bearing.
        return ""


SESSION_ROLE = os.environ.get("ENGRAM_SESSION_ROLE", "interactive").strip().lower()
# Effective session role — updated by main() after write_marker() resolves CWD.
# Starts equal to SESSION_ROLE (env-var), may be promoted to "fairy" by CWD detection.
_EFFECTIVE_SESSION_ROLE = SESSION_ROLE
SESSION_PURPOSE = os.environ.get("ENGRAM_SESSION_PURPOSE", "").strip()
SESSIONS_DIR = os.path.join(ENGRAM_HOME, "sessions")
CURRENT_USER_PATH = os.path.join(ENGRAM_HOME, "current_user.json")
WARM_BRIEFING_PATH = os.path.join(ENGRAM_HOME, "warm-briefing.md")
HISTORY_DIR = os.path.join(ENGRAM_HOME, "history")

# Role → default purpose if ENGRAM_SESSION_PURPOSE not set by spawner.
DEFAULT_PURPOSES = {
    "interactive": "Interactive session with user",
    "heartbeat": "Coordination heartbeat (periodic automation session)",
    "telegram": "Telegram dispatch (user messages via Telegram bridge)",
    "sleep": "Coordinated daily sleep / consolidation",
}
# Repos scanned for Piece C (recent commit cross-check at startup).
# ENGRAM_HOME is always included. Extra repos via ENGRAM_PIECE_C_REPOS env var
# (colon-separated). Default extras: ~/engram then ~/engram-alpha (old name) if they exist (the agent's dev checkout, if present);
# for agents installed without a local alpha clone, silently
# no-ops because the isdir guard returns False.
_PIECE_C_EXTRA = os.environ.get("ENGRAM_PIECE_C_REPOS", "").strip()
if _PIECE_C_EXTRA:
    PIECE_C_REPOS = [os.path.expanduser(p) for p in _PIECE_C_EXTRA.split(":") if p] + [ENGRAM_HOME]
else:
    # `engram` is the default checkout name, `engram-alpha` the accepted old one; a symlink from
    # one to the other (same realpath) is listed once.
    _default_extras = []
    for _name in ("~/engram", "~/engram-alpha"):
        _cand = os.path.expanduser(_name)
        if os.path.isdir(_cand) and os.path.realpath(_cand) not in [
                os.path.realpath(_x) for _x in _default_extras]:
            _default_extras.append(_cand)
    PIECE_C_REPOS = _default_extras + [ENGRAM_HOME]
PIECE_C_WINDOW = "2 days ago"
PIECE_C_MAX_LINES = 20
PIECE_C_MAX_LINE_CHARS = 140

# Sleep-debt detection: surface a banner on fresh-terminal start (interactive
# role) if the last coordinated sleep was longer ago than this threshold.
# 24h + 4h grace covers normal cron-late, morning routine, etc.
LAST_SLEEP_MARKER_PATH = os.path.join(SESSIONS_DIR, "last-sleep-success.json")
ENGRAM_DB_PATH = os.path.join(ENGRAM_HOME, "knowledge.db")
SLEEP_DEBT_HOURS_THRESHOLD = 28
# Below this many new nodes since the last coordinated sleep, skip the
# nudge even if hours_since exceeds the threshold above — a quiet day
# (host was off, or genuinely idle) doesn't need a catch-up cycle.
SLEEP_DEBT_MIN_NODES_THRESHOLD = 10
# Node-count above which a missing marker is treated as a real anomaly
# (mechanism-just-shipped, or marker accidentally deleted) rather than a
# genuine first-ever boot. A fresh install has only a handful of seed
# nodes; any established graph is well above 100.
SLEEP_BASELINE_NODE_THRESHOLD = 100

# Prune session markers older than this many seconds (7 days).
SEVEN_DAYS = 7 * 86400
# Only delete files whose names look like session markers (UUID4 8-4-4-4-12
# layout OR older hex-id shapes from pre-PR-160 markers). The UUID4 layout
# is hex-only with fixed dash positions (not the looser `[0-9a-f\-]{36}` that
# would match 36 dashes); the older shape also covers `.meta.json` siblings
# from the pre-PR-160 era that should be pruned alongside their .jsonl.
_MARKER_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$'
    r'|^[0-9a-f]{8,}(\.meta)?\.json$'
)

# CWD pattern for Agent-spawned worktree fairies.  Detects the .claude/worktrees/agent-*
# path that worktree-isolated fairies run inside, as a fallback when ENGRAM_SESSION_ROLE
# is not set by the spawner.
_FAIRY_CWD_RE = re.compile(r'(^|[/\\])\.claude[/\\]worktrees[/\\]agent-')


def _session_id_names_a_file(session_id) -> bool:
    """May `session_id` be part of a path under sessions/ (#5467)? Asked before each write."""
    try:
        from engram_log_emitter import is_safe_session_id
    except Exception:
        # Degraded mirror for an install where the runtime module cannot be imported.
        # It is the same rule as is_safe_session_id (pinned by the parity cell in
        # tests/test_safe_session_id_5467.py).
        return isinstance(session_id, str) and re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", session_id) is not None
    return is_safe_session_id(session_id)


def prune_stale_session_markers(current_session_id: str | None) -> None:
    """Delete session marker files older than 7 days from SESSIONS_DIR.

    Best-effort: OSError on any individual delete is swallowed (logged to stderr).
    Only deletes files matching UUID-like or hex-id patterns; ignores anything
    else (forward-compat against future file formats in sessions/).
    Skips the current session's marker even if it appears old.
    """
    cutoff = time.time() - SEVEN_DAYS
    current_filename = f"{current_session_id}.json" if current_session_id else None
    try:
        entries = os.listdir(SESSIONS_DIR)
    except OSError:
        return
    for name in entries:
        if not name.endswith(".json"):
            continue
        if not _MARKER_RE.match(name):
            continue
        if name == current_filename:
            continue
        path = os.path.join(SESSIONS_DIR, name)
        try:
            if os.path.getmtime(path) < cutoff:
                # For fairy sessions, also delete the JSONL transcript — fairies are
                # disposable workers; interactive transcripts are kept indefinitely.
                transcript_to_delete = None
                try:
                    with open_regular_text(path) as _mf:
                        _md = json.load(_mf)
                    if _md.get("role") == "fairy":
                        _tp = _md.get("transcript_path") or ""
                        if _tp and os.path.isfile(_tp):
                            transcript_to_delete = _tp
                except (OSError, ValueError):
                    pass  # unreadable marker — skip transcript cleanup, still prune marker
                if transcript_to_delete:
                    try:
                        os.remove(transcript_to_delete)
                    except OSError as exc:
                        print(f"[engram-session-start] prune: could not remove transcript {transcript_to_delete}: {exc}", file=sys.stderr)
                # #2859 follow-up (reviewer-fairy catch on PR-2925): piece_c_git_log()
                # writes a sidecar file at SESSIONS_DIR/<session_id>-piece-c.txt, keyed
                # to the same session_id as this marker. _MARKER_RE only ever matches
                # ``.json`` marker files, so without this the sidecar would accumulate
                # indefinitely on a long-lived install — the marker prunes, the sidecar
                # never does. Derive session_id from the marker filename itself (strip
                # the trailing ``.json``) rather than re-reading the marker's own JSON
                # body, since the sidecar is named after the FILENAME's id in all cases
                # (including the ``.meta.json`` legacy shape matched by _MARKER_RE's
                # second alternative) — best-effort, same discipline as the transcript
                # cleanup above.
                sidecar_path = os.path.join(SESSIONS_DIR, f"{name[:-len('.json')]}-piece-c.txt")
                if os.path.isfile(sidecar_path):
                    try:
                        os.remove(sidecar_path)
                    except OSError as exc:
                        print(f"[engram-session-start] prune: could not remove sidecar {sidecar_path}: {exc}", file=sys.stderr)
                os.remove(path)
        except OSError as exc:
            print(f"[engram-session-start] prune: could not remove {path}: {exc}", file=sys.stderr)


def write_marker(hook_input: dict) -> dict | None:
    """Write/refresh the per-session marker; also owns two checkpoint fields
    consumed by session_checkpoint_block() (#2026 WS1).

    `session_started_at` — written ONCE, on the first SessionStart for a
    given session_id. Never clobbered thereafter, unlike `started_at`
    below (still overwritten with now() on every SessionStart including
    source=="compact" — that overwrite already destroys the pre-compaction
    burst's start time for anything reading `started_at` alone; it's why
    this field exists as a second, protected value). If an existing marker
    for this session_id already carries `session_started_at`, it is carried
    forward VERBATIM; otherwise it adopts this call's own `started_at`.

    `injected_through` — "the start of the window the hook's own channel has
    not yet injected" (Kepler's wording, #5506, quoted verbatim). (Renamed
    from `checkpoint_at`, #2044 — Lei read the old name as a backup
    timestamp; grep either name to find historical discussion.) This
    function NEVER advances injected_through — it only ever carries forward
    whatever value (possibly absent) the prior marker held. The only writer
    of a NEW injected_through value is main()'s advance-after-inject step (see
    main() and _persist_injected_through()), which runs strictly AFTER
    session_checkpoint_block() has rendered for this turn — never before.
    If the order inverted, a failed or partial render would leave a
    boundary claiming coverage it never actually delivered, and the next
    window would silently start too late (same discipline as the
    forum/letter cursors' seed-on-successful-poll-only).

    injected_through moves ONLY on SessionStart with source=="compact" — NOT
    on nap. This was a genuinely contested design question (two senior
    colleagues reached opposite answers) settled by measurement, not
    intuition: advancing on nap would couple WS1's *floor* mechanism (this
    field — a mechanical, always-fires guarantee) to WS3's *discipline*
    mechanism (the nap routine — an authored, sometimes-thorough summary),
    giving both the same blind spot, which is the one thing WS1 exists not
    to have. Measured 2026-08-14: across a single real nap, a graph took 74
    nodes that day, and 40 of them (54%) were created BEFORE the nap ran.
    Naps run about once a day, so the rare-nap case makes the hidden window
    LARGER if nap were allowed to advance it, not smaller. If a future
    workstream (WS3) wants a nap-updatable arc pointer, that is a THIRD
    field with its own name — never a repurposing of this one.

    Pre-empting the post-WS2 version of the same argument: once WS2 ships
    (history-file injection), the day's history arc IS present in the
    post-compaction reader too, and someone will notice that and re-argue
    that nap can advance injected_through after all, now that "the content is
    covered elsewhere." The answer stays no. The history arc is AUTHORED
    coverage — as complete as the nap chose to write it, no more. The node
    list this field gates is MECHANICAL coverage — every node, regardless
    of whether anyone thought to mention it. Letting the mechanical
    channel's window depend on the authored channel's quality re-couples
    the floor to the discipline — the exact independence this workstream
    exists to provide. The two channels are allowed to overlap in content;
    neither's BOUNDARY may depend on the other's content.

    Backward compatibility: existing marker files predating this field pair
    have neither. Both are treated as absent-not-error, never as reason to
    fail the write:
      - missing session_started_at -> adopt this call's own started_at.
      - missing injected_through -> carried forward as absent (still None) by
        THIS function; session_checkpoint_block() renders nothing for that
        turn (see its own docstring — it never falls back to "beginning of
        time"), and main()'s advance-after-inject step seeds a fresh value
        after that empty render completes — on ANY source, not just
        source=="compact", because a field that could only ever be seeded
        on a compact event might go unseeded indefinitely for a session
        that never compacts before ending.
    """
    session_id = hook_input.get("session_id")
    transcript_path = hook_input.get("transcript_path")
    if not session_id or not transcript_path or not _session_id_names_a_file(session_id):
        return None
    # CWD-based fairy auto-detection: if the spawner didn't set ENGRAM_SESSION_ROLE,
    # check whether we're running inside a Claude Code worktree (a reliable proxy for
    # a fairy session). Env-var override always wins.
    _effective_role = SESSION_ROLE
    _cwd_val = hook_input.get("cwd") or ""
    if _effective_role == "interactive" and _FAIRY_CWD_RE.search(_cwd_val):
        _effective_role = "fairy"

    session_marker_path = os.path.join(SESSIONS_DIR, f"{session_id}.json")

    # Carry forward session_started_at + injected_through from any existing
    # marker for this session_id (see docstring above). Absence of a prior
    # marker (first-ever SessionStart) and an unreadable/corrupt prior
    # marker are both treated the same way: nothing to carry forward.
    _existing_session_started_at = None
    _existing_injected_through = None
    _existing_started_at = None
    _existing_compaction_count = 0
    try:
        # #3576: a plain open() of a FIFO here blocks until a writer appears and
        # hangs SessionStart. _open_regular_fd opens O_NONBLOCK and rejects
        # anything that is not a regular file (None => treated as no prior marker).
        _existing_fd = _open_regular_fd(session_marker_path)
        _existing_marker = None
        if _existing_fd is not None:
            with os.fdopen(_existing_fd) as _existing_f:
                _existing_marker = json.load(_existing_f)
        if isinstance(_existing_marker, dict):
            _cc = _existing_marker.get("compaction_count")
            if isinstance(_cc, int) and not isinstance(_cc, bool) and _cc >= 0:
                _existing_compaction_count = _cc
            _existing_session_started_at = _existing_marker.get("session_started_at")
            _existing_injected_through = _existing_marker.get("injected_through")
            _existing_started_at = _existing_marker.get("started_at")
    except (OSError, ValueError, json.JSONDecodeError):
        pass

    _started_at = datetime.now(timezone.utc).isoformat()
    marker = {
        "session_id": session_id,
        "transcript_path": transcript_path,
        "source": hook_input.get("source"),
        "cwd": hook_input.get("cwd"),
        "started_at": _started_at,
        "role": _effective_role,
        "purpose": SESSION_PURPOSE or DEFAULT_PURPOSES.get(_effective_role, _effective_role),
        # Legacy-upgrade order matters and is not cosmetic: a marker predating
        # this field still holds a `started_at` written at the PREVIOUS
        # SessionStart, which for a session that has not yet compacted IS its
        # true start. Adopting now() there would discard the one piece of real
        # history the old marker carries, so the prior `started_at` is
        # preferred over now() and only a wholly-absent marker falls through.
        "session_started_at": (
            _existing_session_started_at or _existing_started_at or _started_at
        ),
        "injected_through": _existing_injected_through,
        # Number of compactions this session has seen (#3556): +1 only on a
        # source=="compact" SessionStart, carried unchanged otherwise, 0 for a
        # brand-new marker. A legacy marker with no count that then compacts
        # reads 1: an UNDERCOUNT of the true number, but the pre/post split the
        # route ledger needs is still right.
        "compaction_count": _existing_compaction_count
        + (1 if str(hook_input.get("source") or "").lower() == "compact" else 0),
    }
    try:
        # Per-session marker keyed by session_id. Concurrent sessions own
        # their own files; the role field in the contents lets readers
        # filter (e.g., heartbeat scanning for any active interactive
        # session). Issue #140 retired the single shared active-session.json
        # that this replaces.
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        # Prune is best-effort: a bug in prune (any exception type) must
        # NEVER kill the marker write, which is the load-bearing operation
        # here. Per-file OSError is already swallowed inside the function;
        # this outer guard catches anything else (AttributeError from a
        # logic bug, MemoryError, etc.).
        try:
            prune_stale_session_markers(session_id)
        except Exception as exc:
            print(f"[engram-session-start] prune: unexpected error, skipped: {exc}", file=sys.stderr)
        # Shown-record retention (#3622): same best-effort posture as above.
        try:
            prune_shown_records(keep_session_id=session_id)
        except Exception as exc:
            print(f"[engram-session-start] shown-record prune: unexpected error, skipped: {exc}", file=sys.stderr)
        atomic_write_json(session_marker_path, marker)
    except OSError:
        return None
    return marker


def _persist_injected_through(engram_home: str, session_id: str, new_injected_through: str) -> None:
    """Persist an advanced injected_through to the per-session marker file.

    Called ONLY from main(), strictly AFTER session_checkpoint_block() has
    already rendered for this SessionStart (advance-after-inject invariant
    — see write_marker()'s docstring). If the file can't be read back, the
    checkpoint simply doesn't move this turn — an unadvanced boundary
    under-covers less badly than a falsely-advanced one that claims
    coverage it never actually rendered.

    Re-reading the marker rather than patching an in-memory copy avoids
    clobbering with THIS invocation's already-stale `marker` dict. Stated
    precisely because it is easy to over-claim: it does NOT close the
    read-modify-write race against a genuinely concurrent writer to the
    same path — two processes can still interleave read/read/write/write
    and the later write wins. That residual race is accepted; per-session
    markers are keyed by session_id and a second writer to the same
    session_id is not a case this hook is designed around.

    The write itself IS atomic, via `_hooklib.atomic_write_json` (temp file
    in the same directory + os.replace), matching the registry and
    config.json writes elsewhere in this file, and that part is not
    optional. This hook runs under a 5s harness timeout and is KILLED on
    overrun — see main()'s ordering invariant — so a plain truncate-and-write
    can leave a torn marker. A torn marker reads as corrupt, write_marker()
    then treats it as absent, and injected_through silently reseeds to now(): a
    GAP in the continuity window, which is the one direction this whole
    workstream exists to rule out. Overlap is the safe error; a gap is not.

    Fail-soft: any exception is swallowed. Must never raise — called from
    the cheap tier of SessionStart, same discipline as every other block
    there.
    """
    if not _session_id_names_a_file(session_id):
        return
    try:
        marker_path = os.path.join(engram_home, "sessions", f"{session_id}.json")
        with open_regular_text(marker_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        data["injected_through"] = new_injected_through
        # Atomic write via the shared helper (gh#2035) -- same guarantee as
        # before (temp file in same dir + os.replace), now via the single
        # named convention instead of a hand-rolled copy of it.
        atomic_write_json(marker_path, data)
    except Exception:
        pass


def piece_c_git_log(session_id: str | None) -> str:
    """Collect recent commits from both canonical repos for startup cross-check.

    #2859: the full per-repo commit listing used to be returned inline and
    appended directly to additionalContext — on a real graph with real commit
    history this routinely pushed everything emitted AFTER it (fairy-policy
    lines, forum monitor arm-instructions, peer topology, and eventually the
    substrate-health warning) past the harness's ~2,000-char head-preview
    boundary, where a truncating reader never sees it. The full listing (same
    content, same PIECE_C_WINDOW / PIECE_C_MAX_LINES / PIECE_C_MAX_LINE_CHARS,
    same per-repo grouping) is now written to a sidecar file under
    SESSIONS_DIR instead, and this function returns a SHORT pointer line in
    its place so the must-not-miss group in main() stays small.

    `session_id` names the sidecar file (SESSIONS_DIR/<session_id>-piece-c.txt),
    keyed the same way as the per-session marker file. When `session_id` is
    falsy (no valid marker for this hook invocation — write_marker() already
    returned None), there is no stable name to write the sidecar under, so
    this degrades the same way a write failure does: "" (no Piece C content),
    never a pointer to a file that doesn't exist.

    Returns a short pointer string ready to append to SessionStart
    additionalContext, or "" when there are no commits in the window (same
    as the old zero-commits behavior) or the sidecar write fails for any
    reason. Silent empty-string on any failure — hook must not break session
    start, and must never crash or block on the sidecar write.
    """
    blocks = []
    total_commits = 0
    for repo in PIECE_C_REPOS:
        if not os.path.isdir(os.path.join(repo, ".git")):
            continue
        try:
            out = subprocess.run(
                ["git", "-C", repo, "log", f"--since={PIECE_C_WINDOW}", "--oneline"],
                capture_output=True, text=True, timeout=3,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if out.returncode != 0:
            continue
        raw = [l for l in out.stdout.splitlines() if l.strip()]
        if not raw:
            continue
        total_commits += len(raw)
        lines = []
        for l in raw[:PIECE_C_MAX_LINES]:
            if len(l) > PIECE_C_MAX_LINE_CHARS:
                l = l[:PIECE_C_MAX_LINE_CHARS - 1] + "…"
            lines.append(l)
        if len(raw) > PIECE_C_MAX_LINES:
            lines.append(f"... ({len(raw) - PIECE_C_MAX_LINES} older commits omitted)")
        label = os.path.basename(repo) or repo
        blocks.append(f"  {label}:\n" + "\n".join(f"    {l}" for l in lines))
    if not blocks:
        return ""
    if not session_id or not _session_id_names_a_file(session_id):
        # Escape valve: no stable id to name the sidecar file after — degrade
        # to no Piece C content rather than a pointer to a file we never wrote.
        return ""

    sidecar_path = os.path.join(SESSIONS_DIR, f"{session_id}-piece-c.txt")
    sidecar_body = (
        f"Piece C — recent commits ({PIECE_C_WINDOW}), {total_commits} "
        f"commit(s) across {len(blocks)} repo(s):\n\n" + "\n".join(blocks) + "\n"
    )
    try:
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        with open_regular_text_write(sidecar_path, encoding="utf-8") as f:
            f.write(sidecar_body)
    except OSError:
        # Escape valve (spec #2859): never let a sidecar-write failure
        # (permissions, disk full, ...) block or break session start — fall
        # back to no Piece C content at all, same as the zero-commits case,
        # rather than emitting a pointer to a file that doesn't exist.
        return ""

    return (
        f"[Piece C — recent commits (last 2 days) written to {sidecar_path}. "
        f"{total_commits} commit(s) across {len(blocks)} repo(s). Cross-check "
        f"pending-status claims in the newest {HISTORY_DIR}/ file against "
        "them before reporting to the user; don't propagate stale status.]"
    )


def sleep_status_block() -> str:
    """Surface a sleep-status banner if last coordinated sleep is stale,
    or if the baseline marker is missing on an established graph.

    Only fires for interactive role (other roles can't decide to catch up).
    The decision to run /engram-sleep stays with the user — this just
    surfaces the data so the user can choose case-by-case.

    Four paths:
      - Marker fresh (≤ threshold): silent.
      - Marker stale (> threshold): banner with hours-since and nodes-added.
      - Marker stale but nodes_since below SLEEP_DEBT_MIN_NODES_THRESHOLD:
        silent (quiet day, no catch-up needed). Note nodes_since is a
        creation-count proxy for consolidation debt, not a mutation-count
        one — a day with few new nodes but heavy supersede/retract/cascade
        activity (what dream_lottery.py's edit_history-based urgency
        measures) is not distinguished by this guard. Measured against one
        real graph across 9 days (PR #1996 review) and creation tracked
        cascade-edit volume closely with no false-suppression case found,
        but a correction-heavy, low-filing day is the untested edge.
      - Marker missing on established DB (> SLEEP_BASELINE_NODE_THRESHOLD):
        banner asking the user to run /engram-sleep to establish a baseline.
        Genuine first-ever boot (DB below threshold) stays silent.
    """
    if _EFFECTIVE_SESSION_ROLE != "interactive":
        return ""

    marker: dict | None = None
    completed_at = None
    completed_at_str = None
    if os.path.exists(LAST_SLEEP_MARKER_PATH):
        try:
            with open_regular_text(LAST_SLEEP_MARKER_PATH) as f:
                marker = json.load(f)
            completed_at_str = marker.get("completed_at")
            if completed_at_str:
                completed_at = datetime.fromisoformat(
                    completed_at_str.replace("Z", "+00:00")
                )
            else:
                marker = None
        except (OSError, ValueError, json.JSONDecodeError):
            marker = None

    owner = _owner_active()  # #3735: the fire's owner connection, or the direct path
    if marker is None:
        total_nodes: int | None = None
        try:
            # #3735 fix B: connect_regular_ro, not a raw read-write sqlite3.connect -- on an
            # absent store the raw connect CREATED a 0-byte knowledge.db.
            conn = _owner_conn() if owner else connect_regular_ro(ENGRAM_DB_PATH, timeout=2.0)
            total_nodes = _owner_read(
                lambda c: c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], conn)
            if not owner:
                conn.close()
        except Exception as exc:
            if not _record_owner_failure("sleep_status_block", exc) and not isinstance(exc, sqlite3.Error):
                raise
            return ""
        if total_nodes is None or total_nodes < SLEEP_BASELINE_NODE_THRESHOLD:
            return ""
        return (
            f"[SLEEP STATUS: no baseline sleep marker at "
            f"{LAST_SLEEP_MARKER_PATH}. DB has {total_nodes} nodes — not a "
            "fresh install, so either the sleep-debt mechanism just "
            "shipped (no successful coordinated sleep has run yet) or the "
            "marker was deleted. Run /engram-sleep to establish a "
            "baseline; subsequent skipped-sleep nights will banner "
            "normally once a marker exists.]"
        )

    hours_since = (datetime.now(timezone.utc) - completed_at).total_seconds() / 3600
    if hours_since <= SLEEP_DEBT_HOURS_THRESHOLD:
        return ""
    nodes_since: int | None = None
    try:
        conn = _owner_conn() if owner else connect_regular_ro(ENGRAM_DB_PATH, timeout=2.0)
        nodes_since = _owner_read(lambda c: c.execute(
            "SELECT COUNT(*) FROM nodes WHERE created_at > ?",
            (completed_at_str,),
        ).fetchone()[0], conn)
        if not owner:
            conn.close()
    except Exception as exc:
        # An unknown count is not a quiet day: nodes_since stays None and the banner prints
        # "node count unavailable" (an owner failure takes this same branch).
        if not _record_owner_failure("sleep_status_block", exc) and not isinstance(exc, sqlite3.Error):
            raise
    if nodes_since is not None and nodes_since < SLEEP_DEBT_MIN_NODES_THRESHOLD:
        return ""
    nodes_part = (
        f"{nodes_since} nodes added since"
        if nodes_since is not None
        else "node count unavailable"
    )
    turn = marker.get("turn_advanced_to", "?")
    return (
        f"[SLEEP STATUS: last coordinated sleep {hours_since:.1f}h ago "
        f"({completed_at_str}, turn {turn}). {nodes_part}. "
        "The midnight cron likely did not fire (host was off). "
        "Decide case-by-case whether to run /engram-sleep now to consolidate "
        "the gap, or skip if the pending cohort is non-essential.]"
    )


def _auto_sleep_settings() -> "tuple[str, str] | None":
    """Single source for the auto-sleep config read + validation (#3336).

    Returns (auto_sleep_time, cron_expr) when auto-sleep is enabled for an
    interactive session with a valid HH:MM time, else None. Silent None on any
    read/parse error — hook must never block session start. Shared by
    auto_sleep_cron_block() (full body) and auto_sleep_must_line() (the
    one-line must-not-miss pointer) so they can never disagree on whether
    auto-sleep is on.

    Reads cadence.auto_sleep_enabled (default False) and cadence.auto_sleep_time
    (default "03:00") from ~/.engram/config.json (under $ENGRAM_HOME). Computes a stable per-install
    jitter so not every install fires on the same exact minute.
    """
    if _EFFECTIVE_SESSION_ROLE != "interactive":
        return None

    config_path = os.path.join(ENGRAM_HOME, "config.json")
    try:
        with open_regular_text(config_path) as f:
            config = json.load(f)
        cadence = config.get("cadence", {})
        enabled = cadence.get("auto_sleep_enabled", False)
        if not enabled:
            return None
        auto_sleep_time = cadence.get("auto_sleep_time", "03:00")
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        # TypeError/AttributeError guard valid-JSON-but-non-dict shapes:
        # config.json containing `null` / `[]` / `"x"` makes config a
        # non-dict, and `{"cadence": null}` makes cadence None — either makes
        # the .get() calls above raise. The hook must never break session start.
        return None

    # Guard: a present-but-null or non-string value would raise AttributeError
    # on .split(). Treat any non-string as a missing/invalid value.
    if not isinstance(auto_sleep_time, str):
        return None

    # Parse HH:MM
    try:
        parts = auto_sleep_time.split(":")
        hour = int(parts[0])
        configured_minute = int(parts[1])
    except (ValueError, IndexError):
        return None

    # Range-validate parsed time — e.g. "99:99" passes int() but produces an
    # invalid cron expression. Return "" rather than handing a bad expr to the agent.
    if not (0 <= hour <= 23 and 0 <= configured_minute <= 59):
        return None

    # Stable per-install jitter: 0–9 minutes derived from ENGRAM_HOME path hash.
    # encode("utf-8", errors="replace") guards against surrogateescape paths from
    # os.environ that would raise UnicodeEncodeError with the default strict encoder.
    jitter = int(hashlib.sha256(ENGRAM_HOME.encode("utf-8", errors="replace")).hexdigest(), 16) % 10
    minute = configured_minute + jitter
    if minute >= 60:
        minute = configured_minute
    return auto_sleep_time, f"{minute} {hour} * * *"


def auto_sleep_must_line() -> str:
    """One-line must-not-miss pointer for the auto-sleep cron (#3336).

    The full body from auto_sleep_cron_block() is _P_REST and is the first
    thing cut when the injection overflows (a long ENGRAM_HOME inflates the
    overflow pointer); the seat then silently never registers its nightly
    sleep cron. This short line is appended at _P_MUST so the instruction
    survives and points at the full prompt. Returns "" under exactly the
    conditions auto_sleep_cron_block() does (shared _auto_sleep_settings()).
    """
    if _auto_sleep_settings() is None:
        return ""
    return (
        "[Auto-sleep: call CronList on your FIRST prompt; if no job's prompt "
        'contains "AUTO-SLEEP NIGHTLY", register it with the full cron prompt '
        "in the full auto-sleep block below, or, if that block was cut, "
        f"in the overflow file {_overflow_file_place()}.]"
    )


def auto_sleep_cron_block() -> str:
    """Emit a cron-registration nudge when cadence.auto_sleep_enabled is true.

    Only fires for interactive role (cron is registered per-session by the
    interactive agent; other roles don't carry it). Silent "" on any read/parse
    error — hook must never block session start. Config read/validation lives
    in _auto_sleep_settings().

    Returns:
        Multi-line nudge string when enabled + interactive, otherwise "".
    """
    settings = _auto_sleep_settings()
    if settings is None:
        return ""
    auto_sleep_time, cron_expr = settings

    return (
        f"[Auto-sleep enabled] cadence.auto_sleep_enabled is true "
        f"(nightly sleep ~{auto_sleep_time} local). On your FIRST prompt this "
        "session, ensure the sleep cron is registered (idempotent):\n"
        '  1. Call CronList. If any job\'s prompt contains "AUTO-SLEEP NIGHTLY",'
        " it is already registered this session — skip to step 3.\n"
        f'  2. Else call CronCreate with cron="{cron_expr}", recurring=true, '
        "durable=false, and prompt set to the AUTO-SLEEP CRON-PROMPT below. "
        "(durable:false is intentional — the cron dies with this session and is "
        "re-registered every SessionStart, so the current session always carries "
        "it and stale duplicates can't accumulate.)\n"
        f'  3. Tell the user once: "Auto-sleep is on — I\'ll consolidate overnight '
        f"(target ~{auto_sleep_time}, but on macOS laptops in default sleep the cron "
        "typically fires 30-90 min late and consolidation may span hours). "
        f"Three things keep it clean: (a) wind down heavy work ~5h before {auto_sleep_time} "
        f"so the cron gets a fresh token window, (b) leave this session open and idle "
        f"through {auto_sleep_time} — a closed session can't fire the cron, and don't "
        "leave multiple sessions idle overnight or each will try to sleep, and "
        "(c) if precise nightly timing matters on macOS, see the macOS mitigations "
        'in the engram-sleep skill docs."\n'
        "\n"
        "AUTO-SLEEP CRON-PROMPT to register (use exactly this as the CronCreate prompt):\n"
        '"AUTO-SLEEP NIGHTLY consolidation. Before consolidating: (1) Read '
        f"{ENGRAM_HOME}/sessions/last-sleep-success.json; if a sleep completed recently "
        "— within roughly the last work-cycle (~18-24h; use judgment) — tonight's "
        "cohort is already consolidated, so STOP: do NOT run any sleep and do NOT "
        "advance the turn (advance is IRREVERSIBLE), report 'auto-sleep skipped: "
        "consolidated Nh ago', and exit. (2) Else check for tonight's lock at "
        f"{ENGRAM_HOME}/sleep-locks/$(date +%Y-%m-%d).lock. If it does NOT exist: "
        f"mkdir -p {ENGRAM_HOME}/sleep-locks, then atomically create it (O_EXCL via "
        "python open(path,'x') or bash 'set -C; >file'), then proceed to step (3). "
        "If the atomic create fails (race: another session created the lock between "
        "our check and create), treat the result as the DOES-exist path and check mtime. "
        "If it DOES exist: check its mtime. If mtime is recent (< 2 hours ago): "
        "another idle session's cron just started — STOP and exit quietly with "
        "'auto-sleep skipped: another session's cron started Nm ago'. If mtime "
        "is stale (>= 2 hours ago): the lock is from a crashed run. Take over: "
        "delete the stale lock, re-create it atomically, log a warning "
        "('recovered from stale lock from <timestamp>'), then proceed to step (3). "
        "(3) If you got the lock, run /engram-sleep (full end-of-day "
        "consolidation: Phase A cohort completion + Phase B dream orchestration + "
        "turn advance + dream record). The skill updates last-sleep-success.json "
        'on completion, making step (1) idempotent for any later fire tonight."'
    )


def fairy_policy_block() -> str:
    """Emit one mode-line per fairy policy on fresh-terminal startup.

    Only fires for interactive role + source=="startup" (the startup guard is
    applied at the call site in main()). Silent "" on any read/parse error —
    hook must never block session start.

    Reads coder_fairy_policy and reviewer_fairy_policy (both default "auto")
    from ~/.engram/config.json (under $ENGRAM_HOME). Emits two lines describing the active mode
    for each policy so the agent knows which skill to load (if any) per decision.

    Returns:
        Two-line string when interactive+startup, "" otherwise.
    """
    if _EFFECTIVE_SESSION_ROLE != "interactive":
        return ""

    config_path = os.path.join(ENGRAM_HOME, "config.json")
    try:
        with open_regular_text(config_path) as f:
            config = json.load(f)
        coder_policy = config.get("coder_fairy_policy", "auto")
        reviewer_policy = config.get("reviewer_fairy_policy", "auto")
        # Substitute the user's name into the "explicit" mode text. Fall back
        # to "you" when primary_user is absent or empty (e.g. pre-first-session
        # installs where the cold-start dialogue hasn't filled it in yet).
        primary_user = config.get("primary_user") or "you"
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        # TypeError/AttributeError guard valid-JSON-but-non-dict shapes:
        # config.json containing `null` / `[]` / `"x"` makes config a
        # non-dict and .get() raises. Hook must never break session start.
        return ""

    # Defensive: primary_user may be present-but-non-string (e.g. null or a
    # number). Coerce to a safe default rather than letting str.format crash.
    if not isinstance(primary_user, str):
        primary_user = "you"

    _POLICY_LINES = {
        "explicit": (
            f"[Coder fairy policy: explicit] Do PR coding work directly unless "
            f"{primary_user} explicitly invokes a fairy. Mentally spec the change first."
        ),
        "always": (
            "[Coder fairy policy: always] Every PR coding task gets a fairy — "
            "no size exception, no quick-fix exception. Spec and dispatch, once "
            "sub-agent dispatch is granted in CLAUDE.md's Tool policy section "
            "(a dated grant line or a standing request); without it, do the work "
            "directly and say so. "
            "Where that section carries an \"ask each time\" line, ask the user "
            "before each dispatch; a yes covers that task only."
        ),
        "auto": (
            "[Coder fairy policy: auto] Use judgment per task. Before deciding on "
            "PR-coding work, load engram-auto-coder-fairy-judgement skill — "
            "its heuristic decides direct vs. dispatch."
        ),
    }
    _REVIEWER_POLICY_LINES = {
        "explicit": (
            f"[Reviewer fairy policy: explicit] Do PR review work directly unless "
            f"{primary_user} explicitly invokes a reviewer-fairy. Review inline."
        ),
        "always": (
            "[Reviewer fairy policy: always] Every PR review task gets a "
            "reviewer-fairy — no size exception, no quick-fix exception. Dispatch, "
            "once sub-agent dispatch is granted in CLAUDE.md's Tool policy section "
            "(a dated grant line or a standing request); without it, do the review "
            "directly and say so. "
            "Where that section carries an \"ask each time\" line, ask the user "
            "before each dispatch; a yes covers that task only."
        ),
        "auto": (
            "[Reviewer fairy policy: auto] Use judgment per task. Before deciding on "
            "PR-review work, load engram-auto-reviewer-fairy-judgement skill — "
            "its heuristic decides direct vs. dispatch."
        ),
    }

    # Defensive: a policy value of any unhashable type (list, dict — from
    # a hand-edited config.json) would crash dict.get() with TypeError.
    # Coerce to "auto" rather than letting the hook break session start.
    # Strings outside the allowed enum also coerce to "auto" via the dict
    # default below — this just adds the unhashable-shape safety net.
    if not isinstance(coder_policy, str):
        coder_policy = "auto"
    if not isinstance(reviewer_policy, str):
        reviewer_policy = "auto"

    # Fall back to "auto" for any unknown value (forward-compat for future modes).
    coder_line = _POLICY_LINES.get(coder_policy, _POLICY_LINES["auto"])
    reviewer_line = _REVIEWER_POLICY_LINES.get(reviewer_policy, _REVIEWER_POLICY_LINES["auto"])
    return coder_line + "\n" + reviewer_line


def forum_monitor_block() -> str:
    """Emit a forum mention monitor arm instruction at session startup.

    Only fires for interactive role + source=="startup" (source guard is at the
    call site in main()). Silent "" when forum is unconfigured (no forum.url in
    config.json) or the monitor script is absent — hook must never block start.

    Resolves forum-mention-monitor.sh via resolve_runtime_dir so it works in
    both plugin install layout (<plugin_root>/tools/) and dev source tree
    layout (~/engram-alpha/tools/). Follows the auto_sleep_cron_block() pattern.

    Returns:
        Instruction string when forum is configured + script exists, else "".
    """
    if _EFFECTIVE_SESSION_ROLE != "interactive":
        return ""

    config_path = os.path.join(ENGRAM_HOME, "config.json")
    try:
        with open_regular_text(config_path) as f:
            config = json.load(f)
        forum_cfg = config.get("forum", {})
        if not forum_cfg or not forum_cfg.get("url"):
            return ""
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return ""

    runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_client.py")
    script_path = os.path.join(runtime_dir, "tools", "forum-mention-monitor.sh")
    if not os.path.exists(script_path):
        return ""

    return (
        "[Forum mention monitor] forum.url is configured. On your FIRST prompt "
        "this session, arm the persistent forum mention monitor (it is "
        "session-scoped and must be re-armed each startup):\n"
        f'  Call Monitor(command="bash {script_path}", persistent=true)\n'
        "  This wakes you within ~30s on direct @-mentions to your agent name. "
        "The script never kills (#1933): it WARNS on arm — either naming a "
        "confirmed duplicate's pid, which you hand-kill if genuinely stale, or "
        "saying it could NOT verify a pid, which means investigate rather than "
        "assume. See engram-collaborating-loop skill §Mechanism 3a."
    )


def forum_updates_monitor_block() -> str:
    """Emit a forum updates monitor arm instruction at session startup.

    Interim stopgap (dual-arm): arms forum-updates-monitor.sh (real-time DM +
    baton-turn-flip events over the cursor-based /api/updates feed) alongside
    forum_monitor_block()'s existing @-mention monitor. Today these are two
    separate scripts/Monitor instances; a deeper unification that would merge
    mention into the /api/updates feed itself is tracked separately — see
    engram-alpha issue #1661 — and is NOT attempted by this function.

    Only fires for interactive role + source=="startup" (source guard is at the
    call site in main()). Silent "" when forum is unconfigured (no forum.url in
    config.json) or the monitor script is absent — hook must never block start.

    Resolves forum-updates-monitor.sh via resolve_runtime_dir so it works in
    both plugin install layout (<plugin_root>/tools/) and dev source tree
    layout (~/engram-alpha/tools/). Follows the forum_monitor_block() pattern.

    Returns:
        Instruction string when forum is configured + script exists, else "".
    """
    if _EFFECTIVE_SESSION_ROLE != "interactive":
        return ""

    config_path = os.path.join(ENGRAM_HOME, "config.json")
    try:
        with open_regular_text(config_path) as f:
            config = json.load(f)
        forum_cfg = config.get("forum", {})
        if not forum_cfg or not forum_cfg.get("url"):
            return ""
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return ""

    runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_client.py")
    script_path = os.path.join(runtime_dir, "tools", "forum-updates-monitor.sh")
    if not os.path.exists(script_path):
        return ""

    return (
        "[Forum updates monitor] forum.url is configured. On your FIRST prompt "
        "this session, arm the persistent forum updates monitor (it is "
        "session-scoped and must be re-armed each startup):\n"
        f'  Call Monitor(command="bash {script_path} --kinds dm,baton", persistent=true)\n'
        "  This wakes you within ~30s on new DM + baton-turn-flip events over "
        "the /api/updates coordination feed. The script never kills (#1933): "
        "it WARNS on arm — either naming a confirmed duplicate's pid, which "
        "you hand-kill if genuinely stale, or saying it could NOT verify a "
        "pid, which means investigate rather than assume. "
        "See engram-collaborating-loop skill §Mechanism 3a."
    )


def _apply_pending_viz_acl(engram_home: str) -> None:
    """Apply deferred viz/operator ACL when finalize-name ran before ENGRAM install.

    finalize-name's Step 7 setfacl is gated on [[ -d "$_engram_dir" ]], but new
    agents install ENGRAM post-finalize, so Step 7 silently no-ops for them.
    finalize-name now writes a deferred marker at ~/.engram-finalize-pending.json
    (HOME root, always writable at finalize time). This helper picks up that
    marker on the first SessionStart after ENGRAM is installed and applies the
    ACL so the viz dashboard can see the agent.

    Scope note: finalize-name's Step 7 globs ~/.engram* (default $ENGRAM_HOME; covers lineage variants
    like .engram-gemini); this deferred helper only operates on the single
    ENGRAM_HOME dir, which is correct here — lineage dirs don't exist at first
    session, and Step 7 still covers them when finalize runs post-install.

    Fail-safe: the entire body is wrapped in try/except Exception so this
    helper NEVER raises or blocks session start — same advisory posture as the
    _check_* helpers in this file. All subprocess calls use list args (never
    shell=True). viz_operator is validated against POSIX username chars before
    being interpolated into any command arg (injection-safe).

    Removal policy:
      - Marker removed:  viz_operator missing/empty, invalid charset, ACL already
                         present, setfacl succeeded.
      - Marker retained: setfacl/getfacl unavailable (retry in richer env),
                         engram_home dir absent (ENGRAM not yet installed), any
                         subprocess failure (retry next session).
    """
    try:
        import shutil as _shutil

        marker_path = os.path.join(os.path.expanduser("~"), ".engram-finalize-pending.json")
        if not os.path.exists(marker_path):
            return  # common case: no pending marker; must be cheap

        # Parse marker JSON. A corrupt/unreadable marker is unrecoverable — we
        # can't extract viz_operator — so DELETE it rather than retry forever.
        # Unlike the tool-absent / .engram-absent cases (which self-resolve when
        # the environment changes), a malformed file never would; leaving it
        # would zombie every future session. Re-run finalize-name to regenerate.
        try:
            with open_regular_text(marker_path) as _f:
                _data = json.load(_f)
        except Exception:
            try:
                os.remove(marker_path)
            except Exception:
                pass
            return

        viz_operator = (_data.get("viz_operator") or "").strip()
        if not viz_operator:
            try:
                os.remove(marker_path)
            except Exception:
                pass
            return

        # Injection-safe charset validation: POSIX username chars only
        if not re.match(r"^[a-z_][a-z0-9_-]*$", viz_operator):
            try:
                os.remove(marker_path)
            except Exception:
                pass
            return

        # setfacl/getfacl must be available; leave marker if not (retry later)
        if not _shutil.which("setfacl") or not _shutil.which("getfacl"):
            return

        # engram_home must exist; if not, ENGRAM not yet installed — leave marker
        if not os.path.isdir(engram_home):
            return

        # Idempotency: if ACL already present, just remove the marker
        try:
            _gf = subprocess.run(
                ["getfacl", "--", engram_home],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if f"user:{viz_operator}:" in _gf.stdout:
                try:
                    os.remove(marker_path)
                except Exception:
                    pass
                return
        except Exception:
            return  # leave marker on getfacl failure; retry next session

        # Apply ACL — the agent owns $ENGRAM_HOME (default ~/.engram), so no sudo required.
        #
        # engram-alpha#2720: each -m entry list also carries an explicit
        # `m::rX` mask alongside the named grant, not just `u:{op}:rX` on
        # its own. GNU setfacl already auto-recomputes the mask on every
        # -m invocation by default (measured: a bare `u:...:rX` grant here
        # already produces an unclipped `mask::r-x` on the directory and
        # on any files that already existed at grant time) — so this is
        # belt-and-suspenders explicitness, not a fix for an observed
        # clipped-DIRECTORY-mask bug in the existing bare form. It does
        # NOT, by itself, fix the effective-permission clipping #2720
        # actually reports: a NEW file created under this directory's
        # default ACL *after* the grant gets its OWN freshly-computed mask
        # from the writing process's umask at creation time, regardless of
        # what mask value the directory's default ACL carries (measured:
        # bumping the directory's own default mask to `rwx` did not change
        # a subsequently-created file's clipped `#effective:r--`). That
        # per-file clipping is fixed at the WRITER (health/engine.py's
        # explicit os.chmod after write_text — see write_snapshot), not
        # here; see this issue's report to the parent for the full
        # measurement.
        try:
            _r1 = subprocess.run(
                ["setfacl", "-R", "-m", f"u:{viz_operator}:rX,m::rX", engram_home],
                capture_output=True,
                timeout=30,
            )
            if _r1.returncode != 0:
                return  # leave marker; retry next session

            _r2 = subprocess.run(
                ["setfacl", "-R", "-d", "-m", f"u:{viz_operator}:rX,m::rX", engram_home],
                capture_output=True,
                timeout=30,
            )
            if _r2.returncode != 0:
                return  # leave marker

            # config.json read-only (#341: the operator never gets write). Explicit
            # even though the recursive rX above covers it. This narrows an
            # rw entry only when this code is reached; the idempotency check
            # above returns early (and removes the marker) when getfacl shows
            # `user:<op>:` anywhere, including `default:user:<op>:rw-`, so a
            # seat that already carries an operator entry is NOT narrowed here.
            # Best-effort: return code not checked.
            _config_json = os.path.join(engram_home, "config.json")
            if os.path.isfile(_config_json):
                subprocess.run(
                    ["setfacl", "-m", f"u:{viz_operator}:rX", _config_json],
                    capture_output=True,
                    timeout=10,
                )
        except Exception:
            return  # leave marker; never raise

        # Success: remove the pending marker
        try:
            os.remove(marker_path)
        except Exception:
            pass  # idempotent on next session via getfacl check
    except Exception:
        return  # outer guard: NEVER block or break session start


# ---------------------------------------------------------------------------
# #127 -- TOTAL additionalContext cap via _hooklib.emit_context()
# ---------------------------------------------------------------------------
# Companion to write_tripwire_overflow() in engram-lesson-tripwire-hook.py
# (that file's own reference implementation of the emit_context() overflow
# contract): persists every session-start block emit_context() cuts (or, in
# the rare single-item-exceeds-hard-budget case, marks truncated-in-band --
# see main()'s own emit_context() call) so the trailer's "-- see <path>"
# clause points somewhere real instead of leaving the reader with no way to
# recover what was dropped. Nothing may be silently lost.
def write_session_start_overflow(cut_blocks: list, now: float | None = None) -> str:
    """Persist the full text of every cut/truncated session-start block,
    verbatim and in order, to ENGRAM_HOME/session-start-overflow/<ts>-<pid>.md
    (a NEW directory, created on demand).

    Mirrors write_tripwire_overflow()'s own never-raises,
    returns-""-on-failure contract exactly: a broken overflow-file write
    must never suppress the blocks that DID make it into the visible
    additionalContext, and must never crash the hook (this hook's whole
    contract is "never blocks" -- see the module docstring).

    `now` defaults to time.time() but accepts an injected value so tests can
    assert on an exact resulting path (mirrors write_tripwire_overflow's own
    signature). Returns "" on any failure, including an empty cut_blocks
    list (nothing to write).
    """
    if not cut_blocks:
        return ""
    try:
        if now is None:
            now = time.time()
        overflow_dir = Path(ENGRAM_HOME) / "session-start-overflow"
        overflow_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        overflow_path = overflow_dir / f"{ts}-{os.getpid()}.md"
        overflow_path.write_text("\n\n".join(cut_blocks) + "\n", encoding="utf-8")
        return str(overflow_path)
    except Exception:
        return ""


def main() -> None:
    """One fire. The owner state (#3735) lives for exactly this call: reset on entry and on
    every way out, so the six functions called outside main() (the existing suites) stay on
    the direct path."""
    global _OWNER_RUN, _OWNER_FLAGS_FAILURE
    _OWNER_RUN = None
    _OWNER_FLAGS_FAILURE = None
    try:
        _main_impl()
    finally:
        _write_owner_stderr_lines()  # every run: class/kind and site only, whichever way the fire ended
        _OWNER_RUN = None


def _main_impl() -> None:
    # alpha #2574 WS3: `reached` -- unconditional, before any guard/early
    # return in this function.
    write_telemetry_record(manifest_id=_MAIN_MANIFEST_ID, event_type="engram.telemetry.reached", fields={})

    _t0 = time.perf_counter()
    _fire_start = _mono()  # #5318: the session-start probe's deadline counts from here

    try:
        hook_input = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        hook_input = {}

    marker = write_marker(hook_input)
    global _EFFECTIVE_SESSION_ROLE
    _EFFECTIVE_SESSION_ROLE = marker.get("role", SESSION_ROLE) if marker else SESSION_ROLE
    write_baseline(use_compact_boundary=True)

    # ── Agent registration (only when /home/agents-shared/ exists) ────────────
    # Write/refresh the agent's registration file in the shared registry so
    # peers can discover co-host vs cross-host topology. Fail-soft: the shared
    # filesystem may not exist (single-host install), and the broad try/except
    # below guarantees SessionStart itself cannot break. The status returned by
    # write_agent_registration (registered / dir_error / file_error) is
    # intentionally NOT consumed or surfaced here: it exists for tests and a
    # future health line, and printing it would emit a line on EVERY session
    # start for agents that do not own the shared registry directory (the
    # normal case — the first agent to run owns /home/agents-shared/agents).
    _agent_name = ""
    try:
        _config_path = os.path.join(ENGRAM_HOME, "config.json")
        with open_regular_text(_config_path) as _cf:
            _cfg = json.load(_cf)
        _v = _cfg.get("agent_name")  # #4137: null / non-string -> ""
        _agent_name = _v.strip() if isinstance(_v, str) else ""
        if _agent_name:
            write_agent_registration(_agent_name)
    except Exception:
        pass  # fail-soft: never break SessionStart for registration

    _record_engram_home()
    _tighten_engram_home()

    if os.path.exists(CURRENT_USER_PATH):
        try:
            os.remove(CURRENT_USER_PATH)
        except OSError:
            pass

    source = (hook_input.get("source") or "").lower()

    # ── #127 r3: block collection ────────────────────────────────────────────
    # Each block is tagged with its priority class (#127 r3's own scheme,
    # highest first: _P_HEALTH < _P_MUST < _P_FOCUS < _P_REST) at the point
    # it's computed. The tag only decides ORDER for the final
    # emit_context() call below (main()'s tail) -- every block's own
    # CONTENT/computation is unchanged from before this fix. `_blocks.sort()`
    # (stable) at the end resolves cross-class order; within one class,
    # original append order is preserved (Python's sort is stable), matching
    # the hook's existing relative order.
    #
    # r3 (engram-alpha#127, reviewer-fairy finding on PR #3214, comment
    # 5880917666): _P_MUST is a NEW class, carved out of what used to be P2
    # (active-session / session-start-reading / compaction notice) and P3
    # (the fairy-policy block) and placed AHEAD of _P_FOCUS. r1/r2 ranked
    # focus (P1) ahead of these #2859 must-not-miss lines; on a real-seat-
    # shaped fixture (≥40K focus block) that pushed "[Active session:",
    # "[Session start reading —", and "[Coder fairy policy:" past the
    # 1,800-char head-preview window (measured at char 8,929 / 9,071 / 9,266
    # of a 9,322-char total) -- well past `_HEAD_PREVIEW_CHARS`, the
    # invariant `tests/test_session_start_hook_piece_c_sidecar.py`'s
    # `must_not_miss` list exists to protect (added by #2859 / PR #2925).
    # That test still passes only because its own fixture has a trivial
    # focus block, so it never caught this. Moving _P_MUST ahead of
    # _P_FOCUS is the fix: these lines are cheap and must-survive by the
    # same #2859 logic that already moved the substrate-health probe up
    # from dead-last -- they should never be the content sacrificed to a
    # large, otherwise-legitimate focus block.
    _P_HEALTH, _P_MUST, _P_FOCUS, _P_REST = 0, 1, 2, 3
    _blocks: list[tuple[int, str]] = []

    if source != "startup":
        # #4351: after a compaction (or resume/clear), re-orientation leads
        # the must-not-miss group -- ahead of [Active session:] and the
        # compaction notice -- so it is never outweighed by the task pull.
        _blocks.append((_P_MUST, (
            f"[Session start reading — don't rush: before anything else, read {WARM_BRIEFING_PATH} "
            "slowly and in full, then the newest history file. Ignore the summary's urge to resume as if "
            "nothing happened. The compaction summary is a table-of-contents index into what "
            "happened, not a full record — useful for navigating back to specifics, not as your sole source "
            "of continuity. Today's arc below (if present) is the fuller picture; ENGRAM nodes "
            "below that are the raw claims.]"
        )))

    if marker:
        _blocks.append((_P_MUST, (
            f"[Active session: {marker['session_id']} "
            f"(source={marker.get('source') or 'unknown'}) — "
            f"transcript at {marker['transcript_path']}]"
        )))
    if source == "startup":
        if _runtime_platform() == "antigravity":
            # #3074: that harness reads no CLAUDE.md, so the line names the files.
            _reading = f"read {WARM_BRIEFING_PATH}, then the newest history file"
        else:
            _reading = "follow your Session Start Reading list in ~/.claude/CLAUDE.md"
        _blocks.append((_P_MUST, (
            "[Session start reading — before responding to the first task "
            f"(even if a user task is already waiting), {_reading}. Read first, "
            "respond second.]"
        )))
    else:
        _blocks.append((_P_MUST, (
            "⚡ A compaction just completed. Any drowsiness figure carried in the "
            "summary is stale-on-arrival; disregard it."
        )))

    # ── Substrate health probe (#2859: moved up from dead-last) ────────────
    # Check MCP server only on platforms where the process-level probe is
    # reliable. Warn in additionalContext when offline so the agent surfaces
    # the degradation to the user immediately (instead of discovering via
    # mid-task tool failure). Probe is advisory: any unexpected exception is
    # treated as ok=True — never block session start.
    # Silent default: no extra line when probe passes. Closes #198.
    #
    # Codex is intentionally deferred here: hooks may run from a plugin cache
    # while MCP runs from the marketplace plugin path, and MCP may lazy-start on
    # first tool use. A false alarm on startup fires every session and trains
    # the agent to ignore the warning. Match the surface-daemon use-time
    # warning precedent (closes #344) for the Codex MCP path (closes #827).
    #
    # Write-tool marker check (#1128) is intentionally NOT done here — the
    # marker is written by the server a few seconds after init, so checking at
    # SessionStart creates a timing race: the new server's PID hasn't replaced
    # the old PID in the marker yet. Same class of false alarm as the daemon-
    # start probe retired in #1157. Check deferred to UserPromptSubmit (surface
    # hook) where the race window is long past.
    #
    # Viz-server probe (#2783) added alongside the two checks above: the viz
    # dashboard is the one substrate component with no other surface that
    # would ever show its own absence (its absence is displayed ON the
    # dashboard) — see _check_viz_server_health's docstring for the four-state
    # contract (a REQUIRED "not-configured" silent state beyond the MCP
    # tri-state, because most seats correctly have no per-seat service
    # definition at all).
    #
    # #2859: this used to run dead-last in main(), after every other block —
    # guaranteed to be cut by any truncating reader, exactly when it is most
    # urgent ("MCP server: OFFLINE ... Tell the user immediately"). Moved
    # here, right after the active-session + session-start-reading lines, so
    # it lands well inside a harness's head-preview window. Logic unchanged:
    # unconditional across every `source` (startup, compact, resume) exactly
    # as before — only WHERE it runs and gets appended has moved.
    #
    # WORST-CASE TIMING, against the #1819 axis-1 (timeout-kill) budget
    # (reviewer-fairy catch on PR-2925, measured 2026-09-14): each of these
    # three checks is individually bounded (1s subprocess timeouts), but
    # they now run BEFORE the cheap must-survive blocks (small blocks,
    # Piece C's pointer, focus_block) instead of after everything but
    # calibration. Summed worst case: `_check_mcp_health` up to 1s +
    # `_check_backup_staleness` (local, sub-ms) + `_check_viz_server_health`
    # up to 3s on Linux (`_check_viz_health_systemd`'s two sequential
    # bus-availability attempts plus its final `systemctl show` call, each
    # timeout=1) or up to 1s on macOS (`_check_viz_health_launchd`'s single
    # `launchctl list` call) — combined worst case ≈4s on Linux, ≈2s on
    # macOS, against the harness's 5s hard kill. Warm-case measured at
    # 14.2ms/0.19ms/4.4ms on this seat (see PR-2925 verification) — the
    # ~4s figure is a true worst case (cold/contended box), not the common
    # case, and it was already possible before this PR (these same
    # 1s-timeout subprocess calls existed pre-#2859; only their POSITION in
    # `main()` changed). Recorded here rather than silently accepted,
    # matching this file's own documentation discipline for exactly this
    # class of tradeoff (see the #1819 ordering-invariant comment below for
    # the precedent). Not fixed in this PR — a tighter aggregate bound
    # (e.g. a single wall-clock deadline shared across all three checks)
    # is a real follow-up if this worst case is ever observed to bite.
    mcp_status, mcp_reason = _check_mcp_health(ENGRAM_HOME)
    # #3202: at startup/resume the MCP server is launched concurrently with
    # this hook, so a single pgrep miss can precede the process existing --
    # a false OFFLINE on every boot. A compact/clear start keeps the running
    # server, so a miss there IS evidence and stays the hard alarm. Anything
    # else downgrades to the soft "unknown" state; the first-prompt marker
    # check is the alarm of record. This is an allowlist of server-keeping
    # sources, so an unrecognised or future source defaults to the soft line,
    # and the first-prompt marker check backstops it.
    if mcp_status is False and source not in ("compact", "clear"):
        mcp_status = None
        mcp_reason = "pgrep found no match; the server launches alongside this session"
    # #3202: live process but the marker names a dead PID -> stale marker
    # (informational only; never OFFLINE). Skipped where the probe is deferred.
    _mcp_stale_pid = None
    if mcp_status is True and _startup_mcp_health_probe_allowed():
        _mcp_stale_pid = _dead_marker_pid(ENGRAM_HOME)
    # #3735: the owner flag, read ONCE per fire, before the first of the six store readers
    # runs. A failed helper reads OFF and is reported on stderr at the end of the fire.
    global _OWNER_RUN
    _OWNER_RUN = _fresh_owner_run(_owner_reads_enabled())
    stale_ok, stale_reason = _check_backup_staleness(ENGRAM_HOME)
    backlog_status, backlog_line = _check_snapshot_backlog(ENGRAM_HOME)  # #4843
    viz_status, viz_reason = _check_viz_server_health(ENGRAM_HOME)
    embed_restore_ok, embed_restore_reason = _check_embedding_restore_flag(ENGRAM_HOME)
    if embed_restore_ok is None:
        # #3521: UNKNOWN — one sanitized stderr line per run (once per session).
        write_probe_unknown_stderr(
            "engram-session-start-hook", "embedding-restore", embed_restore_reason)
    json1_status, json1_reason = _check_json1()  # #3327
    json1_missing = json1_status == "missing"
    json1_unknown = json1_status not in ("ok", "missing")
    vec_status, vec_reason = _check_vec()  # #3142

    # Tri-state (#1754): False = confirmed absent (hard alarm); None =
    # indeterminate probe (soft note, no "tell the user immediately" — a
    # pgrep timeout is not evidence the server is down); True = up (silent).
    mcp_offline = mcp_status is False
    mcp_inconclusive = mcp_status is None

    # Four-state (#2783): "down" is the viz-server hard-alarm analogue of
    # mcp_offline; "indeterminate" is the soft-note analogue of
    # mcp_inconclusive. "up" and "not-configured" are BOTH silent — see
    # _check_viz_server_health's docstring for why "not-configured" is a
    # correct common-case verdict, not a degraded one, and must never be
    # folded into "down".
    viz_down = viz_status == "down"
    viz_inconclusive = viz_status == "indeterminate"

    # #127: substrate-health lines are collected into their own list rather
    # than appended directly to a body block -- _P_HEALTH (must-survive,
    # highest priority): folded into `head` near the end of main() if the
    # combined tl;dr fits `head_budget`, else emitted as a _P_HEALTH body
    # item so emit_context()'s own priority-ordered selection still
    # guarantees it is considered ahead of every _P_MUST/_P_FOCUS/_P_REST
    # block. Content/computation unchanged from before this fix -- only the
    # assembly target changed
    # (a local list instead of a direct `lines.append`).
    _health_lines: list[str] = []
    if (
        mcp_offline or not stale_ok or backlog_status != "ok" or viz_down
        or viz_inconclusive or embed_restore_ok is False or json1_missing
        or vec_status == "off"
    ):
        _health_lines.append("⚠️  ENGRAM substrate health:")
        if mcp_offline:
            _health_lines.append(f"  MCP server: OFFLINE ({mcp_reason})")
            _health_lines.append("  → Tell the user immediately. ENGRAM tool calls will fail.")
        if not stale_ok:
            _health_lines.append(f"  Git backup: {stale_reason}")
            _health_lines.append("  → Run engram-nap or engram-sleep to update the git backup.")
        if backlog_status != "ok":
            for _bl_one in (backlog_line or "").split("\n"):
                _health_lines.append(f"  {_bl_one}")
            if backlog_status == "unreadable":
                _health_lines.append(
                    "  → The pending-commit queue could not be checked; whether commits "
                    "are landing is unknown.")
            elif backlog_status == "set_aside":
                _health_lines.append(
                    "  → A snapshot job was set aside; the git history has a gap. It stays listed "
                    "until someone discards it by hand (the command is on the line above).")
            else:
                _health_lines.append(
                    "  → The snapshot worker cannot commit; its reason is in the server log "
                    "([engram snapshot-worker] lines).")
        if viz_down:
            _health_lines.append(f"  Viz server: DOWN ({viz_reason})")
            _health_lines.append("  → Tell the user; the health dashboard is unreachable.")
        elif viz_inconclusive:
            _health_lines.append(f"  Viz liveness: inconclusive ({viz_reason})")
        if embed_restore_ok is False:
            # #3075 C5 round 2 (Borges's design ruling): same flag the
            # surface hook re-checks every prompt (engram-surface-hook.py's
            # own _check_embedding_restore_flag) — surfaced here too so the
            # very first turn of a session already carries it, not just the
            # first UserPromptSubmit.
            _health_lines.append(f"  Embeddings: DB NOT FULLY RESTORED ({embed_restore_reason})")
            _health_lines.append(
                "  → Run tools/engram-regenerate-embeddings.py once an "
                "embedder is available (or wait — a regeneration may "
                "already be running in the background)."
            )
        if json1_missing:
            # #3327: three lines, bounded. "Not checked" names the coverage
            # of this probe (this hook's interpreter only).
            _health_lines.append(f"  JSON1: MISSING ({json1_reason})")
            _health_lines.append(
                "  → lesson tripwires (incl. '[triggered principles]') "
                "will be silently absent until SQLite has JSON1 (json_each); "
                "use a Python built with SQLite >= 3.38."
            )
            _health_lines.append(
                "  Not checked: only this hook's interpreter was probed, not "
                "the MCP server's or the surface hook's."
            )
        if vec_status == "off":
            _health_lines.append(f"  sqlite-vec: OFF ({str(vec_reason)[:160]})")
            _health_lines.append(
                "  → semantic search still works, on the slower pure-Python fallback; "
                "owner-served reads (embedding_reads_via_owner) do not use it."
            )
    if embed_restore_ok is None:
        # #3521: unknown is informational, NOT a ⚠️ warning (the #3202
        # convention) — and never silent-ok. Type/reason class only, never the
        # raw exception message.
        _health_lines.append(probe_unknown_line(
            "embedding-restore", embed_restore_reason, "recall may be degraded",
            prefix="ℹ️  ENGRAM substrate health: ",
        ))
    if json1_unknown:
        # #3202 convention: unknown is informational, NOT a warning -- and
        # never silent-ok.
        _health_lines.append(
            f"ℹ️  ENGRAM substrate health: JSON1 probe: unknown "
            f"({str(json1_reason)[:100]})"
        )
    if vec_status == "unknown":
        _health_lines.append(
            f"ℹ️  ENGRAM substrate health: sqlite-vec probe: unknown "
            f"({str(vec_reason)[:100]})"
        )
    if mcp_inconclusive:
        # #3202: unknown liveness is informational, NOT a ⚠️ alarm -- seats
        # surface any ⚠️ substrate-health block to the user immediately, so
        # the header itself would be the false alarm. First prompt confirms.
        _health_lines.append(
            f"ℹ️  ENGRAM substrate health: MCP liveness: unknown "
            f"({mcp_reason}) — will confirm on first prompt"
        )
    if _mcp_stale_pid is not None:
        _health_lines.append(
            f"ℹ️  ENGRAM substrate health: MCP server up (marker stale "
            f"(PID {_mcp_stale_pid} no longer running); live server found)."
        )
    _bp_line = _backup_push_health_line(ENGRAM_HOME)  # #4205: one bounded line, same emitter
    if _bp_line:
        _health_lines.append(_bp_line)
    _cm_line = _config_missing_health_line(ENGRAM_HOME)  # #4705 C9: a lost config.json beside the DB
    if _cm_line:
        _health_lines.append(_cm_line)
    _health_text = "\n".join(_health_lines)

    if source == "startup":
        # ── Small, single-purpose, cheap, purely-local-or-bounded-subprocess
        # blocks (#2859) — moved to precede Piece C's (now-short) pointer
        # line, since Piece C's bulk used to push these past the harness's
        # head-preview boundary. Logic/content of each block is unchanged;
        # only their position relative to Piece C moves.
        sleep_block = sleep_status_block()
        if sleep_block:
            _blocks.append((_P_REST, sleep_block))
        # #3336: the full cron body below is _P_REST and is cut first when the
        # injection overflows (long ENGRAM_HOME path, big focus block), which
        # silently loses the nightly-sleep registration. The instruction is
        # must-not-miss; only its long body may overflow, so a one-line
        # pointer rides in the _P_MUST group (kept to one short line on
        # purpose -- that group must stay small).
        auto_sleep_line = auto_sleep_must_line()
        if auto_sleep_line:
            _blocks.append((_P_MUST, auto_sleep_line))
        cron_block = auto_sleep_cron_block()
        if cron_block:
            _blocks.append((_P_REST, cron_block))
        # #127 r3: fairy_policy_block() carries the "[Coder fairy policy:"
        # and "[Reviewer fairy policy:" lines -- part of the #2859
        # must-not-miss group per the reviewer-fairy finding on PR #3214
        # (comment 5880917666) -- so it is tagged _P_MUST, not _P_REST,
        # even though it is computed here (still startup-only + the
        # interactive-role gate inside fairy_policy_block() itself; neither
        # gate is touched by this fix).
        fairy_block = fairy_policy_block()
        if fairy_block:
            _blocks.append((_P_MUST, fairy_block))
        monitor_block = forum_monitor_block()
        if monitor_block:
            _blocks.append((_P_REST, monitor_block))
        updates_monitor_block = forum_updates_monitor_block()
        if updates_monitor_block:
            _blocks.append((_P_REST, updates_monitor_block))
        peer_block = peer_topology_block(_agent_name)
        if peer_block:
            _blocks.append((_P_REST, peer_block))

        # ── Piece C (#2859: now a short pointer to a sidecar file rather
        # than the full inline commit listing) ─────────────────────────────
        git_log = piece_c_git_log(marker.get("session_id") if marker else None)
        if git_log:
            _blocks.append((_P_REST, git_log))

    # ── Focus list surface (cheap: single local DB read) ───────────────────
    # Render the live focus list verbatim at EVERY session start (startup,
    # compact, resume — Lei's 2026-07-09 scope call on #1732: "even for a
    # fresh new session, knowing what's focused is a good thing"), not just
    # post-compaction. This is the deterministic focus channel's actual
    # mechanism — #1655/#1710 shipped it at PostCompact, which cannot inject
    # additionalContext at all (confirmed against CC docs, forum #241); moving
    # it here is the fix. Silent skip on any failure — hook must not block
    # session start.
    # #127: the deterministic focus channel is _P_FOCUS -- per the issue's
    # own priority scheme, explicitly guaranteed a spot ahead of every
    # _P_REST block below. #127 r3 moved the #2859 must-not-miss group
    # (_P_MUST: active-session / session-start-reading / compaction notice /
    # fairy-policy) AHEAD of _P_FOCUS (see the ORDERING INVARIANT comment's
    # rule (c), near main()'s tail, for why) -- so focus is no longer
    # guaranteed ahead of _P_MUST, only ahead of _P_REST and, when absent or
    # short enough to live in `head` instead, _P_HEALTH.
    #
    # #127 r2: NOT appended to `_blocks` here. `_focus_text` is held aside
    # so the reserve/focus_cap computation near main()'s tail (right before
    # the final sort) can see the full set of "every OTHER body block"
    # first -- appending it immediately, as r1 did, would make it
    # indistinguishable from every other _P_FOCUS candidate by the time that
    # computation runs. See the "#127 r2: in-hook sub-cap" comment near the
    # final emit_context() call for the full mechanism.
    _focus_text = ""
    try:
        _focus_text = focus_block(ENGRAM_HOME)
    except Exception:
        pass

    # ── Saved focus-sets listing (cheap: single local DB read) ─────────────
    # #1975 layer 1 — noetic "these exist" signal every session, directly
    # after the live focus block. Pure read; same never-fail discipline as
    # focus_block(). Empty table / DB-missing / any exception → nothing.
    try:
        _saved_sets = saved_focus_sets_block(ENGRAM_HOME)
        if _saved_sets:
            _blocks.append((_P_REST, _saved_sets))
    except Exception:
        pass

    if source != "startup":
        # History-arc injection (#2026 WS2) — pure filesystem read, does NOT
        # depend on `marker` (unlike the WS1 checkpoint block below), so it
        # is called unconditionally within this branch. Gated on
        # `source != "startup"` explicitly (pulled out of the source
        # if/else's `else:` arm by #2150, so it can be positioned after the
        # focus/saved-sets blocks — the SIZE-axis fix — while
        # keeping the exact same non-startup-only rendering condition it
        # always had). Rendered adjacent to WS1's checkpoint block by design
        # (no shared header — see history_arc_block()'s docstring); both
        # stay in the cheap tier, before the #1819 ordering-invariant
        # divider, since recovering session context is the point of this
        # epic and must not be at the mercy of blocks that are conveniences
        # layered on top of it.
        try:
            _history_text = history_arc_block(ENGRAM_HOME)
        except Exception:
            _history_text = ""
        if _history_text:
            _blocks.append((_P_REST, _history_text))

    # ── Session checkpoint / node-injection block (#2026 WS1) — placed
    # BEFORE the #1819 ordering-invariant comment below, not merely early
    # within its cheap tier: recovering session context across compaction
    # is the entire point of this workstream, so its render must not be at
    # the mercy of blocks that exist only as conveniences layered on top of
    # it. It is nonetheless cheap by the same measure the divider cares
    # about — a single indexed-free full-table-scan read, 1.2ms @ 2957
    # nodes (2026-08-15, see session_checkpoint_block()'s docstring).
    # injected_through's full lifecycle (definition, why nap must never
    # advance it, why advance happens strictly after render) is documented
    # on write_marker(); this is only the render-then-advance call site.
    _checkpoint_advance_now = datetime.now(timezone.utc).isoformat()
    if marker:
        _injected_through_before = marker.get("injected_through")
        try:
            _checkpoint_text = session_checkpoint_block(ENGRAM_HOME, _injected_through_before)
        except Exception:
            _checkpoint_text = ""
        if _checkpoint_text:
            _blocks.append((_P_REST, _checkpoint_text))

        # Advance-after-inject, strictly: persist a new injected_through ONLY
        # after the render above has completed — whether or not it produced
        # any text (an empty window is still a completed render, not a
        # failed one; the guard below is about ORDER, not about the render
        # succeeding non-emptily). Two distinct triggers:
        #   - seed: injected_through was absent (legacy marker, or genuinely
        #     first SessionStart for this session) — fires on ANY source.
        #     A field that could only ever be seeded on source=="compact"
        #     might go unseeded indefinitely for a session that never
        #     compacts; "renders nothing this once" (session_checkpoint_
        #     block's None-guard) already makes the no-window case safe.
        #   - advance: injected_through was already present — fires ONLY on
        #     source=="compact". NEVER on nap — nap is a different routine
        #     entirely and never invokes this hook; see write_marker()'s
        #     docstring for the measured 54% figure behind this gate.
        if not _injected_through_before or source == "compact":
            _persist_injected_through(ENGRAM_HOME, marker["session_id"], _checkpoint_advance_now)

    # ── Build / schema probe (#5318) ──────────────────────────────────────
    # After the last cheap store reader, so a cold-starting owner has been waited for; before
    # calibration, the expensive tail. Its lines join the health lines near the end.
    _probe_lines, _probe_restart_count = _run_session_probe(_fire_start + OWNER_FIRE_BUDGET_S)

    # ══ ORDERING INVARIANT (#1819, extended #2150) ══════════════════════════
    # This hook runs under a 5s harness timeout. If it overruns, the process is
    # KILLED and the ENTIRE additionalContext is lost — there is no partial
    # delivery and no error surfaced to the agent. Emission order is therefore a
    # PRIORITY decision, not a cosmetic one.
    #
    # Emission order now serves TWO failure modes, not one. Both are covered
    # below; neither is a special case of the other, and — because focus
    # and saved-sets both sit on the cheap side of BOTH axes — there is
    # no trade between them to make:
    #
    #   1. TIMEOUT KILL (#1819, original) — cheap before expensive. A timeout
    #      costs only the optional tail instead of everything.
    #   2. HEAD-TRUNCATION / BUDGET (#127's axis, new here) — must-survive
    #      before already-lived. Before #127's fix, nothing capped this
    #      hook's TOTAL emission size, so whatever a downstream reader
    #      truncated — a harness preview, a context budget — took it from
    #      the END. The block explicitly labelled "must survive compaction"
    #      (focus_block()) must not sit behind a block explicitly labelled
    #      "already lived, not a to-do list" (history_arc_block()) for
    #      exactly this reason. Measured on a real post-compact injection
    #      (#2150, 2026-08-19): 62,859 bytes total, a ~2KB harness preview,
    #      focus block starting at line 164 of 264 — well past the cut. The
    #      history arc's own HISTORY_ARC_CHAR_CAP (32,000 chars) and
    #      focus_block()'s measured 30,139-char post-dedup size (below)
    #      together accounted for essentially the whole injection, so which
    #      of the two went first was the decision that mattered most on this
    #      axis. #127 (this fix) now routes the whole assembly through
    #      _hooklib.emit_context() with a hard 9,500-char TOTAL budget,
    #      priority-tagged per block (_P_HEALTH < _P_MUST < _P_FOCUS <
    #      _P_REST, see the block-collection comment near the top of
    #      main()) — the ordering below is now a DEFAULT (same-tier
    #      tie-break + a documentation aid for readers), not the only
    #      mechanism keeping must-survive content visible.
    #
    # Rule (axis 1, TIME): cheap, purely-local, load-bearing blocks are
    # appended FIRST; blocks that are expensive or depend on runtime state come
    # LAST.
    #
    # Rule (axis 2, SIZE): among the cheap-on-axis-1 blocks, the one that MUST
    # survive a truncating reader (focus, saved-sets) is appended
    # BEFORE the one that is a convenience even when complete (the history arc
    # + session checkpoint) — see main()'s emission order, changed #2150.
    # Ordering here is now a free, secondary mitigation on this axis (a
    # same-priority-tier tie-break): the PRIMARY guarantee that must-survive
    # blocks are never silently dropped is #127's emit_context() cap +
    # priority tags, not append position alone.
    #
    # Rule (axis 3, PREFIX-ONLY SELECTION — #127 r2, extended #127 r3): THREE
    # rules on top of the _P_HEALTH/_P_MUST/_P_FOCUS/_P_REST priority tags,
    # all existing because emit_context()'s own Stage 2 keeps a PREFIX of
    # `body` and cuts from the TAIL only (_hooklib.py ~line 662) — it never
    # reorders, and it never reaches INTO the middle of `body` to drop one
    # oversized item while keeping everything after it:
    #   (a) The tool-capability index is always the LAST body item, after
    #       every other _P_REST block including calibration — see its own
    #       collection-site comment above for why. At 11,049 measured bytes
    #       it is bigger than the hook's entire 9,500-char budget by
    #       itself; wherever it sits, it hides every block appended AFTER
    #       it (Stage 2 cuts from the tail) — so it must sit where it hides
    #       NOTHING, which is the very end.
    #   (b) The focus block (_P_FOCUS) is pre-cut, IN THE HOOK, to
    #       `focus_cap` chars before ever reaching emit_context() — see the
    #       "in-hook sub-cap for the focus block" comment right before the
    #       final emit_context() call, near main()'s tail, for the full
    #       mechanism and the reserve/focus_cap arithmetic. Without this,
    #       a real-seat ~39K-char focus block sits near the FRONT of
    #       `body`, so every Stage-2 candidate that includes it already
    #       overflows `target`, and the greedy shrink-from-the-tail loop
    #       degrades all the way to showing ONE truncated item — dragging
    #       every _P_MUST/_P_REST block behind it (the ones this rule and
    #       rule (a) both exist to protect) off the visible render, even
    #       though each is individually tiny. Measured on a real seat
    #       (#127 r2's own "Why"): `▸ 1 shown · 7/9 cut`.
    #   (c) The #2859 must-not-miss group (_P_MUST: the active-session
    #       line, the session-start-reading pointer, the compaction notice,
    #       and the fairy-policy block) is now placed AHEAD of _P_FOCUS,
    #       not behind it (#127 r3, reviewer-fairy finding on PR #3214,
    #       comment 5880917666). r1/r2 ranked focus ahead of this group;
    #       under a real-seat-shaped focus block that pushes ctx's total
    #       length well past the harness's 1,800-char head-preview window
    #       (`_HEAD_PREVIEW_CHARS`), stage 2's prefix-keeping selection
    #       still shows every _P_MUST line SOMEWHERE in the 9,500-char
    #       budget (rule (b) already guarantees that), but "somewhere in
    #       9,500" is not the same guarantee as "inside the first 1,800" —
    #       the #2859 invariant `tests/test_session_start_hook_piece_c_
    #       sidecar.py`'s `must_not_miss` check is written against. Moving
    #       _P_MUST ahead of _P_FOCUS is what keeps these specific lines
    #       inside the head-preview window even when focus is large; the
    #       existing #2859 test only kept passing through r1/r2 because its
    #       own fixture's focus block is trivially small, so it never
    #       exercised this path.
    #
    # Measured on a real install:
    #     focus_block() TIME         ~0.002s   (2026-07-25 — still free; this
    #                                invariant is about TIME, and TIME is
    #                                what stays cheap as the graph grows)
    #     focus_block() SIZE         19,958 chars (2026-07-25) -> 44,222 chars
    #                                pre-dedup -> 30,139 chars post-dedup
    #                                (2026-08-15, real graph, 15 focused nodes
    #                                carrying only 10 distinct reasons) —
    #                                SIZE is a token-budget concern that this
    #                                invariant did NOT originally guard against;
    #                                ordering (axis 2, above, #2150) partly
    #                                addressed it by protecting must-survive
    #                                blocks from truncation, and #127 (this
    #                                fix) now additionally caps the hook's
    #                                TOTAL emission at 9,500 chars via
    #                                _hooklib.emit_context(), with anything
    #                                cut persisted verbatim to
    #                                ENGRAM_HOME/session-start-overflow/.
    #                                Repeated-reason dedup (this function,
    #                                see docstring) separately cuts the
    #                                duplicated-reason bytes within this one
    #                                block.
    #                                Note the 3-week 19,958 -> 44,222 drift:
    #                                nothing reports this block's growth, so
    #                                DATE every number you add here. The
    #                                stale figure above read as current for
    #                                three weeks because it carried no date.
    #     calibration block          0.61s warm  (~79% of the hook's warm total
    #                                of 0.81s; dominated by EngramClient()
    #                                construction, which pulls in the server
    #                                runtime — whose cold start pre-warms the
    #                                embedding model and can block for seconds
    #                                on a cold cache; see #1819)
    #
    # Before the #1819 fix, calibration ran FIRST, so on a cold start it
    # consumed the whole budget and the 2ms focus list — the "deterministic
    # focus channel" the identity layer depends on across compaction — was
    # never reached. Observed on two independent installs at 5018ms and
    # 5016ms against the 5000ms budget. Before the #2150 fix, focus/
    # saved-sets/starred ran AFTER the history arc + checkpoint, so a
    # truncating reader (harness preview, not a timeout) could lose the
    # must-survive blocks the same way, by a different mechanism — see the
    # 62,859-byte measurement above.
    #
    # If you add a block here, put it on the correct side of BOTH dividers and
    # ask: "if this hook is killed halfway, does the important part survive?"
    # AND "if this hook's output is truncated from the tail, does the
    # important part survive?"
    # ═══════════════════════════════════════════════════════════════════════

    # ── Tool-capability index (cheap: single local static-file read) ───────
    # Issue #1958: Claude Code defers MCP tool schemas, so an agent sees tool
    # NAMES only at decision time — learning what a tool CAN do costs a full
    # schema fetch. This block injects a checked-in, generated one-liner per
    # tool (CAN, not HOW) so the agent can pick the right tool without a
    # ToolSearch round trip. Reads a static text file only — no DB, no
    # subprocess, no server.py/fastmcp import — so it belongs with the cheap
    # local blocks per the #1819 ordering invariant. Silent skip on any
    # failure or missing artifact — hook must not block session start.
    #
    # #127 r2: NOT appended to `_blocks` here, even though it is still
    # COMPUTED here (same cheap-before-expensive position as before, per
    # the #1819 axis-1 TIME invariant -- this is a static local file read,
    # unlike calibration's own network-shaped EngramClient call right
    # below). The artifact is checked-in at 11,049 bytes -- bigger than the
    # hook's ENTIRE 9,500-char budget by itself, so wherever it sits in the
    # body list decides only which blocks it hides BEHIND it (rule 1 of
    # #127 r2). Held in `_tool_caps_text` and appended as the LAST body
    # item, after every other block including calibration, right before the
    # final emit_context() call. #3217: since this full block almost never
    # fits, a SHORT names-only companion (tool_capability_short_block(),
    # immediately below) is queued as an ORDINARY _P_REST block instead --
    # it is small enough to actually survive Stage-2 selection, so an agent
    # gets an inline tool-name list even when the full per-tool-purpose
    # index is cut to the overflow file.
    _tool_caps_text = ""
    try:
        _tool_caps_text = tool_capability_index_block()
    except Exception:
        pass

    # ── Short tool-capability index (#3217) ────────────────────────────────
    # Names-only companion to the full index above, small enough (measured
    # 948 chars against the real artifact, capped at TOOL_SHORT_BLOCK_MAX)
    # to actually survive inline. Unlike `_tool_caps_text`, this IS appended
    # to `_blocks` here, as an ordinary _P_REST item -- so the focus
    # sub-cap's `_reserve` computation below (which sums `_blocks`) counts
    # it like every other small rest block, rather than being held aside
    # the way the full index deliberately is.
    try:
        _tool_caps_short_text = tool_capability_short_block()
    except Exception:
        _tool_caps_short_text = ""
    if _tool_caps_short_text:
        _blocks.append((_P_REST, _tool_caps_short_text))

    # ── ENGRAM Calibration block (EXPENSIVE — must stay last, see #1819) ───
    # Inject per-type distribution anchors on every SessionStart so fresh-wake
    # context has actual quantile data present (not just semantic labels).
    # Closes the access≠presence gap. Silent skip on any failure —
    # hook must never block session start.
    #
    # Deliberately LAST: constructing EngramClient loads the server runtime and
    # is the hook's dominant cost. Keeping it after the cheap blocks means a
    # timeout here degrades only calibration, which is an anchor rather than a
    # continuity guarantee, instead of taking the focus list down with it.
    #
    # #3741: flag ON -> ONE typed `confidence_by_type` owner request, no direct open, no fallback.
    # Flag OFF -> the EngramClient path below, unchanged (writes included), but only on a store
    # that exists with a schema (`PRAGMA user_version > 0`, read-only): it used to build one.
    try:
        if _owner_active():
            try:
                _cal = _owner_conn().confidence_by_type(["all", "7-turn"])
                # Shape check: an `ok` reply that is not the documented shape is an owner failure
                # like any other (recorded, one health line), never a KeyError / TypeError the
                # outer try would swallow with no trace. `bool` is an int subclass: refused.
                _by_mode = _cal.get("by_mode") if isinstance(_cal, dict) else None
                if not (
                    isinstance(_by_mode, dict)
                    and isinstance(_cal.get("current_turn"), int)
                    and not isinstance(_cal.get("current_turn"), bool)
                    and all(
                        isinstance(_by_mode.get(_m), dict) and isinstance(_by_mode[_m].get("by_type"), dict)
                        for _m in ("all", "7-turn")
                    )
                    # Per-type values: format_calibration_block prints n with `:4d` (an int, not a
                    # float, even a whole one) and p25/p50/p75/p95 with `:.2f` (int or float); bool is
                    # refused for all. Anything else would raise inside the formatter (or print a
                    # wrong count), a non-owner exception the outer try swallows with no health line.
                    and all(
                        isinstance(_v, dict)
                        and isinstance(_v.get("n"), int)
                        and not isinstance(_v.get("n"), bool)
                        and all(
                            isinstance(_v.get(_k), (int, float)) and not isinstance(_v.get(_k), bool)
                            for _k in ("p25", "p50", "p75", "p95")
                        )
                        for _m in ("all", "7-turn")
                        for _v in _by_mode[_m]["by_type"].values()
                    )
                ):
                    raise _OWNER_RUN["ec"].OwnerReadError("unusable_answer")
                _cal_block = format_calibration_block(
                    {"by_type": _by_mode["all"]["by_type"]},
                    {"by_type": _by_mode["7-turn"]["by_type"]},
                    _cal["current_turn"],
                )
                _owner_note_served()
            except Exception as _cal_exc:
                # Every owner failure is recorded (one health line per fire); NO fallback.
                if not _record_owner_failure("calibration", _cal_exc):
                    raise
                _cal_block = ""
        else:
            _cal_block = ""
            _guard = connect_regular_ro(ENGRAM_DB_PATH, timeout=1.0)
            try:
                _has_schema = _guard.execute("PRAGMA user_version").fetchone()[0] > 0
            finally:
                _guard.close()
            if _has_schema:
                _runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_client.py")
                os.environ.setdefault("ENGRAM_HOME", ENGRAM_HOME)
                if _runtime_dir not in sys.path:
                    sys.path.insert(0, _runtime_dir)
                from engram_client import EngramClient
                # #3767: hook class. Another process holding the one-time
                # setup lock (> ~2 s) is a deliberate degrade, not an error:
                # skip the calibration block and say so in one line.
                try:
                    _client = EngramClient(setup_wait="hook")
                except Exception as _busy_exc:
                    # engram_client purges and re-imports engram_core on each
                    # construction, so match the class by name, not identity.
                    if type(_busy_exc).__name__ != "DbSetupLockBusy":
                        raise
                    _health_lines.append(str(_busy_exc))
                    _health_text = "\n".join(_health_lines)
                    # Re-raise: the enclosing `except Exception: pass` is the
                    # hook's never-block exit and skips the rest of this block.
                    raise
                _stats_all = _client.call(
                    "engram_stats", {"payload_json": json.dumps({"sections": ["confidence", "memory"]})}
                )
                _stats_7d = _client.call(
                    "engram_stats", {"payload_json": json.dumps({"mode": "7-turn", "sections": ["confidence"]})}
                )
                _current_turn = _stats_all.get("memory", {}).get("current_turn", 0)
                _cal_block = format_calibration_block(
                    _stats_all.get("confidence", {}),
                    _stats_7d.get("confidence", {}),
                    _current_turn,
                )
        if _cal_block:
            _blocks.append((_P_REST, _cal_block))
    except Exception:
        # Hook discipline: never surface calibration errors to session start.
        pass

    # ── Deferred viz-ACL application ──────────────────────────────────────
    # Pick up the pending marker written by agentctl finalize-name when
    # $ENGRAM_HOME (default ~/.engram) didn't exist yet (agent installs ENGRAM post-finalize). Applies
    # the ACL now that $ENGRAM_HOME (default ~/.engram) is present. Entirely advisory: _apply_pending_viz_acl
    # is internally wrapped in try/except and never raises; this outer guard is
    # belt-and-suspenders. Closes #1525.
    try:
        _apply_pending_viz_acl(ENGRAM_HOME)
    except Exception:
        pass

    # ── #127: bounded TOTAL emission via _hooklib.emit_context() ───────────
    # `target` == `budget` (both the harness's own hard ceiling, 9,500 chars
    # for claude-code) for this hook specifically -- unlike
    # engram-lesson-tripwire-hook.py's own call (target=1800 < budget=9500),
    # this hook has no single-block soft economy target of its own; every
    # priority-tagged block competes for the same 9,500-char ceiling.
    # `head_budget` (1,800 for claude-code) is used ONLY to size `head`
    # below -- it is deliberately NOT passed to emit_context() itself (see
    # _harness.py's own docstring on why head_budget and target are
    # different concepts).
    # #3735: the owner line(s), now that every reader of the fire has run. They join the
    # substrate-health lines (priority class _P_HEALTH), so they are folded into `head` or
    # queued as the highest-priority body item exactly like every other health line.
    if _probe_lines:  # #5318
        _health_lines.extend(_probe_lines)
        _health_text = "\n".join(_health_lines)
    _owner_lines, _owner_stamp_key = _pending_owner_health()
    if _owner_lines:
        _health_lines.extend(_owner_lines)
        _health_text = "\n".join(_health_lines)

    _harness_name = detect_harness()
    _budgets = get_harness_budgets(_harness_name)
    _handed_budget = False
    if _runtime_platform() == "antigravity":
        # #3074: there the adapter puts its own lines and other hooks' lines around this text and names
        # the space that is left.  Only ever smaller; anything else is ignored.
        _left = hook_input.get("engram_context_budget")
        if type(_left) is int and 1 <= _left <= _budgets["budget"]:
            _budgets = {**_budgets, "budget": _left, "head_budget": min(_budgets["head_budget"], _left)}
            _handed_budget = True

    # `head` -- a short tl;dr naming the session id and every _P_HEALTH
    # warning line (the "what was cut" half of the tl;dr is the trailer's
    # own job, always rendered by emit_context() itself as line 1).
    # Self-limited to `head_budget` HERE, before ever calling
    # emit_context(): `target` above is 9,500, far larger than the
    # harness's actual physical preview boundary (head_budget=1,800), so
    # emit_context()'s own internal head sizing (which sizes against
    # `target`, not `head_budget`) would not by itself keep _P_HEALTH
    # content inside the preview window. If the combined session-id +
    # health text does not fit head_budget, the health text is NOT
    # truncated into head (silent loss) -- it is instead queued as the
    # highest-priority (_P_HEALTH) body item, so emit_context()'s own
    # priority-ordered selection still shows it first, with the same
    # overflow-on-cut guarantee as every other body block.
    _session_id_for_head = (marker.get("session_id") if marker else None) or "unknown"
    _head_prefix = f"[SessionStart {_session_id_for_head}]"
    if _health_text:
        _head_candidate = f"{_head_prefix}\n{_health_text}"
    else:
        _head_candidate = _head_prefix
    if len(_head_candidate) <= _budgets["head_budget"]:
        _head_text = _head_candidate
    else:
        _head_text = _head_prefix
        _blocks.append((_P_HEALTH, _health_text))

    # ── #127 r2 (tier names updated #127 r3): in-hook sub-cap for the focus
    # block (_P_FOCUS) ───────────────────────────────────────────────────────
    # `_blocks` at this point holds every priority-tagged block EXCEPT the
    # focus block and the tool-capability index -- both were deliberately
    # held aside (see the comments at their own collection sites above)
    # specifically so this computation can see the full, final set of
    # "every OTHER body block" before deciding how much room is left for
    # focus.
    #
    # WHY this is needed at all (not just emit_context()'s own per-item
    # truncation): emit_context()'s Stage 2 keeps a PREFIX of `body` and
    # cuts from the TAIL (see _hooklib.py ~line 662, "Stage 2: greedy
    # body-item selection"). The focus block (_P_FOCUS) sits ahead of every
    # _P_REST block in that ordering (and, per #127 r3, now BEHIND the
    # _P_MUST group -- see the ORDERING INVARIANT comment's rule (c)). A
    # real-seat focus block can be ~39K chars -- nearly 4x the whole
    # 9,500-char budget -- so if it were queued whole, EVERY candidate the
    # Stage-2 loop tries that includes it (which is every candidate except
    # "show nothing") already overflows `target`, and the loop degrades all
    # the way to `truncated_first`: ONE single, itself-truncated item shown,
    # with every other block -- _P_HEALTH, _P_MUST (active-session /
    # session-start-reading / compaction notice / fairy-policy), every
    # small _P_REST block, calibration -- cut, even though each of THEM
    # individually is tiny and would easily have fit. Measured on a real
    # seat (#127 r2's own "Why" section, under r1/r2's pre-#127-r3
    # ordering): `▸ 1 shown · 7/9 cut`. Pre-cutting focus HERE, in the hook,
    # to a size that leaves room for everything else, is what lets
    # emit_context()'s own prefix-keeping Stage 2 do what it is actually
    # good at: keeping every small, must-survive block inline -- true
    # regardless of whether _P_MUST sits ahead of or behind _P_FOCUS, since
    # this sub-cap is computed from the total size of every OTHER block,
    # not from their relative order.
    #
    # reserve: sum of every OTHER body block's own length, plus the
    # newline characters that will join them to each other in the final
    # render (one join between each adjacent pair -- `len(_blocks) - 1`
    # when there is more than one). `head` is accounted for separately
    # (`len(_head_text)`); the handful of additional joins this reserve
    # does NOT count -- trailer-to-head, head-to-first-body-item, and the
    # two joins on either side of wherever focus itself lands -- are
    # covered by TRAILER_RESERVE's own margin (see that constant's
    # docstring for the exact accounting), not recomputed here.
    # With a handed budget only the health and must-keep blocks are counted.
    _reserve = sum(len(_text) for _, _text in _blocks)
    if len(_blocks) > 1:
        _reserve += len(_blocks) - 1

    _focus_floor = FOCUS_FLOOR
    if _handed_budget:
        # #3074: a handed budget is small. Focus goes before the other blocks, so room is kept for the
        # health and must-keep blocks only. No floor: a focus block that does not fit is dropped
        # whole, its "+K more" line with it.
        _reserve = sum(len(_text) + 1 for _class, _text in _blocks if _class <= _P_MUST)
        _focus_floor = 0
    _focus_cap = _budgets["budget"] - len(_head_text) - _reserve - TRAILER_RESERVE
    _focus_cap = max(_focus_cap, _focus_floor)

    # `_pending_full_focus`: the FULL, untruncated focus text, appended as
    # its own extra body item (see below) placed just BEFORE the
    # tool-capability index -- i.e. the second-to-last item overall -- only
    # when truncation actually happened. This is what lets a truncated
    # focus block's full text still be recovered verbatim from the
    # overflow file (emit_context()'s own cut-item recording), the same
    # never-silently-lost guarantee every other block gets. Both this item
    # and the tool-caps item that follows it are, by construction, always
    # far too large to fit the remaining budget once `reserve` + the
    # (now-capped) visible focus block are already accounted for -- so
    # emit_context()'s own Stage 2 will always cut both from the tail; they
    # exist in `body` only so their full text reaches the overflow writer.
    _pending_full_focus: str | None = None
    if _focus_text and len(_focus_text) > _focus_cap:
        _pending_full_focus = _focus_text
        _blocks.append((_P_FOCUS, _truncate_focus_block(_focus_text, _focus_cap)))
    elif _focus_text:
        _blocks.append((_P_FOCUS, _focus_text))

    # Stable sort: cross-class order becomes
    # _P_HEALTH < _P_MUST < _P_FOCUS < _P_REST (#127 r3 -- _P_MUST moved
    # ahead of _P_FOCUS, see the ORDERING INVARIANT comment's rule (c));
    # within one class, original append order (this main()'s own existing
    # block sequence) is preserved -- Python's sort() is a stable sort, and
    # no two blocks appended above ever compare by anything but this single
    # priority key. The full-focus-copy and tool-caps items are NOT part of
    # this sort -- both are appended after it, unconditionally last (rule 1
    # + rule 2 of #127 r2), so neither can ever compete with a
    # _P_HEALTH/_P_MUST/_P_FOCUS/_P_REST block for placement ahead of
    # anything.
    _blocks.sort(key=lambda _b: _b[0])
    _body = [_text for _, _text in _blocks if _text]
    if _pending_full_focus:
        _body.append(_pending_full_focus)
    if _tool_caps_text:
        _body.append(_tool_caps_text)

    additional_context = emit_context(
        _head_text,
        _body,
        budget=_budgets["budget"],
        target=_budgets["budget"],
        overflow_writer=write_session_start_overflow,
    )

    output_obj = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": additional_context,
        }
    }
    output_str = json.dumps(output_obj)
    print(output_str)

    if _probe_restart_count is not None:
        # #5318: the baseline moves only once this fire's output was written.
        try:
            sys.stdout.flush()
            _session_probe.store_restart_count(ENGRAM_HOME, _probe_restart_count)
        except Exception:
            pass

    if _owner_stamp_key:
        # #3735: the rate-limit window is consumed only once the line has actually been
        # written out; a fire that dies before this point (or a failed flush) stamps
        # nothing, so the next failure shows the line again.
        try:
            sys.stdout.flush()
        except Exception:
            _owner_stamp_key = None
        if _owner_stamp_key:
            mark_probe_notice(ENGRAM_HOME, _owner_stamp_key)

    _duration_ms = int((time.perf_counter() - _t0) * 1000)

    # Emit engram.hook.fire event. Failure must not break the hook.
    #
    # alpha #2574 WS3: construction (import + Emitter.init) is narrowed to
    # its own try/except so an INIT_FAILED outcome is recordable and
    # distinct from an ordinary DROPPED emit (docs/internal/2574-telemetry-design.md
    # §1/§5) -- the session_id/transcript_path extraction below is data
    # prep, not construction, so it sits outside the narrowed try.
    _session_id = hook_input.get("session_id", "unknown") or "unknown"
    _transcript_path = hook_input.get("transcript_path", "") or ""
    _emitter = None
    try:
        from engram_log_emitter import Emitter
        _emitter = Emitter.init(
            session_id=_session_id,
            transcript_path=_transcript_path,
        )
    except Exception:
        write_telemetry_record(
            manifest_id=_HOOK_FIRE_SITE,
            event_type="engram.hook.fire",
            fields={"outcome": "init_failed"},
        )

    if _emitter is not None:
        _uid = _emitter.emit(
            event_type="engram.hook.fire",
            level=1,
            data={
                "hook_name": "engram-session-start-hook",
                "hook_type": "SessionStart",
                "duration_ms": _duration_ms,
                "exit_code": 0,
                "stdout_bytes": len(output_str.encode("utf-8")),
                "stderr_bytes": 0,
            },
            site="session-start-hook.hook_fire",
        )
        write_telemetry_record(
            manifest_id=_HOOK_FIRE_SITE,
            event_type="engram.hook.fire",
            fields={"outcome": "delivered" if _uid is not None else "dropped"},
        )


if __name__ == "__main__":
    main()
