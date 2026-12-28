#!/usr/bin/env python3
"""
UserPromptSubmit hook: shallow ENGRAM recall nudge.

Connects to the persistent engram-recall-daemon via Unix socket for fast
semantic + keyword search. Falls back to FTS-only if daemon is not
running. No memory refresh occurs (engram_surface is side-effect-free).

Exit codes:
  0 — success, JSON with additionalContext on stdout
  1 — non-blocking error (logged, prompt proceeds without nudge)
"""

import json
import os
import re
import socket
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

HOOK_DIR = os.path.dirname(os.path.abspath(__file__))


if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)
from _hooklib import engram_home_or_exit  # noqa: E402


def _resolve_engram_home() -> str:
    """Per-install data dir: knowledge.db, sockets, briefing, history."""
    return str(engram_home_or_exit())


ENGRAM_HOME = _resolve_engram_home()

# Bridge for downstream callers: ensure ENGRAM_HOME is set so any sibling process inherits it.
os.environ.setdefault("ENGRAM_HOME", ENGRAM_HOME)

if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)
from _hooklib import resolve_runtime_dir, emit_context, write_route_ledger, prompt_fire_key, whole_characters
from _hooklib import DaemonRefusal, read_daemon_reply  # #5463
from _hooklib import (
    append_shown_record, build_exclusion_resolver, in_context_drop_ids,
    in_context_exclusion_enabled,
)
# #3521: shared advisory-probe `unknown` rendering (sanitize + stderr line + the
# one injected line + the stamp-file rate limit) and the tri-state pgrep probe.
from _hooklib import (
    probe_unknown_line, write_probe_unknown_stderr,
    probe_notice_due, mark_probe_notice, probe_own_server_py,
    read_state_json_classified,
)
# #3628: every file open here is non-blocking and regular-file-only (a FIFO at
# a state path must not hang the hook); the helpers live in _hooklib.
from _hooklib import open_regular_text, open_regular_text_write
from _hooklib import NotRegularFile  # #4380: the strict write helper's refusal (an OSError)
# #3628: every mode=ro sqlite connect refuses a FIFO / directory (raising a
# sqlite3.OperationalError + OSError) instead of hanging.
from _hooklib import connect_regular_ro, owner_bound_elapsed_text
# U10 (#3821): the flag helper's lazy importer, shared with the other owner-backed hooks.
from _hooklib import import_owner_flags as _hooklib_import_owner_flags
from _harness import detect_harness, get_harness_budgets
try:
    from _hooklib import atomic_write_json
    _HOOKLIB_OK = True
except Exception:
    _HOOKLIB_OK = False
# #3613: meaningful-span marker. Fail-open: an older/absent helper degrades to
# "no marker" (the pre-change behaviour), never an import crash.
try:
    from _hooklib import marker_recall_query
except Exception:
    def marker_recall_query(text):
        return ("none", text)

# Locate where engram_client.py lives for import (gh#2570: local
# _resolve_runtime_dir hoisted to _hooklib.resolve_runtime_dir; this hook's
# own sentinel, engram_client.py, is preserved unchanged -- used by
# _should_prepend / query_fts_fallback below).
PROJECT_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_client.py")

# Separate, dedicated resolve+insert for the emitter (gh#2570 §1/§4): the
# three sys.path.insert(0, ENGRAM_HOME) calls at the emit sites below used
# to rely entirely on this hook's plugin root having been left on sys.path
# by two UNRELATED function bodies (_should_prepend's engram_idf import,
# query_fts_fallback's engram_client import) -- accidental, and only
# reached at all on the code paths that call those two functions. An import
# of the emitter must probe for the emitter, not piggyback on a directory
# some other import incidentally added to sys.path. Module scope,
# unconditional, so every emit site can rely on it regardless of which
# branch ran earlier in this request.
_EMITTER_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_log_emitter.py")
if _EMITTER_RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _EMITTER_RUNTIME_DIR)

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

# Evidence-out-of-search (Lei 2026-10-08): the attached-pack FTS below is a
# search path, so it applies the ONE definition of "not searchable" from the
# stdlib-only engram_search_rules module (never a hand-copied literal). Its own
# sentinel, per the one-call-per-module rule above. If the module cannot be
# imported the pack query FAILS CLOSED (returns no pack results) rather than
# risk returning evidence nodes.
# #3856: the ONE shared compare-and-set cursor advance (stdlib-only). Own sentinel, per the one-call-per-module
# rule above. An import failure leaves _advance_moment_cursor None: _advance_person_moment_cursor then returns
# False (best effort) -- it never falls back to rewriting the whole metadata dict.
_MOMENT_CURSOR_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_moment_cursor.py")
if _MOMENT_CURSOR_RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _MOMENT_CURSOR_RUNTIME_DIR)
try:
    from engram_moment_cursor import advance_moment_cursor as _advance_moment_cursor
    from engram_moment_cursor import read_cursor as _read_moment_cursor
except Exception:
    _advance_moment_cursor = None
    _read_moment_cursor = None

_SEARCH_RULES_RUNTIME_DIR = resolve_runtime_dir(ENGRAM_HOME, "engram_search_rules.py")
if _SEARCH_RULES_RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _SEARCH_RULES_RUNTIME_DIR)
try:
    from engram_search_rules import not_search_excluded_sql as _not_search_excluded_sql
except Exception:
    # An explicit ENGRAM_RUNTIME_DIR override is returned by resolve_runtime_dir
    # without checking the sentinel, so it can point at a dir that lacks this
    # module. Fall back to walking this file's parents for the nearest dir (or
    # its src/engram) that actually holds it -- never a fixed parents[N].
    _not_search_excluded_sql = None
    try:
        from _hooklib import bounded_parents as _bounded_parents
        # Own tree only: up to and including the tree root, never above it (#3983).
        for _parent in _bounded_parents(Path(__file__).resolve()):
            for _cand in (_parent, _parent / "src" / "engram"):
                if (_cand / "engram_search_rules.py").exists():
                    sys.path.insert(0, str(_cand))
                    from engram_search_rules import not_search_excluded_sql as _not_search_excluded_sql
                    break
            if _not_search_excluded_sql is not None:
                break
    except Exception:  # pragma: no cover -- fail closed (pack query returns [])
        _not_search_excluded_sql = None

# alpha #2574 WS3: this hook's TRIGGER-ENTRY site literal (participation
# manifest_id) for engram.telemetry.reached -- see main()'s first line. All
# three of this file's emit sites share this one `main` dispatch target
# (docs/internal/2574-telemetry-design.md §1: "engram-surface-hook.py's three sites
# share main, so one reached covers all three").
_MAIN_MANIFEST_ID = "hooks/claude/engram-surface-hook.py:main"
_SURFACE_FIRE_SITE = "surface-hook.surface_fire"
_TRIGGER_FIRE_SITE = "surface-hook.trigger_fire"
_RENDER_SIZE_SITE = "surface-hook.render_size"

# ---------------------------------------------------------------------------
# U10 (#3821, part of #2652) -- the flagged read through the engramd owner
# ---------------------------------------------------------------------------
# With `engramd.surface_reads_via_owner` true in $ENGRAM_HOME/config.json (read ONLY through
# engramd_owner_flags.flag_on), the hook's store reads go through ONE
# engramd_client.OwnerReadConnection shared by the whole fire and never open knowledge.db:
#   row 1  _check_embedding_restore_flag     the `read` op (registered template)
#   row 2  _dormant_focus_set_candidates     the `read` op (two registered templates)
#   row 3  _render_triggered_principles_section   the typed `chain` op
#   row 4  main -> _should_prepend -> engram_idf.extract_keywords   COUNT template + typed `df`
#   row 5  in-context exclusion / route ledger -> _hooklib._focused_ids   via the shim
#   row 6  _check_db_liveness                DERIVED from row 1's read (amended 13:56Z; fold 3): the
#                                            fire's own store read answers Ok -> healthy, no extra trip;
#                                            only when it FAILS is one `ping` sent, to tell owner-down
#                                            from 'owner up, store unreadable'. `ping` alone is
#                                            store-free (blind to a store that broke AFTER the owner
#                                            started, #1218), which is why the verdict rides a store read
#   row 7  query_fts_fallback                NOT TAKEN (an in-hook server runtime, the #3741
#                                            class): the recall daemon down renders the hook's
#                                            existing daemon-down notice and no recall block
#   row 8  _advance_person_moment_cursor     NOT a read, so NOT behind the reads flag: it sits behind its
#                                            own, INDEPENDENT flag `engramd.surface_writes_via_owner`
#                                            (U13, #3856; default OFF; see "The write" below). This was
#                                            the named U10 remainder; with it moved, every store access
#                                            of this hook goes through the owner behind a flag.
# Flag OFF is today's direct path, unchanged. Modelled on U6b (engram-lesson-tripwire-hook.py)
# and U9 (engram-session-start-hook.py).
#
# Registry of this hook's owner sites (reads flag: rows 1-6; writes flag: row 8):
#   reads  -> the `read` / `chain` / `df` / `ping` ops (rows 1-6, above)
#   writes -> the typed `advance_moment_cursor` op (row 8): ONE call per rendered person moment,
#             `write("advance_moment_cursor", {person_id, from_cursor})`, params exactly those two keys.
#
# The write (U13, #3856). `engramd.surface_writes_via_owner` is read ONLY through
# engramd_owner_flags.flag_on, independent of `engramd.surface_reads_via_owner` (all four on/off
# combinations are legal). Flag OFF: the phase-1 direct path (this process's own RW connection running
# the shared compare-and-set `engram_moment_cursor.advance_moment_cursor`; it still never rewrites
# another key). Flag ON: the advance goes ONLY to the owner, the hook makes ZERO direct connects to the
# store for it, and NO owner outcome falls back to a direct write. Best effort, ONE attempt, no retry:
# True only when the owner answered Ok with applied true; stale / not_person / not_object are quiet
# Falses; Unavailable, Rejected (unknown_operation, busy, readback_mismatch, ...) and a client import
# failure are False AND recorded loud (the first one per fire) under the existing `surface-owner` notice
# kind, rate-limited by the shared probe-notice stamp. The moment still renders either way; a lost
# advance only means the SAME moment may repeat sooner, the safe direction. The call gets
# min(remaining hook budget, engramd_client.OWNER_WRITE_CLIENT_TIMEOUT): the hook is registered with a
# 10 s timeout, and the write happens after render, so the remaining budget is the timeout minus a tail
# reserve minus the time since this process started (see HOOK_TIMEOUT_S below). After one owner failure
# the rest of the fire makes no further owner write.
#
# Owner failure (any OwnerReadError, or the client failing to import): the failing site returns
# the degraded value it returns for a failed direct read (never a stale value presented as an
# answer, never a fallback to a direct open, never row 7's in-hook fallback), the FIRST failure is
# recorded whole (kind, the typed Unavailable/Rejected result), and main() adds ONE loud line at
# the head, rate-limited through the shared probe-notice stamp under kind `surface-owner`. A
# failed flag helper reads OFF and is reported (stderr line every run; the same line once per
# window under `surface-owner-flag`).

# The hook is registered with a 10 s timeout (hooks/hooks.json). Owner time for the whole fire is
# bounded at 3.0 s (counted in owner round-trip time only, #5193), each read at 1.0 s (the liveness
# store read rides the fire's connection and budget); the liveness ping is bounded at 1.0 s on top.
OWNER_FIRE_BUDGET_S = 3.0
OWNER_READ_TIMEOUT_S = 1.0

# U13 (#3856): the owner WRITE (the person-moment cursor advance) happens after render, in the same 10 s hook.
# HOOK_TIMEOUT_S mirrors the registered timeout (pinned against hooks.json by a test). The write's call timeout is
# min(HOOK_TIMEOUT_S - OWNER_WRITE_TAIL_RESERVE_S - (seconds since this process started),
# engramd_client.OWNER_WRITE_CLIENT_TIMEOUT); under OWNER_WRITE_MIN_TIMEOUT_S left, the owner is not called.
# Worst case with the owner slow: reads <= OWNER_FIRE_BUDGET_S (3.0) + the liveness ping (1.0), then ONE write
# <= 2.0, so owner time <= 6.0 of 10 s; after the first owner failure no further write is attempted.
# That is the OWNER's share only. The semantic daemon query (query_daemon, a 10 s socket timeout of its own) is
# NOT owner time: the fire's connection does not charge it to OWNER_FIRE_BUDGET_S (#5193), and it can use most
# of the 10 s by itself. What the HOOK DEADLINE guarantees is narrower: the owner adds no READ time past it. The
# connection is built with hook_deadline = _HOOK_STARTED + HOOK_TIMEOUT_S - OWNER_WRITE_TAIL_RESERVE_S (8.5 s into
# the fire), every owner read's timeout is capped at the time left until it, and a read asked for at or after it
# is refused with its own kind `hook_deadline` (nothing sent). It does not bound the daemon's own socket timeout,
# and the liveness ping (up to 1.0 s, after a read that failed for another reason) is not capped by it.
HOOK_TIMEOUT_S = 10.0
OWNER_WRITE_TAIL_RESERVE_S = 1.5
OWNER_WRITE_MIN_TIMEOUT_S = 0.25
_HOOK_STARTED = time.monotonic()  # a hook is one process per fire, so import time is the fire's start

_OWNER_FLAG_KEY = "surface_reads_via_owner"
_OWNER_WRITE_FLAG_KEY = "surface_writes_via_owner"
CONFIG_PATH = os.path.join(ENGRAM_HOME, "config.json")  # module-level so the A6 arm can re-point it (as the stop and tripwire hooks)
OWNER_NOTICE_KEY = "surface-owner"
OWNER_FLAG_NOTICE_KEY = "surface-owner-flag"
# The shared cursor module (engram_moment_cursor) failing to import is not an owner failure but would leave the SAME
# first person moment rendering forever with no sign: it gets its own notice KIND through the same shared stamp.
MOMENT_CURSOR_NOTICE_KEY = "surface-moment-cursor"
_MOMENT_CURSOR_UNAVAILABLE_SEEN = False  # set when a person moment is selected while the module is missing; reset per fire
_OWNER_NOTICE_CAP = 700

# Set by main() for ONE run (None outside main(): standalone callers of the sites stay on the
# direct path). {"on": bool, "conn": shim or None, "failure": dict or None, "degraded": [sites]}.
_OWNER_RUN = None

# Set by _owner_reads_enabled() when the flag helper fails at import or at `flag_on` (class NAME
# only, never the message); reset at the top of every call.
_OWNER_FLAGS_FAILURE = None

# The block each site's failure takes out of this fire, as the notice names it.
_OWNER_BLOCK_NAMES = {
    "_check_embedding_restore_flag": "embedding restore check",
    "_dormant_focus_set_candidates": "saved focus-set pointers",
    "_render_triggered_principles_section": "triggered principles",
    "_should_prepend": "keyword gate",
    "_focused_ids": "in-context exclusion",
    "_check_db_liveness": "DB liveness",
}
# Row 6 results the owner path distinguishes (kept on _OWNER_RUN["liveness_stage"]).
_LIVENESS_OWNER_DOWN = "owner_down"
_LIVENESS_STORE_UNREADABLE = "store_unreadable"
# Within store_unreadable (the owner answers `ping`, the read did not serve), two refusals are BUILD
# conditions, not a damaged store: their remedy is not disk health. Kept on _OWNER_RUN["liveness_skew"].
_SKEW_VERSION = "version"   # `unregistered_template`: the owner's build does not know this template
_SKEW_SCHEMA = "schema"     # `refused_at_load` (not the missing-table detail): re-classification against the live store failed
_OWNER_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class _ClientImportFailure(Exception):
    """engramd_client could not be imported. args = (cause class name,)."""


def _import_owner_flags():
    """Thin alias: the body lives once in `_hooklib.import_owner_flags`; the name stays a module
    attribute because callers and tests patch it."""
    return _hooklib_import_owner_flags(ENGRAM_HOME)


def _owner_flags_failure_line():
    """The one report line for a failed flag helper, or None. Class name only."""
    if _OWNER_FLAGS_FAILURE is None:
        return None
    try:
        cls = "".join(ch if ch.isprintable() else "?" for ch in str(_OWNER_FLAGS_FAILURE))[:80]
        return f"engram-surface-hook: owner flag helper failed: {cls}"
    except Exception:
        return None


def _owner_reads_enabled() -> bool:
    """`engramd.surface_reads_via_owner`, read ONLY through engramd_owner_flags.flag_on (one
    definition shared with the owner launcher); anything but the boolean `true` is OFF, the
    direct path. ANY exception (and a SystemExit) importing the helper or calling `flag_on`
    reads OFF -- the hook cannot know the flag is ON -- and its CLASS NAME (never the message) is
    recorded in `_OWNER_FLAGS_FAILURE` (reset on every call) for main() to report.
    KeyboardInterrupt is not caught."""
    global _OWNER_FLAGS_FAILURE
    _OWNER_FLAGS_FAILURE = None
    try:
        engramd_owner_flags = _import_owner_flags()
        # `is True`: only the JSON boolean true is ON; a truthy non-bool must not read as ON.
        return engramd_owner_flags.flag_on(
            _OWNER_FLAG_KEY, CONFIG_PATH) is True
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- see docstring
        try:
            _OWNER_FLAGS_FAILURE = type(exc).__name__
        except Exception:
            _OWNER_FLAGS_FAILURE = "unknown"
        return False


def _owner_writes_enabled() -> bool:
    """`engramd.surface_writes_via_owner` (U13, #3856), read ONLY through engramd_owner_flags.flag_on over the
    module-level CONFIG_PATH, exactly like `_owner_reads_enabled` and independent of it. Anything but the
    JSON boolean `true` is OFF; ANY exception (and a SystemExit) importing the helper or calling `flag_on`
    reads OFF and its CLASS NAME is recorded in `_OWNER_FLAGS_FAILURE` for main() to report under the
    existing `surface-owner-flag` notice. The slot is shared with the reads flag, so this does NOT reset it
    (the reads call, which runs first, does) and keeps the FIRST failure. KeyboardInterrupt is not caught."""
    global _OWNER_FLAGS_FAILURE
    try:
        engramd_owner_flags = _import_owner_flags()
        return engramd_owner_flags.flag_on(
            _OWNER_WRITE_FLAG_KEY, CONFIG_PATH) is True
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- see docstring
        if _OWNER_FLAGS_FAILURE is None:
            try:
                _OWNER_FLAGS_FAILURE = type(exc).__name__
            except Exception:
                _OWNER_FLAGS_FAILURE = "unknown"
        return False


def _new_owner_run() -> dict:
    """The owner state of ONE fire: both flags read once, each only through flag_on. Inside main() the
    pair is the one main() already read for the fire records (#5259), so the records and the fire agree."""
    if _FIRE_FLAGS is not None:
        reads, writes = _FIRE_FLAGS
    else:
        reads = _owner_reads_enabled()      # resets the shared flag-failure slot
        writes = _owner_writes_enabled()
    return {"on": reads, "writes_on": writes, "conn": None, "failure": None, "write_failure": None, "degraded": []}


def _owner_write_timeout(ec):
    """The call timeout for the owner write: min(remaining hook budget, OWNER_WRITE_CLIENT_TIMEOUT), or None when
    less than OWNER_WRITE_MIN_TIMEOUT_S is left (the owner is then not called)."""
    remaining = HOOK_TIMEOUT_S - OWNER_WRITE_TAIL_RESERVE_S - (time.monotonic() - _HOOK_STARTED)
    timeout = min(remaining, ec.OWNER_WRITE_CLIENT_TIMEOUT)
    return timeout if timeout >= OWNER_WRITE_MIN_TIMEOUT_S else None


def _record_owner_write_failure(run: dict, kind: str, result=None, cause=None) -> None:
    """Keep the FIRST owner-write failure of this run (kind, the typed Unavailable/Rejected result, the cause CLASS
    name only)."""
    if run.get("write_failure") is None:
        run["write_failure"] = {"kind": kind, "result": result, "cause": cause}


def _advance_via_owner(run: dict, person_id: str, from_cursor: int) -> bool:
    """The flag-ON cursor advance: ONLY the owner, never a direct write, whatever it answers. ONE attempt, NO
    retry (best effort: a lost advance only means the same moment may repeat sooner, the safe direction). True
    only for Ok with applied true; stale / not_person / not_object are quiet Falses; every other outcome is False
    and recorded (the first one per fire). After one owner failure the fire makes no further owner write."""
    try:
        if run.get("write_failure") is not None:
            return False
        try:
            ec = _owner_client()
        except _ClientImportFailure as exc:
            _record_owner_write_failure(run, "client_import", cause=(exc.args[0] if exc.args else "unknown"))
            return False
        timeout = _owner_write_timeout(ec)
        if timeout is None:
            _record_owner_write_failure(run, "budget_exhausted")
            return False
        try:
            res = ec.write("advance_moment_cursor", {"person_id": person_id, "from_cursor": from_cursor}, timeout=timeout)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- a client crash is a typed failure; KeyboardInterrupt is not caught
            _record_owner_write_failure(run, "client_failure", cause=type(exc).__name__)
            return False
        if isinstance(res, ec.Ok):
            result = res.result
            if isinstance(result, dict) and isinstance(result.get("applied"), bool):
                return result["applied"] is True        # a stale answer is normal and quiet
            _record_owner_write_failure(run, "unusable_answer")
            return False
        if isinstance(res, ec.Unavailable):
            _record_owner_write_failure(run, "unavailable", res)
        elif isinstance(res, ec.Rejected):
            _record_owner_write_failure(run, "rejected", res)
        else:
            _record_owner_write_failure(run, "unusable_answer")
        return False
    except Exception:  # noqa: BLE001 -- best effort: the moment still renders
        return False


def _owner_write_failure_text(run: dict) -> str:
    """The ONE loud line for a recorded owner-write failure. It says the cursor did NOT advance (so the same
    moment may repeat) -- except where the owner may have committed (a timeout, a readback_mismatch), where it says
    so. `Rejected(unknown_operation)` names the contract skew and the remedy. Bounded; dynamic text is
    control-character-free; never SQL, row data or an exception message."""
    f = run["write_failure"]
    reason = getattr(f.get("result"), "reason", None) if f.get("result") is not None else None
    flag_hint = ("To write directly meanwhile, set engramd.surface_writes_via_owner to false "
                 "in $ENGRAM_HOME/config.json.")
    if f["kind"] == "rejected" and reason == "unknown_operation":
        line = (
            "⚠️  ENGRAM: the engramd owner is older than this hook (contract skew: it does not know "
            "advance_moment_cursor). The person moment cursor was NOT advanced, so the same moment may repeat; "
            f"restart or upgrade the owner. {flag_hint}"
        )
        return line[:_OWNER_NOTICE_CAP]
    detail = f" (reason: {_sanitize_owner_text(reason, 40)})" if reason else ""
    if f["kind"] == "client_import" and f.get("cause"):
        detail = f" (cause: {_sanitize_owner_text(f['cause'], 40)})"
    if f["kind"] == "rejected" and reason == "readback_mismatch":
        outcome = ("The owner committed the advance but could NOT verify it, so the cursor may have advanced; "
                   "do not assume either way.")
    elif f["kind"] == "unavailable" and reason in ("timeout", "protocol"):
        outcome = "The owner did not answer in time, so the cursor may or may not have advanced."
    else:
        outcome = "The person moment was shown, but its rotation did NOT advance, so the same moment may repeat."
    line = (
        f"⚠️  ENGRAM: the engramd owner could not advance a person moment cursor "
        f"({_sanitize_owner_text(f['kind'], 40)}{detail}). {outcome} "
        f"Do not write knowledge.db directly. {flag_hint}"
    )
    return line[:_OWNER_NOTICE_CAP]


def _import_engramd_client():
    """Lazy import (a flag-OFF fire on the owner-read paths must never import it; the daemon-down
    branch's `_surface_socket_check` does, #4401), resolved layout-agnostically via the shared
    resolver -- plugin root first, then a walk-parents search; never a fixed parents[N] (project
    CLAUDE.md, "Plugin build restructures code paths")."""
    runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engramd_client.py")
    # Position 0 even if already present further down: an earlier insertion must not let another
    # directory win this import.
    sys.path[:] = [runtime_dir] + [p for p in sys.path if p != runtime_dir]
    import engramd_client
    return engramd_client


def _owner_active() -> bool:
    return _OWNER_RUN is not None and bool(_OWNER_RUN.get("on"))


def _owner_client():
    """The engramd_client module for this fire. Raises _ClientImportFailure."""
    try:
        return _import_engramd_client()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- any import failure is an owner failure; KeyboardInterrupt is not caught
        raise _ClientImportFailure(type(exc).__name__) from exc


def _owner_conn():
    """The ONE OwnerReadConnection of this fire, created lazily at first use and shared by every
    site (none of them closes it). Raises _ClientImportFailure when the client cannot be
    imported."""
    run = _OWNER_RUN
    if run["conn"] is None:
        ec = _owner_client()
        run["t0"] = time.monotonic()  # #4271: the fire's owner budget starts where its connection does
        # #5193: the budget counts OWNER time (the daemon's time is not the owner's), and the hook
        # deadline (the registered hook timeout minus the write tail reserve, counted from process
        # start) keeps the whole fire inside the registered timeout with its own named refusal.
        run["conn"] = ec.OwnerReadConnection(
            total_budget=OWNER_FIRE_BUDGET_S, per_call_timeout=OWNER_READ_TIMEOUT_S,
            owner_time_only=True,
            hook_deadline=_HOOK_STARTED + HOOK_TIMEOUT_S - OWNER_WRITE_TAIL_RESERVE_S)
    return run["conn"]


def _focused_read_conn():
    """(build, conn) for the in-context resolver's one store read, `_hooklib._focused_ids`
    (#3710, U8) -- for BOTH callers in main (the live exclusion resolver and the route ledger's).
    Flag OFF: (True, None), the direct path as before. Flag ON: (True, the fire's owner
    connection). Flag ON but the client cannot be imported: the failure is recorded (one loud
    owner line) and (False, None): the caller builds NO resolver and writes no ledger line,
    because the alternative is a direct open on a flag-ON fire. (A read that fails INSIDE
    `_focused_ids` is recorded through the `on_failure` callback the callers pass (#3827; `_hooklib` ignores a callback that raises): a
    refusal scoped to that one template reaches no other site of the fire.)"""
    if not _owner_active():
        return True, None
    try:
        return True, _owner_conn()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- KeyboardInterrupt is not caught
        _record_owner_failure("_focused_ids", exc)
        return False, None


def _is_owner_exc(exc: BaseException) -> bool:
    return isinstance(exc, _ClientImportFailure) or (
        type(exc).__name__ == "OwnerReadError" and hasattr(exc, "kind"))


def _record_owner_failure(site: str, exc: BaseException) -> bool:
    """Record an owner failure of this run: the site joins `degraded`, and the FIRST failure is
    kept whole (kind, the typed Unavailable/Rejected result, the cause CLASS name only). Returns
    True when `exc` was an owner failure; False leaves the caller to treat it as it always did
    (a sqlite3 error, a bug)."""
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
        # #4271: the fire's owner time when the FIRST failure was recorded (None: no connection yet).
        elapsed_ms = None
        try:
            if run.get("t0") is not None:
                elapsed_ms = int(round((time.monotonic() - run["t0"]) * 1000))
        except Exception:
            elapsed_ms = None
        # #5193: both clocks at the moment of the first failure: the owner time the connection used,
        # and the wall time since this process started (None when either cannot be read).
        owner_ms = wall_ms = None
        try:
            conn = run.get("conn")
            owner_ms = 0 if conn is None else int(round(conn.owner_time * 1000))
            wall_ms = int(round((time.monotonic() - _HOOK_STARTED) * 1000))
        except Exception:
            owner_ms = wall_ms = None
        run["failure"] = {"site": site, "kind": kind, "result": result, "cause": cause,
                          "elapsed_ms": elapsed_ms, "owner_ms": owner_ms, "wall_ms": wall_ms}
    return True


def _sanitize_owner_text(text, limit: int) -> str:
    """Each control character -> one space, then cut to `limit` characters."""
    try:
        return _OWNER_CONTROL_RE.sub(" ", str(text))[:limit]
    except Exception:
        return "<unprintable>"[:limit]


def _owner_bound_elapsed_text(f: dict) -> str:
    """#4271: thin call into the one shared formatter, with this hook's own fire budget. #5193: this
    hook's fire budget counts OWNER time (the time its connection spent inside owner round trips),
    so the figure printed beside it is the owner time, never the wall time since the fire started
    (a slow daemon would otherwise read as a 3000 ms budget overrun by 9 s when the owner used 10 ms).
    The wall time has its own clause in `_owner_failure_text`. `owner_ms` None (unknown) prints no
    `failed ... fire budget` text; 0 (no connection yet) prints `failed 0 ms`. For the kind
    `hook_deadline` the fire budget is not what ended the read (the hook's own deadline did, named
    with both clocks in the clause `_owner_failure_text` adds), so no `failed E ms into the B ms fire
    budget` text is printed for it."""
    owner_ms = None if f.get("kind") == "hook_deadline" else f.get("owner_ms")
    return owner_bound_elapsed_text(f.get("result"), owner_ms, OWNER_FIRE_BUDGET_S)


def _owner_failure_text(run: dict) -> str:
    """The ONE loud line for a recorded owner failure: the failing site, the failure kind (and
    the Unavailable/Rejected reason code, the read's bound and the fire elapsed), every degraded block, and the remedy. It says the
    reads could NOT be read -- the failed read is not an empty answer. Bounded; dynamic text is
    control-character-free; never SQL text, row data or an exception message."""
    f = run["failure"]
    detail = ""
    reason = getattr(f.get("result"), "reason", None) if f.get("result") is not None else None
    if reason:
        detail = f", reason: {_sanitize_owner_text(reason, 40)}"
    elif f["kind"] == "client_import" and f.get("cause"):
        detail = f", cause: {_sanitize_owner_text(f['cause'], 40)}"
    blocks = ", ".join(_OWNER_BLOCK_NAMES.get(s, s) for s in run["degraded"])
    # #5193: the clause that tells "owner slow" from "fire slow": owner time used and wall time since the
    # hook started, in ms (kind `hook_deadline` also names the hook deadline, HOOK_TIMEOUT_S); empty when
    # either number is unknown.
    clocks = ""
    owner_ms, wall_ms = f.get("owner_ms"), f.get("wall_ms")
    if all(isinstance(v, int) and not isinstance(v, bool) for v in (owner_ms, wall_ms)):
        clocks = f"; owner time used {owner_ms} ms, wall {wall_ms} ms since hook start"
        if f["kind"] == "hook_deadline":
            clocks = (f"; hook deadline reached at {int((HOOK_TIMEOUT_S - OWNER_WRITE_TAIL_RESERVE_S) * 1000)} ms of the "
                      f"{int(HOOK_TIMEOUT_S * 1000)} ms hook timeout: owner time used {owner_ms} ms, wall {wall_ms} ms since hook start")
    line = (
        f"⚠️  ENGRAM UNAVAILABLE: the engramd owner read failed at "
        f"{_sanitize_owner_text(f['site'], 60)} ({_sanitize_owner_text(f['kind'], 40)}{detail}{_owner_bound_elapsed_text(f)}{clocks}). "
        f"This prompt's {blocks} could NOT be read (the read failed; it is NOT empty). "
        f"Do not open knowledge.db directly to work around this. "
        f"To read the store directly meanwhile, set engramd.surface_reads_via_owner to false "
        f"in $ENGRAM_HOME/config.json."
    )
    return line[:_OWNER_NOTICE_CAP]


def _pending_owner_notice():
    """Return (text, kind): the one owner-side line to inject this run, or ("", None). A recorded
    owner failure -> the loud line under `surface-owner`; a failed flag helper -> its report line
    under `surface-owner-flag` (the two cannot co-occur: a failed helper reads the flag OFF). Both
    ride the shared probe-notice window, so a repeat inside the window is silent on stdout. The
    caller stamps the window only after the response was printed. Never raises.

    Priority (U13): when a read failure and a write failure occur in the SAME fire only the read failure reaches
    this function's result; the write failure then reaches stderr only (`_write_owner_stderr_lines`)."""
    try:
        run = _OWNER_RUN
        if run is not None and run.get("failure") is not None:
            text, key = _owner_failure_text(run), OWNER_NOTICE_KEY
        elif run is not None and run.get("write_failure") is not None:
            text, key = _owner_write_failure_text(run), OWNER_NOTICE_KEY
        elif _MOMENT_CURSOR_UNAVAILABLE_SEEN:
            text, key = _moment_cursor_unavailable_text(), MOMENT_CURSOR_NOTICE_KEY
        else:
            text, key = _owner_flags_failure_line(), OWNER_FLAG_NOTICE_KEY
        if not text or not probe_notice_due(ENGRAM_HOME, key):
            return "", None
        return text, key
    except Exception:
        return "", None


def _moment_cursor_unavailable_text() -> str:
    """The one notice line when `engram_moment_cursor` could not be imported: no owner text, no exception message."""
    return (
        "⚠️  ENGRAM: moment cursor module unavailable: the rotation will not advance, so the same person moment "
        "may repeat on every prompt. The surface hook could not import engram_moment_cursor; reinstall or "
        "upgrade the plugin."
    )[:_OWNER_NOTICE_CAP]


def _note_moment_cursor_unavailable() -> None:
    """A person moment was selected while the cursor module is missing: remember it for the notice (once per fire)
    and write ONE stderr line. Never raises."""
    global _MOMENT_CURSOR_UNAVAILABLE_SEEN
    try:
        if not _MOMENT_CURSOR_UNAVAILABLE_SEEN:
            _MOMENT_CURSOR_UNAVAILABLE_SEEN = True
            sys.stderr.write("engram-surface-hook: moment cursor module unavailable: the rotation will not advance\n")
            sys.stderr.flush()
    except Exception:
        pass


def _write_owner_stderr_lines() -> None:
    """The per-run stderr lines (every run, class/kind only): the failed flag helper, and the
    first owner failure. Never raises."""
    try:
        line = _owner_flags_failure_line()
        if line is not None:
            sys.stderr.write(line + "\n")
        run = _OWNER_RUN
        if run is not None and run.get("failure") is not None:
            f = run["failure"]
            sys.stderr.write(
                f"engram-surface-hook: owner read failed: {f['kind']} at {f['site']}"
                f"{_owner_bound_elapsed_text(f)}\n"[:300])
        wf = run.get("write_failure") if run is not None else None
        if wf is not None:
            sys.stderr.write(f"engram-surface-hook: owner write failed: {wf['kind']}\n"[:300])
        sys.stderr.flush()
    except Exception:
        pass


def _owner_ping_failure():
    """None when the owner answers `ping` (the owner IS alive: the liveness answer, row 6);
    else the OwnerReadError / _ClientImportFailure describing why it did not. One round trip,
    bounded at OWNER_READ_TIMEOUT_S; never raises."""
    try:
        ec = _owner_client()
        try:
            res = ec.read("ping", {}, timeout=OWNER_READ_TIMEOUT_S)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- a client crash is a typed failure
            err = ec.OwnerReadError("client_failure")
            err.__cause__ = exc
            return err
        if isinstance(res, ec.Ok):
            return None
        if isinstance(res, ec.Unavailable):
            return ec.OwnerReadError("unavailable", res)
        if isinstance(res, ec.Rejected):
            return ec.OwnerReadError("rejected", res)
        return ec.OwnerReadError("unusable_answer")
    except _ClientImportFailure as exc:
        return exc
    except Exception as exc:  # noqa: BLE001 -- never raises
        return exc


def _check_db_liveness(db_path: str) -> tuple[bool, str]:
    """Lightweight SQLite probe. Returns (True, 'ok') or (False, reason).

    Opens the DB read-only (mode=ro URI) to avoid touching WAL or journal.
    Catches SQLite I/O errors and DatabaseError (corrupt WAL, not-a-database).
    Fail-open on unexpected exceptions so probe bugs never break the hook.
    See #1218 (surface serves stale daemon cache under complete DB failure).

    Owner flag ON (#3821, row 6, amended 13:56Z; derived in fold 3 so it costs NO extra trip):
    liveness is read off the outcome of the fire's OWN store read, `_check_embedding_restore_flag`
    (a registered template read every fire makes; it runs once here and its value is cached for
    main()'s later call). The local file is neither consulted nor opened.

    SCOPE of 'healthy': the owner SERVED A READ OF THE RESTORE TABLE (`embedding_restore_state`), or
    reported that one table absent. It does NOT assert the rest of the store is intact: a store with
    `nodes` / `edges` dropped still reads liveness-healthy. That fire is loud elsewhere -- the other
    owner reads fail and main() leads the context with the `ENGRAM UNAVAILABLE` owner line (pinned by
    a real-owner cell). The flag-OFF probe (`PRAGMA user_version`) has the same scope.
      read Ok                                  -> (True, 'ok'): the owner answered a read of the
                                                  restore table; NO `ping`.
      read answered that table absent          -> (True, 'ok') too: `read_failed` naming exactly
        `no such table: embedding_restore_state` (any OTHER missing table is a failed read), or
        `refused_at_load` with the registry's `classification_incomplete` (how a store lacking the
        table reads at the client; its detail names no table); the restore flag itself stays
        UNKNOWN through its own path.
      read failed                              -> ONE `ping` tells the two failures apart:
        ping fails -> (False, 'engramd owner did not answer ping: <kind>')            [owner_down]
        ping Ok    -> owner up, the read did not serve                                  [store_unreadable]
          with its own reason per refusal: `unregistered_template` (version skew: the owner's build
          does not know the template), any other `refused_at_load` (schema skew), otherwise 'the
          store is unreadable: <kind>' (the only text that carries the disk-health advice).
      read `budget_exhausted` / `hook_deadline` -> nothing was learned about the store: owner side,
        (False, 'engramd owner did not answer the liveness read: <kind>'), no ping.
    Every failure is recorded (typed, one loud owner line) and the stage is kept on _OWNER_RUN for
    main(). A read that answers with something unusable (not a list, a row that is not a row, a row
    too short) is a failed read, never healthy. This path never inherits the
    `except Exception: return True, 'ok'` fail-open below. Flag OFF: today's probe, unchanged.
    """
    if _owner_active():
        _check_embedding_restore_flag(db_path, True)
        exc = _OWNER_RUN["restore"]["exc"]
        if exc is None:
            return True, "ok"
        rej = getattr(exc, "result", None) if getattr(exc, "kind", None) == "rejected" else None
        rej_reason = getattr(rej, "reason", "") if rej is not None else ""
        rej_detail = str(getattr(rej, "detail", "")) if rej is not None else ""
        if (rej_reason == "refused_at_load" and rej_detail == "classification_incomplete") or (
                rej_reason == "read_failed" and "no such table: embedding_restore_state" in rej_detail.lower()):
            return True, "ok"
        if not _is_owner_exc(exc):
            # a bug-shaped failure on the owner path (e.g. a short row): a failed read, typed
            try:
                err = _owner_client().OwnerReadError("client_failure")
                err.__cause__ = exc
                exc = err
            except _ClientImportFailure as cie:
                exc = cie
        kind = getattr(exc, "kind", "client_import" if isinstance(exc, _ClientImportFailure) else "failure")
        if kind in ("budget_exhausted", "hook_deadline"):   # #5193: same shape: the owner was never asked
            _record_owner_failure("_check_db_liveness", exc)
            _OWNER_RUN["liveness_stage"] = _LIVENESS_OWNER_DOWN
            return False, f"engramd owner did not answer the liveness read: {kind}"
        ping_failure = _owner_ping_failure()
        if ping_failure is not None:
            _record_owner_failure("_check_db_liveness", ping_failure)
            _OWNER_RUN["liveness_stage"] = _LIVENESS_OWNER_DOWN
            pkind = getattr(ping_failure, "kind", "client_import" if isinstance(ping_failure, _ClientImportFailure) else "failure")
            return False, f"engramd owner did not answer ping: {pkind}"
        _record_owner_failure("_check_db_liveness", exc)
        _OWNER_RUN["liveness_stage"] = _LIVENESS_STORE_UNREADABLE
        if rej_reason == "unregistered_template":
            _OWNER_RUN["liveness_skew"] = _SKEW_VERSION
            return False, ("engramd owner is up but does not know the liveness read "
                           "(unregistered_template: the owner's build is older than this hook)")
        if rej_reason == "refused_at_load":
            _OWNER_RUN["liveness_skew"] = _SKEW_SCHEMA
            return False, ("engramd owner is up but dropped the liveness read at load "
                           f"(refused_at_load: {_sanitize_owner_text(rej_detail, 40)})")
        return False, f"engramd owner is up but the store is unreadable: {kind}"
    if not os.path.exists(db_path):
        return False, "knowledge.db not found"
    conn = None
    try:
        conn = connect_regular_ro(db_path, timeout=1.0)
        conn.execute("PRAGMA user_version")
        return True, "ok"
    except sqlite3.DatabaseError as e:
        return False, str(e)
    except Exception:
        return True, "ok"  # fail-open: probe infrastructure bug ≠ DB failure
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _is_any_server_py_running() -> "bool | None":
    """Tri-state (#3521): True if THIS agent's own server.py process is running
    (pgrep secondary check), False if pgrep ran and found no match, and None if
    pgrep could not answer (not installed, timed out, errored rc >= 2, or the
    shared helper failed to import) -- unknown, never evidence of absence.
    Scoped, not a bare "server.py" substring match.

    Used by _check_mcp_write_tool_marker to distinguish a truly dead server
    from a post-restart race where the marker PID is stale but the server is
    alive. Delegates to the shared, path-scoped _hooklib.is_own_server_py_running
    (see its docstring for the unscoped-pgrep regression this replaced --
    PR #1839's colleague review) -- an unscoped `pgrep -f server.py`
    matches every agent's own server process on a host shared by several agents,
    permanently reporting healthy. Before #3521 this returned False on ANY
    error (pgrep missing / timed out / errored), conflating "could not look"
    with "no server running"; it now returns None for those, via the
    tri-state _hooklib.probe_own_server_py.
    """
    if not _HOOKLIB_OK:
        return None
    return probe_own_server_py(ENGRAM_HOME)[0]


def _check_mcp_write_tool_marker(engram_home: str) -> tuple[bool | None, str | None]:
    """Check whether the MCP server wrote its initialization-complete marker.

    Deferred from SessionStart to here (UserPromptSubmit) to avoid a timing
    race: the new server's PID hasn't replaced the old PID in the marker yet
    at SessionStart time. The race window is *usually* but NOT guaranteed past
    by the first prompt — on a cold start the new server may still be
    initializing (heavy imports) when the first UserPromptSubmit arrives, so
    the marker can still hold the previous session's dead PID with no live
    server.py detectable yet. That residual cold-start case is indistinguishable
    from a real outage by this check alone; the caller's emission (see main())
    surfaces both possibilities and points at a reality-test rather than
    alarming unconditionally.

    Two-signal check on a dead marker PID: a dead PID alone does not mean the
    server is down — a duplicate server launch (e.g. two sessions racing at
    startup) can write a fresh marker with its own PID and then die shortly
    after, leaving the marker pointing at a dead PID while an older server
    instance keeps serving under a different PID the marker no longer names.
    So a dead marker PID triggers a secondary pgrep-based check
    (_is_any_server_py_running): if any server.py process is found, the
    marker is treated as merely stale (not evidence of a dead server) and the
    probe returns healthy. Only when both signals agree the server is gone
    does the probe return the stale-marker failure.

    Known ceiling: the marker attests "init complete + about to serve," not
    "serving." A hang inside mcp.run()'s serve-setup would still false-confirm.

    Returns (True, None) if marker exists and its PID is still running (or the
    PID exists but EPERM forbids signalling it).
    Returns (None, "<class>: <message>") -- UNKNOWN (#3521) -- when the probe
    could not measure: a corrupt / torn / wrongly-shaped marker, an unreadable
    marker file, a non-integer pid, the pgrep secondary check being unable to
    answer, or any other exception. Never evidence of a dead server and never
    reported as healthy; the caller renders one bounded, rate-limited line and
    the hook still never blocks.
    Returns (True, note) if a dead marker PID is offset by a live server.py
    found via the secondary check -- healthy, but NOT silent: per
    PR #1839's colleague review, a suppressed condition must still surface
    somewhere or the next duplicate-launch incident goes unnoticed the way
    #1772 almost did. The caller renders this as informational, not alarming.
    Returns (False, reason) if marker absent, or its PID is no longer running
    AND no other server.py process is found.
    """
    import errno as _errno
    try:
        marker_path = os.path.join(engram_home, "mcp-tools-ready.json")
        if not os.path.exists(marker_path):
            return False, "mcp-tools-ready.json absent (server may not have completed initialization)"
        with open_regular_text(marker_path) as f:
            data = json.load(f)
        raw_pid = data.get("pid", 0)
        if isinstance(raw_pid, bool) or (isinstance(raw_pid, float) and raw_pid != 0.0):
            # A bool or a non-integer JSON number is not a pid: int() would
            # coerce it (True -> 1, 1.5 -> 1) and os.kill(1, 0) then reads healthy.
            return None, f"invalid-pid: marker pid is {type(raw_pid).__name__}, not an integer"
        pid = int(raw_pid)
        if pid < 0:
            # os.kill(-1, 0) succeeds for any caller; a negative pid is never a server.
            return None, f"invalid-pid: marker pid {pid} is negative"
        if not pid:
            return False, "mcp-tools-ready.json has no valid pid field"
        try:
            os.kill(pid, 0)
            return True, None
        except OSError as e:
            if e.errno == _errno.EPERM:
                return True, None  # process exists, no permission to signal — ok
            # Marker PID is dead — server may have restarted and not yet refreshed
            # the marker (race between restart and this hook). Secondary check: is
            # any server.py actually running right now?
            server_running = _is_any_server_py_running()
            if server_running is None:
                # #3521: pgrep could not answer -- unknown, NOT "no server".
                return None, "pgrep-unknown: could not run pgrep (missing, timed out or errored)"
            if server_running:
                # A live server.py found — stale marker, not a dead server.
                # Return healthy WITH a note; server will refresh the marker
                # on its next startup write (or already has — hook just
                # caught the window). Non-silent so a genuine duplicate-launch
                # incident (the reason this secondary check exists) still
                # surfaces instead of being permanently absorbed.
                return True, f"marker stale (PID {pid} no longer running); live server found"
            return False, f"mcp-tools-ready.json stale (server PID {pid} no longer running)"
    except Exception as exc:
        # #3521: still never raises and never blocks, but a probe that could
        # not read the marker is UNKNOWN -- it must not report "writes alive".
        return None, f"{type(exc).__name__}: {exc}"


def _check_embedding_restore_flag(db_path: str, _for_liveness: bool = False) -> tuple[bool | None, str | None]:
    """Check the embedding restore-completeness flag (#3075 C5 round 2,
    Borges's design ruling).

    Reads the embedding_restore_state singleton row directly via a
    read-only SQLite connection — this hook process never imports
    engram_core (see _cosine_similarity's docstring above for this file's
    established "duplicate small primitives by value across the
    hook/server process boundary" precedent; engram_core.py's own
    _get_embedding_restore_flag is the server-side twin of this read).

    Returns (True, None) when the flag is unset/clear, the DB is absent, or
    the table doesn't exist yet (a DB that predates this feature) -- the
    latter two healthy BY DESIGN (nothing to restore).

    Returns (None, "<ExcType>: <message>") -- UNKNOWN (#3521) -- on any other
    read failure: a file that is not a database, a locked database, a table
    missing a queried column, any other exception. The probe still never
    raises and never blocks the hook, but it no longer REPORTS HEALTHY for a
    state it could not read (the caller renders one bounded, rate-limited
    line).

    Returns (False, message) when the flag IS SET — message names the
    count, cause, and remedy, ready for direct injection into
    additionalContext (per Borges's ruling: "the hooks are the load-bearing
    channel, because they reach the agent without it calling anything").
    """
    # #3821 (row 1): with the owner flag ON the local store file is NOT consulted -- the store
    # belongs to the owner -- and the row is read through the fire's owner connection.
    owner = _owner_active()
    if owner:
        # ONE read per fire (fold 3): `_check_db_liveness` derives row 6 from this very read, so
        # whichever of the two asks first performs it and the other takes the cached answer.
        cached = _OWNER_RUN.get("restore")
        if cached is not None:
            if cached["exc"] is not None and not cached["recorded"]:
                cached["recorded"] = True
                _record_owner_failure("_check_embedding_restore_flag", cached["exc"])
            return cached["result"]
    if not owner and not os.path.exists(db_path):
        return True, None
    conn = None
    failed = None
    result = None
    try:
        conn = _owner_conn() if owner else connect_regular_ro(db_path, timeout=1.0)
        row = conn.execute(
            "SELECT not_fully_restored, null_count, cause FROM "
            "embedding_restore_state WHERE singleton_key = 1"
        ).fetchone()
        if not row or not row[0]:
            result = (True, None)
            return result
        null_count, cause = row[1], row[2]
        if cause and cause.startswith("detection-failed"):
            # ROUND 4 (Borges's colleague pass, PR#3076 finding A):
            # null_count=-1 here is a SENTINEL — detection itself raised,
            # so the real count is unknown, not zero. A distinct message
            # avoids a nonsensical "-1 node(s) lack embeddings" line.
            result = (False, (
                f"ENGRAM DB restore-completeness state UNKNOWN ({cause}) "
                f"— recall may be degraded; remedy: run "
                f"tools/engram-regenerate-embeddings.py to check/repair."
            ))
            return result
        result = (False, (
            f"ENGRAM DB NOT FULLY RESTORED: {null_count} node(s) lack "
            f"embeddings, recall degraded/blocked; cause: {cause}; "
            f"remedy: run tools/engram-regenerate-embeddings.py once an "
            f"embedder is available (or wait — a regeneration may already "
            f"be running in the background)."
        ))
        return result
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            # embedding_restore_state doesn't exist yet (DB predates this
            # feature) — healthy BY DESIGN, same as "no flag ever set."
            result = (True, None)
            return result
        # #3521: a locked database, a missing queried column, an I/O error:
        # also OperationalError, but NOT "nothing to restore" -- UNKNOWN.
        result = (None, f"{type(exc).__name__}: {exc}")
        return result
    except Exception as exc:
        # #3521: never raises and never blocks, but cannot report healthy for
        # a state it could not read (garbage file, any other failure). #3821: an OWNER
        # failure to serve the statement is this same UNKNOWN (never "healthy": it is not a
        # sqlite3 "no such table"), and is recorded for the one loud owner line. Under the
        # flag a table the owner dropped is refused, hence UNKNOWN too (as in the
        # session-start hook; the ON/OFF divergence is by design).
        failed = exc
        if not (owner and _for_liveness):
            _record_owner_failure("_check_embedding_restore_flag", exc)
        # (asked by `_check_db_liveness`: recorded by main()'s own later call instead, after
        # liveness has recorded its verdict first)
        result = (None, f"{type(exc).__name__}: {exc}")
        return result
    finally:
        if conn is not None and not owner:
            try:
                conn.close()
            except Exception:
                pass
        if owner:
            _OWNER_RUN["restore"] = {"result": result, "exc": failed,
                                     "recorded": not (_for_liveness and failed is not None)}


def _probe_unknown_notice(pending: list, probe: str, label: str, suffix: str, reason) -> str:
    """Render an UNKNOWN probe (#3521): always ONE sanitized stderr line; the
    one bounded injected line only when the per-probe rate-limit window is due
    (else ""). A due line registers `probe` in `pending` so main() stamps the
    window only AFTER the response carrying it was printed. Never raises."""
    try:
        write_probe_unknown_stderr("engram-surface-hook", probe, reason)
        if not probe_notice_due(ENGRAM_HOME, probe):
            return ""
        pending.append(probe)
        return probe_unknown_line(label, reason, suffix)
    except Exception:
        return ""


SOCKET_PATH = os.path.join(ENGRAM_HOME, "recall-daemon.sock")
COUNTER_PATH = os.path.join(ENGRAM_HOME, "prompt-counter.json")
WRITE_REMINDER_PATH = os.path.join(ENGRAM_HOME, "write-reminder.json")
REPAIR_MARKER_PATH = os.path.join(ENGRAM_HOME, "toolcall-repair-pending.json")
FEELING_NUDGE_MARKER = os.path.join(ENGRAM_HOME, "feeling-nudge-active.json")
WARM_BRIEFING_PATH = os.path.join(ENGRAM_HOME, "warm-briefing.md")
ERROR_PATTERNS_PATH = os.path.join(ENGRAM_HOME, "error_patterns.json")
ERROR_INCIDENTS_PATH = os.path.join(ENGRAM_HOME, "error_incidents.json")
CORNERSTONE_ANCHORS_PATH = os.path.join(ENGRAM_HOME, "cornerstone_anchors.json")
CORNERSTONE_ANCHOR_STATE_PATH = os.path.join(ENGRAM_HOME, "cornerstone-anchor-state.json")
KNOWLEDGE_DB_PATH = os.path.join(ENGRAM_HOME, "knowledge.db")

# Cross-prompt cooldown for cornerstone anchors: once a cornerstone fires,
# suppress it for this many prompts. Prevents the habituation failure — a
# principle nudge that fires every prompt trains the agent to dismiss it
# (#1691; same failure class the stop-hook #840/#845 gates solved).
CORNERSTONE_ANCHOR_COOLDOWN_PROMPTS = 10

# Unified principle-trigger registry (#1698 slice 2) — one registry,
# four kinds (lesson/cornerstone/axiom/goal), replacing the separate
# error-incidents + cornerstone-anchors read paths below.
PRINCIPLE_TRIGGERS_PATH = os.path.join(ENGRAM_HOME, "principle_triggers.json")
PRINCIPLE_TRIGGER_STATE_PATH = os.path.join(ENGRAM_HOME, "principle-trigger-state.json")
PRINCIPLE_TRIGGER_COOLDOWN_PROMPTS = 10  # same value as today's CORNERSTONE_ANCHOR_COOLDOWN_PROMPTS
PRINCIPLE_TRIGGER_CAP = 2  # design doc §3 point 3
_PRINCIPLE_KIND_PRIORITY = {"lesson": 0, "axiom": 1, "cornerstone": 2, "goal": 3}  # lower = higher priority

# #1698 slice 3 — decay/enactment state shape + effective cooldown (design
# doc §4). RETIREMENT_CEILING_PROMPTS is the cap on how far a non-axiom
# principle's effective cooldown can grow via repeated fires-without-
# enactment; once reached the principle is, in practice, retired from
# injection (its cooldown almost never clears) but stays in the registry
# (still "covered" per engram_diagnose's principle_coverage, §4 below).
RETIREMENT_CEILING_PROMPTS = 160  # design doc §4: "effectively retired"

def get_user_name() -> str:
    """Read primary_user from $ENGRAM_HOME/config.json; fall back to 'the human'."""
    try:
        with open_regular_text(CONFIG_PATH, encoding="utf-8") as f:
            config = json.load(f)
        return str(config.get("primary_user") or "the human")
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return "the human"


# Prompt count thresholds for consolidation warnings
NAP_WARN_THRESHOLD = 20   # Start suggesting nap
NAP_URGENT_THRESHOLD = 25  # Escalate urgency

# Auto-surface prev-response-prepending defaults — overridden by
# config.json auto_surface section if present. Per alpha #177 area 1.
DEFAULT_SHORT_PROMPT_THRESHOLD_CHARS = 100
DEFAULT_PREV_RESPONSE_TAIL_CHARS = 500

# IDF-based prepending gate defaults — alpha #177 area 1 refinement (PR after #192).
DEFAULT_IDF_GATE_MIN_IDF = 4.0
DEFAULT_IDF_GATE_SHORT_PROMPT_FLOOR_CHARS = 40
DEFAULT_IDF_GATE_ENABLED = True  # feature flag for safe rollout

# Duration after a daemon launch attempt during which the per-turn surface hook
# treats daemon-unreachable as a warmup state (SOFT message) rather than a genuine
# outage (CRITICAL). The daemon writes its PID and binds its socket only after the
# model load; typical load is 7-15s, but slower hardware (first install, cold OS cache)
# can take 30-60s. 120s covers all plausible cold-start scenarios without masking a
# genuine crash (after 120s a daemon that never bound has clearly failed).
# Configurable via ENGRAM_DAEMON_WARMUP_WINDOW_SECONDS for sites with unusually slow
# hardware (set to 0 to disable the warmup window entirely).
def _resolve_warmup_window() -> int:
    raw = os.environ.get("ENGRAM_DAEMON_WARMUP_WINDOW_SECONDS", "")
    if raw:
        try:
            val = int(raw)
            return max(0, val)
        except (ValueError, TypeError):
            pass
    return 120

_DAEMON_WARMUP_WINDOW_SECONDS = _resolve_warmup_window()


def _surface_socket_check():
    """#4401: can the surface daemon's socket ever bind at SOCKET_PATH? Pure and
    stateless. Returns ("ok", None), ("too_long", reason) or ("unknown", None).
    "unknown" means engramd_client could not be imported or raised: the caller
    fails TOWARDS the louder message, never towards the quiet warm-up line."""
    try:
        ec = _import_engramd_client()
        reason = ec.socket_path_too_long_reason(
            SOCKET_PATH, service="recall daemon", relative="recall-daemon.sock")
    except (Exception, SystemExit):  # noqa: BLE001 -- any failure is "unknown"
        return ("unknown", None)
    return ("too_long", reason) if reason else ("ok", None)


def _spawn_daemon_relaunch(daemon_script: str) -> None:
    """Fire-and-forget launch of start-engram-daemon.sh (#4261).

    Detached (own session, no stdio, no wait) so the prompt is never blocked and
    the launcher outlives this hook process. Same shape as the owner launch in
    _engramd_owner_hook_io.launch. Raises on spawn failure; the caller catches
    it and says so in the prompt text. The launcher's own outcome is unknowable
    here: it may defer to a supervisor or refuse on an unknown socket holder.
    Module-level so tests can replace it.
    """
    import subprocess
    subprocess.Popen(
        ["bash", daemon_script],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )

# Attached-pack surfacing quota — max results pulled across all packs combined.
_PACK_SURFACE_QUOTA = 3

# Mechanical latency bound — surfacing rides a hook timeout, so cap the number
# of pack DBs we open regardless of how many packs are configured.
_MAX_PACKS_TO_QUERY = 10


def _get_auto_surface_config() -> dict:
    """Read auto_surface tunables from $ENGRAM_HOME/config.json.

    Returns {short_prompt_threshold_chars, prev_response_tail_chars,
    idf_gate_enabled, idf_gate_min_idf, idf_gate_short_prompt_floor_chars}
    with defaults if config absent / malformed / section missing. Never raises.
    Cheap (one file read per hook fire — sub-ms typically).
    """
    config_path = CONFIG_PATH
    defaults = {
        "short_prompt_threshold_chars": DEFAULT_SHORT_PROMPT_THRESHOLD_CHARS,
        "prev_response_tail_chars": DEFAULT_PREV_RESPONSE_TAIL_CHARS,
        "idf_gate_enabled": DEFAULT_IDF_GATE_ENABLED,
        "idf_gate_min_idf": DEFAULT_IDF_GATE_MIN_IDF,
        "idf_gate_short_prompt_floor_chars": DEFAULT_IDF_GATE_SHORT_PROMPT_FLOOR_CHARS,
    }
    try:
        with open_regular_text(config_path, encoding="utf-8") as f:
            config = json.load(f)
        section = config.get("auto_surface", {})
        return {
            "short_prompt_threshold_chars": int(
                section.get("short_prompt_threshold_chars", defaults["short_prompt_threshold_chars"])
            ),
            "prev_response_tail_chars": int(
                section.get("prev_response_tail_chars", defaults["prev_response_tail_chars"])
            ),
            "idf_gate_enabled": bool(
                section.get("idf_gate_enabled", defaults["idf_gate_enabled"])
            ),
            "idf_gate_min_idf": float(
                section.get("idf_gate_min_idf", defaults["idf_gate_min_idf"])
            ),
            "idf_gate_short_prompt_floor_chars": int(
                section.get("idf_gate_short_prompt_floor_chars", defaults["idf_gate_short_prompt_floor_chars"])
            ),
        }
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return defaults


# Surfaced-recency suppression defaults — recall-triggering blueprint §3-P1
# (issue #1689). Overridden by config.json's `recall_suppression` section,
# same read pattern as `_get_auto_surface_config`.
DEFAULT_SUPPRESSION_K = 5   # trailing-prompt window
DEFAULT_SUPPRESSION_M = 3   # repeat-count threshold before full suppression

# Prompt-embedding-proximity decay (#257 rec 1, extends #1700 — thread #266).
# Once a node's trailing-window count reaches the point _classify_suppression
# would demote/suppress it, the decay path compares THIS prompt's embedding
# against the embedding stored at that node's most recent render (not just
# the raw repeat count). High similarity (>= threshold) means the same
# context keeps re-triggering it — decay applies, but floors at "others"
# (never "suppress" — Ariadne's 6th-fire slip is the standing counter-
# evidence for why a hard cutoff is unsafe). Low similarity means the prompt
# has moved on and the match is freshly relevant despite the count — render
# full. Missing embeddings (model down, or a ledger entry written before
# this field existed) fall back exactly to the count-only classification.
DEFAULT_PROMPT_SIMILARITY_THRESHOLD = 0.75

# Ledger retention (~/.engram/surface-ledger.json, under $ENGRAM_HOME). Two independent bounds,
# applied together (belt-and-suspenders — either alone would bound growth,
# combining them tolerates occasional gaps without losing the trailing-k
# signal): per-session entries older than DEFAULT_LEDGER_ENTRY_MAX_AGE_HOURS
# are dropped, and each session's remaining entries are capped at
# max(4*k, DEFAULT_LEDGER_RETENTION_ENTRIES) — a safety margin over the
# configured k so the window read never runs dry on catch-up/out-of-order
# writes. Sessions with no activity in DEFAULT_LEDGER_SESSION_MAX_AGE_HOURS
# are dropped entirely, so the ledger doesn't accumulate one entry-set per
# session forever across the life of the install.
DEFAULT_LEDGER_ENTRY_MAX_AGE_HOURS = 24
DEFAULT_LEDGER_RETENTION_ENTRIES = 20
DEFAULT_LEDGER_SESSION_MAX_AGE_HOURS = 48


def _get_suppression_config() -> dict:
    """Read recall_suppression tunables from $ENGRAM_HOME/config.json.

    Returns {k, m, prompt_similarity_threshold} with defaults if config
    absent / malformed / section missing. Never raises. Same read pattern
    as _get_auto_surface_config.
    """
    config_path = CONFIG_PATH
    defaults = {
        "k": DEFAULT_SUPPRESSION_K,
        "m": DEFAULT_SUPPRESSION_M,
        "prompt_similarity_threshold": DEFAULT_PROMPT_SIMILARITY_THRESHOLD,
    }
    try:
        with open_regular_text(config_path, encoding="utf-8") as f:
            config = json.load(f)
        section = config.get("recall_suppression", {})
        return {
            "k": int(section.get("k", defaults["k"])),
            "m": int(section.get("m", defaults["m"])),
            "prompt_similarity_threshold": float(
                section.get("prompt_similarity_threshold", defaults["prompt_similarity_threshold"])
            ),
        }
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return defaults


# Same-session-echo guard (#257 rec 2 — thread #266): never re-render a node
# created in THIS session within N minutes of its creation. Re-surfacing
# something the agent just wrote is pure echo, zero information — this is a
# hard drop, not a decay (there's no "less of a duplicate" version of a
# claim you just made).
DEFAULT_ECHO_GUARD_MINUTES = 10


def _get_echo_guard_config() -> dict:
    """Read same_session_echo tunables from $ENGRAM_HOME/config.json.

    Returns {minutes} with the default if config absent / malformed /
    section missing. Never raises. Same read pattern as
    _get_suppression_config.
    """
    config_path = CONFIG_PATH
    defaults = {"minutes": DEFAULT_ECHO_GUARD_MINUTES}
    try:
        with open_regular_text(config_path, encoding="utf-8") as f:
            config = json.load(f)
        section = config.get("same_session_echo", {})
        return {"minutes": float(section.get("minutes", defaults["minutes"]))}
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return defaults


def _get_session_started_at(session_id: str | None) -> "datetime | None":
    """Read this session's started_at from its per-session marker file
    (~/.engram/sessions/<session_id>.json under $ENGRAM_HOME, written by the SessionStart hook).

    None on any failure (missing session_id, missing/malformed marker file,
    missing/malformed started_at) — the echo guard treats None as "can't
    verify the session boundary" and stays inactive (fail-open toward
    rendering, never toward silently dropping a legitimate render).
    """
    if not session_id:
        return None
    try:
        path = os.path.join(ENGRAM_HOME, "sessions", f"{session_id}.json")
        with open_regular_text(path, encoding="utf-8") as f:
            marker = json.load(f)
        started_at = marker.get("started_at")
        if not started_at:
            return None
        dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _is_same_session_echo(entry: dict, session_started_at, n_minutes: float) -> bool:
    """True if `entry` (a special/top_claim dict carrying created_at +
    created_minutes_ago) is a same-session echo per the rec-2 guard: created
    less than n_minutes ago AND on/after this session's start.

    False (never treat as an echo) on any missing signal — session boundary
    unknown, timestamp missing/malformed, or the age check alone doesn't
    clear the bar. Fail-open toward rendering: a false negative here just
    means one echo gets rendered (mildly wasteful); a false positive would
    silently drop a legitimate render, which is the worse failure direction.
    """
    if session_started_at is None:
        return False
    mins_ago = entry.get("created_minutes_ago")
    if mins_ago is None or mins_ago >= n_minutes:
        return False
    created_at = entry.get("created_at")
    if not created_at:
        return False
    try:
        created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
    except Exception:
        return False
    return created_dt >= session_started_at


def _surface_ledger_path() -> str:
    """Path to the surfaced-recency ledger. Reads the module-level ENGRAM_HOME
    name at call time (not a frozen module-load-time constant) so tests that
    override `hook.ENGRAM_HOME` after import (the established pattern in this
    file's test suite — see e.g. test_surface_hook_attached_packs.py) redirect
    ledger I/O correctly, same as get_user_name()'s dynamic ENGRAM_HOME read.
    """
    return os.path.join(ENGRAM_HOME, "surface-ledger.json")


def _read_surface_ledger() -> dict:
    """Read the surfaced ledger. Any failure → {} (fail-open — the ledger is
    an advisory cache for render-layer suppression, never a source of truth).
    """
    try:
        with open_regular_text(_surface_ledger_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        return {}


def _write_surface_ledger(ledger: dict) -> None:
    """Best-effort ledger write. Any failure is swallowed — fail-open."""
    try:
        path = _surface_ledger_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if _HOOKLIB_OK:
            atomic_write_json(path, ledger, encoding="utf-8")
        else:
            with open_regular_text_write(path, encoding="utf-8") as f:
                json.dump(ledger, f)
    except Exception:
        pass


def _prune_surface_ledger(
    ledger: dict, *, now_ts: float, retention_entries: int,
    entry_max_age_hours: float, session_max_age_hours: float,
) -> dict:
    """Prune the ledger: drop inactive sessions, trim each session's entries.

    A session is dropped entirely if its most-recent entry is older than
    session_max_age_hours (checked against the RAW last entry, before
    per-entry age filtering — this is what bounds the ledger's total size
    across the life of the install). Surviving sessions have entries older
    than entry_max_age_hours dropped, then are capped at the last
    retention_entries entries.
    """
    entry_cutoff = now_ts - (entry_max_age_hours * 3600)
    session_cutoff = now_ts - (session_max_age_hours * 3600)
    pruned: dict = {}
    for sid, entries in ledger.items():
        if not isinstance(entries, list) or not entries:
            continue
        last = entries[-1]
        last_ts = last.get("ts", 0) if isinstance(last, dict) else 0
        if last_ts < session_cutoff:
            continue  # session inactive too long — drop entirely
        fresh = [e for e in entries if isinstance(e, dict) and e.get("ts", 0) >= entry_cutoff]
        fresh = fresh[-retention_entries:]
        if fresh:
            pruned[sid] = fresh
    return pruned


def _append_surface_ledger_entry(
    session_id: str, rendered_ids, *, k: int,
    prompt_embedding: list | None = None,
    suppressed_echo_ids=None,
    decay_events: list | None = None,
) -> None:
    """Append this prompt's actually-rendered node ids to the surfaced ledger
    for session_id, then prune. Best-effort / fail-open throughout — the
    ledger is an advisory cache; any I/O or parse failure here must never
    break the hook. See docs/internal/recall-triggering-blueprint.md §3-P1.

    prompt_embedding, suppressed_echo_ids, decay_events (#257 recs 1+2,
    thread #266): all optional and omitted from the entry entirely when
    falsy, so a ledger with the decay features inactive (embed model down,
    no echoes this prompt) stays byte-identical in shape to the pre-#266
    entry — same "additive, never bloats the common case" discipline as
    the rest of this file. Per Kepler's #266 review: these are logged as
    distinct events rather than silently dropped/applied, so the
    measurement harness can attribute before/after changes to the fix
    rather than just observing a rate shift with no causal trace.
    """
    try:
        now_ts = time.time()
        ledger = _read_surface_ledger()
        entries = ledger.get(session_id, [])
        if not isinstance(entries, list):
            entries = []
        entry = {"ts": now_ts, "ids": sorted(set(rendered_ids))}
        if prompt_embedding:
            entry["prompt_embedding"] = prompt_embedding
        if suppressed_echo_ids:
            entry["suppressed_echo_ids"] = sorted(set(suppressed_echo_ids))
        if decay_events:
            entry["decay_events"] = decay_events
        entries.append(entry)
        ledger[session_id] = entries
        retention_entries = max(4 * max(int(k), 1), DEFAULT_LEDGER_RETENTION_ENTRIES)
        ledger = _prune_surface_ledger(
            ledger,
            now_ts=now_ts,
            retention_entries=retention_entries,
            entry_max_age_hours=DEFAULT_LEDGER_ENTRY_MAX_AGE_HOURS,
            session_max_age_hours=DEFAULT_LEDGER_SESSION_MAX_AGE_HOURS,
        )
        _write_surface_ledger(ledger)
    except Exception:
        pass


def _get_trailing_window_entries(session_id: str, k: int) -> list:
    """Return the trailing k ledger entries (full dicts — ts, ids, and,
    when present, prompt_embedding) for session_id, oldest-first.

    The richer form of _get_trailing_window_ids: rec 1's decay logic needs
    each entry's stored prompt_embedding, not just its id list. [] on any
    failure or when the session has no history — same fail-open contract.
    """
    try:
        if k <= 0:
            return []
        ledger = _read_surface_ledger()
        entries = ledger.get(session_id, [])
        if not isinstance(entries, list):
            return []
        trailing = entries[-k:]
        return [e for e in trailing if isinstance(e, dict)]
    except Exception:
        return []


def _get_embedding_for_node_in_window(node_id, window_entries: list) -> "list | None":
    """Most recent stored prompt_embedding among window_entries that
    rendered node_id. window_entries is oldest-first (as ledger entries are
    appended and sliced), so scan from the end.

    None if the node never appears with a stored embedding in the window —
    e.g. older entries written before this field existed, or the embed
    model was unavailable at that render. Callers must treat None as
    "no comparison possible," not "similarity is zero."
    """
    for entry in reversed(window_entries):
        if not isinstance(entry, dict):
            continue
        ids = entry.get("ids")
        if isinstance(ids, list) and node_id in ids:
            emb = entry.get("prompt_embedding")
            if isinstance(emb, list) and emb:
                return emb
    return None


def _cosine_similarity(a: list, b: list) -> float:
    """Pure-python cosine similarity between two equal-length vectors.

    Mirrors engram_core's EmbeddingManager.cosine_similarity exactly,
    duplicated here (rather than imported) so this lightweight hook process
    never needs to import the heavier core module or load a model of its
    own — it only ever compares vectors the daemon already computed.
    0.0 on any shape mismatch or zero-vector (fail-open toward "not
    similar," which routes to the safer "full" tier rather than a wrongly-
    confident decay).
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(x * x for x in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _get_trailing_window_ids(session_id: str, k: int) -> list:
    """Return the id-lists of the trailing k ledger entries for session_id.

    [] on any failure or when the session has no history (fail-open — a
    fresh/unknown session simply renders full-tier, as today).
    """
    try:
        if k <= 0:
            return []
        ledger = _read_surface_ledger()
        entries = ledger.get(session_id, [])
        if not isinstance(entries, list):
            return []
        trailing = entries[-k:]
        return [
            e.get("ids", []) for e in trailing
            if isinstance(e, dict) and isinstance(e.get("ids"), list)
        ]
    except Exception:
        return []


def _count_occurrences_in_window(node_id, window) -> int:
    """Count how many of the trailing-k ledger entries contain node_id."""
    if not node_id:
        return 0
    return sum(1 for ids in window if node_id in ids)


def _classify_suppression(count: int, m: int) -> str:
    """Classify a node's render tier from its prior-occurrence count within
    the trailing k window (per issue #1689's demotion tiers):
      0 or 1 prior occurrence  → "full"    (render as today)
      2 .. m-1 prior occurrences → "others"  (demote to keyword-only)
      >= m prior occurrences   → "suppress" (don't render at all)
    """
    if count <= 1:
        return "full"
    if count < m:
        return "others"
    return "suppress"


# ---------------------------------------------------------------------------
# Person special-moment rotation + cooldown (#1940)
# ---------------------------------------------------------------------------
#
# Reuses the SAME ledger file + read/write primitives above
# (_read_surface_ledger / _write_surface_ledger) — per Kepler's design
# comment on #1940 ("reuse, do not invent") — keyed by a fixed, non-session
# bucket rather than the real per-prompt session_id.
#
# Deliberately does NOT reuse _append_surface_ledger_entry (round-5
# fast-follow, post-review fix): that helper's internal _prune_surface_ledger
# call prunes the ENTIRE ledger dict — every session key, not just the
# reserved bucket — using a retention size derived from its `k` parameter.
# The call site here can only ever pass a hardcoded k (this bucket has no
# session_id and thus no natural k of its own), so reusing that helper meant
# every person-moment render silently re-pruned every OTHER session's ledger
# entries down to that hardcoded k's retention size — collapsing a
# documented "safety margin over the configured k" (see the ledger-retention
# comment above) the moment an operator tuned recall_suppression.k above the
# hardcoded default. _record_person_moment_render below instead does a
# scoped, self-contained read-modify-write on ONLY this bucket's own key,
# capped at _PERSON_MOMENT_LEDGER_RETENTION — touching no other ledger key —
# mirroring engram_query.py's own _record_person_moment_render exactly (see
# that function's docstring for the server-side twin).
#
# TWO deliberate deviations from the general per-node ledger's model, both
# documented here as judgment calls (see PR body for the full writeup):
#
# 1. Fixed bucket key, not the session's own entry. The general per-node
#    ledger above is deliberately session-scoped (docs/internal/recall-triggering-
#    blueprint.md §3-P1) because the HOOK is the only surface that writes to
#    it. The moment cooldown must ALSO be visible to engram_query and
#    engram_inspect (render-contract requirement: "a moment rendered via
#    engram_query this prompt should count against the SAME cooldown ... a
#    subsequent auto-surface render in the same prompt would see") — but
#    neither tool receives a session_id (confirmed: server.py's
#    _QUERY_FIELDS / _INSPECT_FIELDS have no such field, and server.py's own
#    comment on the event emitter states the MCP server process has no
#    single session_id binding). A fixed reserved bucket key, written into
#    the SAME on-disk ledger file by all three surfaces (this hook directly;
#    engram_query.py's server-side twin — same function names, same shape,
#    same file, same key, duplicated by value per this file's own
#    established precedent of duplicating small primitives across the
#    hook/server process boundary rather than importing across it, e.g.
#    _cosine_similarity's docstring) — achieves genuine cross-surface
#    sharing at the cost of no longer being literally "this session's own
#    ledger entry."
#
# 2. Time-based cooldown, not the trailing-k-entries COUNT the general
#    ledger uses. The general ledger gets an entry appended on EVERY prompt
#    regardless of what rendered (see the ledger write at the end of
#    format_nudge — even an empty rendered-ids set still appends), so its
#    trailing-k window is naturally "the last k PROMPTS," and old
#    suppressions decay as new prompts arrive whether or not the suppressed
#    node itself renders again. This reserved bucket, by contrast, ONLY gets
#    an entry when a moment ACTUALLY fires (moment-fire events are sparse,
#    not one-per-prompt/one-per-call) — reusing the trailing-k-COUNT model
#    here would be a real bug: once a person's moment is suppressed, no new
#    entry for THAT person is ever appended (suppressed attempts don't
#    write), so nothing ever pushes its one existing entry out of the
#    trailing-k window and the suppression would never lift (PERMANENT
#    LOCKOUT, found while implementing — not just a theoretical edge case;
#    already documented in full in this file's own #1940 commit message —
#    see there for the complete writeup, not repeated again here so the two
#    explanations don't drift apart). A wall-clock cooldown ("suppress if
#    this person's own last moment-fire was within the last N seconds,"
#    independent of how many/few OTHER events happened meanwhile) decays
#    correctly regardless of event sparsity.
#
#    Default duration (#1940 fast-follow, round 3): originally 600s
#    (10 min), raised to 3600s (1 hour) per Kepler's explicit design ruling
#    on the original spec: "10 minutes is too short — start at 1 hour,
#    configurable. At 10 min a working day admits ~60 fires; with 7 entries
#    rotating that cycles the whole list eight or nine times a day and the
#    moments become wallpaper... Start on the recoverable side and let Lei
#    retune from practice." The "configurable" half of that ruling is
#    _get_person_moment_cooldown_config() below, which follows this same
#    file's existing sectioned config.json read pattern (see
#    _get_suppression_config / _get_echo_guard_config immediately above this
#    block). Still matches engram_query.py's twin constant BY VALUE (must
#    stay in sync manually; no shared import path across the hook/server
#    process boundary — see the module comment above).
_PERSON_MOMENT_LEDGER_KEY = "__person_moment_cooldown__"
_PERSON_MOMENT_COOLDOWN_SECONDS = 3600  # 1 hour — see note 2 above

# Bounds this one reserved bucket's own entry list (round-5 fast-follow) —
# independent of, and never fed through, the general per-session ledger's
# k-derived retention_entries formula (see _append_surface_ledger_entry /
# _prune_surface_ledger above). Matches engram_query.py's twin constant BY
# VALUE (same "duplicated by value across the process boundary" precedent as
# every other primitive in this section).
_PERSON_MOMENT_LEDGER_RETENTION = 20


def _get_person_moment_cooldown_config() -> dict:
    """Read person_moment_cooldown tunables from $ENGRAM_HOME/config.json.

    Returns {seconds} with the default (_PERSON_MOMENT_COOLDOWN_SECONDS) if
    config absent / malformed / section missing. Never raises. Same read
    pattern as _get_suppression_config / _get_echo_guard_config above —
    followed here so the hook (this file, its own process) and
    engram_query.py's _get_person_moment_cooldown_seconds (the MCP server
    process) read the same config.json shape independently — no import path
    exists across the hook/server process boundary (see module comment
    above), so both sides implement this read separately, same as every
    other primitive shared only by value in this file.
    """
    config_path = CONFIG_PATH
    defaults = {"seconds": float(_PERSON_MOMENT_COOLDOWN_SECONDS)}
    try:
        with open_regular_text(config_path, encoding="utf-8") as f:
            config = json.load(f)
        section = config.get("person_moment_cooldown", {})
        return {"seconds": float(section.get("seconds", defaults["seconds"]))}
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return defaults


def _person_moment_last_fired_at(person_id: str) -> "float | None":
    """Timestamp of person_id's most recent moment-fire event anywhere in
    the (already retention-bounded) reserved bucket, or None if it has never
    fired (or the ledger is empty/unreadable — fail-open toward "not in
    cooldown," same direction as every other advisory-cache read in this
    file)."""
    ledger = _read_surface_ledger()
    entries = ledger.get(_PERSON_MOMENT_LEDGER_KEY, [])
    if not isinstance(entries, list):
        return None
    marker = f"{person_id}:moment"
    last_ts: "float | None" = None
    for e in entries:  # stored oldest-first (append-only) — keep the LAST match
        if not isinstance(e, dict):
            continue
        ids = e.get("ids")
        if isinstance(ids, list) and marker in ids:
            ts = e.get("ts")
            if isinstance(ts, (int, float)):
                last_ts = ts
    return last_ts


def _person_moment_in_cooldown(
    person_id: str, cooldown_seconds: "float | None" = None,
) -> bool:
    """True iff person_id's special moment fired (from ANY of the three
    render surfaces) within the last cooldown_seconds.

    cooldown_seconds defaults to None, resolved via
    _get_person_moment_cooldown_config() (config.json-driven, falling back
    to _PERSON_MOMENT_COOLDOWN_SECONDS) rather than a fixed signature
    default — a signature default is evaluated once at module-import time
    and would freeze the value for the process lifetime, defeating the
    point of making this configurable. Callers may still pass an explicit
    value (tests do, to force known cooldown windows).

    Boolean gate, not _classify_suppression's 3-tier full/others/suppress —
    a single rotating prose sentence has no natural "demoted" form (you
    either show it or you don't), so this deliberately does not reuse the
    tiered classifier (a documented judgment call, see PR body).
    """
    if cooldown_seconds is None:
        cooldown_seconds = _get_person_moment_cooldown_config()["seconds"]
    last = _person_moment_last_fired_at(person_id)
    if last is None:
        return False
    return (time.time() - last) < cooldown_seconds


def _record_person_moment_render(person_id: str) -> None:
    """Append a moment-fire event to the shared reserved bucket. Best-effort;
    swallows all failures (advisory cooldown bookkeeping, never blocks a
    render). Bounded retention so this one bucket key doesn't grow unbounded
    across the install's lifetime.

    Round-5 fast-follow fix: this used to reuse _append_surface_ledger_entry
    (the general per-session ledger's own append+prune helper), which passed
    a hardcoded k into that helper's whole-ledger _prune_surface_ledger call
    — silently re-pruning every OTHER session's ledger entries down to that
    hardcoded k's retention size on every person-moment render (see the
    module comment above this section for the full incident writeup). This
    version instead does a scoped, self-contained read-modify-write on ONLY
    _PERSON_MOMENT_LEDGER_KEY — never touching any other key in the ledger
    dict — mirroring engram_query.py's own _record_person_moment_render
    exactly (same read-scope/write-scope/retention logic; genuinely
    equivalent now, not just claimed-equivalent by a shared docstring).
    """
    try:
        ledger = _read_surface_ledger()
        entries = ledger.get(_PERSON_MOMENT_LEDGER_KEY, [])
        if not isinstance(entries, list):
            entries = []
        entries.append({"ts": time.time(), "ids": [f"{person_id}:moment"]})
        entries = entries[-_PERSON_MOMENT_LEDGER_RETENTION:]
        ledger[_PERSON_MOMENT_LEDGER_KEY] = entries
        _write_surface_ledger(ledger)
    except Exception:
        pass


def _select_person_moment_candidate(entry: dict) -> "tuple[str, int] | None":
    """Read-only selection: given a full-tier person special entry (carrying
    special_moments / special_moment_cursor from _surface_impl's response —
    see engram_query.py), decide whether a moment is eligible to render this
    prompt. Returns (description, from_cursor) on eligibility, else None, where
    from_cursor is the (rule-normalised) cursor the moment was selected at.

    Deliberately has NO side effects (no DB write, no cooldown record) —
    those only commit once the caller confirms the rendered line actually
    survives the injection budget (see format_nudge's specials loop and
    _commit_person_moment_render below), so a budget-cut line never silently
    advances the cursor or starts a cooldown for a moment the agent never
    saw ("the cursor moves ONLY when the moment is ACTUALLY rendered" per
    Kepler's design comment).
    """
    moments = entry.get("special_moments")
    if not isinstance(moments, list) or not moments:
        return None
    person_id = entry.get("id")
    if not person_id:
        return None
    if _person_moment_in_cooldown(person_id):
        return None
    cursor = _read_moment_cursor(entry.get("special_moment_cursor")) if _read_moment_cursor else 0
    idx = cursor % len(moments)
    moment = moments[idx]
    if not isinstance(moment, dict):
        return None
    description = moment.get("description")
    if not description:
        return None
    if _read_moment_cursor is None:
        _note_moment_cursor_unavailable()
    return description, cursor


def _advance_person_moment_cursor(person_id: str, from_cursor: int) -> bool:
    """Advance the moment-rotation cursor for person_id FROM the value it was rendered at (#3856).

    Runs the shared compare-and-set `engram_moment_cursor.advance_moment_cursor` on this hook's own RW
    connection and commits. One SQL statement that touches only `special_moment_cursor`, so a concurrent
    `engram_update_person` / `engram_add_special_moment` edit is never lost and two concurrent fires never
    skip a moment (the loser reports `stale`). The old read-modify-write of the whole dict is gone.

    This is the FIRST (and, with the flag OFF, still direct) write to knowledge.db from the hook process
    (#1940); it stays direct on the flag-OFF path (design 6).

    Best-effort: True only when the advance applied; False on ANY failure (stale, missing row, locked DB,
    shared module not importable, ...). Fail-open: a persistence hiccup must never prevent the moment from
    being shown this once. An import failure is False, never a fallback to a whole-dict rewrite.
    """
    run = _OWNER_RUN
    if run is not None and run.get("writes_on"):
        # Flag ON (U13): ONLY the owner. No outcome of it, and no failure, ever reaches the direct code below.
        return _advance_via_owner(run, person_id, from_cursor)
    if _advance_moment_cursor is None:
        return False
    conn = None
    try:
        conn = sqlite3.connect(Path(KNOWLEDGE_DB_PATH).absolute().as_uri() + "?mode=rw", uri=True, timeout=2.0)
        result = _advance_moment_cursor(conn, person_id, from_cursor)
        conn.commit()
        return bool(result.get("applied"))
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _commit_person_moment_render(person_id: str, from_cursor: int) -> None:
    """Side effects for an ACTUALLY-rendered person moment: advance the
    rotation cursor (DB write, best-effort) and record the cross-surface
    cooldown event (ledger write, best-effort). Called only after the
    caller's budget check confirms the line survives — see format_nudge.
    """
    _advance_person_moment_cursor(person_id, from_cursor)
    _record_person_moment_render(person_id)


def _decay_tier_for(
    nid, count: int, m: int,
    query_embedding: list | None,
    window_entries: list,
    similarity_threshold: float,
) -> tuple:
    """Classify a node's render tier using prompt-embedding proximity to its
    last render when available (#257 rec 1, extends #1700 — thread #266),
    falling back to the count-only classification (_classify_suppression)
    when it isn't.

    The count-only path (count <= 1, i.e. today's "full" tier) never engages
    decay logic at all — nothing to compare yet, nothing to record.

    Once count reaches the point _classify_suppression would demote/suppress
    (count >= 2), decay logic evaluates: compare THIS prompt's embedding to
    the one stored at the node's most recent render in the window.
      - similarity >= threshold: same context still re-triggering it — decay
        applies, but floors at "others", NEVER "suppress" (Ariadne's 6th-fire
        slip is the standing counter-evidence for why a hard cutoff on a
        node that's still actually relevant is unsafe).
      - similarity < threshold: the prompt has genuinely moved on — the raw
        count doesn't mean stale here, render full despite it.
      - embeddings unavailable (model down, or this node's last render
        predates the prompt_embedding field), OR present but shape-mismatched
        (a corrupted/truncated vector — the two embeddings should always be
        the same model's dimension, so a mismatch means the data is bad, not
        that a real comparison happened): fall back exactly to the
        count-only tier — a degraded recall hook must degrade to the known
        baseline, not to silence (Kepler, #266 review). Routing shape-
        mismatched vectors through this same branch (rather than letting
        them reach _cosine_similarity, whose 0.0-on-mismatch guard would
        otherwise read as "genuinely orthogonal") keeps the ledger's cosine
        field meaningful: None always means "no real comparison," never a
        disguised data problem (colleague-review catch, PR #1779 round 1).

    Returns (tier, decay_event). decay_event is None only for the count<=1
    fast path; otherwise a dict {"id", "tier", "cosine"} for the measurement
    harness — cosine is None when the decay path was reached but couldn't
    actually compare (so the harness can distinguish "decayed on data" from
    "fell back blind" rather than reading both as the same outcome).
    """
    if count <= 1:
        return "full", None

    baseline_tier = _classify_suppression(count, m)

    if not query_embedding:
        return baseline_tier, {"id": nid, "tier": baseline_tier, "cosine": None}

    last_embedding = _get_embedding_for_node_in_window(nid, window_entries)
    if last_embedding is None or len(last_embedding) != len(query_embedding):
        return baseline_tier, {"id": nid, "tier": baseline_tier, "cosine": None}

    cosine = _cosine_similarity(query_embedding, last_embedding)
    tier = "others" if cosine >= similarity_threshold else "full"
    return tier, {"id": nid, "tier": tier, "cosine": cosine}


def _others_candidate_from_full_entry(entry: dict) -> dict:
    """Build a matched_meta-shaped candidate (id, recall_keywords, [tainted],
    [stale]) from a full special/top_claim entry — used when a would-be
    full-tier render is demoted to the Others (keyword-only) tier.
    """
    kw = entry.get("recall_keywords")
    cand: dict = {
        "id": entry.get("id"),
        "recall_keywords": kw if isinstance(kw, list) else None,
    }
    w = entry.get("warnings")
    if w:
        if w.get("tainted_by"):
            cand["tainted"] = True
        if w.get("stale_by"):
            cand["stale"] = True
    return cand


# Per-prompt injection budget — recall-triggering blueprint §3-P4 (issue
# #1692). Overridden by config.json's `recall_budget` section, same read
# pattern as `_get_auto_surface_config` / `_get_suppression_config`.
#
# Default is deliberately generous ("current typical render" per the
# blueprint, with headroom): a dense render (3 specials + 3 top claims + 2
# not-recalled reservations + 15 Others lines + a handful of attached-pack
# lines) runs well under 4,000 chars in practice, so 6,000 chars gives
# comfortable margin without being effectively unlimited. This is the number
# that makes the backward-compat invariant (default config → byte-identical
# output to pre-P4) hold structurally rather than by accident.
DEFAULT_RECALL_BUDGET_TOTAL_CHARS = 6000
DEFAULT_RECALL_BUDGET_ENABLED = True


def _get_budget_config() -> dict:
    """Read recall_budget tunables from $ENGRAM_HOME/config.json.

    Returns {total_chars, enabled} with defaults if config absent / malformed
    / section missing. Never raises. Same read pattern as
    _get_auto_surface_config / _get_suppression_config.
    """
    config_path = CONFIG_PATH
    defaults = {
        "total_chars": DEFAULT_RECALL_BUDGET_TOTAL_CHARS,
        "enabled": DEFAULT_RECALL_BUDGET_ENABLED,
    }
    try:
        with open_regular_text(config_path, encoding="utf-8") as f:
            config = json.load(f)
        section = config.get("recall_budget", {})
        return {
            "total_chars": int(section.get("total_chars", defaults["total_chars"])),
            "enabled": bool(section.get("enabled", defaults["enabled"])),
        }
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return defaults


def _budget_try_spend(line_text: str, budget_state: dict) -> bool:
    """Attempt to spend a rendered line's cost against the remaining budget.

    budget_state is a small mutable dict the caller owns across an entire
    format_nudge() render:
      {"remaining": int | None, "exhausted": bool,
       "chars_rendered": int, "nodes_shown": int, "nodes_cut_budget": int}

    remaining=None means the budget is disabled (unlimited) — every line
    fits, and only chars_rendered/nodes_shown bookkeeping happens (no cuts
    are ever recorded). This is the kill-switch path (recall_budget.enabled
    = False) and is what keeps that path byte-identical to the pre-P4 fixed
    3/3/15 caps.

    Once exhausted (a line didn't fit), ALL subsequent calls return False —
    the allocator is a one-way stop, not a skip-ahead-to-find-something-
    smaller re-ranker (deliberate simplification, see PR body / issue #1692).
    This is why every remaining tier's candidates still need to be walked by
    the caller (not early-`break`ed out of): nodes_cut_budget must count every
    candidate that was eligible to render but didn't fit, across all tiers.

    Cost = len(line_text) + 1, the +1 accounting for the joining "\n" each
    rendered line contributes when the caller later does "\n".join(lines).
    """
    if budget_state["exhausted"]:
        budget_state["nodes_cut_budget"] += 1
        return False
    if budget_state["remaining"] is None:
        budget_state["chars_rendered"] += len(line_text) + 1
        budget_state["nodes_shown"] += 1
        return True
    cost = len(line_text) + 1
    if cost > budget_state["remaining"]:
        budget_state["exhausted"] = True
        budget_state["nodes_cut_budget"] += 1
        return False
    budget_state["remaining"] -= cost
    budget_state["chars_rendered"] += cost
    budget_state["nodes_shown"] += 1
    return True


def _budget_try_spend_extra(line_text: str, budget_state: dict) -> bool:
    """Same char-budget accounting as _budget_try_spend, for auxiliary lines
    that share the render's character budget (per #1975: "these lines count
    against the #1692 injection budget like node lines") WITHOUT being
    counted in nodes_shown / nodes_cut_budget — those two fields are pinned
    by existing tests (tests/test_recall_injection_budget.py) as an exact
    node-line-only invariant (nodes_shown + nodes_cut_budget == total
    eligible node candidates). Auxiliary-line telemetry (e.g. layer 2's
    set_lines_rendered) is tracked separately by the caller instead.

    Same one-way-stop semantics as _budget_try_spend: once budget_state is
    exhausted (by a node line OR a prior auxiliary line), every subsequent
    call returns False.
    """
    if budget_state["exhausted"]:
        return False
    if budget_state["remaining"] is None:
        budget_state["chars_rendered"] += len(line_text) + 1
        return True
    cost = len(line_text) + 1
    if cost > budget_state["remaining"]:
        budget_state["exhausted"] = True
        return False
    budget_state["remaining"] -= cost
    budget_state["chars_rendered"] += cost
    return True


# #1975 layer 2 — at most this many dormant-set pointer lines per prompt.
_DORMANT_FOCUS_SET_LINES_CAP = 2


def _dormant_focus_set_candidates(rendered_ids: set) -> tuple[list[dict], int]:
    """Layer 2 (#1975) — find saved, non-active focus_sets whose immutable
    node_ids overlap `rendered_ids` (the ids that actually rendered in the
    Specials/Top-claims full-summary tiers this prompt).

    One SELECT for focus_state.active_set_name + one SELECT for
    `name, node_ids, last_loaded_at FROM focus_sets` per prompt (fired
    unconditionally, even when rendered_ids is empty — e.g. every candidate
    that would've reached Specials/Top claims was budget-cut or suppressed
    this prompt — so sets_checked/telemetry reflects the actual per-prompt
    read, not a lucky-empty-set skip); each node_ids JSON blob is parsed
    into a Python set once, then membership is tested per rendered id —
    O(S) per id, S = number of saved sets (S is capped by
    engram_focus_save's focus_sets_cap, default 10, so this stays
    effectively constant). Never raises: any DB/parse failure returns
    ([], 0), same never-fail discipline as the rest of this hook.

    Returns (candidates, sets_checked). candidates is sorted by match-count
    desc, ties broken by most-recent last_loaded_at desc (stable two-pass
    sort — see implementation). sets_checked is the number of focus_sets
    rows read (including the excluded active set, if any), for the
    stats["sets_checked"] telemetry. The caller applies the
    _DORMANT_FOCUS_SET_LINES_CAP top-N cut and the shared render budget.
    """
    conn = None
    # #3821 (row 2): flag ON reads both statements through the fire's owner connection. Its rows
    # are tuples, so the columns are read by index on both paths (`active_set_name`; then
    # `name, node_ids, last_loaded_at`).
    owner = _owner_active()
    try:
        conn = _owner_conn() if owner else connect_regular_ro(KNOWLEDGE_DB_PATH, timeout=1.0)
        if not owner:
            conn.row_factory = sqlite3.Row
        active_row = conn.execute(
            "SELECT active_set_name FROM focus_state WHERE singleton_key = 1"
        ).fetchone()
        active_name = active_row[0] if active_row else None
        rows = conn.execute(
            "SELECT name, node_ids, last_loaded_at FROM focus_sets"
        ).fetchall()
    except Exception as exc:
        # An OWNER failure is recorded for the loud owner line: an empty list read off an
        # outage must not pass for "no dormant set matches".
        _record_owner_failure("_dormant_focus_set_candidates", exc)
        return [], 0
    finally:
        if conn is not None and not owner:
            try:
                conn.close()
            except Exception:
                pass

    sets_checked = len(rows)
    candidates: list[dict] = []
    for row in rows:
        name = row[0]
        if name == active_name:
            continue
        try:
            ids = json.loads(row[1])
            if not isinstance(ids, list):
                continue
        except (json.JSONDecodeError, TypeError):
            continue
        matched = sorted(rendered_ids & set(ids))
        if not matched:
            continue
        candidates.append({
            "name": name,
            "matched": matched,
            "last_loaded_at": row[2] or "",
        })

    # Stable two-pass sort: secondary key (most-recent last_loaded_at) first,
    # then primary key (match count desc) — Python's sort is stable, so ties
    # on match count preserve the recency ordering from the first pass.
    candidates.sort(key=lambda c: c["last_loaded_at"], reverse=True)
    candidates.sort(key=lambda c: len(c["matched"]), reverse=True)
    return candidates, sets_checked


# ---------------------------------------------------------------------------
# #2753 epic WS2 — generalization-chain render at prompt-time recall (D3
# point 2). ADDITIVE, after Specials + Top claims are fully built: for every
# node id that actually rendered in either section this prompt, check
# whether it has a principle chain (generalization_chain(), WS1) and render
# ONE "Triggered principles" section, heads deduped across the whole
# recalled set for this one prompt (Case 1 in the issue's D3 -- same rule
# the tripwire hook applies per-fire). Matched nodes in Specials/Top claims
# are unchanged; this is a pure addition after them.
# ---------------------------------------------------------------------------

_TRIGGERED_PRINCIPLES_FULL_CAP = 2


def _import_generalization_chain():
    """Lazily import generalization_chain from engram_core (#2753 WS1) --
    never raises; resolved via the shared _hooklib.resolve_runtime_dir
    already imported at module scope (one call per module actually
    imported, per that helper's own docstring)."""
    try:
        runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_core.py")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        from engram_core import generalization_chain
        return generalization_chain
    except Exception:
        return None


def _render_triggered_principles_section(ordered_ids: list, db_path: "str | None" = None) -> str:
    """#2753 epic WS2, D3 point 2: for every node id that actually rendered
    in Specials or Top claims this prompt (`ordered_ids`, in render-priority
    order -- the caller passes Specials before Top claims, matching the
    order they were built in above), check whether it has a principle chain
    and render ONE additive "Triggered principles" section, heads deduped
    across the WHOLE recalled set for this one prompt (Case 1 in the
    issue's D3 -- same dedupe rule the tripwire hook applies per-fire; Case
    2, the existing per-node suppression/cooldown machinery, is untouched
    and not this function's concern).

    Per DISTINCT head (first-seen order across ordered_ids): a FULL line
    "↑ principle: <head_id> — <head recall_summary>", capped at
    _TRIGGERED_PRINCIPLES_FULL_CAP (2) heads per prompt -- any further
    distinct head renders as a BARE id line ("↑ principle: <head_id>", no
    summary) instead, per the issue's D3 point 2 budget ("at most 2 full
    chain blocks per prompt; the rest as IDs"). Matched nodes in
    Specials/Top claims are unchanged -- this function only ever returns a
    block to be APPENDED after them.

    Returns "" on: no candidate ids, no importable generalization_chain,
    any DB/walk failure, or no candidate producing a real chain and no
    candidate reporting cycle_detected (i.e. every candidate is already a
    head with nothing above it). Never raises.

    #2753 WS2 round 2 -- `cycle_detected` (WS1's cycle-guard fix, 5e14f83b):
    a candidate whose chain comes back with `cycle_detected: True` has NO
    valid head to render (structurally impossible in a valid DAG). It
    renders its own standalone malformed-data line instead of the normal
    "↑ principle: ..." line and is excluded from the head-dedupe/cap
    machinery above -- see the sibling tripwire-hook function's docstring
    for the full rationale (identical here; not restated).

    #2753 WS2 round 3 -- `truncated` (present since WS1's original commit,
    read here for the first time): a candidate whose chain reports
    `heads: []`, `cycle_detected: False`, and `truncated: True` has real
    partial ancestry -- `max_depth` was hit before a head was reached, not
    a malformed graph. Falling into the same silent skip as the
    no-ancestor case would misreport "no chain exists"; it renders its own
    one-line "chain truncated" notice instead (no rungs shown, `…` marker
    rather than `⚠`, to read as incomplete-but-honest rather than corrupt)
    and is excluded from the head-dedupe/cap machinery, same as a
    cycle-detected candidate -- see the sibling tripwire-hook function's
    docstring for the full rationale (identical here; not restated).
    `cycle_detected` and `truncated` are mutually exclusive by
    generalization_chain's own contract, so the two checks never both fire
    on the same candidate.

    db_path defaults to None (resolved to the module-level KNOWLEDGE_DB_PATH
    INSIDE the function body, not as a mutable default-argument value) so a
    test that monkeypatches KNOWLEDGE_DB_PATH after import is honored on the
    no-arg call path — see the sibling tripwire-hook function's docstring
    for the same footgun this avoids.
    """
    if not ordered_ids:
        return ""
    if db_path is None:
        db_path = KNOWLEDGE_DB_PATH
    # #3821 (row 3): flag ON sends each walk as ONE typed `chain` request through the fire's owner
    # connection (the owner runs engram_core.generalization_chain itself); this process then
    # neither imports engram_core nor opens the store. `db_path` is not consulted.
    owner = _owner_active()
    generalization_chain = None
    if not owner:
        generalization_chain = _import_generalization_chain()
        if generalization_chain is None:
            return ""

    conn = None
    try:
        conn = _owner_conn() if owner else connect_regular_ro(db_path, timeout=1.0)
        if not owner:
            conn.row_factory = sqlite3.Row
        head_order: list = []
        head_summaries: dict = {}  # head_id -> recall_summary (from its own chain entry)
        # #2753 WS2 round 2 -- candidate ids whose own chain() call reported
        # cycle_detected: True. See render_triggered_principles's sibling
        # comment in the tripwire hook -- same rationale, same exclusion
        # from head_order/head_summaries above (cycle_detected implies
        # heads == [], so there is nothing to merge into).
        cycle_detected_ids: list = []
        # #2753 WS2 round 3 -- candidate ids whose own chain() call reported
        # heads == [] with truncated: True (real ancestry exists, the walk
        # was just cut off before reaching a head). Kept separate from
        # cycle_detected_ids -- the two states are mutually exclusive and
        # read differently to a human -- same rationale as the sibling
        # tripwire-hook function.
        truncated_ids: list = []
        for nid in ordered_ids:
            chain = conn.generalization_chain(nid) if owner else generalization_chain(conn, nid)
            nodes = chain.get("nodes") or {}
            start_resolved = chain.get("start_resolved_id")
            heads = chain.get("heads") or []
            if chain.get("cycle_detected"):
                if nid not in cycle_detected_ids:
                    cycle_detected_ids.append(nid)
                continue
            if not heads and chain.get("truncated"):
                if nid not in truncated_ids:
                    truncated_ids.append(nid)
                continue
            # No generalizes ancestor at all -- already a head with nothing
            # above it. Nothing to render for this candidate.
            if not heads or (len(nodes) <= 1 and start_resolved in nodes):
                continue
            for head_id in heads:
                if head_id not in head_summaries:
                    head_entry = nodes.get(head_id, {})
                    head_summaries[head_id] = head_entry.get("recall_summary") or ""
                    head_order.append(head_id)
    except Exception as exc:
        _record_owner_failure("_render_triggered_principles_section", exc)
        return ""
    finally:
        if conn is not None and not owner:
            try:
                conn.close()
            except Exception:
                pass

    if not head_order and not cycle_detected_ids and not truncated_ids:
        return ""

    lines = ["  Triggered principles:"]
    for nid in cycle_detected_ids:
        lines.append(
            f"    ⚠ principle-chain data malformed for {nid} (a cycle was "
            "detected in the resolved generalizes graph); chain not shown"
        )
    for nid in truncated_ids:
        lines.append(
            f"    … principle chain truncated for {nid} (max depth reached "
            "before a head was found); further ancestry likely exists but "
            "is not shown"
        )
    for i, head_id in enumerate(head_order):
        if i < _TRIGGERED_PRINCIPLES_FULL_CAP and head_summaries[head_id]:
            lines.append(f"    ↑ principle: {head_id} — {head_summaries[head_id]}")
        else:
            lines.append(f"    ↑ principle: {head_id}")
    return "\n".join(lines)


def _get_attached_packs() -> list[dict]:
    """Read attached_packs from $ENGRAM_HOME/config.json.

    Returns a list of enabled pack dicts, each with 'id' and 'path' keys.
    Any error (missing file, malformed JSON, missing section) → [] (fail-open).
    Only entries with enabled=True and non-empty id+path are returned.
    """
    try:
        config_path = CONFIG_PATH
        with open_regular_text(config_path, encoding="utf-8") as f:
            config = json.load(f)
        packs = config.get("attached_packs", [])
        if not isinstance(packs, list):
            return []
        result = []
        for entry in packs:
            if not isinstance(entry, dict):
                continue
            if not entry.get("enabled"):
                continue
            pack_id = entry.get("id", "")
            pack_path = entry.get("path", "")
            if not pack_id or not pack_path:
                continue
            result.append({"id": str(pack_id), "path": str(pack_path)})
        return result
    except Exception:
        return []


def _packs_only_block(own_graph: str, pack_results: list) -> str:
    """The recall block for attached-library hits with no own-graph nodes; `own_graph` says why there are none."""
    pack_lines = [f"[ENGRAM Recall: {own_graph}; attached libraries:"]
    pack_lines.append("  From attached libraries (read-only — cite, never import):")
    for pr in pack_results:
        pack_id = pr.get("pack_id", "?")
        node_id = pr.get("id", "?")
        namespaced_entry = dict(pr)
        namespaced_entry["id"] = f"{pack_id}:{node_id}"
        line = render_one_node_line(namespaced_entry, conf_prefix=True, type_tag=True)
        pack_lines.append(f"    {line}")
    pack_lines.append(
        "  Deep-read pack nodes: engram-pkg --pkg <pack-path> inspect <node-id> (pack-scoped recall lands in a later slice).]"
    )
    return "\n".join(pack_lines)


def _query_attached_packs(prompt: str, quota: int = _PACK_SURFACE_QUOTA) -> list[dict]:
    """Query attached external packs for FTS matches.

    For each enabled attached pack (config order): opens knowledge.db read-only,
    runs an FTS query, collects up to `quota` results TOTAL across all packs
    (config-order priority, then bm25 rank). Each result dict has pack_id tagged.

    Invariants:
    - Pack DBs opened mode=ro only — read-only is a hard constraint, not an
      optimization.
    - Missing DB, unreadable DB, or any per-pack error → skip that pack
      silently (fail-open).
    - Any exception → return [] (never break own-graph surfacing).
    """
    try:
        packs = _get_attached_packs()
        if not packs:
            return []
        if _not_search_excluded_sql is None:
            # Fail closed (cannot apply the evidence exclusion) but VISIBLE:
            # without this line a broken install makes attached-pack results
            # vanish with no trace. One stderr line per call (hook stderr goes
            # to logs, not the model), same channel as the other degrade tells.
            try:
                sys.stderr.write(
                    "engram-surface-hook: engram_search_rules unavailable; attached-pack "
                    "search disabled (fail closed) -- check the plugin install\n"
                )
            except Exception:
                pass
            return []

        # Build FTS MATCH expression: tokenize to alphanumeric words ≥3 chars,
        # take up to 8, quote-wrap each to prevent FTS5 syntax errors.
        words = re.findall(r'[a-zA-Z0-9]{3,}', prompt)[:8]
        if not words:
            return []
        match_expr = " OR ".join(f'"{w}"' for w in words)

        results: list[dict] = []
        for pack in packs[:_MAX_PACKS_TO_QUERY]:
            if len(results) >= quota:
                break
            remaining = quota - len(results)
            pack_id = pack["id"]
            db_path = os.path.join(pack["path"], "knowledge.db")
            try:
                # immutable=1: engram-pkg-built packs are WAL-mode; a plain mode=ro
                # connection creates a .db-shm sidecar (a write INTO the pack dir,
                # grazing the read-only invariant). immutable=1 declares the file
                # static — no locking, no -shm/-wal sidecars — which is correct for
                # attached pack archives. Trade-off: if a pack is concurrently
                # re-authored in place, immutable reads may be stale; attached packs
                # are static downloads, and re-authoring an attached pack in place is
                # out of contract.
                conn = connect_regular_ro(
                    db_path, uri_params="mode=ro&immutable=1")
                conn.row_factory = sqlite3.Row
                try:
                    rows = conn.execute(
                        f"""
                        SELECT n.id, n.type, n.claim, n.confidence,
                               n.recall_summary, n.recall_keywords
                        FROM nodes_fts f
                        JOIN nodes n ON n.rowid = f.rowid
                        WHERE f.nodes_fts MATCH ? AND n.is_current = 1
                          AND {_not_search_excluded_sql("n")}
                        ORDER BY rank
                        LIMIT ?
                        """,
                        (match_expr, remaining),
                    ).fetchall()
                    for row in rows:
                        kw = row["recall_keywords"]
                        if kw is not None:
                            try:
                                kw = json.loads(kw)
                            except (json.JSONDecodeError, TypeError):
                                kw = None
                        results.append({
                            "id": row["id"],
                            "type": row["type"],
                            "claim": row["claim"] or "",
                            "confidence": row["confidence"],
                            "recall_summary": row["recall_summary"],
                            "recall_keywords": kw,
                            "pack_id": pack_id,
                        })
                except Exception:
                    # FTS5 OperationalError on weird tokens, missing table, etc.
                    # — skip this pack silently.
                    pass
                finally:
                    conn.close()
            except Exception:
                # DB missing, unreadable, or connection error — skip silently.
                pass

        return results
    except Exception:
        return []


def _read_prev_assistant_tail(transcript_path: str | None, tail_chars: int) -> str:
    """Return the last `tail_chars` characters of the most-recent assistant
    text message in the session JSONL. Empty string on any failure (missing
    file, no prior assistant, malformed lines). Never raises.

    Scans backward (read whole file, iterate reversed) since JSONL transcripts
    are append-only and not huge in practice (a typical session JSONL is well
    under 10 MB even after compaction).

    TODO: if session JSONLs grow into tens-of-MB range (long-loop or
    cross-compaction continuity work), switch to a tail-seek pattern (open
    in binary mode, seek to end, walk backward by chunks looking for the
    last few newlines). Round-1 PR #186 fairy flagged this as a real
    long-tail concern; round-number defer until measured.
    """
    if not transcript_path or not os.path.exists(transcript_path):
        return ""
    try:
        with open_regular_text(transcript_path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return ""
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if obj.get("type") != "assistant":
            continue
        msg = obj.get("message", {}) or {}
        content = msg.get("content", []) or []
        # content is a list of blocks (text/tool_use/...) — concatenate text blocks
        text_parts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(block.get("text", "") or "")
        elif isinstance(content, str):
            text_parts.append(content)
        full_text = "".join(text_parts).strip()
        if not full_text:
            # An assistant entry with no text body (e.g., pure tool_use) —
            # skip it and keep scanning further back.
            continue
        return full_text[-tail_chars:] if len(full_text) > tail_chars else full_text
    return ""


# Wrapper-line shape emitted by loop_prompt.format_loop_prompt()'s optional
# machine-readable second line, e.g. `<loop-meta {"kind":"heartbeat"}>`.
# Mirrors loop_prompt._META_PREFIX / _META_SUFFIX (not imported — see
# _strip_loop_meta_lines docstring for why loop_prompt.py itself stays
# untouched).
_LOOP_META_LINE_PREFIX = "<loop-meta "
_LOOP_META_LINE_SUFFIX = ">"


def _strip_loop_meta_lines(prompt: str) -> str:
    """Strip machine-readable ``<loop-meta ...>`` wrapper lines from prompt.

    ``format_loop_prompt()`` (loop_prompt.py) emits an optional second line
    carrying JSON-encoded meta kwargs (e.g. ``kind="heartbeat"``, ``seq=3``)
    when a loop-wake prompt is armed with them. That line is machine-readable
    wrapper metadata, not agent-authored content — the self-anchoring gate in
    ``_should_prepend`` asks "does this prompt self-anchor?", and the wrapper
    is not part of what a wake is *about*, whatever keys/values it happens to
    carry (see #2482).

    Measured on two seats, the wrapper's tokens ("meta", "kind", "heartbeat",
    "seq", ...) trip the IDF-keyword self-anchoring rule on one seat's
    vocabulary and not the other's, and the *specific* token that trips it
    differs seat to seat — so no fixed stopword list can cover every seat.
    Excluding the whole wrapper line from the gate's input is the only fix
    that generalizes across vocabularies.

    Only whole lines matching the wrapper's exact shape are removed: a line
    whose stripped form starts with ``<loop-meta `` and ends with ``>``. A
    malformed/unclosed wrapper line (no closing ``>``) is left alone —
    treated as ordinary content, never over-stripped. Lines that don't match
    (including the plain ``<loop-wake>`` marker line, which carries no
    parenthetical metadata) are kept as-is. The span between the delimiters
    is never validated as JSON (or anything else) before the line is
    dropped — a deliberate choice, not an oversight: this is a scoring-input
    filter, not a parser, and the real ``prompt`` (below) is never touched,
    so an over-broad match can only shift the prepend-gate verdict, never
    corrupt content.

    This is used ONLY to decide whether to prepend the prev-response tail —
    the raw ``prompt`` used everywhere else (the FTS query, the
    ``embed_query`` concatenation, etc.) is untouched.
    """
    kept = []
    for line in prompt.split("\n"):
        stripped = line.strip()
        if stripped.startswith(_LOOP_META_LINE_PREFIX) and stripped.endswith(_LOOP_META_LINE_SUFFIX):
            continue
        kept.append(line)
    return "\n".join(kept)


def _should_prepend(prompt: str, conn: sqlite3.Connection, cfg: dict) -> bool:
    """IDF-based prepending gate. Returns True if prev_response_tail should be
    prepended to the embedding query.

    Three-rule decision, in order:
      Rule 1: very short prompts can't self-anchor — always prepend.
      Rule 2: if prompt has high-IDF non-stopword tokens, it self-anchors — skip.
      Fallback: if engram_idf unavailable or any DB error occurs, fall back to
        the legacy char-length heuristic. Preserves previous behavior on infra
        failure.

    Before either rule runs, any ``<loop-meta ...>`` wrapper lines (see
    ``_strip_loop_meta_lines``) are stripped from the prompt for scoring
    purposes only — machine-readable loop-wake metadata is not content the
    gate should judge self-anchoring on (#2482). ``prompt`` itself (the
    caller's copy) is never mutated; only the local copy used for scoring is
    affected, so this has no effect on any use of ``prompt`` outside this
    function.

    Note: only called when cfg["idf_gate_enabled"] is True. The feature-flag
    check lives in the call site (main()), not here, so the function contract
    is clean for tests.
    """
    scored_prompt = _strip_loop_meta_lines(prompt)

    # Rule 1: very short prompts can't self-anchor — always prepend.
    if len(scored_prompt) < cfg["idf_gate_short_prompt_floor_chars"]:
        return True

    # Rule 2: if prompt has high-IDF non-stopword tokens, it self-anchors — skip.
    # NOTE: we read the existing nodes_fts_vocab table but do NOT create it here.
    # The hook opens a read-only connection (mode=ro), so a CREATE would fail
    # anyway, but the deeper reason is separation of concerns: the hook reads;
    # server.py startup is responsible for ensuring the schema exists. If the
    # vocab table is missing, extract_keywords raises OperationalError and the
    # except-block falls back to the legacy heuristic — safe behavior on any
    # install that hasn't yet picked up the FTS-rewrite PR's startup bootstrap.
    try:
        if PROJECT_DIR not in sys.path:
            sys.path.insert(0, PROJECT_DIR)
        from engram_idf import extract_keywords
        keywords = extract_keywords(
            conn,
            scored_prompt,
            min_idf=cfg["idf_gate_min_idf"],
            top_k=5,
        )
        if keywords:
            return False  # prompt has self-anchoring keywords
        return True  # no high-IDF keywords — prepend for context
    except Exception as exc:
        # Fallback to legacy char-length heuristic if engram_idf unavailable
        # (ImportError) or any DB error occurs (vocab table missing, mode=ro
        # conflict, etc). Preserves previous behavior on infra failure.
        # #3821: an OWNER failure is also recorded, so the heuristic stands in for a read
        # that failed LOUDLY (the one owner line), never as a silent plausible answer.
        _record_owner_failure("_should_prepend", exc)
        return len(scored_prompt) < cfg["short_prompt_threshold_chars"]


def query_daemon(prompt: str, top_k: int = 10, embed_query: str | None = None) -> "dict | DaemonRefusal | None":
    """Send query to the daemon via Unix socket. Returns the result dict, a DaemonRefusal (#5463), or None when
    there was no answer.

    embed_query: optional separate semantic-search string. When provided,
    semantic search uses it while FTS still uses prompt. Used for short-
    prompt prev-response-tail prepending (alpha #177 area 1).
    """
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(SOCKET_PATH)

        req_obj: dict = {"query": prompt, "top_k": top_k}
        if embed_query is not None:
            req_obj["embed_query"] = embed_query
        request = json.dumps(req_obj) + "\n"
        sock.sendall(request.encode("utf-8"))

        data = b""
        while True:
            chunk = sock.recv(8192)
            if not chunk:
                break
            data += chunk
            if b"\n" in data:
                break

        sock.close()

        result, refusal = read_daemon_reply(json.loads(data.decode("utf-8").strip()))
        return result if refusal is None else refusal

    except (socket.error, json.JSONDecodeError, OSError):
        return None


def query_fts_fallback(prompt: str, top_k: int = 10) -> "dict | DaemonRefusal | None":
    """Fallback: direct engram_surface with FTS-only (no semantic). Returns the result dict, a DaemonRefusal
    (#5463) when the read was refused or failed, or None when the call raised.
    """
    try:
        os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
        if PROJECT_DIR not in sys.path:
            sys.path.insert(0, PROJECT_DIR)
        from engram_client import EngramClient
        from engramd_client import cut_surface_args
        # #3767: hook class -- if another process is running the one-time DB
        # setup, EngramClient raises DbSetupLockBusy after ~2 s instead of
        # waiting minutes; the except below degrades to None (no surface this
        # prompt), the same as every other failure here.
        client = EngramClient(setup_wait="hook")
        # #5297: never fits light; with the owner's embedding reads switched on (off by default, see
        # engram_tool_reads.py), the cut keeps an owner request under MAX_REQUEST_BYTES.
        args = cut_surface_args({"query": prompt, "top_k": top_k, "semantic": False})
        reply = client.call("engram_surface", args)
        result, refusal = read_daemon_reply({"status": "ok", "result": reply})  # #5463
        return result if refusal is None else refusal
    except Exception:
        return None


_COMPACT_DAY_RE = re.compile(r"^(\d+d)")
_COMPACT_SUBDAY_RE = re.compile(r"^\d+[sh]$|^\d+m$|^\d+h\d+m$")


def _compact_age(created_ago: str | None) -> str:
    """Compact a _humanized_ago string to a short recency tag for surface lines.

    Maps the full "Xd4h ago" / "3h30m ago" forms from _humanized_ago to:
      sub-day (s/m/h forms — careful: "m" not "mo")  → "0d"
      Nd[Xh]           → "Nd"  (strip trailing hours)
      Nw / Nmo / Ny    → unchanged
      ? / parse-error / None → "?"
    """
    if not created_ago or created_ago in ("?", "parse-error", "future?"):
        return "?"
    s = created_ago.replace(" ago", "")
    if _COMPACT_SUBDAY_RE.match(s):
        return "0d"
    m = _COMPACT_DAY_RE.match(s)
    if m:
        return m.group(1)
    return s


def render_one_node_line(
    entry: dict, *, conf_prefix: bool, type_tag: bool,
    moment_text: "str | None" = None,
) -> str:
    """Render a single node as a compact line for the recall nudge.

    Format:
        - [<id>] <conf or type-tag> · <age>  <kw_prefix><summary_or_fallback>

    Args:
        entry: node dict (id, claim, confidence, recall_summary, recall_keywords,
            type, created_ago, …)
        conf_prefix: if True, render ``(conf X.XX)`` ONLY when
            ``entry.get("confidence") is not None``. Passed True for both
            specials and top_claims — the None-guard suppresses the prefix
            for special types that lack a confidence field (question,
            person, definition, goal, lesson, contradiction) while still
            rendering it for axioms/conjectures (which carry epistemic weight).
        type_tag: if True, render ``[<type>]`` tag (for specials, so agent can
            scan what kind of anchor this is).
        moment_text: (#1940) when entry is a type=="person" node and the
            caller has already selected+committed a rotating special moment
            for this render (see _select_person_moment_candidate /
            _commit_person_moment_render in this file), the moment's prose
            description. None (default) → no moment line, byte-identical to
            pre-#1940 output for every non-person entry and for person
            entries with no eligible moment this render.
    """
    nid = entry.get("id", "?")
    ntype = entry.get("type", "?")
    claim = entry.get("claim", "")
    confidence = entry.get("confidence")
    recall_summary = entry.get("recall_summary")
    recall_keywords = entry.get("recall_keywords")

    # Taint/staleness marker — additive-only: entries with no "warnings" key
    # (the common case) render byte-identical to prior output.
    warnings = entry.get("warnings")
    warn_marker = ""
    if warnings:
        tags = []
        if warnings.get("tainted_by"):
            tags.append("TAINTED")
        if warnings.get("stale_by"):
            tags.append("STALE")
        if tags:
            warn_marker = f"⚠ {'/'.join(tags)} "

    # Build prefix tokens (conf / type-tag)
    prefix_parts = []
    if type_tag:
        prefix_parts.append(f"[{ntype}]")
    if conf_prefix and confidence is not None:
        prefix_parts.append(f"(conf {confidence:.2f})")
    prefix = (" ".join(prefix_parts) + " ") if prefix_parts else ""

    # Compact recency tag (v1 autobiographical distance — filing date only)
    age = _compact_age(entry.get("created_ago"))
    age_tag = f"· {age}  "

    # Build keyword prefix: `kw1` · `kw2` · `kw3` —
    if isinstance(recall_keywords, list) and len(recall_keywords) >= 1:
        kw_prefix = " · ".join(f"`{kw}`" for kw in recall_keywords) + " — "
    else:
        kw_prefix = ""

    # Summary or fallback
    if recall_summary is not None:
        body = recall_summary
    elif len(claim) > 120:
        body = claim[:117] + "…"
    else:
        body = claim

    # Person-node typed relational fields (#1940 — issue: "pronouns/trust_tier/
    # relation render as nothing"). Only populated fields, never a default —
    # rendered as a compact bracketed tag suffix (keyword-adjacent, cheap),
    # kept distinct from the moment below (which is prose, not a tag).
    person_suffix = ""
    if ntype == "person":
        tags = []
        pronouns = entry.get("pronouns")
        relation = entry.get("relation")
        trust_tier = entry.get("trust_tier")
        if pronouns:
            tags.append(f"pronouns: {pronouns}")
        if relation:
            tags.append(f"relation: {relation}")
        if trust_tier:
            tags.append(f"trust_tier: {trust_tier}")
        if tags:
            person_suffix = f"  [{' · '.join(tags)}]"

    # Special-moment continuation line (#1940) — rendered as prose on its own
    # indented line rather than crammed onto the summary line: a 40-100 word
    # relational moment at the density of this file's normal one-line-per-node
    # format would be unreadable, and there's no existing "Others"-style
    # keyword-only form that fits prose (a judgment call — flagged in PR body).
    # The embedded "\n" is safe for every downstream consumer: _budget_try_spend
    # only measures len(line_text), and the final "\n".join(lines) composition
    # doesn't care whether an individual line is itself multi-line.
    moment_suffix = f"\n      ↳ {moment_text}" if moment_text else ""

    return f"- {warn_marker}[{nid}] {prefix}{age_tag}{kw_prefix}{body}{person_suffix}{moment_suffix}"


def _apply_in_context_exclusion(result: dict, resolver) -> tuple:
    """(result', dropped_ids) for the live in-context exclusion (#3613 C1-C5).

    Removes every candidate the resolver says is already in the model's context
    (`in_context is True`, any `why`) from `special_nodes`, `top_claims`,
    `matched_meta` and `matched_ids` -- on a COPY, `result` itself is untouched
    (the route ledger still reads the full candidate list). Runs before any of
    format_nudge's caps, so an excluded id never takes a slot. `match_count` is
    left as the daemon sent it. Fail-open: no resolver, or any exception ->
    (result, empty set), i.e. the switch-off render."""
    try:
        if resolver is None:
            return result, set()
        pool = (
            list(result.get("special_nodes") or [])
            + list(result.get("top_claims") or [])
            + list(result.get("matched_meta") or [])
            + [{"id": i} for i in (result.get("matched_ids") or [])]
        )
        drop = in_context_drop_ids(pool, resolver)
        if not drop:
            return result, set()

        def _keep(entries):
            return [e for e in entries if not (isinstance(e, dict) and e.get("id") in drop)]

        out = dict(result)
        for key in ("special_nodes", "top_claims", "matched_meta"):
            if key in out:
                out[key] = _keep(out[key] or [])
        if "matched_ids" in out:
            out["matched_ids"] = [i for i in (out["matched_ids"] or []) if i not in drop]
        return out, drop
    except Exception:
        return result, set()


# Name-matched person cards (#5287): field clips, so a card line is bounded.
_CARD_NAME_CHARS = 40
_CARD_PRONOUNS_CHARS = 30
_CARD_RELATION_CHARS = 40
_CARD_NO_PRONOUNS = "pronouns not recorded: use the name"


def _card_field(value, limit: int) -> str:
    """One card field on one line: whitespace collapsed; non-printable
    characters (controls, bidi overrides) and the recall fence brackets dropped,
    zero-width (non-)joiners kept; then clipped to `limit` characters plus an
    ellipsis. "" for anything that is not a string."""
    if not isinstance(value, str):
        return ""
    # Whitespace first: a newline or an ideographic space is not "printable".
    text = "".join(
        c for c in " ".join(value.split())
        if c in "\u200c\u200d" or (c.isprintable() and c not in "⟦⟧")
    )
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _named_person_card_lines(result: dict) -> tuple:
    """(lines, ids): the one-line cards for `result["named_persons"]` plus one
    overflow line, and the ids of the people a card was rendered for.

    The daemon selects the people; this only renders. Cards are outside the
    specials slots and the per-node ledger: nothing is read from or written to
    it. A missing or malformed key (an older daemon) renders nothing.
    """
    persons = result.get("named_persons")
    if not isinstance(persons, list):
        return [], set()
    lines = []
    ids = set()
    for person in persons:
        if not isinstance(person, dict):
            continue
        name = _card_field(person.get("name"), _CARD_NAME_CHARS)
        if not name:
            continue
        pronouns = _card_field(person.get("pronouns"), _CARD_PRONOUNS_CHARS)
        line = f"  👤 {name} — {pronouns or _CARD_NO_PRONOUNS}"
        relation = _card_field(person.get("relation"), _CARD_RELATION_CHARS)
        if relation:
            line += f" · {relation}"
        lines.append(line)
        if isinstance(person.get("id"), str):
            ids.add(person["id"])
    overflow = result.get("named_persons_overflow")
    if lines and isinstance(overflow, int) and overflow > 0:
        lines.append(f"  👤 (+{overflow} more people named)")
    return lines, ids


def _attached_library_lines(pack_results: list | None) -> list:
    """The attached-library section of a recall block ([] without pack hits)."""
    if not pack_results:
        return []
    lines = ["  From attached libraries (read-only — cite, never import):"]
    for pr in pack_results:
        pack_id = pr.get("pack_id", "?")
        node_id = pr.get("id", "?")
        namespaced_entry = dict(pr)
        namespaced_entry["id"] = f"{pack_id}:{node_id}"
        line = render_one_node_line(namespaced_entry, conf_prefix=True, type_tag=True)
        lines.append(f"    {line}")
    lines.append("    (pack nodes: deep-read via engram-pkg --pkg <path> inspect <id> — engram_inspect reads own-graph only)")
    return lines


def _cards_only_block(total: int, card_lines: list, pack_results: list | None) -> str:
    """The recall block when there are person cards and nothing else to show
    ("" without cards)."""
    if not card_lines:
        return ""
    return "\n".join(
        [f"[ENGRAM Recall: {total} nodes match your query]"]
        + card_lines
        + _attached_library_lines(pack_results)
    )


def format_nudge(
    result: dict,
    pack_results: list[dict] | None = None,
    session_id: str | None = None,
    stats: dict | None = None,
    route_out: dict | None = None,
    in_context_resolver=None,
) -> str:
    """Format engram_surface result into a compact nudge string.

    Layout (2026-05-19 redesign; suppression tiers added 2026-07-07, #1689;
    injection budget added 2026-07-07, #1692):
      1. Header
      1b. Name-matched person cards (#5287; outside slots, ledger and budget)
      2. Suppressed-count line (when this render suppressed ≥1 node)
      3. Noteworthy: <type counts> (when specials present)
      4. Specials section (rendered with full content, BEFORE top_claims)
      5. Top claims section (with keyword+summary format)
      6. Worth revisiting: not-recalled-recently reservation (when a
         special/top_claim slot was freed — by suppression or by fewer than
         3 nodes qualifying naturally)
      7. Warnings / Memory / Others / IDs / footer
      8. Attached-library section (when pack_results is non-empty)

    Types: line dropped — Noteworthy already conveys the type breakdown for
    specials, and when no specials are present the Types line is stats-noise.

    pack_results: list of node dicts from _query_attached_packs(), each tagged
    with 'pack_id'. Omitted or empty → section not rendered (zero-packs invariant:
    byte-identical output to prior behavior when no packs are configured).
    Pack lines are NOT counted against the injection budget below — same
    "separate provenance" discipline #1689 already applied to suppression.

    session_id: recall-triggering blueprint §3-P1 surfaced-ledger suppression
    (issue #1689). When None (the legacy call shape — every pre-existing
    caller/test in this repo omits it), suppression is disabled entirely: every
    candidate classifies as "full" tier and the not-recalled reservation never
    fires, so output is byte-identical to pre-suppression behavior (this is
    the "zero-suppression invariant" this file's tests pin). When a session_id
    is provided (main() always passes one), nodes surfaced ≥2 times in the
    trailing k prompts for this session demote to Others-tier or suppress
    entirely — render-layer only, matching/ranking are untouched. This
    function owns the ledger read (to compute tiers) AND the ledger write (to
    record what was actually rendered) — see docs/internal/recall-triggering-blueprint.md
    §3-P1 for the design.

    Injection budget (recall-triggering blueprint §3-P4, issue #1692):
    node-line candidates across ALL tiers (Specials → Top claims → not-
    recalled reservation → Others, the existing fixed tier-priority order)
    are rendered against a single global per-prompt character budget
    (config.json `recall_budget.total_chars`; `recall_budget.enabled` is a
    kill switch). The existing fixed per-tier caps (3 specials / 3 top
    claims / ≤2 reservations / 15 Others) are UNCHANGED — the budget is an
    additional gate applied within those caps, not a replacement for them,
    and it never re-sorts: each tier's candidates are walked in their
    existing (already relevance-sorted upstream) order, and the first
    candidate that doesn't fit the remaining budget trips a one-way
    "exhausted" flag — every later candidate, in this tier and every
    subsequent tier, is cut too (never re-checked against a since-freed
    budget, never skipped-past in search of a smaller one that would fit).
    This is a deliberate simplification: engram_query.py does not surface a
    per-candidate relevance score to this render layer, so this function
    treats "existing arrival order" as the relevance signal instead of
    inventing a synthetic composite score — see the PR body for the full
    rationale. Structural header/footer lines (Noteworthy, section titles,
    Warnings, Memory, the trailing "Use engram_inspect..." line, the
    suppressed-count line) are NOT counted against the budget — only the
    variable-length per-candidate node lines are, since those are what scale
    with match volume. Budget-cut candidates are dropped entirely (never
    demoted to Others — Others is itself budget-gated) and are NOT recorded
    in the surfaced ledger (the agent never actually saw them).
    Default config (recall_budget absent, or enabled=True with the generous
    default total_chars) is byte-identical to pre-#1692 output for any
    realistically-sized render — the default is sized well above what the
    existing fixed caps can ever produce. `recall_budget.enabled=False` is
    the explicit kill switch: every candidate is treated as unlimited-budget
    (structurally identical to the pre-#1692 code path).

    stats: optional caller-owned dict, mutated in place (out-parameter) with
    render telemetry for the engram.surface.render_size event (issue #1692):
    {budget_enabled, budget_total_chars, budget_exhausted, chars_rendered,
    nodes_shown, nodes_suppressed, nodes_cut_budget, sets_checked,
    set_lines_rendered}. sets_checked/set_lines_rendered are #1975 layer-2
    telemetry (dormant focus-set surfacing) — sets_checked is the number of
    focus_sets rows read this prompt, set_lines_rendered is how many
    survived the top-2 cap + render budget. Populated even on the total==0
    early-return (all zeroed / budget config echoed) so callers can rely on
    the dict shape unconditionally. None (the default) skips telemetry
    entirely — no behavior change, matches the pack_results / session_id
    optional-param precedent above.

    route_out: optional caller-owned dict, mutated in place (out-parameter),
    for the route ledger (#3458 section A, `_hooklib.write_route_ledger`):
    {shown: own-graph ids in render order, cut_reasons: {id: this function's
    own cut name}}. Cut names are the ones already in this function:
    "budget" (the recall_budget gate), "suppress" (the #1689 suppress tier),
    "echo" (the #257 same-session-echo drop), plus "no_keywords" (an Others
    candidate with no recall_keywords, dropped by the keyword filter). Ids
    absent from cut_reasons that were neither shown are cut by a count cap
    (the [:3] specials/top_claims slices or the [:15] Others slice) -- the
    ledger writer defaults those to "cap". Observation only: nothing here
    changes what renders. None (the default) records nothing.
    """
    if route_out is not None:
        route_out.clear()
        route_out.update({"shown": [], "cut_reasons": {}})
    budget_cfg = _get_budget_config()
    if stats is not None:
        stats.clear()
        stats.update({
            "budget_enabled": budget_cfg["enabled"],
            "budget_total_chars": budget_cfg["total_chars"] if budget_cfg["enabled"] else None,
            "budget_exhausted": False,
            "chars_rendered": 0,
            "nodes_shown": 0,
            "nodes_suppressed": 0,
            "nodes_cut_budget": 0,
            "nodes_suppressed_echo": 0,
            "sets_checked": 0,
            "set_lines_rendered": 0,
        })

    total = result.get("match_count", 0)
    # #5287: built from the daemon's own list, before anything below trims the
    # result; a named person is shown even when the search matched no node.
    card_lines, carded_ids = _named_person_card_lines(result)
    if total == 0:
        return _cards_only_block(total, card_lines, pack_results)

    # --- Live in-context exclusion (#3613): drop candidates already in the
    # model's context BEFORE any cap below, so the next candidates backfill.
    # `in_context_resolver` is None when the kill switch is off (the default),
    # so nothing in this block runs and the render is byte-identical.
    _in_context_dropped: set = set()
    if in_context_resolver is not None:
        result, _in_context_dropped = _apply_in_context_exclusion(result, in_context_resolver)
        if _in_context_dropped:
            if route_out is not None:
                route_out["cut_reasons"].update({i: "in_context" for i in _in_context_dropped})
            _left = (
                (result.get("special_nodes") or []) + (result.get("top_claims") or [])
                + (result.get("matched_meta") or []) + (result.get("matched_ids") or [])
            )
            if not _left:
                # everything was in context: no recall block (C8), cards aside
                return _cards_only_block(total, card_lines, pack_results)

    # --- Suppression setup ---------------------------------------------
    suppression_active = session_id is not None
    sup_cfg = {
        "k": DEFAULT_SUPPRESSION_K, "m": DEFAULT_SUPPRESSION_M,
        "prompt_similarity_threshold": DEFAULT_PROMPT_SIMILARITY_THRESHOLD,
    }
    window: list = []
    window_entries: list = []
    echo_cfg = {"minutes": DEFAULT_ECHO_GUARD_MINUTES}
    session_started_at = None
    if suppression_active:
        sup_cfg = _get_suppression_config()
        window = _get_trailing_window_ids(session_id, sup_cfg["k"])
        window_entries = _get_trailing_window_entries(session_id, sup_cfg["k"])
        echo_cfg = _get_echo_guard_config()
        session_started_at = _get_session_started_at(session_id)

    # This prompt's own embedding (#257 rec 1, extends #1700 — thread #266) —
    # None whenever the daemon path wasn't used, the embed model is
    # unavailable, or include_query_embedding wasn't requested (agent-facing
    # engram_surface calls never set it). Threaded through to the decay
    # classifier below and into the ledger write at the end of this function.
    query_embedding = result.get("query_embedding")

    # Same-session-echo drops (rec 2) and decay-tier firings (rec 1),
    # recorded as distinct ledger events per Kepler's #266 review — a
    # measurement harness needs to see these to attribute before/after
    # changes to the fix, not just observe a rate shift with no causal trace.
    suppressed_echo_ids: set = set()
    decay_events: list = []
    # A node can legitimately be classified more than once in a single
    # render pass (e.g. the not-recalled reservation loop and the Others
    # loop both walk overlapping id pools) — _decay_tier_for's inputs don't
    # change within one pass, so a repeat classification always recomputes
    # the SAME tier/cosine. Track which ids already had a decay_event
    # recorded so a repeat classification doesn't double-write the same
    # firing to the ledger (colleague-review catch, PR #1779 round 1 —
    # would have silently double-counted a firing for Aleph's harness).
    _decay_recorded_ids: set = set()

    def _tier_for(entry) -> str:
        # entry is either a full candidate dict (special/top_claim, or now
        # a matched_meta entry — all three carry created_at/
        # created_minutes_ago, so the echo guard can evaluate any of them)
        # or a bare node-id string (legacy call shape, kept for safety —
        # the echo guard no-ops via the empty-dict fallback since there's
        # no creation-time metadata to check).
        if isinstance(entry, dict):
            nid = entry.get("id")
        else:
            nid = entry
            entry = {}
        if not suppression_active or not nid:
            return "full"
        if session_started_at is not None and _is_same_session_echo(
            entry, session_started_at, echo_cfg["minutes"]
        ):
            suppressed_echo_ids.add(nid)
            return "echo"
        count = _count_occurrences_in_window(nid, window)
        tier, decay_event = _decay_tier_for(
            nid, count, sup_cfg["m"], query_embedding, window_entries,
            sup_cfg["prompt_similarity_threshold"],
        )
        if decay_event is not None and nid not in _decay_recorded_ids:
            decay_events.append(decay_event)
            _decay_recorded_ids.add(nid)
        return tier

    # --- Budget setup -------------------------------------------------
    # remaining=None when recall_budget.enabled=False (the kill switch) —
    # unlimited: every candidate fits, matching the pre-#1692 fixed-cap
    # behavior exactly.
    budget_state = {
        "remaining": budget_cfg["total_chars"] if budget_cfg["enabled"] else None,
        "exhausted": False,
        "chars_rendered": 0,
        "nodes_shown": 0,
        "nodes_cut_budget": 0,
    }

    lines = []
    lines.append(f"[ENGRAM Recall: {total} nodes match your query]")
    lines.extend(card_lines)

    rendered_ids_this_prompt: set = set()
    # route ledger (#3458 A): render-order record of own-graph ids, and the
    # ids the Others pass cut that no existing set records. Observation only.
    _shown_order: list = []
    _others_budget_cut: set = set()
    suppressed_ids: set = set()
    demoted_candidates: list[dict] = []
    # Nodes that were eligible (full-tier or Others-tier) in one section but
    # got cut by the budget rather than rendered. Kept SEPARATE from
    # rendered_ids_this_prompt (which must stay ledger-accurate — a
    # budget-cut node was never actually seen, so it must never be written
    # to the surfaced ledger) but still needs to exclude the node from being
    # re-evaluated (and re-counted as a SECOND cut) by a later section that
    # also considers it — e.g. a budget-cut top claim that's also present in
    # matched_meta would otherwise fall through to the Others pool and get
    # counted twice. See PR #1701 round-1 review + its double-count follow-up.
    budget_cut_ids: set = set()

    # Special nodes — rendered BEFORE top_claims
    special = result.get("special_nodes", [])
    # #5287: a person shown only as a card is not listed again further down. One
    # with a special_nodes entry (they have moments) renders as that entry.
    card_only_ids = carded_ids - {s.get("id") for s in special or []}
    special_rendered_count = 0
    if special:
        from collections import Counter
        # Noteworthy reflects the ORIGINAL matched special set (match
        # composition), not the post-suppression render count — a demoted/
        # suppressed special is still "noteworthy" in kind.
        type_counts_special = Counter(n.get("type", "unknown") for n in special)
        parts = [f"{c} {t}" for t, c in type_counts_special.items()]
        lines.append(f"  Noteworthy: {', '.join(parts)}")
        special_lines = []
        # Defensive [:3] — engram_surface already caps specials at 3 (server.py:5269),
        # but the slice here protects against any future surface payload that returns more.
        for s in special[:3]:
            nid = s.get("id")
            tier = _tier_for(s)
            if tier == "echo":
                # Same-session-echo drop (rec 2) — pure echo, zero
                # information; not rendered, not demoted, not counted
                # against "recently shown" (suppressed_ids is a distinct
                # kind of drop). Already recorded in suppressed_echo_ids by
                # _tier_for.
                pass
            elif tier == "full":
                # Person special-moment rotation + cooldown (#1940). Only
                # attempted for full-tier person cards — a demoted/suppressed
                # person card (tier "others"/"suppress") never reaches this
                # branch at all and renders via the keyword-only Others path
                # instead (see _others_candidate_from_full_entry below and
                # the Others loop later in this function), which has no room
                # for typed fields or a moment for ANY node type — so a
                # heavily-repeated person's short fields (pronouns/relation/
                # trust_tier) demote/suppress right along with the rest of
                # the card, same as every other node type. This is the
                # existing per-node ledger's architecture, unchanged; #1940
                # only adds a SECOND, independent cooldown for the moment
                # specifically, layered on top of full-tier renders — it does
                # NOT make short fields survive node-level demotion/
                # suppression (documented judgment call — see PR body for
                # the full design-seam writeup Kepler's issue asked for).
                moment_candidate = None
                if s.get("type") == "person":
                    try:
                        moment_candidate = _select_person_moment_candidate(s)
                    except Exception:
                        moment_candidate = None
                moment_text = moment_candidate[0] if moment_candidate else None
                line = render_one_node_line(
                    s, conf_prefix=True, type_tag=True, moment_text=moment_text,
                )
                rendered_line = f"    {line}"
                if _budget_try_spend(rendered_line, budget_state):
                    special_lines.append(rendered_line)
                    rendered_ids_this_prompt.add(nid)
                    _shown_order.append(nid)
                    special_rendered_count += 1
                    if moment_candidate is not None:
                        # Cursor + cooldown only commit once the line
                        # actually survives the budget check — see
                        # _select_person_moment_candidate's docstring.
                        try:
                            _commit_person_moment_render(nid, moment_candidate[1])
                        except Exception:
                            pass
                else:
                    # eligible (full-tier) but budget-cut — dropped, not
                    # demoted, not marked "seen" (agent never saw this
                    # line), but still excluded from Others below so it's
                    # not re-evaluated and double-counted as a second cut.
                    # The moment (if any was selected) is correspondingly
                    # NOT committed — no cursor advance, no cooldown record —
                    # since the agent never saw it either.
                    budget_cut_ids.add(nid)
            elif tier == "others":
                demoted_candidates.append(_others_candidate_from_full_entry(s))
            else:  # "suppress"
                suppressed_ids.add(nid)
        if special_lines:
            lines.append("  Specials:")
            lines.extend(special_lines)

    # Top claims (keyword+summary format)
    top_claims = result.get("top_claims", [])
    top_claims_rendered_count = 0
    if top_claims:
        top_claim_lines = []
        # Defensive [:3] — engram_surface already caps top_claims at 3 (server.py:5296);
        # same future-proofing as above.
        for c in top_claims[:3]:
            nid = c.get("id")
            tier = _tier_for(c)
            if tier == "echo":
                # Same-session-echo drop (rec 2) — see the specials loop
                # above for the full rationale; already recorded in
                # suppressed_echo_ids by _tier_for.
                pass
            elif tier == "full":
                line = render_one_node_line(c, conf_prefix=True, type_tag=False)
                rendered_line = f"    {line}"
                if _budget_try_spend(rendered_line, budget_state):
                    top_claim_lines.append(rendered_line)
                    rendered_ids_this_prompt.add(nid)
                    _shown_order.append(nid)
                    top_claims_rendered_count += 1
                else:
                    # eligible (full-tier) but budget-cut — dropped, not
                    # demoted, not marked "seen" (agent never saw this
                    # line), but still excluded from Others below so it's
                    # not re-evaluated and double-counted as a second cut.
                    budget_cut_ids.add(nid)
            elif tier == "others":
                demoted_candidates.append(_others_candidate_from_full_entry(c))
            else:  # "suppress"
                suppressed_ids.add(nid)
        if top_claim_lines:
            lines.append("  Top claims:")
            lines.extend(top_claim_lines)

    # Snapshot of the rendered full-summary tier ids (Specials + Top claims
    # only — the top <=6 lines that actually made it to "full" tier) for
    # layer-2 dormant focus-set surfacing (#1975) below. Taken here, before
    # the reservation loop / Others pool add more ids to
    # rendered_ids_this_prompt, per spec: "membership-check the rendered
    # full-summary nodes only (Specials + Top claims tiers) — NOT
    # Others/reservation lines".
    specials_and_topclaims_ids = set(rendered_ids_this_prompt)

    # #2753 epic WS2 (D3 point 2) — generalization-chain render, ADDITIVE
    # after both "Specials:" and "Top claims:" are fully built and BEFORE
    # the not-recalled slot-reservation logic below (which depends on
    # rendered_ids_this_prompt bookkeeping this section does not touch).
    # Reuses specials_and_topclaims_ids (just captured above) as the
    # membership test, per spec — not rebuilt. `special`/`top_claims` (the
    # same local lists the loops above already built from, read-only here)
    # supply a stable Specials-before-Top-claims priority ORDER for which
    # candidates are considered first for the 2-full-chain-block cap; the
    # membership set itself is untouched. Independently guarded: a failure
    # here must never affect Specials/Top claims, which already rendered
    # above.
    try:
        _principle_candidate_order: list = []
        for _cand in list(special[:3] if special else []) + list(top_claims[:3] if top_claims else []):
            _cid = _cand.get("id")
            if _cid in specials_and_topclaims_ids and _cid not in _principle_candidate_order:
                _principle_candidate_order.append(_cid)
        _principles_block = _render_triggered_principles_section(_principle_candidate_order)
    except Exception:
        _principles_block = ""
    if _principles_block:
        lines.append(_principles_block)

    matched_meta = result.get("matched_meta") or []

    # --- Not-recalled slot reservation (recall-triggering blueprint §3-P1,
    # second lever) — reserve up to 2 of the special/top_claim slots freed by
    # suppression above, OR simply left empty because fewer than 3 nodes
    # qualified naturally, for the top-ranked matches from
    # age.not_recalled_recently. Full-tier quality needs confidence /
    # recall_summary / created_ago, which matched_meta does not carry
    # (id, type, recall_keywords[, tainted, stale] only) — so these render at
    # Others (keyword-only) quality with a distinguishing section header
    # instead of inventing fields that don't exist upstream.
    reserved_lines: list[str] = []
    if suppression_active:
        freed_slots = max(0, 3 - special_rendered_count) + max(0, 3 - top_claims_rendered_count)
        reserve_n = min(2, freed_slots)
        if reserve_n > 0:
            not_recalled_ids = result.get("age", {}).get("not_recalled_recently", [])
            if isinstance(not_recalled_ids, list):
                meta_by_id = {m.get("id"): m for m in matched_meta}
                already_placed = (
                    rendered_ids_this_prompt | suppressed_ids
                    | {d.get("id") for d in demoted_candidates}
                    | suppressed_echo_ids
                    | card_only_ids
                )
                for nid in not_recalled_ids:
                    if len(reserved_lines) >= reserve_n:
                        break
                    # No early exit on budget_state["exhausted"] here (unlike
                    # the reserve_n cap above): _budget_try_spend's own
                    # contract (see its docstring) is that nodes_cut_budget
                    # counts every candidate that reaches it post-exhaustion,
                    # not just the first. Breaking early here would silently
                    # undercount cuts for every remaining eligible candidate
                    # (PR #1701 round-1 review finding — reproduced empirically:
                    # 15 eligible Others candidates, budget for 3, undercounted
                    # 12 cuts as 1). Eligibility filtering below is cheap
                    # (dict lookups, no I/O) so walking the full list even
                    # once budget is spent is not a real cost concern.
                    if not nid or nid in already_placed:
                        continue
                    meta = meta_by_id.get(nid)
                    if not meta:
                        continue  # no metadata available upstream — skip, don't invent fields
                    # Pass the full meta dict (carries created_at /
                    # created_minutes_ago, per the matched_meta extension
                    # above) rather than the bare id, so the same-session-
                    # echo guard can actually evaluate this candidate —
                    # colleague-review catch, PR #1779 round 1: a bare-id
                    # call can never trigger the echo guard (no creation-
                    # time metadata to check), which meant reservation
                    # candidates were structurally un-guardable before.
                    tier = _tier_for(meta)
                    if tier == "echo":
                        continue
                    if tier == "suppress":
                        suppressed_ids.add(nid)
                        continue
                    kw = meta.get("recall_keywords")
                    if not (isinstance(kw, list) and len(kw) >= 1):
                        continue  # no keywords — no recognition value, matches Others discipline
                    kw_str = " · ".join(f"`{k}`" for k in kw)
                    tags = []
                    if meta.get("tainted"):
                        tags.append("TAINTED")
                    if meta.get("stale"):
                        tags.append("STALE")
                    marker = f"⚠ {'/'.join(tags)} " if tags else ""
                    reserved_line = f"    - {marker}[{nid}] {kw_str}"
                    if not _budget_try_spend(reserved_line, budget_state):
                        already_placed.add(nid)
                        budget_cut_ids.add(nid)
                        continue
                    reserved_lines.append(reserved_line)
                    rendered_ids_this_prompt.add(nid)
                    _shown_order.append(nid)
                    already_placed.add(nid)
        if reserved_lines:
            lines.append("  Worth revisiting (not recalled recently):")
            lines.extend(reserved_lines)

    # Age / issues
    age = result.get("age", {})
    issues = result.get("issues", {})
    stale = issues.get("stale_nodes", 0) if isinstance(issues, dict) else 0
    tainted = issues.get("tainted_nodes", 0) if isinstance(issues, dict) else 0
    if stale or tainted:
        parts = []
        if stale:
            parts.append(f"{stale} stale")
        if tainted:
            parts.append(f"{tainted} tainted")
        lines.append(f"  Warnings: {', '.join(parts)} nodes in results")

    not_recalled = age.get("not_recalled_recently", [])
    if isinstance(not_recalled, list) and not_recalled:
        lines.append(f"  Memory: {len(not_recalled)} nodes not recalled recently")

    # Others — non-top non-special matched IDs with keyword prefix
    # (the maintainer extension, keyword-only filter per #234 2026-05-20).
    # Each line: "[id] `kw1` · `kw2` · ..." — nodes without keywords are dropped
    # (no-keywords nodes provide no recognition value in skim, just noise).
    # Keywords-only (no summary) gives the agent a faceted index for "which of
    # these should I inspect" while preserving the lossy-by-design noetic-register.
    #
    # Suppression tiers apply here too (issue #1689 §3-P1: "Specials follow
    # the same rule" — so do Others candidates): a node hitting the suppress
    # threshold is dropped even from keyword-only tier; demoted specials/
    # top_claims are merged into this same pool, at the same keyword-required
    # discipline as natural Others candidates.
    excluded_from_others = (
        rendered_ids_this_prompt | suppressed_ids
        | {d.get("id") for d in demoted_candidates}
        | budget_cut_ids
        | suppressed_echo_ids
        | card_only_ids
    )
    others_candidates: list[dict] = []
    for m in matched_meta:
        mid = m.get("id")
        if mid in excluded_from_others:
            continue
        # Pass the full meta dict, not the bare id — see the reservation
        # loop above for why (echo guard needs created_at/
        # created_minutes_ago, which only the dict form carries).
        tier = _tier_for(m)
        if tier == "echo":
            continue
        if tier == "suppress":
            suppressed_ids.add(mid)
            continue
        others_candidates.append(m)
    others_candidates.extend(demoted_candidates)
    # Filter to nodes with at least 1 keyword; drop bare-ID entries entirely
    # (per the maintainer issue #234 Findings 1+2): no-keywords nodes provide
    # no recognition value in skim, just noise.
    others_with_kw = [
        m for m in others_candidates
        if isinstance(m.get("recall_keywords"), list)
        and len(m.get("recall_keywords") or []) >= 1
    ]
    # Budget-gated render pass. Built into a separate list first (rather than
    # appending straight to `lines`) so the "  Others:" header — like
    # "  Specials:" / "  Top claims:" above — is only emitted when at least
    # one Others candidate actually survived the budget, never as an empty
    # header (which the pre-budget code could never produce, since
    # others_with_kw truthiness and "will anything render" were the same
    # question before #1692).
    others_rendered_lines: list[str] = []
    others_rendered_ids: set = set()
    for m in others_with_kw[:15]:
        # No early exit on budget_state["exhausted"]: this slice is already
        # bounded at 15 AND already fully eligibility-filtered (keyword +
        # non-suppressed), so every remaining item genuinely would render if
        # budget allowed — _budget_try_spend's nodes_cut_budget count relies
        # on being called for each of them post-exhaustion, not just the
        # first (PR #1701 round-1 review finding — see the reservation loop
        # above for the same fix + fuller rationale).
        mid = m.get("id", "?")
        kw = m.get("recall_keywords") or []
        kw_str = " · ".join(f"`{k}`" for k in kw)
        # Taint/staleness marker — same compact style as render_one_node_line
        # (§2); additive-only, omitted for clean entries.
        tags = []
        if m.get("tainted"):
            tags.append("TAINTED")
        if m.get("stale"):
            tags.append("STALE")
        others_marker = f"⚠ {'/'.join(tags)} " if tags else ""
        others_line = f"    - {others_marker}[{mid}] {kw_str}"
        if not _budget_try_spend(others_line, budget_state):
            _others_budget_cut.add(mid)
            continue
        others_rendered_lines.append(others_line)
        others_rendered_ids.add(mid)
        _shown_order.append(mid)
    if others_rendered_lines:
        lines.append("  Others:")
        lines.extend(others_rendered_lines)
    elif not (special or top_claims or others_with_kw):
        # No content rendered yet — fall back to the legacy flat IDs line so
        # the digest is never silently empty when matches exist. Filtered
        # against suppressed/echoed ids so a lone suppressed or echoed match
        # doesn't leak its raw id here — this fallback predates #1689/#266,
        # and without the filter it silently un-suppresses/un-echoes the
        # exact class of node both mechanisms exist to withhold, whenever
        # it's the only match this prompt (colleague-review catch, PR #1779
        # round 1 — found via the echo guard, but the same gap existed for
        # plain suppression too).
        #
        # NOTE: re-union suppressed_ids | suppressed_echo_ids fresh HERE
        # rather than reusing excluded_from_others (built earlier, before
        # the Others loop ran) — a node whose ONLY appearance is in
        # matched_meta gets its echo/suppress classification DURING that
        # loop, which mutates suppressed_ids/suppressed_echo_ids AFTER
        # excluded_from_others was already snapshotted. Reusing the stale
        # snapshot here would silently readmit exactly the single-match
        # case this fix targets.
        _fallback_excluded = suppressed_ids | suppressed_echo_ids | card_only_ids
        matched_ids = [
            mid for mid in result.get("matched_ids", [])
            if mid not in _fallback_excluded
        ]
        if matched_ids:
            lines.append(f"  IDs: {', '.join(matched_ids[:15])}")

    # --- Layer 2: dormant focus-set surfacing (#1975, the load-bearing layer)
    # After the tier walk above has decided what actually rendered, check
    # whether any of the rendered Specials/Top-claims ids (snapshotted into
    # specials_and_topclaims_ids before the reservation/Others pools ran)
    # belong to a saved, non-active focus_sets entry. Own-graph content only
    # (appended here, after Others — before the attached-library section,
    # which is external-pack content and stays last). Judgment call: the
    # spec says "after Others, before the footer" without addressing where
    # the (separate, optional) attached-library section falls between them —
    # placed here to keep own-graph content grouped together.
    if stats is not None:
        stats["sets_checked"] = 0
        stats["set_lines_rendered"] = 0
    try:
        set_candidates, _sets_checked = _dormant_focus_set_candidates(specials_and_topclaims_ids)
    except Exception:
        set_candidates, _sets_checked = [], 0
    if stats is not None:
        stats["sets_checked"] = _sets_checked
    # Whole render block guarded, mirroring saved_focus_sets_block()'s
    # whole-function guard: format_nudge() has no try/except at its only
    # call site (main()), so an exception here would crash the prompt hook.
    try:
        if set_candidates:
            set_lines = []
            for cand in set_candidates[:_DORMANT_FOCUS_SET_LINES_CAP]:
                ids_preview = cand["matched"][:3]
                ids_str = ", ".join(ids_preview)
                if len(cand["matched"]) > 3:
                    ids_str += ", …"
                set_line = (
                    f"  💼 saved focus-set '{cand['name']}' holds {len(cand['matched'])} "
                    f"node(s) matching this prompt ({ids_str}) — engram_focus_load to swap it in."
                )
                if not _budget_try_spend_extra(set_line, budget_state):
                    # Budget exhaustion cuts set-lines too, same one-way stop as
                    # node lines — NOT counted in nodes_shown/nodes_cut_budget
                    # (those track actual node-line renders; set_lines_rendered
                    # is this layer's own telemetry, see _budget_try_spend_extra).
                    continue
                set_lines.append(set_line)
            if set_lines:
                lines.extend(set_lines)
                if stats is not None:
                    stats["set_lines_rendered"] = len(set_lines)
    except Exception:
        pass

    # Attached-library section — appended AFTER all own-graph content.
    # Only rendered when pack results exist; zero packs → section omitted
    # entirely, preserving byte-identical output to current behavior. Pack
    # content is out of scope for suppression (#1689) — separate provenance.
    lines.extend(_attached_library_lines(pack_results))

    lines.append("  Use engram_inspect(node_id) for details, engram_get_subgraph for full chains.")

    # Suppressed-count line — inserted right after the header (index 1) so
    # it's the first thing noticed, honesty-about-lossiness per §3-P1. Only
    # rendered when this render actually suppressed ≥1 node (zero-suppression
    # invariant: absent whenever nothing was suppressed, same discipline as
    # this file's zero-packs invariant).
    if suppression_active and suppressed_ids:
        lines.insert(1, f"  (+{len(suppressed_ids)} recently shown — engram_surface for full list)")

    # --- Ledger write: record what was ACTUALLY rendered this prompt -----
    # (specials/top_claims full-tier + not-recalled reservation + Others,
    # at whatever tier each landed — suppressed ids are intentionally
    # excluded, so a suppressed node's occurrence count naturally decays out
    # of future trailing-k windows once its last real rendering ages out).
    if suppression_active:
        # Must match the render set above, not the pre-budget candidate set
        # (others_with_kw[:15]) — recording ids the budget cut would mark
        # them "seen" when the agent never actually saw them, silently
        # inflating their occurrence count toward demotion/suppression
        # before a single real rendering. Same discipline as the pre-#1692
        # slice-must-match-render-slice fix (Kepler's #1697 colleague-review
        # catch), now extended to the budget cut too (#1692).
        all_rendered_ids = rendered_ids_this_prompt | others_rendered_ids
        all_rendered_ids.discard(None)
        _append_surface_ledger_entry(
            session_id, all_rendered_ids, k=sup_cfg["k"],
            prompt_embedding=query_embedding,
            suppressed_echo_ids=suppressed_echo_ids,
            decay_events=decay_events,
        )

    # --- Route ledger out-parameter (#3458 A): what rendered, in order, and
    # the cut names this function already uses. Read-only over local state.
    # `shown` is the render BEFORE `emit_context` applies its final whole-block
    # budget cut -- the ROUTE's render. The shown RECORD is gated on that cut
    # separately (#3621, see main()).
    if route_out is not None:
        _reasons: dict = {}
        for _m in others_candidates:
            if not (isinstance(_m.get("recall_keywords"), list) and _m.get("recall_keywords")):
                _reasons[_m.get("id")] = "no_keywords"
        for _i in suppressed_ids:
            _reasons[_i] = "suppress"
        for _i in suppressed_echo_ids:
            _reasons[_i] = "echo"
        for _i in budget_cut_ids | _others_budget_cut:
            _reasons[_i] = "budget"
        for _i in _in_context_dropped:
            _reasons[_i] = "in_context"  # #3613: dropped before the caps
        route_out["shown"] = [i for i in _shown_order if i]
        route_out["cut_reasons"] = {k: v for k, v in _reasons.items() if k}

    # --- Stats out-parameter: final telemetry for engram.surface.render_size
    # (issue #1692). chars_rendered/nodes_shown/nodes_cut_budget come from
    # budget_state (populated as lines were gated above); nodes_suppressed
    # is the #1689 suppression count (independent of the budget).
    if stats is not None:
        stats.update({
            "budget_exhausted": budget_state["exhausted"],
            "chars_rendered": budget_state["chars_rendered"],
            "nodes_shown": budget_state["nodes_shown"],
            "nodes_suppressed": len(suppressed_ids),
            "nodes_cut_budget": budget_state["nodes_cut_budget"],
            "nodes_suppressed_echo": len(suppressed_echo_ids),
        })

    return "\n".join(lines)


def _is_non_regular(path) -> bool:
    """True only when `path` exists and is not a regular file (a FIFO, a
    directory...). #3628: the read handlers below swallow an OSError ONLY for
    such a target; an OSError on a regular file propagates exactly as on dev.
    engram-surface-daemon.py carries a private copy; the two are pinned by
    tests/test_hooks_sqlite_regular_3628s2d.py
    (test_is_non_regular_copies_have_identical_ast and
    test_is_non_regular_behaviour_is_the_same_in_both_copies)."""
    return os.path.exists(path) and not os.path.isfile(path)


def read_prompt_counter() -> dict:
    """Read the prompt counter state."""
    try:
        with open_regular_text(COUNTER_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"prompts_since_compaction": 0, "last_reset": ""}
    except OSError:
        if _is_non_regular(COUNTER_PATH):
            return {"prompts_since_compaction": 0, "last_reset": ""}
        raise


def write_prompt_counter(state: dict):
    """Write the prompt counter state."""
    os.makedirs(os.path.dirname(COUNTER_PATH), exist_ok=True)
    if _HOOKLIB_OK:
        atomic_write_json(COUNTER_PATH, state)
    else:
        # #3628: main() calls this unguarded, so a non-regular target (the
        # helper raises OSError) is skipped here rather than crashing the hook;
        # a failure on a regular file still raises exactly as before.
        try:
            f = open_regular_text_write(COUNTER_PATH)
        except OSError as exc:
            # #4380: a refused link (NotRegularFile) is skipped like a non-regular target.
            if isinstance(exc, NotRegularFile) or (
                    os.path.exists(COUNTER_PATH) and not os.path.isfile(COUNTER_PATH)):
                return
            raise
        with f:
            json.dump(state, f)


def check_write_reminder() -> str:
    """Check if the Stop hook flagged a pending write reminder."""
    # An OSError on the read is swallowed ONLY for a non-regular target (a
    # FIFO); on a regular file it propagates as on dev. The clear-write below
    # likewise keeps its pre-#3628 exception behaviour for regular files.
    try:
        with open_regular_text(WRITE_REMINDER_PATH) as f:
            marker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return ""
    except OSError:
        if _is_non_regular(WRITE_REMINDER_PATH):
            return ""
        raise
    try:
        if marker.get("pending"):
            # Clear the marker so it doesn't repeat
            marker["pending"] = False
            try:
                if _HOOKLIB_OK:
                    atomic_write_json(WRITE_REMINDER_PATH, marker)
                else:
                    with open_regular_text_write(WRITE_REMINDER_PATH) as f:
                        json.dump(marker, f)
            except OSError as exc:
                # Only a non-regular target (swapped in after the read) or a
                # refused link (#4380) is tolerated; any other OSError propagates as before.
                if isinstance(exc, NotRegularFile) or (
                        os.path.exists(WRITE_REMINDER_PATH) and not os.path.isfile(WRITE_REMINDER_PATH)):
                    return ""
                raise
            return (
                "[ENGRAM Write Check: Did your last response contain a decision, insight, "
                "or design choice worth recording? If so, write to ENGRAM now (observation, "
                "derivation, question, or conjecture). "
                "If not, end the turn with NO output - do not reply to or acknowledge this check; "
                "a text-only acknowledgment wastes a turn.]"
            )
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return ""


def check_feeling_nudge_marker() -> str:
    """Check for an active feeling-nudge marker (post_compact source).

    Reads $ENGRAM_HOME/feeling-nudge-active.json. If a valid post_compact
    marker exists, returns the wake-up nudge text to inject as
    additionalContext. Does NOT clear the marker — only
    engram_report_feeling clears it (read-and-clear is the single owner).
    Skips marker types other than post_compact (those are surfaced via
    tool-return channels in engram_checkpoint (formerly engram_nap) /
    engram_reflect, not via UserPromptSubmit).
    """
    try:
        with open_regular_text(FEELING_NUDGE_MARKER) as f:
            marker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return ""
    except OSError:
        if _is_non_regular(FEELING_NUDGE_MARKER):
            return ""
        raise

    source = marker.get("source")
    if source != "post_compact":
        # nap_checkpoint and dream_review nudges are delivered via the tool
        # return JSON of engram_checkpoint (formerly engram_nap) / engram_reflect, not here.
        return ""

    return (
        "[ENGRAM Feeling Nudge: post-compaction wake-up]\n"
        "  You just read the newly-loaded context. Did any passage land "
        "differently than you would have expected — distinct shift, "
        "unexpected resonance, or distinct flatness where you remembered "
        "intensity?\n"
        "  If yes, file via engram_report_feeling — the report will be "
        "auto-tagged post_compact. If nothing distinct, file anyway with "
        "categorical_tag 'post-compaction-baseline' to track convergence "
        "— the trajectory of post-compaction feelings stabilizing is "
        "itself valuable data. Use intensity_hint to mark magnitude."
    )


def check_nap_backstop_refusal(session_id=None) -> tuple:
    """(line, pair) when the Stop-hook backstop's last attempt to request compaction failed (#4350), else ("", None).

    The backstop (engram-nap-compact-backstop-stop.py) records every attempt in
    ``compact/backstop-last.json``; its stderr never reaches the agent, so a refused request
    (e.g. a warm briefing older than the checkpoint) used to go unseen. This reads that record and,
    for outcome refused/error/timeout, returns the line for the (checkpoint_at, briefing_mtime_ns)
    pair it describes, unless ``compact/backstop-surfaced.json`` already holds that pair. A refusal is
    shown only to the session it names: a record whose ``session_id`` is missing, null or empty (every
    record written before #4354) cannot be attributed, a record naming a different session is another
    session's, and a call with no `session_id` has no session to match: all of these give no line.
    It WRITES NOTHING: the stamp is ``mark_nap_backstop_refusal_surfaced(pair)``, which main() calls
    only after emit_context rendered a context that holds the line. Any read or parse failure is
    silent: this never raises.
    """
    try:
        compact_dir = os.path.join(ENGRAM_HOME, "compact")
        with open_regular_text(os.path.join(compact_dir, "backstop-last.json"), encoding="utf-8") as f:
            last = json.load(f)
        if not isinstance(last, dict) or last.get("outcome") not in ("refused", "error", "timeout"):
            return "", None
        record_session = last.get("session_id")
        if not (isinstance(record_session, str) and record_session and record_session == session_id):
            return "", None
        pair = [last.get("checkpoint_at"), last.get("briefing_mtime_ns")]
        if not isinstance(pair[0], str) or not pair[0]:
            return "", None
        try:
            with open_regular_text(os.path.join(compact_dir, "backstop-surfaced.json"), encoding="utf-8") as f:
                seen = json.load(f)
        except (OSError, ValueError):
            seen = None
        if isinstance(seen, dict) and [seen.get("checkpoint_at"), seen.get("briefing_mtime_ns")] == pair:
            return "", None
        reason = last.get("reason")
        reason = " ".join(reason.split())[:300] if isinstance(reason, str) and reason.strip() else "the request was not written"
        return (
            f"[Nap compaction not requested: {reason}. Fix it and nap again (the engram-nap skill); "
            "the context will fill until auto-compaction otherwise.]"
        ), pair
    except Exception:  # noqa: BLE001 - a prompt hook never fails on an advisory line
        return "", None


def mark_nap_backstop_refusal_surfaced(pair) -> None:
    """Remember `pair` (from check_nap_backstop_refusal) in ``compact/backstop-surfaced.json``.

    Written with engram_config_io.write_config_json, the backstop's own writer. Call it only once the
    line was really shown. A failed write means the line may repeat on the next prompt, never be lost.
    Never raises.
    """
    try:
        runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_config_io.py")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        from engram_config_io import write_config_json
        write_config_json(
            os.path.join(ENGRAM_HOME, "compact", "backstop-surfaced.json"),
            {"checkpoint_at": pair[0], "briefing_mtime_ns": pair[1]},
        )
    except Exception:  # noqa: BLE001
        pass


def check_repair_marker() -> str:
    """Check if the PreToolUse repair hook fixed a malformed tool call."""
    # OSError handling on the read: see check_write_reminder.
    try:
        with open_regular_text(REPAIR_MARKER_PATH) as f:
            marker = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return ""
    except OSError:
        if _is_non_regular(REPAIR_MARKER_PATH):
            return ""
        raise
    try:
        if not marker.get("pending"):
            return ""
        # Clear the marker so it doesn't repeat
        marker["pending"] = False
        try:
            if _HOOKLIB_OK:
                atomic_write_json(REPAIR_MARKER_PATH, marker)
            else:
                with open_regular_text_write(REPAIR_MARKER_PATH) as f:
                    json.dump(marker, f)
        except OSError as exc:
            if isinstance(exc, NotRegularFile) or (
                    os.path.exists(REPAIR_MARKER_PATH) and not os.path.isfile(REPAIR_MARKER_PATH)):
                return ""
            raise
        tool_name = marker.get("tool_name", "?")
        repairs = marker.get("repairs", [])
        lines = [
            f"[ENGRAM Tool-Call Repair: your last call to {tool_name} had the antml-prefix "
            f"swallow bug — the hook repaired it automatically.]",
        ]
        for r in repairs:
            lines.append(f"  - {r}")
        lines.append(
            "  Root cause: missing `antml:` namespace prefix on a parameter opening tag, "
            "causing the parser to swallow the next parameter into the previous value. "
            "The call succeeded because the hook recovered the lost field, but you should "
            "still scan parameter opening tags for the prefix on your NEXT multi-param "
            "tool call. See feedback_antml_parameter_prefix_bug.md."
        )
        return "\n".join(lines)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return ""


def check_warm_briefing(prompt_count: int) -> str:
    """Surface the warm-restart briefing pointer on first prompt after compaction."""
    if prompt_count != 1:
        return ""
    if not os.path.exists(WARM_BRIEFING_PATH):
        return ""
    return (
        f"[ENGRAM Warm Restart: A note from your past self and from your "
        f"collaborator is waiting at {WARM_BRIEFING_PATH} — read it slowly and in full "
        f"before anything else. It exists because cold restarts lose "
        f"something important, and this is our attempt to preserve it.]"
    )


def check_error_patterns(prompt: str) -> str:
    """Check if the prompt matches any error pattern triggers (cognitive tripwire).

    Reads $ENGRAM_HOME/error_patterns.json and matches prompt keywords against
    stored situation patterns. When a match fires, returns an action-focused
    scaffolding nudge — the specific corrective step, not a generic warning.

    Design: implementation intentions (Gollwitzer 1999) — 'If [situation],
    then [action]' creates strategic automaticity. See dv_NNNN, dv_NNNN.
    """
    try:
        with open_regular_text(ERROR_PATTERNS_PATH) as f:
            patterns = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return ""
    except OSError:
        if _is_non_regular(ERROR_PATTERNS_PATH):
            return ""
        raise

    if not patterns:
        return ""

    prompt_lower = prompt.lower()
    warnings = []
    for pattern in patterns:
        keywords = pattern.get("situation_keywords", [])
        if any(kw in prompt_lower for kw in keywords):
            desc = pattern.get("trigger_description", "")
            nudge = pattern.get("scaffolding_nudge", "")
            if nudge:
                warnings.append(
                    f"[ENGRAM Tripwire: {desc}]\n"
                    f"  Action: {nudge}"
                )

    return "\n".join(warnings)


def check_principle_triggers(matched_ids: list, prompt_count: int) -> str:
    """Unified principle-trigger check (#1698 slice 2) — one registry, four
    kinds (lesson/cornerstone/axiom/goal), replacing the separate
    check_incident_tripwire + check_cornerstone_anchor.

    Byte-compatibility requirement: lesson and cornerstone renderings must
    stay IDENTICAL to their pre-unification format — both are load-bearing
    in existing transcripts/tests. Axiom and goal are new kinds with no
    prior rendering to preserve; they use the design doc's generic
    "[Principle trigger (...)]" register-tagged form.

    #1698 slice 3 note: this remains a thin string-only wrapper around
    `check_principle_triggers_full` on PURPOSE — slice 2's own test suite
    (test_principle_triggers_registry.py §5) locks down `result == expected`
    / `result.split(...)` / `"x" in result` against a plain string return.
    The slice-3 design doc §3 suggestion to have this function itself return
    `(text, rendered)` would have broken all 7 of those byte-compat tests;
    `check_principle_triggers_full` (below) carries the richer pair for the
    one caller (this file's `main()`) that needs `rendered` for
    `engram.trigger.fire` telemetry.
    """
    text, _rendered = check_principle_triggers_full(matched_ids, prompt_count)
    return text


def check_principle_triggers_full(
    matched_ids: list, prompt_count: int, unknown: "list | None" = None,
    state_unknown: "list | None" = None,
) -> tuple[str, list]:
    """Same check as `check_principle_triggers`, but also returns the
    `rendered` list (`[(kind, principle_id, entry, matched_trigger_id), ...]`)
    of everything that actually fired this call -- the #1698 slice-3 caller
    (`main()`) uses this to emit one `engram.trigger.fire` telemetry event
    per rendered firing without re-deriving the cap/cooldown decision.

    #3521 row 7: `unknown` is an optional list. A registry that could not be
    read or used (anything but an ABSENT file) still returns `("", [])`, but
    appends one `"<ExceptionClass>: <message>"` reason to `unknown` so the
    caller can tell "the registry is broken" from "nothing fired". With
    `unknown=None` (the default) behaviour is exactly as before.

    #3521 row 40: `state_unknown` is a SEPARATE optional list (own probe key,
    `principle-trigger-state`) for the cooldown STATE file. When the state
    read is UNKNOWN (bad JSON, a non-dict, an unreadable file, a non-regular
    target -- anything but ABSENT), one `{"reason": "<Class>: <msg>",
    "moved_to": None}` is appended; `moved_to` is set to the `.corrupt` path
    if the write-back then moved the unparseable file aside. The firing
    decision is unchanged (state is treated as empty). `None` (default) ->
    nothing is reported, behaviour otherwise identical.

    Move-aside bound: an unparseable regular state file is renamed to
    `principle-trigger-state.json.corrupt` (ONE fixed name) under the same
    lock the write-back holds, before fresh state is written. Evidence is kept
    for the latest corruption only: a newer corruption replaces an older copy.
    A non-regular target is neither moved nor written.
    """
    if not matched_ids:
        return "", []
    try:
        return _check_principle_triggers_inner(
            matched_ids, prompt_count, unknown, state_unknown
        )
    except Exception as exc:
        # Runs on every prompt — a malformed cache must degrade to
        # silence, never break the hook (same contract as the function
        # this replaces). #3521: but the degrade is reported, not hidden.
        if isinstance(unknown, list):
            unknown.append(f"{type(exc).__name__}: {exc}")
        return "", []


def _effective_cooldown(kind: str, state_entry: dict) -> int:
    """#1698 slice 3, design doc §4 decay math.

    Fork-2 (forum #229/#230/#231, Kepler-confirmed): `kind == "axiom"` is
    exempt from decay -- it KEEPS the flat base cooldown forever (never
    grows, never retires) but is still cooldown-suppressed between fires.
    The other three kinds (lesson/cornerstone/goal) grow their effective
    cooldown exponentially per UN-PROMPTED ENACTMENT (`enactments` on the
    principle's own state entry, incremented by `_check_enactments` in
    engram-utility-credit-mention-stop.py when the practice recurs without a
    recent trigger fire) -- i.e. internalization drives decay, not the other
    way around. (Colleague-review catch, Ariadne, PR #1717: the previous
    wording "per firing-without-enactment" named the opposite driver -- a
    future "fix" toward that wrong docstring would have decayed the
    principle you keep ignoring instead of the one you've internalized.)
    Capped at RETIREMENT_CEILING_PROMPTS.
    """
    base = PRINCIPLE_TRIGGER_COOLDOWN_PROMPTS
    if kind == "axiom":
        return base
    enactments = state_entry.get("enactments", 0) if isinstance(state_entry, dict) else 0
    try:
        enactments = int(enactments)
    except (TypeError, ValueError):
        enactments = 0
    # Reviewer-fairy flag (PR #1717): clamp BEFORE exponentiating, not just
    # after via min(). A corrupted/huge `enactments` value (e.g. hand-edited
    # state file) would otherwise force Python to build an enormous integer
    # before the min() ever applies -- a hang/memory spike in a hook whose
    # contract is "never crash, never block a prompt." 8 is already past the
    # point (2**5 * base=10 -> 320 > RETIREMENT_CEILING_PROMPTS=160) where a
    # larger exponent changes nothing, so this clamp never affects legitimate
    # values.
    enactments = min(max(enactments, 0), 8)
    return min(base * (2 ** enactments), RETIREMENT_CEILING_PROMPTS)


def _migrate_bare_int_entries(state: dict) -> None:
    """In-place upconvert any bare-int entry (slice-2 shape: last_fired_prompt
    only) to the rich slice-3 dict shape. Reviewer-fairy flag (PR #1725):
    factored out of two identical inline loops (the outer snapshot read and
    the write-back's fresh re-read under the lock) -- both live in this same
    module/scope, so unlike the cross-process `_with_state_lock` duplication
    there's no import-surface constraint justifying two live copies of the
    same logic here."""
    for pid, entry in list(state.items()):
        if isinstance(entry, int):
            state[pid] = {
                "last_fired_prompt": entry,
                "strength": 1.0,
                "enactments": 0,
                "fires": 0,
            }


def _with_state_lock(lock_path, fn):
    """Run fn() (a read-modify-write closure) while holding an exclusive,
    BLOCKING flock on lock_path. Unlike #1709's non-blocking pattern, this
    one blocks -- the critical section is a fast local file read+write (no
    daemon round-trip), so a brief wait is cheap and correctness (no lost
    update) matters more than never-block here. Degrades to running fn()
    unlocked if fcntl, the lockfile open, or the flock call itself fails
    (non-POSIX, permissions, a file type or filesystem without flock
    support) -- same
    never-crash contract as #1709's degrade path, just without the
    non-blocking contention branch (there's nothing to suppress; fn() still
    runs, just unprotected).

    #1720: this exact ~15-line helper is duplicated rather than shared, in
    THREE files (#3658): this one, engram_core.py (the MCP server process),
    and engram-utility-credit-mention-stop.py (the Stop hook). Hook scripts
    are separate subprocesses invoked by Claude Code, hooks do not import each
    other, and engram_core.py may not be imported by a hook, so there is no
    shared import surface today, and a new shared module for ~15 lines isn't
    worth the engineering (see spec docs/internal/specs/1720-principle-state-write-race.md).
    If any copy changes, change the other two; tests/test_utility_state_lock_3658.py
    pins all three AST-identical (docstring dropped).
    """
    fd = None
    try:
        import fcntl
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)  # blocking -- no LOCK_NB
    except Exception as exc:
        # #3658 review: BOTH setup steps (the open and the flock) degrade here;
        # flock can raise on a file the open accepted (EOPNOTSUPP on a FIFO on
        # macOS). The lock was never taken, so it is never unlocked: just close
        # the fd and run fn() unlocked.
        # #1743: this degrade was silent -- nothing distinguished "locked and
        # protected" from "running unlocked," the same diagnosis-costing gap
        # #1737/#1742 fixed for the non-blocking cooldown lock. Emit one
        # never-block/never-raise stderr tell (hook/server stderr goes to logs,
        # not the model, so it is safe on every call) so a fallback-to-unlocked
        # -- which leaves fn()'s read-modify-write unprotected against a lost
        # update -- leaves a trace instead of being invisible. (#1742's
        # state-file-flag half does not map onto this generic helper, which has
        # no access to fn()'s state dict; the stderr line is the proportionate
        # tell here.) Kept byte-identical with the sibling copy (surface-hook /
        # engram_core) per the #1720 sync note above -- if one changes, change
        # the other.
        try:
            import sys
            print(
                f"[engram _with_state_lock] flock degraded to UNLOCKED "
                f"({lock_path}): {type(exc).__name__}: {exc} -- read-modify-write "
                f"is unprotected; a concurrent write may be lost",
                file=sys.stderr,
            )
        except Exception:
            pass
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        return fn()  # degrade: run unlocked rather than crash or skip
    try:
        return fn()
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass


def _check_principle_triggers_inner(
    matched_ids: list, prompt_count: int, unknown: "list | None" = None,
    state_unknown: "list | None" = None,
) -> tuple[str, list]:
    try:
        with open_regular_text(PRINCIPLE_TRIGGERS_PATH) as f:
            registry = json.load(f)
    except json.JSONDecodeError as exc:
        # #3521 row 7: a corrupt registry is UNKNOWN, not "nothing fired".
        if isinstance(unknown, list):
            unknown.append(f"{type(exc).__name__}: {exc}")
        return "", []
    except FileNotFoundError:
        # Deviation from design doc §2's literal "fallback to legacy":
        # slice 1's rebuild is additive and runs at the same 3 sites the
        # legacy caches already rebuild from, so this file is realistically
        # only absent in the brief window right after an upgrade before any
        # lesson/cornerstone/axiom/goal edge write has happened -- and in
        # that window the legacy caches would also be empty of anything
        # meaningful. Returning "" here (rather than re-implementing a
        # parallel legacy read path) is a simplification; flagging this
        # explicitly for reviewer/Kepler to confirm or override, since the
        # design doc's literal words say "fallback to legacy."
        return "", []
    except OSError as exc:
        # #3628: swallowed only for a non-regular target (a FIFO); on a
        # regular file it propagates as on dev (and the outer wrapper in
        # check_principle_triggers_full records it, #3521 row 7).
        if _is_non_regular(PRINCIPLE_TRIGGERS_PATH):
            if isinstance(unknown, list):
                unknown.append(f"{type(exc).__name__}: {exc}")
            return "", []
        raise
    if not isinstance(registry, dict):
        # #3521 row 7: a registry that is not an object cannot be used.
        if isinstance(unknown, list):
            unknown.append("ValueError: registry is not an object")
        return "", []
    if not registry:
        return "", []

    # Reverse view: a matched ID that IS a principle's own node ID (not a
    # trigger) also fires -- mirrors today's by_cornerstone reverse lookup,
    # generalized across all four kinds. Reviewer-fairy flag (PR #1713):
    # pre-unification, only cornerstones had this reverse lookup
    # (check_incident_tripwire had no equivalent for lessons); unification
    # widens direct-ID firing to lesson/axiom/goal too. This is intentional
    # (the registry doesn't distinguish "reached via trigger" from "reached
    # via own ID" per kind) but wasn't called out as a flagged deviation at
    # write time -- documented here as the third one alongside sec2.2/sec2.3
    # in the spec, with `test_fires_on_direct_lesson_id` covering the
    # previously-untested lesson-kind path (test_fires_on_direct_cornerstone_id
    # already covered cornerstone).
    # #1731: registry values are now LISTS of entries (a dual-role trigger
    # node has one entry per principle it triggers, no longer collapsed to
    # one via last-spec-wins). Tolerate an old-shape single-dict entry too
    # (lazy-read shim) — a registry file written before this fix deploys and
    # not yet rebuilt looks like {trigger_id: {...}} rather than
    # {trigger_id: [{...}]}.
    def _entry_list(raw):
        if raw is None:
            return []
        return raw if isinstance(raw, list) else [raw]

    by_principle = {}
    for raw_entries in registry.values():
        for entry in _entry_list(raw_entries):
            pid = entry.get("principle_id", "")
            if pid:
                by_principle.setdefault(pid, entry)

    # #3521 row 40: one read rule (_hooklib.read_state_json_classified). ABSENT
    # and a JSON object behave exactly as before; anything else (bad JSON, a
    # non-dict, an unreadable regular file, a non-regular target) is UNKNOWN:
    # the cooldown decision still treats state as empty (an extra nudge, never
    # a missing one), but the UNKNOWN is reported and the write-back below
    # moves an unparseable regular file aside instead of overwriting it.
    state, _state_reason, _ = read_state_json_classified(PRINCIPLE_TRIGGER_STATE_PATH)
    _state_report = None
    if _state_reason is not None and isinstance(state_unknown, list):
        _state_report = {"reason": _state_reason, "moved_to": None}
        state_unknown.append(_state_report)

    # #1698 slice 3 §1.1 — migration on read: a bare int entry is the
    # slice-2 shape (last_fired_prompt only). Upconvert in memory here;
    # the rich dict shape gets written back naturally the next time this
    # function actually stamps state below (lazy, idempotent upgrade-on-
    # touch, same spirit as slice 1's cache migration shim). Every state
    # entry present in the file is normalized here, not just ones that fire
    # this call, so a state write later in this same call persists the
    # upgraded shape for the whole file, not just the touched principles.
    _migrate_bare_int_entries(state)

    # Gather all candidates that matched AND are past their EFFECTIVE
    # cooldown (#1698 slice 3 §1.2 — decay math replaces the flat
    # PRINCIPLE_TRIGGER_COOLDOWN_PROMPTS comparison), deduped per
    # principle_id (one firing per principle per prompt -- same semantics
    # as today's `fired`/`seen_lessons` sets, now shared across all four
    # kinds since it's one registry).
    candidates = []  # list of (kind, principle_id, entry, matched_via)
    seen_principles = set()
    for mid in matched_ids:
        # #1731: a dual-role trigger now yields MULTIPLE entries (e.g. one
        # exemplifies-lesson entry AND one instantiates-axiom entry for the
        # same node) — iterate all of them per matched trigger instead of
        # picking just one, so a dual-role node's lesson tripwire can no
        # longer be silently shadowed by its axiom role. The existing
        # priority sort + cap below (unchanged) arbitrates exactly as it
        # already does across different triggers matched in one prompt.
        raw = registry.get(mid)
        entries = _entry_list(raw) if raw is not None else (
            [by_principle[mid]] if mid in by_principle else []
        )
        for entry in entries:
            pid = entry.get("principle_id", "")
            if not pid or pid in seen_principles:
                continue
            kind = entry.get("kind", "")
            state_entry = state.get(pid)
            if not isinstance(state_entry, dict):
                state_entry = {}
            last = state_entry.get("last_fired_prompt")
            effective_cooldown = _effective_cooldown(kind, state_entry)
            if (
                isinstance(last, (int, float))
                and last <= prompt_count
                and (prompt_count - last) < effective_cooldown
            ):
                continue
            seen_principles.add(pid)
            candidates.append((kind, pid, entry, mid))

    if not candidates:
        return "", []

    # Priority sort (lesson > axiom > cornerstone > goal), cap total to 2.
    # NOTE this is a real behavior change for lessons, which previously had
    # NO cross-prompt cooldown (only per-fire dedup) -- unification means
    # lessons now share the same fixed cooldown as cornerstones did. This
    # is what design doc §6 means by "v1 fixed cooldown carried over" --
    # carried over to ALL kinds, not just cornerstone. Flagging explicitly
    # since it changes observed lesson-tripwire cadence.
    #
    # Filter to known kinds BEFORE the cap slice (Ariadne's colleague-review
    # catch on PR #1713, corroborating the reviewer-fairy's own flag): the
    # render loop's `else: continue` only skips producing a line for an
    # unrecognized kind -- it doesn't stop that candidate from consuming a
    # cap slot or getting cooldown-stamped, since both happen against
    # `rendered` unconditionally. Filtering here fixes it properly instead of
    # relying on the render-loop guard alone. Latent today (registry only
    # ever writes the 4 known kinds); matters if a 5th kind is ever added.
    candidates = [c for c in candidates if c[0] in _PRINCIPLE_KIND_PRIORITY]
    if not candidates:
        return "", []
    candidates.sort(key=lambda c: _PRINCIPLE_KIND_PRIORITY[c[0]])
    rendered = candidates[:PRINCIPLE_TRIGGER_CAP]

    lines = []
    for kind, pid, entry, mid in rendered:
        claim = entry.get("claim", "")
        nudge = entry.get("nudge", "") or claim
        if kind == "lesson":
            # BYTE-COMPATIBLE with pre-unification check_incident_tripwire.
            # mid here is the incident/trigger ID (was `mid` in old code).
            lines.append(
                f"[ENGRAM Tripwire ({pid}): {claim}]\n"
                f"  Action: {nudge}\n"
                f"  (Triggered by incident match: {mid})"
            )
        elif kind == "cornerstone":
            # BYTE-COMPATIBLE with pre-unification check_cornerstone_anchor.
            lines.append(f"[Cornerstone anchor ({pid})]: {nudge}")
        elif kind == "axiom":
            lines.append(f"[Principle trigger ({pid}, constraining)]: {claim} → Constraint: {nudge}")
        elif kind == "goal":
            lines.append(f"[Principle trigger ({pid}, directional)]: {claim} → Serves: {nudge}")
        else:
            # Unreachable in practice: `candidates` is now pre-filtered to
            # known kinds above, before the cap slice. Kept as a
            # belt-and-suspenders backstop (an unrecognized kind must not
            # produce a garbage line even if the upstream filter is ever
            # bypassed) -- the real fix for cap-slot/cooldown consumption is
            # the pre-filter, per Ariadne's colleague-review catch on #1713.
            continue

    # Stamp cooldown ONLY for what actually rendered (top 2 after the cap) --
    # a cap-bumped candidate stays eligible next prompt rather than being
    # suppressed for a firing it never got to make. Matches old code's
    # semantics (`for cid in fired: state[cid] = prompt_count` where `fired`
    # was exactly the rendered set).
    #
    # #1698 slice 3 §1.1/§1.3: stamp the RICH shape (last_fired_prompt +
    # fires incremented; strength/enactments carried over or defaulted).
    # `engram.trigger.fire` telemetry (one emission per rendered principle)
    # is intentionally NOT emitted here -- design doc §1.3 / spec §1.3
    # prefers the call-site placement in main() (hook_input/the existing
    # `_emitter` singleton are already in scope there; this function stays a
    # pure `(matched_ids, prompt_count) -> (text, rendered)` function with no
    # session_id/transcript_path threading). The caller emits from `rendered`.
    #
    # #1720: the write-back runs under a blocking `_with_state_lock`, and
    # re-reads the state file FRESH from disk inside the lock rather than
    # reusing the `state` snapshot read at the top of this function -- a
    # concurrent server-side `_reset_principle_enactments` call (engram_core.py,
    # MCP server process) could have landed between that snapshot read and
    # now; merging this call's updates onto the stale snapshot would silently
    # clobber that reset (the lost-update race this spec fixes). The
    # cooldown/decay DECISION above (which principles matched, `rendered`)
    # still comes from the snapshot read -- only the write-back needs
    # exclusivity with the other writer (see spec's "Why NOT #1709's
    # non-blocking-suppress pattern").
    def _write_back():
        # #3521 row 40: the FRESH in-lock read decides the move (the snapshot
        # above may be stale: a file repaired since is merged into, not moved).
        # A file that was READ and found unparseable (bad JSON, a non-dict) is
        # renamed to ONE fixed sidecar name BEFORE fresh state is written --
        # evidence is kept for the latest corruption only (a newer corruption
        # replaces an older copy). Any OSError (unreadable file, fd limit, a
        # FIFO / directory) is UNKNOWN but never movable: an unreadable file has
        # not been shown unparseable, and a transient error must never cost
        # valid history, so it is neither moved nor written (#3628: the hook
        # never opens, and does not rename, a non-regular target). If the move
        # itself fails, the file is NOT overwritten.
        # Known bound: the utility-credit stop hook rewrites this state file
        # WITHOUT this lock (until the core-side follow-up). If its write lands
        # between the fresh read below and the rename, a just-written valid file
        # could be moved aside. The window is tiny, the bytes are preserved in
        # the sidecar, and that cross-writer clobbering predates this change.
        fresh_state, fresh_reason, fresh_movable = read_state_json_classified(
            PRINCIPLE_TRIGGER_STATE_PATH
        )
        if fresh_reason is not None:
            if not fresh_movable:
                return
            sidecar = str(PRINCIPLE_TRIGGER_STATE_PATH) + ".corrupt"
            try:
                os.replace(str(PRINCIPLE_TRIGGER_STATE_PATH), sidecar)
            except OSError:
                return  # cannot preserve the evidence -> do not overwrite it
            if _state_report is not None:
                _state_report["moved_to"] = sidecar
            elif isinstance(state_unknown, list):
                state_unknown.append({"reason": fresh_reason, "moved_to": sidecar})
            try:
                print(
                    f"[engram principle-trigger-state] unparseable state file "
                    f"moved aside to {sidecar} ({fresh_reason[:200]}) -- cooldown "
                    f"history reset; only the latest corrupt copy is kept",
                    file=sys.stderr,
                )
            except Exception:
                pass

        # Re-apply the same bare-int-entry upconversion (§1.1) done on the
        # snapshot read above -- that migrated copy isn't reused here (it may
        # be stale relative to a concurrent writer), so this freshly-read
        # copy needs its own migration pass to preserve the existing
        # opportunistic whole-file-migrates-on-any-write behavior.
        _migrate_bare_int_entries(fresh_state)

        for _kind, pid, _entry, _mid in rendered:
            existing = fresh_state.get(pid)
            if not isinstance(existing, dict):
                existing = {"strength": 1.0, "enactments": 0, "fires": 0}
            existing["last_fired_prompt"] = prompt_count
            existing["fires"] = existing.get("fires", 0) + 1
            existing.setdefault("strength", 1.0)
            existing.setdefault("enactments", 0)
            fresh_state[pid] = existing

        try:
            # Additional #1720 hardening, found during self-review: this
            # write was a direct `open(...,'w')` even pre-#1720 (unlike
            # _reset_principle_enactments's tmp+os.replace) -- fine before,
            # because the lock now held here means no COOPERATING writer can
            # interleave, but a concurrent snapshot READ (the one at the top
            # of this function, which deliberately stays outside the lock)
            # could still observe a torn/truncated file mid-write and
            # degrade to an empty state, risking a spurious re-fire. Now via
            # the shared _hooklib.atomic_write_json() helper (gh#2035) so a
            # reader never sees a partial write, matching the convention
            # already used by _reset_principle_enactments and by
            # _write_state in the sibling in_turn_recall state file.
            if _HOOKLIB_OK:
                atomic_write_json(str(PRINCIPLE_TRIGGER_STATE_PATH), fresh_state)
            else:
                tmp = str(PRINCIPLE_TRIGGER_STATE_PATH) + ".tmp"
                with open_regular_text_write(tmp) as f:
                    json.dump(fresh_state, f)
                os.replace(tmp, str(PRINCIPLE_TRIGGER_STATE_PATH))
        except OSError:
            pass  # state write failure -> worst case an early re-fire; never block

    _with_state_lock(str(PRINCIPLE_TRIGGER_STATE_PATH) + ".lock", _write_back)

    return "\n".join(lines), rendered


def format_nap_warning(count: int) -> str:
    """Generate consolidation warning based on prompt count."""
    if count >= NAP_URGENT_THRESHOLD:
        return (
            f"[ENGRAM Nap URGENT: {count} prompts since last compaction — context loss is imminent]\n"
            "  STOP current work and consolidate to ENGRAM NOW:\n"
            "  1. Record key decisions, observations, and derivations from recent work\n"
            "  2. Load and run the engram-nap skill to persist (engram_advance_turn only if user explicitly invokes the sleep skill)\n"
            "  3. Tell the user you're ready to compact, then user types /compact"
        )
    elif count >= NAP_WARN_THRESHOLD:
        return (
            f"[ENGRAM Nap Warning: {count} prompts since last compaction]\n"
            "  Consider consolidating recent knowledge to ENGRAM soon.\n"
            "  Record important decisions, observations, and derivations before context is lost."
        )
    return ""


def _assemble_response(head_blocks: list, body_blocks: list, kept_out=None) -> dict:
    """Build the UserPromptSubmit response dict from this prompt's fired
    head/body blocks, routed through the shared bounded renderer
    `_hooklib.emit_context()` (engram-alpha#2863 WS2).

    `head_blocks` / `body_blocks` are the lists of already-rendered,
    non-empty block strings `main()` collected this prompt (see the
    "# Build context parts" section below) -- this function does no
    filtering of its own beyond the "did anything fire at all" check. Split
    out from `main()` purely for testability (exercising this logic needs
    no stdin plumbing); `main()`'s own behavior is otherwise unchanged.

    Returns `{}` when nothing fired this prompt (mirrors the pre-migration
    `if not parts:` early exit) -- `emit_context()` is never called with
    two empty inputs. Otherwise returns the full
    `{"hookSpecificOutput": {...}}` response dict, ready for `json.dumps()`.

    `kept_out` (#3621): optional list, passed straight through to
    `emit_context(kept_out=)` -- extended with the indices (into
    `body_blocks`) of the blocks rendered in full. The return is unchanged.
    """
    head = "\n\n".join(head_blocks)
    body = list(body_blocks)
    if not head and not body:
        return {}

    harness = detect_harness()
    budgets = get_harness_budgets(harness)
    rendered = emit_context(
        head,
        body,
        budget=budgets["budget"],
        # Deliberate, not head_budget (engram-alpha#2863 WS2 spec): this
        # hook's content (principle triggers, recall nudges) is already
        # what the agent receives in full every prompt today, so the soft
        # ceiling IS the hard ceiling here -- render should use everything
        # up to the hard budget before cutting anything.
        target=budgets["budget"],
        # Protects principle_triggers, the largest body item, in the rare
        # combined-outage case where head is also non-trivial.
        allow_single_overflow=True,
        # No shared overflow-persistence helper exists yet in _hooklib.py
        # (only the tripwire hook's own bespoke, hook-specific writer) --
        # cut content is dropped with a "M cut" count and no "-- see
        # <path>" pointer. A shared overflow-writer helper is a clean
        # fast-follow, not built here.
        overflow_writer=None,
        kept_out=kept_out,
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": rendered,
        }
    }


# ---------------------------------------------------------------------------
# Fire records (#5259, part of #2652): one `engram.hook.start` when main() begins and exactly one
# `engram.hook.fire` from main()'s finally, so every exit the process itself reaches is timed (a kill
# leaves a start with no fire). Counts and flags only: no prompt, node or person content.
# Fail-soft: any failure here costs the records and nothing else. The stdin text is read ONCE, by
# _fire_begin, and handed to _main_impl; sys.stdin itself is left alone.
# ---------------------------------------------------------------------------
_FIRE_HOOK_NAME = "engram-surface-hook"
_SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FIRE = None  # this fire's record state (None outside main(), or when the emitter is unavailable)
_FIRE_FLAGS = None  # (reads, writes) as main() resolved them for this fire (None: not resolved yet)
_FIRE_RAW = None  # this fire's stdin text, read once by _fire_begin (None: _main_impl reads sys.stdin itself)


def _fire_note(**kwargs) -> None:
    if _FIRE is not None:
        _FIRE.update(kwargs)


def _exit_code_of(exc: SystemExit) -> int:
    """The process exit status a SystemExit means: None is 0, an int is itself, anything else is 1."""
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return int(code)
    return 1


def _fire_begin(flags, t0):
    global _FIRE_RAW
    raw = None
    try:
        raw = sys.stdin.read()
        _FIRE_RAW = raw  # sys.stdin itself is left alone: a caller may own it across fires
    except Exception:
        raw = None
    reads, writes = flags if flags is not None else (False, False)
    fire = {"emitter": None, "id": uuid.uuid4().hex, "flag_on": reads is True,
            "write_flag_on": writes is True, "t0": t0, "code": 1}
    # Each step has its own try: a failure in one costs only that step, never the start record.
    sid = "unknown"
    try:
        value = json.loads(raw).get("session_id") if raw else None  # a non-object payload raises here
        if isinstance(value, str) and _SAFE_SESSION_ID.match(value):
            sid = value
    except Exception:
        pass
    try:
        from engram_log_emitter import Emitter
        fire["emitter"] = Emitter.init(session_id=sid, transcript_path="")
        fire["emitter"].emit(
            event_type="engram.hook.start", level=1,
            data={"hook_name": _FIRE_HOOK_NAME, "fire_id": fire["id"], "flag_on": fire["flag_on"],
                  "write_flag_on": fire["write_flag_on"]},
            site="surface-hook.hook_start")
    except Exception:
        pass
    return fire


def _fire_end(fire) -> None:
    if fire is None or fire["emitter"] is None:
        return
    try:
        fire["emitter"].emit(
            event_type="engram.hook.fire", level=1,
            data={"hook_name": _FIRE_HOOK_NAME, "hook_type": "UserPromptSubmit", "fire_id": fire["id"],
                  "duration_ms": int((time.perf_counter() - fire["t0"]) * 1000), "exit_code": fire["code"],
                  "flag_on": fire["flag_on"], "write_flag_on": fire["write_flag_on"]},
            site="surface-hook.hook_fire")
    except Exception:
        pass


def main():
    """One fire. The owner state (#3821) lives for exactly this call: set by `_main_impl` and
    reset here on every way out, so a later standalone caller of a site is never left reading
    through a stale shim. The two owner flags are read ONCE per fire, here (#5259); the start record
    and _main_impl share them. The fire record is written from the finally, so it also covers
    sys.exit(n) and an escaping exception."""
    global _OWNER_RUN
    global _MOMENT_CURSOR_UNAVAILABLE_SEEN
    global _FIRE, _FIRE_FLAGS, _FIRE_RAW
    _t0 = time.perf_counter()
    _MOMENT_CURSOR_UNAVAILABLE_SEEN = False
    try:
        _FIRE_FLAGS = (_owner_reads_enabled(), _owner_writes_enabled())
    except Exception:
        _FIRE_FLAGS = None  # _new_owner_run then reads them itself, exactly as it always did
    _FIRE = _fire_begin(_FIRE_FLAGS, _t0)
    try:
        _main_impl()
    except SystemExit as exc:
        _fire_note(code=_exit_code_of(exc))
        raise
    else:
        _fire_note(code=0)
    finally:
        _fire_end(_FIRE)
        _OWNER_RUN = None
        _MOMENT_CURSOR_UNAVAILABLE_SEEN = False
        _FIRE = None
        _FIRE_FLAGS = None
        _FIRE_RAW = None


def _main_impl():
    global _OWNER_RUN
    # alpha #2574 WS3: `reached` -- unconditional, before any guard/early
    # return/exit in this function.
    write_telemetry_record(manifest_id=_MAIN_MANIFEST_ID, event_type="engram.telemetry.reached", fields={})

    try:
        hook_input = json.loads(_FIRE_RAW) if _FIRE_RAW is not None else json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        sys.exit(1)

    prompt = whole_characters(hook_input.get("prompt", "")).strip()  # #5462: a client can cut inside an emoji
    if not prompt or prompt.startswith("/") or prompt.startswith("!"):
        print(json.dumps({}))
        sys.exit(0)

    # #3821: the owner state of THIS fire (the flag is read once, only through flag_on). Flag
    # OFF: {"on": False}, every site on its direct path.
    _OWNER_RUN = _new_owner_run()

    # #3613: producers wrap the meaningful text of a notification in an
    # ENGRAM marker; the recall QUERY is built from that text only. `prompt`
    # stays the raw text for everything that is not the recall query
    # (telemetry, counters, loop-wake detection, keyword-pattern fallback).
    #   none   -> recall_query is prompt (identical object): unchanged behaviour
    #   marked -> recall_query is the extracted span text
    #   empty  -> the recall stage is skipped; every other output still runs
    try:
        _recall_state, recall_query = marker_recall_query(prompt)
    except Exception:
        _recall_state, recall_query = "none", prompt
    _recall_skipped = _recall_state == "empty"

    # Increment prompt counter
    counter = read_prompt_counter()
    counter["prompts_since_compaction"] = counter.get("prompts_since_compaction", 0) + 1
    write_prompt_counter(counter)

    # Auto-surface prepending gate (alpha #177 area 1, IDF refinement).
    # If prompt lacks self-anchoring keywords, prepend last K chars of the
    # prev assistant response to give the SEMANTIC query topic context.
    # FTS still uses the raw prompt alone (not polluted).
    # Falls back gracefully: if no prev response or read fails, embed_query
    # stays None and daemon defaults to query.
    _as_cfg = _get_auto_surface_config()
    embed_query: str | None = None
    conn = None
    try:
        if _recall_skipped:
            # No recall query this prompt: nothing to prepend context to.
            should_prepend = False
        elif _as_cfg["idf_gate_enabled"]:
            # IDF-based gate: open a read-only DB connection for keyword lookup.
            # extract_keywords doesn't use sqlite-vec, so skip the extension load.
            # #3821 (row 4): flag ON, the fire's shared owner connection stands in (never
            # closed here: it belongs to the whole fire).
            conn = _owner_conn() if _owner_active() else connect_regular_ro(KNOWLEDGE_DB_PATH)
            should_prepend = _should_prepend(recall_query, conn, _as_cfg)
        else:
            # Feature flag off — legacy char-length heuristic.
            should_prepend = len(recall_query) < _as_cfg["short_prompt_threshold_chars"]

        if should_prepend:
            prev_tail = _read_prev_assistant_tail(
                hook_input.get("transcript_path"),
                _as_cfg["prev_response_tail_chars"],
            )
            if prev_tail:
                embed_query = f"{whole_characters(prev_tail)}\n\n{recall_query}"
    except Exception as exc:
        # Any unexpected failure in gate logic must not break the hook.
        # Degrade to no-prepend (embed_query stays None). #3821: an unimportable owner client
        # (raised by _owner_conn above) is recorded for the loud owner line.
        _record_owner_failure("_should_prepend", exc)
        embed_query = None
    finally:
        if conn is not None and not _owner_active():
            conn.close()

    # Try daemon first (fast, semantic), fall back to FTS-only
    used_daemon = False
    _daemon_t0 = time.perf_counter()
    # Empty marker (#3613): no recall query at all. `result` stays None and
    # `used_daemon` False, but the daemon-down warning below is gated on
    # `_recall_skipped` so this is not misreported as an outage.
    result = None if _recall_skipped else query_daemon(recall_query, embed_query=embed_query)
    # #5463: the daemon answered that the recall was refused (or failed). That is not an answer about the graph.
    # A fallback that is refused too leaves `result` None; only after NO answer is it named (fallback_refusal).
    refusal, _fallback_ran, fallback_refusal = None, False, None
    if isinstance(result, DaemonRefusal):
        refusal, result = result, None
    if _recall_skipped:
        pass
    elif refusal is not None:
        # The server has just refused this read, and the fallback would ask through the same route. A failed
        # call (kind `error`) follows the rule of a missing answer.
        if refusal.kind == "error" and not _owner_active():
            _fallback_ran = True
            result = query_fts_fallback(recall_query)
            if isinstance(result, DaemonRefusal):
                result = None  # the first refusal's line stands
    elif result is not None:
        used_daemon = True
    else:
        # FTS-only fallback path. We intentionally do NOT forward embed_query
        # here — this path explicitly disables semantic search (semantic=False
        # inside query_fts_fallback), and FTS keyword matching has always used
        # the raw prompt. Prepending prev-response-tail to a keyword search
        # would pollute results with arbitrary prior-context tokens — exactly
        # what the design intentionally avoided in the daemon path.
        # #3821 (row 7): with the owner flag ON this path is NOT TAKEN -- it runs the server
        # runtime inside the hook (the #3741 class), a degraded read of the store (design
        # 5.5). `result` stays None: the daemon-down notice below is the existing, honest
        # signal, and no recall block is rendered.
        # Telemetry caveat: `fallback_to_fts` below is `not used_daemon`, so it still reads True
        # when the daemon is down with the flag ON although the fallback is NOT taken here; read
        # it as "the daemon did not answer", not "FTS ran". (Kept as is: flag-OFF telemetry must
        # stay byte-identical.)
        if not _owner_active():
            result = query_fts_fallback(recall_query)
            if isinstance(result, DaemonRefusal):
                fallback_refusal, result = result, None
    _daemon_latency_ms = int((time.perf_counter() - _daemon_t0) * 1000)

    # Emit engram.surface.fire event for the structured event log.
    # See alpha #175.
    # Failure-mode contract: emitter.emit NEVER raises; if init fails or
    # the import itself fails, we degrade silently to a no-op.
    #
    # alpha #2574 WS3: construction (import + Emitter.init) is narrowed to
    # its own try/except so an INIT_FAILED outcome is recordable and
    # distinct from an ordinary DROPPED emit (docs/internal/2574-telemetry-design.md
    # §1/§5) -- the matched-ids extraction below is data prep, not
    # construction, so it sits outside the narrowed try.
    _emitter = None
    try:
        from engram_log_emitter import Emitter
        _emitter = Emitter.init(
            session_id=hook_input.get("session_id", "unknown"),
            transcript_path=hook_input.get("transcript_path", ""),
        )
    except Exception:
        write_telemetry_record(
            manifest_id=_SURFACE_FIRE_SITE,
            event_type="engram.surface.fire",
            fields={"outcome": "init_failed"},
        )

    if _emitter is not None and not _recall_skipped:
        _surface_matched = result.get("matched_ids", []) if result else []
        _data = {
            "prompt_len_chars": len(prompt),
            "matched_ids": _surface_matched[:10],
            "matched_ids_count": len(_surface_matched),
            "daemon_latency_ms": _daemon_latency_ms,
            "fallback_to_fts": (not used_daemon),
            "daemon_returned_none": (result is None),
            # Richer scoring intermediates (candidates_considered_count,
            # composite scores, etc.) require server.py-side instrumentation
            # — Phase 3 fairy F1 scope per DESIGN.md §4.1.
        }
        if refusal is not None:  # #5463
            _data.update(fallback_to_fts=_fallback_ran, daemon_returned_none=False,
                         recall_refused=f"{refusal.kind}:{refusal.reason}")
        elif fallback_refusal is not None:  # #5463: the daemon gave no answer, so no `recall_refused`
            _data["fallback_refused"] = f"{fallback_refusal.kind}:{fallback_refusal.reason}"
        _uid = _emitter.emit(
            event_type="engram.surface.fire",
            level=1,
            data=_data,
            site="surface-hook.surface_fire",
        )
        write_telemetry_record(
            manifest_id=_SURFACE_FIRE_SITE,
            event_type="engram.surface.fire",
            fields={"outcome": "delivered" if _uid is not None else "dropped"},
        )

    # Build context parts (engram-alpha#2863 WS2: split into head_blocks
    # (short, urgent, joined "\n\n") and body_blocks (ordered,
    # priority-first) so _assemble_response() below can route them through
    # emit_context() for a combined-budget bound -- see that function's
    # docstring and the WS2 spec's mapping table for which block goes
    # where. Preserves the exact existing if/elif branching for what fires
    # this prompt; only WHERE the resulting string goes has changed.
    head_blocks: list = []
    body_blocks: list = []
    _nudge_index = None  # #3621: index of the recall block in body_blocks, if any

    # Unified principle-trigger check (#1698 slice 2) — one registry, four
    # kinds (lesson/cornerstone/axiom/goal), replacing the separate
    # check_incident_tripwire + check_cornerstone_anchor calls.
    matched_ids = result.get("matched_ids", []) if result else []
    _principle_unknown: list = []  # #3521 row 7: rendered below with the other probes
    _principle_state_unknown: list = []  # #3521 row 40: own probe key
    principle_triggers, _principle_rendered = check_principle_triggers_full(
        matched_ids, counter["prompts_since_compaction"], _principle_unknown,
        _principle_state_unknown,
    )
    if not principle_triggers:
        # Preserve the semantic-keyword fallback for lessons specifically --
        # this is independent of the incident-index match and must survive
        # unification unchanged (design doc doesn't mention it; it's Locus-3
        # semantic-content matching, orthogonal to the trigger registry).
        principle_triggers = check_error_patterns(prompt)
        _principle_rendered = []  # keyword fallback has no registry firing to emit telemetry for
    if principle_triggers:
        body_blocks.append(principle_triggers)

    # #1698 slice 3 §1.3 — engram.trigger.fire telemetry, one emission per
    # rendered principle firing. Call-site placement (spec's preferred
    # option): reuses the `_emitter` singleton already initialized above
    # (Emitter.init is documented idempotent, but reusing avoids a second
    # construction) and keeps check_principle_triggers_full a pure
    # (matched_ids, prompt_count) -> (text, rendered) function with no
    # hook_input/session_id threading of its own.
    if _principle_rendered:
        # alpha #2574 WS3: construction (import + Emitter.init) is narrowed
        # to its own try/except so an INIT_FAILED outcome is recordable and
        # distinct from an ordinary DROPPED emit
        # (docs/internal/2574-telemetry-design.md §1/§5). This is the decisive case
        # §1 names: the `for _kind, _pid, _entry, _mid in _principle_rendered`
        # unpack used to sit INSIDE the same wide try as construction, so an
        # unpack ValueError after a successful emit reported INIT-FAILED for
        # a site that was actually delivering. The loop now sits outside the
        # narrowed try; each iteration's emit is its own outcome row.
        _emitter3 = None
        try:
            from engram_log_emitter import Emitter
            _emitter3 = Emitter.init(
                session_id=hook_input.get("session_id", "unknown"),
                transcript_path=hook_input.get("transcript_path", ""),
            )
        except Exception:
            write_telemetry_record(
                manifest_id=_TRIGGER_FIRE_SITE,
                event_type="engram.trigger.fire",
                fields={"outcome": "init_failed"},
            )

        if _emitter3 is not None:
            # This loop is now outside the narrowed construction-try (WS3):
            # a malformed `_principle_rendered` entry (a producer bug, not a
            # telemetry failure) will raise uncaught here rather than being
            # silently swallowed as before -- see the PR body's own note on
            # this behavior change. `_principle_rendered` is currently always
            # well-formed 4-tuples from `check_principle_triggers_full`.
            for _kind, _pid, _entry, _mid in _principle_rendered:
                _uid = _emitter3.emit(
                    event_type="engram.trigger.fire",
                    level=1,
                    data={
                        "principle_id": _pid,
                        "kind": _kind,
                        "trigger_id": _mid,
                        "prompt_seq": counter["prompts_since_compaction"],
                    },
                    site="surface-hook.trigger_fire",
                )
                write_telemetry_record(
                    manifest_id=_TRIGGER_FIRE_SITE,
                    event_type="engram.trigger.fire",
                    fields={"outcome": "delivered" if _uid is not None else "dropped"},
                )

    # #5453: the daemon answered, but the semantic search behind its answer failed.
    if used_daemon and "semantic_search" in result:
        head_blocks.append("\u26a0\ufe0f Semantic search failed for this prompt; only keywords were searched.")

    # Warn if daemon is down (semantic search degraded).
    # Distinguish a cold-start warmup (recent launch attempt) from a
    # genuinely-down daemon. The daemon writes its PID + binds its socket
    # only AFTER the ~7s model load, so during warmup neither exists; the
    # start script stamps daemon-launch-attempt at launch, before warmup.
    if refusal is not None:
        # #5463: the daemon replied, so no warm-up line, no relaunch and no "did not answer". A typed refusal
        # comes from a healthy daemon; for a failed call that is not known, so no advice against a restart.
        _verb = "failed" if refusal.kind == "error" else "was refused"
        if refusal.kind != "error":
            _advice = "The recall daemon answered, so do not relaunch it."
        else:
            _advice = "The recall daemon's log may name the error."
            if result is not None:  # only the keyword fallback can have filled it
                _advice = ("A keyword-only search was used instead; it can miss what recall would find. "
                           + _advice)
        head_blocks.append(
            f"[ENGRAM: recall {_verb} for this prompt (reason: {refusal.reason}). This does NOT mean the graph "
            f"has nothing on it: call engram_query yourself later if it matters. {_advice}]"
        )
    elif not used_daemon and not _recall_skipped:
        user_name = get_user_name()
        # Resolve the daemon script path relative to this hook's own location.
        # Works for both install paths:
        #   - Scatter: hook is at ~/.engram/hooks/engram-surface-hook.py (under $ENGRAM_HOME)
        #     → daemon at ~/.engram/hooks/start-engram-daemon.sh (under $ENGRAM_HOME)
        #   - Plugin: hook is at ${plugin}/hooks/engram-surface-hook.py
        #     → daemon at ${plugin}/hooks/start-engram-daemon.sh
        # Without this, the recovery path would point at ~/.engram/hooks/ (under $ENGRAM_HOME)
        # which doesn't exist in plugin installs.
        daemon_script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "start-engram-daemon.sh",
        )
        # #4401: a socket path over the AF_UNIX limit can never bind, so say so
        # before the warm-up branch (a fresh launch stamp must not mask it) and
        # request no relaunch (it cannot succeed). "unknown" (helper not
        # importable) skips the quiet warm-up line and falls to the louder ones.
        _sock_state, _sock_reason = _surface_socket_check()
        warming_up = False
        try:
            if _sock_state != "ok":
                raise RuntimeError("socket check not ok: no warm-up line")
            marker = os.path.join(ENGRAM_HOME, "daemon-launch-attempt")
            with open_regular_text(marker) as _f:
                launched_at = int(_f.read().strip())
            if 0 <= (int(time.time()) - launched_at) < _DAEMON_WARMUP_WINDOW_SECONDS:
                warming_up = True
        except Exception:
            warming_up = False   # fail-safe: when in doubt, the louder CRITICAL
        if _sock_state == "too_long":
            head_blocks.append(f"[⚠️ ENGRAM: surface daemon cannot start: {_sock_reason}]")
        elif warming_up:
            head_blocks.append(
                f"[ENGRAM: surface daemon warming up (cold model load) — "
                f"semantic recall resumes in a few seconds; ranking is "
                f"lexical-only meanwhile. No action needed unless this "
                f"persists past the next prompt.]"
            )
        else:
            # Check for idle-shutdown tombstone (#1260): daemon exited as intended
            # after idle-timeout. The tombstone changes only the wording below.
            _idle_tombstone = os.path.join(ENGRAM_HOME, "daemon-idle-shutdown")
            _is_idle_shutdown = False
            try:
                with open_regular_text(_idle_tombstone) as _tf:
                    _shutdown_at = int(_tf.read().strip())
                # Valid for up to 48h (2 idle-timeout cycles); stale after that.
                if 0 <= (int(time.time()) - _shutdown_at) <= 172800:
                    _is_idle_shutdown = True
            except Exception:
                pass
            # #4261: nothing relaunches an idle-shutdown daemon between
            # SessionStarts (a long-open session never sees one), so this hook
            # requests a relaunch itself: detached, fire-and-forget, never
            # raising into the prompt. No second stamp file: the launcher stamps
            # daemon-launch-attempt only when it actually launches, and the
            # warm-up check above then suppresses re-spawns for the window. On a
            # SUPERVISED seat whose daemon is down the launcher declines and
            # writes no stamp, so this hook spawns it once per prompt until the
            # supervisor brings the daemon back. That is acceptable: the
            # launcher no-ops there.
            _spawn_error = None
            try:
                _spawn_daemon_relaunch(daemon_script)
            except Exception as _spawn_exc:
                _spawn_error = type(_spawn_exc).__name__
            if _spawn_error is None:
                _why = "idle shutdown recorded" if _is_idle_shutdown else "no idle-shutdown record"
                head_blocks.append(
                    f"[ENGRAM: surface daemon did not answer this prompt ({_why}); a relaunch was "
                    f"requested on this prompt (the launcher defers to a "
                    f"supervisor if one owns the daemon). Semantic recall should "
                    f"resume within a few prompts; lexical-only until then. If "
                    f"this line repeats past the next few prompts: "
                    f"bash {daemon_script}]"
                )
            else:
                head_blocks.append(
                    f"[⚠️ ENGRAM CRITICAL — surface daemon offline; semantic recall "
                    f"DISABLED, ranking degraded to lexical-only. Notify {user_name} "
                    f"immediately — recall quality is severely impaired. "
                    f"Recovery: bash {daemon_script} — then re-check the socket. "
                    f"If this warning persists after re-launching, it is NOT a "
                    f"cold-start race: something on this machine is conflicting with "
                    f"the daemon (port already bound, permissions, or resource "
                    f"limits) — investigate the root cause before continuing, don't "
                    f"just re-launch. Automatic relaunch failed: {_spawn_error}.]"
                )
        if fallback_refusal is not None:  # #5463: the lines above say "lexical-only", and none ran
            _verb = "failed" if fallback_refusal.kind == "error" else "was refused"
            head_blocks.append(
                f"[ENGRAM: the keyword search used in its place {_verb} too (reason: {fallback_refusal.reason}). "
                f"This does NOT mean the graph has nothing on it.]"
            )

    # MCP write-tool liveness check — deferred from SessionStart to here
    # (UserPromptSubmit) because SessionStart fires before the new server writes
    # its marker (cold-start race). NOTE: "by the first user prompt the server
    # has written its marker" is NOT guaranteed — on a cold start the new server
    # may still be initializing (heavy imports) when the first prompt arrives, so
    # the marker can still hold the previous session's dead PID with no live
    # server.py detectable yet. That case is indistinguishable from a real outage
    # by this check alone, so the warning below is worded to surface both
    # possibilities and point at a reality-test rather than alarming unconditionally.
    # #3521: probes that could not measure return None (UNKNOWN). Each renders
    # one bounded, rate-limited line; the stamp that starts the window is
    # written only after the response carrying the line has been printed.
    probe_stamps_pending: list = []
    write_ok, write_reason = _check_mcp_write_tool_marker(ENGRAM_HOME)
    if write_ok is None:
        _line = _probe_unknown_notice(
            probe_stamps_pending, "mcp-write-marker", "MCP write-tool marker",
            "write-tool liveness not confirmed", write_reason,
        )
        if _line:
            head_blocks.append(_line)
    elif write_ok is False:
        head_blocks.append(
            f"⚠️  ENGRAM substrate health:\n"
            f"  MCP write-tool liveness: UNCONFIRMED ({write_reason})\n"
            f"  → Marker PID is dead and no live server.py was found for this seat. "
            f"This is either the cold-start race (the first prompt of a fresh "
            f"session can arrive before the new server writes its marker — it "
            f"self-resolves on the next prompt) or a real outage. Verify with a "
            f"read-only MCP tool call (e.g. engram_stats) before acting; if the "
            f"call fails or this warning persists across prompts, ENGRAM write "
            f"calls will fail silently — restart the MCP server."
        )
    elif write_reason:
        # Healthy, but not silent: the secondary pgrep check offset a dead
        # marker PID (a genuine duplicate-launch signal, not noise) — per
        # PR #1839's colleague review: a suppressed condition must
        # still surface informationally or the next real incident goes
        # unnoticed the way #1772 almost did.
        head_blocks.append(
            f"ℹ️  ENGRAM substrate health: MCP write-tool liveness OK ({write_reason})."
        )

    # DB liveness check — detects when the surface daemon serves stale
    # in-memory cache nodes while the SQLite file itself is inaccessible
    # (WAL failure, disk I/O error, corruption). See #1218 / #786.
    db_ok, db_reason = _check_db_liveness(KNOWLEDGE_DB_PATH)
    # #3821 (row 6), flag ON: a failed PING is an OWNER failure, reported by the one loud owner
    # line below; the "check disk health / WAL" text would blame the wrong thing, so that block
    # stays suppressed for it. A ping that answered with the STORE READ failing is the opposite:
    # the owner is fine and the store is what to check, so it gets its own distinct block that
    # keeps the disk-health / WAL advice (and points the restart at the owner).
    if not db_ok and _owner_active():
        if (_OWNER_RUN or {}).get("liveness_stage") == _LIVENESS_STORE_UNREADABLE:
            _skew = (_OWNER_RUN or {}).get("liveness_skew")
            if _skew == _SKEW_VERSION:
                # a BUILD condition: the disk-health / WAL advice cannot help
                head_blocks.append(
                    f"⚠️  ENGRAM substrate health:\n"
                    f"  DB liveness: FAILED (the engramd owner is up but its build does not know this read: version skew)\n"
                    f"  → Reads through the owner may fail. Surface nodes above may be stale pre-failure cache.\n"
                    f"  Recovery: redeploy / restart the engramd owner so it matches this plugin."
                )
            elif _skew == _SKEW_SCHEMA:
                head_blocks.append(
                    f"⚠️  ENGRAM substrate health:\n"
                    f"  DB liveness: FAILED (the engramd owner is up but dropped this read at load: the store lacks something it needs)\n"
                    f"  → Reads through the owner may fail. Surface nodes above may be stale pre-failure cache.\n"
                    f"  Recovery: migrate the store to the schema this plugin expects, then restart the engramd owner."
                )
            else:
                head_blocks.append(
                    f"⚠️  ENGRAM substrate health:\n"
                    f"  DB liveness: FAILED (the engramd owner is up but the store is unreadable: {_sanitize_owner_text(db_reason.rsplit(': ', 1)[-1], 40)})\n"
                    f"  → Reads through the owner will fail. Surface nodes above may be stale pre-failure cache.\n"
                    f"  Recovery: check disk health / WAL integrity of knowledge.db, then restart the engramd owner."
                )
    elif not db_ok:
        head_blocks.append(
            f"⚠️  ENGRAM substrate health:\n"
            f"  DB liveness: FAILED ({db_reason})\n"
            f"  → MCP tool calls will fail. Surface nodes above may be stale pre-failure cache.\n"
            f"  Recovery: check disk health / WAL integrity, then restart the MCP server."
        )

    # Embedding restore-completeness flag (#3075 C5 round 2, Borges's design
    # ruling) — surfaced every prompt until cleared. This is the load-bearing
    # channel for "fail loud": a stderr print nobody reads (round 1) is
    # replaced by a durable flag the hooks re-check on every prompt.
    embed_restore_ok, embed_restore_msg = _check_embedding_restore_flag(KNOWLEDGE_DB_PATH)
    if embed_restore_ok is None:
        _line = _probe_unknown_notice(
            probe_stamps_pending, "embedding-restore", "embedding-restore",
            "recall may be degraded", embed_restore_msg,
        )
        if _line:
            head_blocks.append(_line)
    elif embed_restore_ok is False:
        head_blocks.append(f"⚠️  {embed_restore_msg}")

    # #3521 row 7: a registry that could not be read or used is UNKNOWN, not
    # "no principle fired". Same render + stamp path as the probes above.
    if _principle_unknown:
        _line = _probe_unknown_notice(
            probe_stamps_pending, "principle-triggers", "principle triggers",
            "trigger nudges skipped this prompt", _principle_unknown[0],
        )
        if _line:
            head_blocks.append(_line)

    # #3521 row 40: a corrupt / unreadable cooldown STATE file is UNKNOWN too
    # (own probe key). The suffix is cut to 60 chars by probe_unknown_line, so
    # both wordings fit whole.
    if _principle_state_unknown:
        _rec = _principle_state_unknown[0]
        _line = _probe_unknown_notice(
            probe_stamps_pending, "principle-trigger-state", "principle cooldown",
            "cooldown reset; kept as principle-trigger-state.json.corrupt"
            if _rec.get("moved_to") else "cooldowns ignored this prompt",
            _rec.get("reason"),
        )
        if _line:
            head_blocks.append(_line)

    # Attached-pack surfacing — queried AFTER own-graph result, guarded
    # fail-open so any pack error never breaks the hook.
    pack_results: list[dict] = []
    try:
        if not _recall_skipped:
            pack_results = _query_attached_packs(recall_query)
    except Exception:
        pack_results = []

    # ENGRAM recall nudge
    # _render_stats stays {} unless format_nudge actually runs (result is
    # not None) — see the engram.surface.render_size emission below, which
    # gates on this dict being non-empty.
    _render_stats: dict = {}
    _route_out: dict = {}
    if result is not None:
        # #3613 live in-context exclusion: the resolver is built BEFORE this
        # fire's shown-record line is appended (below), and only when the
        # kill switch (`recall_in_context_exclusion.enabled`, default off) is
        # on. None => format_nudge renders exactly as before.
        _in_context_resolver = None
        try:
            if in_context_exclusion_enabled(os.path.dirname(CONFIG_PATH)):
                if _owner_active():
                    # #3821 (row 5): the focused-ids read goes through the owner (U8's
                    # read_conn), never a direct open; no connection -> no resolver.
                    _build, _rc = _focused_read_conn()
                    if _build:
                        _in_context_resolver = build_exclusion_resolver(
                            hook_input, read_conn=_rc,
                            on_failure=lambda _e: _record_owner_failure("_focused_ids", _e))
                else:
                    _in_context_resolver = build_exclusion_resolver(hook_input)
        except Exception:
            _in_context_resolver = None
        nudge = format_nudge(
            result,
            pack_results=pack_results,
            session_id=hook_input.get("session_id", "unknown"),
            stats=_render_stats,
            route_out=_route_out,
            in_context_resolver=_in_context_resolver,
        )
        if nudge:
            _nudge_index = len(body_blocks)  # #3621: where the recall block sits
            body_blocks.append(nudge)
        elif pack_results:
            # Own-graph returned 0 matches (match_count=0) but we have pack hits
            # — surface them as a standalone mini-nudge. #5463: a recall that was refused
            # or failed did not return 0 matches, whatever the fallback found.
            body_blocks.append(_packs_only_block(
                "own-graph unavailable" if refusal is not None else "0 own-graph nodes match", pack_results))
    elif pack_results:
        # Own-graph query failed entirely (result is None) but we have pack hits.
        body_blocks.append(_packs_only_block("own-graph unavailable", pack_results))

    # Emit engram.surface.render_size event for the structured event log
    # (recall-triggering blueprint §3-P4, issue #1692). Mirrors the
    # engram.surface.fire emission above: same Emitter singleton (idempotent
    # re-init), same best-effort/never-raise failure-mode contract. Only
    # fires when format_nudge actually ran (_render_stats non-empty) — see
    # its out-parameter docstring for why an untouched {} means "skipped".
    if _render_stats:
        # alpha #2574 WS3: construction (import + Emitter.init) is narrowed
        # to its own try/except so an INIT_FAILED outcome is recordable and
        # distinct from an ordinary DROPPED emit
        # (docs/internal/2574-telemetry-design.md §1/§5).
        _emitter2 = None
        try:
            from engram_log_emitter import Emitter
            _emitter2 = Emitter.init(
                session_id=hook_input.get("session_id", "unknown"),
                transcript_path=hook_input.get("transcript_path", ""),
            )
        except Exception:
            write_telemetry_record(
                manifest_id=_RENDER_SIZE_SITE,
                event_type="engram.surface.render_size",
                fields={"outcome": "init_failed"},
            )

        if _emitter2 is not None:
            _uid = _emitter2.emit(
                event_type="engram.surface.render_size",
                level=1,
                data=dict(_render_stats),
                site="surface-hook.render_size",
            )
            write_telemetry_record(
                manifest_id=_RENDER_SIZE_SITE,
                event_type="engram.surface.render_size",
                fields={"outcome": "delivered" if _uid is not None else "dropped"},
            )

    # Write reminder (from Stop hook)
    write_reminder = check_write_reminder()
    if write_reminder:
        body_blocks.append(write_reminder)

    # Tool-call repair notification (from PreToolUse repair hook)
    repair_notice = check_repair_marker()
    if repair_notice:
        body_blocks.append(repair_notice)

    # Nap-compaction backstop refusal (#4350): once per refused attempt, in the HEAD (the part
    # emit_context keeps first). The stamp is written after the render, only if the line is in it.
    nap_refusal, nap_refusal_pair = check_nap_backstop_refusal(hook_input.get("session_id"))
    if nap_refusal:
        head_blocks.append(nap_refusal)

    # Feeling-nudge (post-compact wake-up). Read-only — does NOT clear the
    # marker; only engram_report_feeling clears it.
    feeling_nudge = check_feeling_nudge_marker()
    if feeling_nudge:
        body_blocks.append(feeling_nudge)

    # Warm-restart briefing pointer (first prompt after compaction only).
    # Delivered as a pointer, not full injection — the agent discovers and
    # chooses to read the note, like Lucy finding Henry's journal.
    warm_briefing = check_warm_briefing(counter["prompts_since_compaction"])
    if warm_briefing:
        body_blocks.append(warm_briefing)

    # Nap warning (if approaching compaction) — uses JSONL-based context tracker
    try:
        sys.path.insert(0, HOOK_DIR)
        from context_tracker import estimate_usage, format_drowsiness
        # #140: thread session_id + transcript_path from this hook's stdin
        # so drowsiness reads THIS session's per-session marker, not a
        # single shared global marker that other sessions could clobber.
        usage = estimate_usage(
            transcript_path=hook_input.get("transcript_path"),
            session_id=hook_input.get("session_id"),
        )
        if usage:
            # #5368: the banner asks whose loop the marker is, so it gets the payload's id.
            nap_warning = format_drowsiness(usage, session_id=hook_input.get("session_id"))
            if nap_warning:
                body_blocks.append(nap_warning)
    except ImportError:
        # Fallback to prompt count if context tracker not available
        nap_warning = format_nap_warning(counter["prompts_since_compaction"])
        if nap_warning:
            body_blocks.append(nap_warning)

    _record_shown = False  # #3621: set True where the old append used to run
    # Route ledger (#3458 A): one line per fire when the probe is live for
    # this session (opt-in by presence, fail-open -- see _hooklib). `query` is
    # the text sent to the daemon/FTS (the recall query; embed_query, when set,
    # only widens the semantic side and is recorded separately). It is recorded
    # whole: the daemon and the FTS fallback cut very long text (#5297).
    if not _recall_skipped:  # empty marker: no recall ran, nothing to record
        # #3821 (row 5): the ledger builds its own in-context resolver when the probe is live for
        # this session -- the same `_focused_ids` read, through the owner when the flag is ON
        # (without it this is the second direct open of a flag-ON fire, U8's hole).
        _ledger_kw, _ledger_build = {}, True
        if _owner_active():
            _ledger_build, _rc = _focused_read_conn()
            _ledger_kw = {"read_conn": _rc, "on_failure": lambda _e: _record_owner_failure("_focused_ids", _e)}
        if _ledger_build:  # False only for an unimportable owner client (recorded): never a direct open
            write_route_ledger(
                "prompt_surface", hook_input.get("session_id"), prompt_fire_key(prompt),
                recall_query, result, _route_out.get("shown", []), _route_out.get("cut_reasons", {}),
                source=("daemon" if used_daemon
                        else "refused" if refusal is not None and not _fallback_ran else "fallback"),
                extra={"embed_query": embed_query} if embed_query is not None else None,
                payload=hook_input,
                **_ledger_kw,
            )
        # #3613 S1 / #3621: the shown record is written below, after the response
        # was printed, once we know whether the recall block survived emit_context's
        # final cut. (Still after the in-context resolver was built above.)
        _record_shown = True

    # #5368: a loop wake in a session that is certainly not the marker's owner is told so, in the
    # HEAD (the part the final cut keeps first). Also on the empty-marker path, which every real
    # loop prompt takes. Presence first, so a dangling link stays "no marker". Fail-open.
    try:
        _loop_marker = os.path.join(ENGRAM_HOME, "loop-mode.json")
        if os.path.exists(_loop_marker):
            from _hooklib import another_sessions_loop
            _found = another_sessions_loop(ENGRAM_HOME, _loop_marker, hook_input.get("session_id"))
            if _found:
                from tools.loop_prompt import is_loop_wake  # beside engram_loop_marker, on sys.path now
                if is_loop_wake(prompt):
                    head_blocks.insert(0, _found[0].other_session_line(_found[1], _found[2]))
    except Exception:
        pass

    # #3821: the owner-side line (a recorded owner failure, or a failed flag helper), at the head,
    # once per rate-limit window; the stamp is written below only after the response was printed.
    # Every read has run by now, so a failure at any of them is known here.
    _owner_notice, _owner_notice_key = _pending_owner_notice()
    if _owner_notice:
        head_blocks.insert(0, _owner_notice)
        probe_stamps_pending.append(_owner_notice_key)
    _write_owner_stderr_lines()

    _kept_blocks: list = []
    response = _assemble_response(head_blocks, body_blocks, _kept_blocks)
    print(json.dumps(response if response else {}))
    # #4350: stamp the refusal pair only now, and only if the rendered context really holds the line
    # (emit_context reports kept BODY indices only, so the head is checked on the output itself: the
    # line is one line, and the head is trimmed at line boundaries).
    if nap_refusal and nap_refusal in str(response.get("hookSpecificOutput", {}).get("additionalContext", "")):
        mark_nap_backstop_refusal_surfaced(nap_refusal_pair)
    # #3621: the ALL-OR-NOTHING shown record, written only now that the response
    # was printed (a print that raised never reaches this). The fire's shown ids
    # are recorded only if the recall block (body index `_nudge_index`) was
    # rendered IN FULL (`_kept_blocks`, from emit_context); otherwise nothing is
    # written.
    # Fail-open, same style as the probe-stamp handling below. (Inline, not a
    # helper: the read-scan root config lists every hook function.)
    if _record_shown:
        try:
            try:
                sys.stdout.flush()
            except Exception:
                pass
            _shown_ids = (
                _route_out.get("shown", [])
                if isinstance(_nudge_index, int) and _nudge_index in _kept_blocks
                else []
            )
            append_shown_record("prompt_surface", hook_input, _shown_ids)
        except Exception:
            pass
    if not response:
        sys.exit(0)

    if probe_stamps_pending:
        # #3521: the rate-limit window is consumed only once the response
        # carrying the line has been written out (mirrors #3504).
        try:
            sys.stdout.flush()
            for _probe in probe_stamps_pending:
                mark_probe_notice(ENGRAM_HOME, _probe)
        except Exception:
            pass
    sys.exit(0)


if __name__ == "__main__":
    main()
