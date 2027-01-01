"""ENGRAM event emitter — append-only structured event log.

Spec: alpha #175 (two-level logging architecture)
Tracking: alpha #175

This module is the single emit-side entry point for ENGRAM's append-only
event log. Hooks and server.py call Emitter.init() once per process and
emit() per interesting moment. Events are routed to per-session JSONL files
at ~/.engram/logs/sessions/<session_id> ($ENGRAM_HOME).l{1,2}.jsonl, partitioned by
privacy level (1 = stats-only / 2 = content, LOCAL ONLY).

Failure-mode contract (load-bearing): emit() NEVER raises into the caller.
All exceptions are caught, logged to stderr, and the event is dropped.
The emitter must not be a source of agent-impacting bugs.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from engram_home_resolver import engram_home_or_none
from engram_regular_io import open_regular_text, open_regular_text_append

# Module-level singleton — first init() call wins; subsequent calls return
# the existing instance bound to the same session context. This matches
# the "one emitter per process" semantics.
_EMITTER_INSTANCE: Optional["Emitter"] = None
_INIT_LOCK = threading.Lock()

# Turn-cache TTL: turn advances only at sleep, so refreshing from
# knowledge.db every emit() would be wasteful. Cache for 60s; lazy refresh.
_TURN_CACHE_TTL_SECONDS = 60

# Once-per-process warning sentinels for the durability path (alpha #2801).
# Two DISTINCT flags (not a shared one) -- the per-event fsync and the
# one-time directory fsync are different failure surfaces, and keeping them
# separate lets each condition be warned about at least once even if the
# other has already fired. Tests reset both between runs.
_FSYNC_WARNED: bool = False
_DIR_FSYNC_WARNED: bool = False


def _warn_fsync_once(stderr_fn, exc: OSError) -> None:
    """Warn once per process that a per-event fsync failed. The line was
    still written -- this is NOT a dropped event, just reduced durability."""
    global _FSYNC_WARNED
    if _FSYNC_WARNED:
        return
    _FSYNC_WARNED = True
    stderr_fn(f"fsync failed ({exc!r}); durability not guaranteed")


def _warn_dir_fsync_once(stderr_fn, exc: OSError) -> None:
    """Warn once per process that a directory fsync (on file creation)
    failed. Same not-a-drop rule as _warn_fsync_once, distinct flag."""
    global _DIR_FSYNC_WARNED
    if _DIR_FSYNC_WARNED:
        return
    _DIR_FSYNC_WARNED = True
    stderr_fn(f"directory fsync failed ({exc!r}); durability not guaranteed")

# The one definition of a session_id that may become part of a file name (#5467).
# Use it through is_safe_session_id(): fullmatch, so a trailing newline is refused.
_SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Once-per-process sentinel for the refusal line. Tests reset it between runs.
_UNSAFE_SESSION_ID_WARNED: bool = False


def is_safe_session_id(value: Any) -> bool:
    """True iff `value` is a str that is safe as part of a file name."""
    return isinstance(value, str) and _SAFE_SESSION_ID.fullmatch(value) is not None


def _shown_session_id(value: Any) -> str:
    """`value` for a stderr line: as it is when safe, else the repr of a bounded prefix."""
    if is_safe_session_id(value):
        return value
    if isinstance(value, str):
        return repr(value[:64])
    return f"<{type(value).__name__}>"


def _warn_unsafe_session_id_once(stderr_fn, session_id: Any) -> None:
    global _UNSAFE_SESSION_ID_WARNED
    if _UNSAFE_SESSION_ID_WARNED:
        return
    _UNSAFE_SESSION_ID_WARNED = True
    stderr_fn(
        f"session_id {_shown_session_id(session_id)} is not safe as a file name; "
        f"no session log is written"
    )


# Event-type namespace check. All event types must match engram.<domain>.<action>.
# Cheap regex equivalent without importing re — three dots required, all
# segments non-empty, starts with "engram.".
def _is_valid_event_type(et: str) -> bool:
    if not isinstance(et, str) or not et.startswith("engram."):
        return False
    parts = et.split(".")
    if len(parts) < 3:
        return False
    return all(parts)


class Emitter:
    """Append-only structured event emitter.

    Use Emitter.init() to construct or fetch the process singleton, then
    bind() to attach durable session context, then emit() per event.

    Thread-safety: emit() is safe to call from multiple threads. The
    underlying open-append-close per event is atomic on POSIX for line
    writes under PIPE_BUF (typically 4096 bytes); larger events use an
    OS-level lock.
    """

    def __init__(
        self,
        session_id: str,
        transcript_path: str,
        initial_turn: Optional[int],
        logs_dir: Optional[Path],
    ) -> None:
        # #3863 step 2 (the rulings: engram_home_resolver's docstring): this module is imported by hooks, so it
        # NEVER raises on a relative ENGRAM_HOME. `logs_dir=None` is the DISABLED emitter (init() builds it when
        # the home is refused): no directory, no file, every emit() returns None.
        self._disabled = logs_dir is None
        if logs_dir is None:
            logs_dir = Path(os.devnull)
        self.session_id = session_id
        self.transcript_path = transcript_path
        self.logs_dir = logs_dir
        self.sessions_dir = logs_dir / "sessions"
        self._bound_context: dict[str, Any] = {}
        self._write_lock = threading.Lock()
        self._engram_home = engram_home_or_none()
        if self._engram_home is None:
            self._disabled = True  # a refused home disables writes even if a logs_dir was passed
        if not self._disabled and not is_safe_session_id(session_id):
            self._disabled = True  # #5467: the id names the log files
            _warn_unsafe_session_id_once(self._stderr, session_id)
        if not self._disabled:
            try:
                self.sessions_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._stderr(f"could not create sessions dir {self.sessions_dir}: {exc}")
        # Seed turn cache. If caller passed an explicit initial_turn, honor
        # it; otherwise read from knowledge.db. Either way set cache time so
        # subsequent emits within TTL skip the db hit. Per DESIGN.md §5.
        if initial_turn is not None:
            self._turn = initial_turn
        else:
            self._turn = self._read_turn_from_db()
        self._turn_cached_at = time.time()

    @classmethod
    def init(
        cls,
        session_id: str,
        transcript_path: str,
        initial_turn: Optional[int] = None,
        logs_dir: Optional[Path] = None,
    ) -> "Emitter":
        """Idempotent: first call constructs, subsequent calls return same instance.

        If subsequent calls pass a DIFFERENT session_id, return the existing
        instance and log a warning — switching session mid-process is a bug.
        """
        global _EMITTER_INSTANCE
        with _INIT_LOCK:
            if _EMITTER_INSTANCE is None:
                if logs_dir is None:
                    engram_home = engram_home_or_none()
                    # None (a refused relative home) builds the disabled emitter: logs_dir stays None
                    logs_dir = None if engram_home is None else engram_home / "logs"
                _EMITTER_INSTANCE = cls(
                    session_id=session_id,
                    transcript_path=transcript_path,
                    initial_turn=initial_turn,
                    logs_dir=logs_dir,
                )
            elif _EMITTER_INSTANCE.session_id != session_id and (
                # two unsafe ids: the refusal line already said what there is to say
                is_safe_session_id(session_id) or is_safe_session_id(_EMITTER_INSTANCE.session_id)
            ):
                _EMITTER_INSTANCE._stderr(
                    f"init() called with session_id={_shown_session_id(session_id)} but instance "
                    f"already bound to {_shown_session_id(_EMITTER_INSTANCE.session_id)}; "
                    f"returning existing instance"
                )
            return _EMITTER_INSTANCE

    @classmethod
    def get(cls) -> Optional["Emitter"]:
        """Return the singleton if initialized, else None. Use for opportunistic emit."""
        return _EMITTER_INSTANCE

    def bind(self, **kwargs: Any) -> None:
        """Attach durable context that auto-merges into every subsequent event's `data`.

        Typical use at session start:
            emitter.bind(model_id="claude-opus-4-7[1m]")
        """
        self._bound_context.update(kwargs)

    def emit(
        self,
        event_type: str,
        level: int,
        data: dict[str, Any],
        tool_use_id: Optional[str] = None,
        parent_uuid: Optional[str] = None,
        site: Optional[str] = None,
    ) -> Optional[str]:
        """Emit one event. Returns the generated uuid for child-event linking, or None on failure.

        NEVER raises — caller code is never disrupted by emitter errors.

        ``site`` (alpha #2574 WS3): an optional literal call-site id, e.g.
        ``site="surface-hook.trigger_fire"``. Purely additive — default
        ``None``, no behavior change for any existing caller that omits it.
        It exists so ``tools/telemetry_manifest_gate.py``'s AST scan (which
        looks for a ``site="..."`` keyword literal at `emit`/
        `emit_if_initialized` call sites, per docs/internal/2574-telemetry-design.md
        §1/§4a) can find it directly at the call. It is NOT threaded into
        this module's own L1/L2 session-log JSONL schema (a different, older
        system — see this module's own docstring); a caller that wants the
        site attested in the telemetry store records it separately via
        ``engram_telemetry_store.write_telemetry_record(manifest_id=site,
        ...)``, which is WS3's job, not this module's.
        """
        if self._disabled:
            return None
        try:
            return self._emit_inner(event_type, level, data, tool_use_id, parent_uuid, site)
        except Exception as exc:
            self._stderr(f"emit({event_type}) FAILED: {exc!r}; event dropped")
            return None

    def _emit_inner(
        self,
        event_type: str,
        level: int,
        data: dict[str, Any],
        tool_use_id: Optional[str],
        parent_uuid: Optional[str],
        site: Optional[str] = None,
    ) -> Optional[str]:
        # `site` is accepted-and-currently-unused by this method's actual
        # write path (see `emit`'s own docstring for why) -- it exists on
        # this signature only so the parameter threads cleanly from `emit`
        # without needing a second private method shape. Referenced here
        # (a no-op) purely so linters don't flag it as unused.
        del site
        # Validate
        if not _is_valid_event_type(event_type):
            self._stderr(f"invalid event_type {event_type!r}; must be engram.<domain>.<action>")
            return None
        if level not in (1, 2):
            self._stderr(f"invalid level {level}; must be 1 or 2")
            return None
        if not isinstance(data, dict):
            self._stderr(f"data must be dict, got {type(data).__name__}")
            return None

        # Enrich. Capture `now` once and derive both seconds and milliseconds
        # from the SAME datetime object — a previous version called now() twice
        # and could produce a malformed timestamp at sub-second boundaries
        # (one second ahead of the milliseconds reading) per round-1 fairy review.
        _now = datetime.now(timezone.utc)
        event_uuid = str(_uuid.uuid4())
        ts = _now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{_now.microsecond // 1000:03d}Z"
        merged_data = {**self._bound_context, **data}
        event = {
            "ts": ts,
            "sessionId": self.session_id,
            "turn": self._current_turn(),
            "uuid": event_uuid,
            "parentUuid": parent_uuid,
            "event_type": event_type,
            "tool_use_id": tool_use_id,
            "level": level,
            "data": merged_data,
        }

        # Privacy-filter: route to l1 or l2 file by level (separate files,
        # structural enforcement — see DESIGN.md §2)
        target = self.sessions_dir / f"{self.session_id}.l{level}.jsonl"

        # Serialize (compact form for efficiency)
        line = json.dumps(event, separators=(",", ":"))

        # Append (atomic on POSIX for sub-PIPE_BUF line writes; explicit
        # lock for larger lines to avoid interleave from concurrent threads).
        #
        # fsync the fd before returning (alpha #2801): flush first so the
        # written bytes actually reach the fd, then fsync so they reach disk
        # before emit() reports success back to the caller. A failed fsync
        # is NOT a dropped event -- the line IS written -- so its OSError is
        # caught here (never allowed to propagate into emit()'s catch-all,
        # which would wrongly log "event dropped" and return None) and
        # warned about once per process, not once per event.
        with self._write_lock:
            file_existed = target.exists()
            with open_regular_text_append(target, encoding="utf-8") as f:
                f.write(line + "\n")
                # NOT wrapped in the not-a-drop carve-out below (round-1
                # review, PR #3168): a flush() failure means the bytes
                # plausibly never left the process, so it's routed to
                # emit()'s generic "event dropped" catch-all -- unlike a
                # post-write fsync failure, where the bytes are already out.
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError as exc:
                    _warn_fsync_once(self._stderr, exc)

            # If this append CREATED the file (first event of this session
            # and level), also fsync the parent directory once so the
            # directory ENTRY is durable too -- otherwise an unclean
            # shutdown can lose the whole file, not just its tail. Only
            # needed on the creating emit; every later append to the same
            # file is a no-op here.
            #
            # os.open(dir, O_RDONLY) + os.fsync + close is the POSIX
            # directory-fsync idiom (Linux/macOS). On Windows this raises
            # (no Windows-specific branch beyond that) -- treated the same
            # as any other fsync failure: warn once, continue.
            if not file_existed:
                try:
                    dir_fd = os.open(str(target.parent), os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError as exc:
                    _warn_dir_fsync_once(self._stderr, exc)

        return event_uuid

    def _current_turn(self) -> int:
        """Return cached turn, refreshing from knowledge.db if stale."""
        now = time.time()
        if now - self._turn_cached_at < _TURN_CACHE_TTL_SECONDS:
            return self._turn
        fresh = self._read_turn_from_db()
        if fresh is not None:
            self._turn = fresh
        self._turn_cached_at = now
        return self._turn

    def _read_turn_from_db(self) -> Optional[int]:
        """One-shot read of current_turn from ~/.engram/config.json ($ENGRAM_HOME) (mirrors
        server.py:_get_current_turn — config.json is the canonical source of
        truth for the turn counter, NOT the nodes table). Returns None on
        any failure."""
        if self._engram_home is None:
            return None
        try:
            config_path = self._engram_home / "config.json"
            if not config_path.exists():
                return None
            with open_regular_text(config_path, encoding="utf-8") as f:
                config = json.load(f)
            turn = config.get("memory", {}).get("current_turn")
            if turn is not None:
                return int(turn)
        except Exception as exc:
            self._stderr(f"turn read failed: {exc!r}")
        return None

    def _stderr(self, msg: str) -> None:
        """Failure logging — to stderr, never raise into caller."""
        try:
            print(f"[engram-emitter] {msg}", file=sys.stderr)
        except Exception:
            # Even stderr can fail (closed fd, etc.) — drop silently.
            pass


# Convenience function for opportunistic emit from sites that don't manage
# init lifecycle (e.g. server.py tool handlers). Returns None if no emitter
# is initialized — silent no-op, never raises.
def emit_if_initialized(
    event_type: str,
    level: int,
    data: dict[str, Any],
    tool_use_id: Optional[str] = None,
    parent_uuid: Optional[str] = None,
    site: Optional[str] = None,
) -> Optional[str]:
    # alpha #2574 WS5: `site` is purely additive (default None, same shape as
    # WS3's addition to Emitter.emit()/_emit_inner() -- see that method's own
    # docstring) so tools/telemetry_manifest_gate.py's AST scan can find a
    # `site="..."` keyword literal directly at THIS call, not only at
    # Emitter.emit() itself. No other behavior change.
    emitter = Emitter.get()
    if emitter is None:
        return None
    return emitter.emit(event_type, level, data, tool_use_id=tool_use_id, parent_uuid=parent_uuid, site=site)
