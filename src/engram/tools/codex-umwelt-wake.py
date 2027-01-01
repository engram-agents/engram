#!/usr/bin/env python3
"""codex-umwelt-wake — same-thread Umwelt wake bridge for Codex app-server.

Local watcher only: polls one agent-wide Umwelt crossings stream for addressed
crossings / granted mentions (with a route-unavailable per-place fallback),
queues stable event IDs durably, and starts a new SAME-THREAD Codex turn over
an already-running local app-server when the target thread is idle.

A thread in system error (#5609): Codex sets that mark when a turn ends with an
error, for example a usage limit, and clears it only when the next turn starts.
So the bridge does not wait for `idle` there. It waits a growing delay
(ERROR_RETRY_FIRST_S, doubled up to ERROR_RETRY_MAX_S), then starts a turn. The
events of a wake turn that failed go back to the queue. It acts only when an
event is queued: a failed human turn with an empty queue is not retried.

Transport selection:
- `unix://` (default) — talk directly to the managed local app-server over its
  Unix domain socket, auto-discovering the daemon control socket.
- `unix:///abs/path.sock` — direct websocket-over-UDS to an explicit socket.
- `proxy://` / `proxy:///abs/path.sock` — same websocket framing, tunneled
  through `codex app-server proxy`.
- `ws://127.0.0.1:4500` / `wss://…` — explicit websocket endpoint.

Typical usage:
  python3 tools/codex-umwelt-wake.py start
  python3 tools/codex-umwelt-wake.py status
  python3 tools/codex-umwelt-wake.py stop

Environment overrides:
  ENGRAM_HOME                       default ~/.engram
  CODEX_APP_SERVER                  default unix://
  CODEX_THREAD_ID                   explicit thread override
  UMWELT_CONFIG                     default ~/.umwelt/config.json
  CODEX_UMWELT_WAKE_INTERVAL        default 2.0 seconds
  CODEX_UMWELT_WAKE_NO_REAP         non-empty => skip single-instance reap
  CODEX_UMWELT_WAKE_REFUSAL_RECHECK_S
                                    default 60 seconds between rechecks while
                                    the pidfile path is not a regular file

A pidfile path that is not a single regular file (a FIFO, symlink, hard link,
directory, socket ...) is never read through a blocking open and never written
through. `run` reports the refusal ONCE and idles, rechecking slowly, starting
normally the moment the path is acceptable; it never exits on it, because a
supervising unit that restarts on exit would relaunch it every few seconds.
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
import contextlib
import errno
import hashlib
import importlib
import json
import math
import os
import select
import secrets
import shlex
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# Inline copy, not an import: this helper has to find the runtime root BEFORE any sibling module can be imported (the `tools` import of #3863 comes later, below).
# Pinned identical to every other copy by tests/test_bounded_sibling_lookups_3983.py.
def _bounded_parents(here):
    """Directories to search for a sibling runtime file: `here`'s own directory
    up to and INCLUDING its own tree root, nearest first, never above it (#3983).
    The tree root is the nearest ancestor holding engram_core.py (the plugin root
    installed, src/engram/ in a source checkout; an essential-tier file, so every
    build ships it).  server.py is no marker: viz/server.py exists.  With no
    engram_core.py above, only the own directory and its parent are searched
    (the conservative case).  An unreadable directory is skipped
    (never taken for the root), so the walk still ends at the first readable root."""
    chain = []
    for d in here.parents:
        chain.append(d)
        try:
            if (d / "engram_core.py").exists():
                return chain
        except OSError:
            continue  # unreadable: not a root we can see; keep climbing
    return chain[:2]


def _find_helper_dir() -> Path | None:
    """The directory holding engram_regular_io.py: CLAUDE_PLUGIN_ROOT first,
    then a walk of this file's parents (the installed plugin has the helper at
    the plugin root with tools/ beside it; the source tree has it in
    src/engram/). Never a fixed parents[N]: the build flattens the layout."""
    cands: list[Path] = []
    root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if root:
        cands.append(Path(root))
    here = Path(__file__).resolve()
    for p in _bounded_parents(here):  # own tree only, never above its root (#3983)
        cands.append(p)
        cands.append(p / "src" / "engram")
    for c in cands:
        if (c / "engram_regular_io.py").exists():
            return c
    return None


try:
    import engram_regular_io  # noqa: F401
except ImportError:
    _helper_dir = _find_helper_dir()
    if _helper_dir is not None:
        sys.path.append(str(_helper_dir))
    try:
        import engram_regular_io  # noqa: F401
    except ImportError:
        print("codex-umwelt-wake: cannot import engram_regular_io (the shared "
              "pidfile helper, installed beside the engram plugin); set "
              "CLAUDE_PLUGIN_ROOT or reinstall", file=sys.stderr)
        sys.exit(1)
from engram_regular_io import (
    NotRegularFile,
    append_regular_line,
    kind_of_path,
    open_regular_append_strict,
    read_regular_text,
    read_regular_text_strict,
    write_pidfile,
    write_regular_bytes_synced,
)

from websockets.sync.client import connect as ws_connect

# The ENGRAM home has ONE definition: tools/_owner_read.engram_home() (#3863); `tools` sits beside this file's
# directory in BOTH layouts (src/engram/ and the deployed plugin root). This is a long-lived daemon: a RELATIVE
# ENGRAM_HOME must not raise at import (`--help` and the importing tests still work), so the refusal is recorded
# here and main() acts on it before ANY other step (before binding, spawning or writing); the home is then a
# poison path under a file (nothing can be created below /dev/null) so no code path can use it by accident.
_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.append(_PKG_ROOT)
try:
    from tools import _owner_read as owner_read  # noqa: E402
except ImportError:
    print("codex-umwelt-wake: cannot import tools/_owner_read (the ENGRAM-home definition; the install looks "
          "partial); set CLAUDE_PLUGIN_ROOT or reinstall", file=sys.stderr)
    sys.exit(1)

try:
    ENGRAM_HOME = owner_read.engram_home()
    _HOME_REFUSAL = None
except ValueError as _home_exc:
    _HOME_REFUSAL = str(_home_exc)
    ENGRAM_HOME = Path("/dev/null/engram-home-refused")
DEFAULT_STATE_DIR = ENGRAM_HOME / "codex-wake"
DEFAULT_APP_SERVER = os.environ.get("CODEX_APP_SERVER", "unix://")
DEFAULT_INTERVAL = float(os.environ.get("CODEX_UMWELT_WAKE_INTERVAL", "2.0"))
DEFAULT_UMWELT_CONFIG = Path(os.environ.get("UMWELT_CONFIG", Path.home() / ".umwelt" / "config.json"))
DEFAULT_THREAD_OVERRIDE = os.environ.get("CODEX_THREAD_ID")
STATUS_VERSION = 2
DEFAULT_REFUSAL_RECHECK_S = 60.0
EXIT_LOG_NOT_REGULAR = 4  # `start` on a non-regular watcher.log (#3781)
STATE_VERSION = 6
MAX_RECENT_DELIVERED = 256
ERROR_RETRY_FIRST_S = 60
ERROR_RETRY_MAX_S = 1800
MAX_MONITOR_RECOVERY_TURNS = 32
MAX_MONITOR_RECOVERY_ITEMS = 256
MAX_MONITOR_SEEN_TERMINAL_EVENTS = 256
HTTP_READ_LIMIT = 64 * 1024
HTTP_OPEN_TIMEOUT = 5
WS_OPEN_TIMEOUT = 5
REPLY_TIMEOUT = 10
WS_MESSAGE_LIMIT = 32 * 1024 * 1024
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
CODEX_NOTIFICATION_DRAIN_TIMEOUT = 0.001
MAX_PENDING_RPC_NOTIFICATIONS = 256
TERMINAL_COLLAB_AGENT_STATUSES = {"completed", "errored", "interrupted", "shutdown", "notFound"}

# One cursor covers the whole addressee stream.  Umwelt place identifiers are
# ``place_*``, so this reserved key cannot collide with a real place cursor.
_AGENT_CURSOR_KEY = "_agent_seq"
_AGENT_ENDPOINT_FALLBACK_CODES = {404, 405, 501}

_STOP_REQUESTED = False


@dataclass(frozen=True)
class RuntimePaths:
    state_dir: Path
    state_path: Path
    status_path: Path
    log_path: Path
    pid_path: Path


@dataclass(frozen=True)
class UmweltContext:
    self_name: str
    world_url: str
    # The config file this came from; the umwelt client package is looked for beside it first.
    config_path: Path | None = field(default=None, compare=False)


@dataclass(frozen=True)
class DeliveryResult:
    status: str
    detail: str | None = None
    thread_id: str | None = None


@dataclass(frozen=True)
class TransportTarget:
    kind: str
    value: str


@dataclass(frozen=True)
class SessionCandidate:
    thread_id: str
    marker_path: Path | None
    transcript_path: Path | None
    recency: tuple[float, float, float]


@dataclass(frozen=True)
class ThreadResolution:
    thread_id: str
    status: str


class RpcError(RuntimeError):
    """JSON-RPC error returned by the Codex app-server."""


class RpcProtocolError(RuntimeError):
    """Malformed or out-of-order JSON-RPC message from the Codex app-server."""


class AgentCrossingsUnavailable(RuntimeError):
    """The world lacks the optional agent-wide crossings endpoint this cycle."""


class Logger:
    def __init__(self, path: Path, *, stdout: bool) -> None:
        self.path = path
        self.stdout = stdout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # #3781: the log is a DIAGNOSTIC sink. A watcher.log that is a FIFO /
        # directory / socket / symlink / hard link degrades to stderr and keeps
        # running; the refusal is reported once per transition, never per line.
        self.degraded = False  # True when the last line went to stderr
        self._refusal_reported = False

    def log(self, message: str) -> None:
        line = f"{utc_now()} {message}"
        try:
            append_regular_line(self.path, line)
            self.degraded = False
            self._refusal_reported = False
        except NotRegularFile as exc:
            self._degrade(f"codex-umwelt-wake: log file {exc}; writing log lines to stderr instead", line)
        except OSError as exc:
            # #3793: ANY other failure of the append (EACCES, ENOSPC, EROFS, EDQUOT,
            # EIO ...) degrades the same way: a log is never a kill switch.
            if exc.errno is None:
                what = type(exc).__name__
            else:
                what = errno.errorcode.get(exc.errno, f"errno {exc.errno}")
            self._degrade(f"codex-umwelt-wake: log write failed: {what} on {self.path}; "
                          f"writing log lines to stderr instead", line)
        if self.stdout:
            try:
                print(line, flush=True)
            except (OSError, ValueError):
                pass  # a broken stdout must not end the watcher either

    def _degrade(self, refusal: str, line: str) -> None:
        """Send `line` to stderr and report `refusal` once per transition. The
        stderr fallback never raises: a closed or broken stderr drops the line."""
        self.degraded = True
        try:
            if not self._refusal_reported:
                self._refusal_reported = True
                print(refusal, file=sys.stderr, flush=True)
            print(line, file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now() -> float:
    return time.time()


def utc_text(epoch: float) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).isoformat()


def stable_hash(value: str, length: int = 16) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def bounded_meta(value: Any, limit: int = 72) -> str:
    text = str(value or "unknown").replace("\n", " ").replace("\r", " ").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "unknown"


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    # #3781: the temp file must be ONE regular file; NotRegularFile otherwise,
    # nothing touched. Same bytes as json.dump(indent=2, sort_keys=True) + "\n",
    # fsynced before the replace as before.
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    write_regular_bytes_synced(tmp, data.encode("utf-8"))
    try:
        os.replace(tmp, path)
    except OSError:
        # The tmp was written by us (the strict write above succeeded), so a
        # failed replace (e.g. the destination is a directory) must not leave it
        # behind. Never reached when the strict write refused the tmp path.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class StateRefused(BaseException):
    """The state file, or the temp file its atomic write goes through, is not ONE
    regular file (#3781). A state INVARIANT, so the watcher reports and idles
    (cmd_run); it never falls back to default_state() and never exits.

    A BaseException on purpose: attempt_delivery and the persist callbacks sit
    under many `except Exception` handlers that would turn this into a logged
    delivery error and a retry on the next cycle, i.e. a wake delivered again
    every cycle because its state could not be saved. Only cmd_run catches it.
    .op is "read" or "write"; .exc is the NotRegularFile."""

    def __init__(self, op: str, exc: NotRegularFile) -> None:
        super().__init__(op, str(exc))
        self.op = op
        self.exc = exc


def _resolves_to_regular_file(path: str) -> bool:
    """True only when `path` (following the whole symlink chain) is a regular file.
    os.stat never opens the target, so a link to a FIFO cannot block here (#3795);
    a dangling link, a loop or an unreadable link is not a regular file."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def state_refusal_advice(refused: "StateRefused") -> str:
    """The operator's next step for a refused state file, by what the path IS.

    A symlink or hard link to a regular file IS the state (queue, inflight batch,
    cursors): removing it reads as default_state(), the next poll re-seeds every
    cursor to now, and everything queued or missed meanwhile is lost. So a READ
    refusal of those two kinds gets a ready-to-run copy-and-replace command (one
    line; 'run: ' to '; removing it instead' is the command, for tests and
    operators alike). A FIFO, directory, socket (nothing to keep) and any WRITE
    refusal (the .tmp path holds no state) keep 'Remove it to resume'.

    A symlink gets the copy advice ONLY when it resolves (the whole chain) to a
    regular file. A dangling link, a link loop, or a link to a FIFO, directory or
    other non-regular target gets 'Remove it to resume' like the other non-regular
    kinds: there is no state behind it to copy."""
    if refused.op == "read" and (
            refused.exc.kind == "hard-linked file"
            or (refused.exc.kind == "symlink" and _resolves_to_regular_file(refused.exc.path))):
        p = shlex.quote(refused.exc.path)
        new = shlex.quote(refused.exc.path + ".new")
        return (f"Replace it with a regular copy of its content, run: "
                f"cp -- {p} {new} && mv -- {new} {p}; "
                f"removing it instead restarts from now and LOSES the queue and any "
                f"crossings missed meanwhile (if the link target is gone the state is gone)")
    return "Remove it to resume"


def write_state(paths: "RuntimePaths", state: dict[str, Any]) -> None:
    try:
        atomic_write_json(paths.state_path, state)
    except NotRegularFile as exc:
        raise StateRefused("write", exc) from exc


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    """The state-file read. A path that is not ONE regular file (FIFO, directory,
    socket, symlink, hard link) raises NotRegularFile (#3781): falling back to the
    default there would silently reset persisted state. Absent, unreadable, or
    corrupt JSON still read as the default (corrupt JSON is #3786, unchanged)."""
    try:
        data = json.loads(read_regular_text_strict(path, encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except NotRegularFile:
        raise
    except Exception:
        return dict(default)


def default_monitor_recovery() -> dict[str, Any]:
    return {
        "thread_id": None,
        "armed": False,
        "seen_terminal_event_ids": [],
    }


def normalize_monitor_recovery(value: Any) -> dict[str, Any]:
    normalized = default_monitor_recovery()
    if not isinstance(value, dict):
        return normalized
    normalized.update(value)
    thread_id = normalized.get("thread_id")
    normalized["thread_id"] = thread_id if isinstance(thread_id, str) and thread_id else None
    normalized["armed"] = bool(normalized.get("armed"))
    seen_ids: list[str] = []
    for event_id in normalized.get("seen_terminal_event_ids", []):
        if not isinstance(event_id, str) or not event_id or event_id in seen_ids:
            continue
        seen_ids.append(event_id)
    normalized["seen_terminal_event_ids"] = seen_ids[-MAX_MONITOR_SEEN_TERMINAL_EVENTS:]
    return normalized


def monitor_recovery_state(state: dict[str, Any]) -> dict[str, Any]:
    recovery = normalize_monitor_recovery(state.get("codex_monitor_recovery"))
    state["codex_monitor_recovery"] = recovery
    return recovery


def seen_terminal_event_ids(recovery: dict[str, Any]) -> set[str]:
    return {x for x in recovery.get("seen_terminal_event_ids", []) if isinstance(x, str)}


def remember_seen_terminal_event_id(recovery: dict[str, Any], event_id: str) -> None:
    seen = [x for x in recovery.get("seen_terminal_event_ids", []) if isinstance(x, str)]
    if event_id in seen:
        seen.remove(event_id)
    seen.append(event_id)
    recovery["seen_terminal_event_ids"] = seen[-MAX_MONITOR_SEEN_TERMINAL_EVENTS:]


def default_state() -> dict[str, Any]:
    return {
        "state_version": STATE_VERSION,
        "seeded": False,
        "cursors": {},
        "umwelt_coverage": "not-yet-polled",
        "queue": [],
        "delivered_event_ids": [],
        "inflight_batch": None,
        "active_wake": None,
        "error_wait": None,
        "codex_monitor_recovery": default_monitor_recovery(),
    }


def normalize_error_wait(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    failures, next_try_at = value.get("failures"), value.get("next_try_at")
    if not isinstance(value.get("thread_id"), str) or not value["thread_id"]:
        return None
    if type(failures) is not int or failures < 1:
        return None
    # A bound and not isfinite(): that raises on an int too large for a float. NaN fails it too.
    if type(next_try_at) not in (int, float) or not 0 <= next_try_at <= 10**11:
        return None
    return value


def normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    normalized = default_state()
    if not isinstance(state, dict):
        return normalized
    normalized.update(state)
    if not isinstance(normalized.get("cursors"), dict):
        normalized["cursors"] = {}
    if normalized.get("umwelt_coverage") not in {"not-yet-polled", "agent-wide", "per-place-fallback"}:
        normalized["umwelt_coverage"] = "not-yet-polled"
    if not isinstance(normalized.get("queue"), list):
        normalized["queue"] = []
    if not isinstance(normalized.get("delivered_event_ids"), list):
        normalized["delivered_event_ids"] = []
    inflight = normalized.get("inflight_batch")
    if inflight is not None and not isinstance(inflight, dict):
        normalized["inflight_batch"] = None
    active_wake = normalized.get("active_wake")
    if active_wake is not None and not isinstance(active_wake, dict):
        normalized["active_wake"] = None
    normalized["error_wait"] = normalize_error_wait(normalized.get("error_wait"))
    normalized["codex_monitor_recovery"] = normalize_monitor_recovery(normalized.get("codex_monitor_recovery"))
    normalized["state_version"] = STATE_VERSION
    return normalized


def default_status(paths: RuntimePaths) -> dict[str, Any]:
    return {
        "status_version": STATUS_VERSION,
        "running": False,
        "pid": None,
        "started_at": None,
        "last_cycle_at": None,
        "mode": "stopped",
        "detail": None,
        "queue_depth": 0,
        "seeded": False,
        "umwelt_coverage": "not-yet-polled",
        "thread_id": None,
        "app_server": DEFAULT_APP_SERVER,
        "transport": None,
        "state_path": str(paths.state_path),
        "log_path": str(paths.log_path),
    }


def remember_delivered_id(state: dict[str, Any], event_id: str) -> None:
    delivered = [x for x in state.get("delivered_event_ids", []) if isinstance(x, str)]
    if event_id in delivered:
        delivered.remove(event_id)
    delivered.append(event_id)
    state["delivered_event_ids"] = delivered[-MAX_RECENT_DELIVERED:]


def queue_event_ids(state: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for item in state.get("queue", []):
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            ids.add(item["id"])
    return ids


def delivered_event_ids(state: dict[str, Any]) -> set[str]:
    return {x for x in state.get("delivered_event_ids", []) if isinstance(x, str)}


def event_ref(crossing: dict[str, Any]) -> str:
    if crossing.get("seq") is not None:
        return str(crossing["seq"])
    if crossing.get("id") is not None:
        return str(crossing["id"])
    filtered = {
        key: crossing.get(key)
        for key in (
            "sender",
            "to_agent",
            "mentions",
            "wakes_granted",
            "wake_granted",
            "viewer_relation",
            "created_at",
            "sent_at",
        )
        if key in crossing
    }
    return stable_hash(json.dumps(filtered, sort_keys=True, ensure_ascii=False), 24)


def relevant_crossing(crossing: dict[str, Any], self_name: str) -> str | None:
    mentions = {
        str(x).casefold()
        for x in (crossing.get("mentions") or [])
        if x is not None
    }
    wakes_granted = {
        str(x).casefold()
        for x in (crossing.get("wakes_granted") or [])
        if x is not None
    }
    to_agent = crossing.get("to_agent")
    is_self_addressed = isinstance(to_agent, str) and to_agent.casefold() == self_name.casefold()
    is_addressee = crossing.get("viewer_relation") == "addressee" or is_self_addressed
    is_mentioned = self_name.casefold() in mentions
    if not (is_addressee or is_mentioned):
        return None
    granted = False
    if is_addressee:
        granted = bool(crossing.get("wake_granted"))
    if self_name.casefold() in wakes_granted:
        granted = True
    return "gong" if granted else "message"


def build_event(place_id: str, crossing: dict[str, Any], self_name: str) -> dict[str, Any] | None:
    kind = relevant_crossing(crossing, self_name)
    if kind is None:
        return None
    ref = event_ref(crossing)
    event_id = f"umwelt-crossing:{place_id}:{ref}"
    return {
        "id": event_id,
        "kind": kind,
        "source": "umwelt",
        "place_id": bounded_meta(place_id),
        "sender": bounded_meta(crossing.get("sender")),
        "crossing_ref": bounded_meta(ref, 48),
        "prompt_token": stable_hash(event_id, 12),
    }


def collab_terminal_agents(item: dict[str, Any], target_thread_id: str) -> list[dict[str, str]]:
    agents_states = item.get("agentsStates")
    if not isinstance(agents_states, dict):
        return []

    receiver_ids: list[str] = []
    for raw_receiver in item.get("receiverThreadIds") or []:
        receiver_id = str(raw_receiver or "").strip()
        if receiver_id and receiver_id != target_thread_id:
            receiver_ids.append(receiver_id)
    if not receiver_ids:
        receiver_ids = [
            str(receiver_id).strip()
            for receiver_id in agents_states
            if str(receiver_id or "").strip() and str(receiver_id).strip() != target_thread_id
        ]

    terminal: list[dict[str, str]] = []
    for receiver_id in receiver_ids:
        agent_state = agents_states.get(receiver_id)
        if not isinstance(agent_state, dict):
            continue
        status = str(agent_state.get("status") or "").strip()
        if status in TERMINAL_COLLAB_AGENT_STATUSES:
            terminal.append({"thread_id": receiver_id, "status": status})
    terminal.sort(key=lambda item: (item["status"], item["thread_id"]))
    return terminal


def _status_summary(terminal_agents: list[dict[str, str]]) -> str:
    counts: dict[str, int] = {}
    for agent in terminal_agents:
        status = agent["status"]
        counts[status] = counts.get(status, 0) + 1
    return ",".join(f"{status}={counts[status]}" for status in sorted(counts))


def parse_collab_completion_item(item: dict[str, Any], target_thread_id: str) -> dict[str, Any] | None:
    if not target_thread_id:
        return None
    if str(item.get("type") or "").strip() != "collabAgentToolCall":
        return None
    if str(item.get("senderThreadId") or "").strip() != target_thread_id:
        return None
    if str(item.get("status") or "").strip() != "completed":
        return None
    if str(item.get("tool") or "").strip() != "spawnAgent":
        return None
    item_id = str(item.get("id") or "").strip()
    if not item_id:
        return None
    terminal_agents = collab_terminal_agents(item, target_thread_id)
    if not terminal_agents:
        return None
    event_key = {
        "target_thread_id": target_thread_id,
        "item_id": item_id,
        "terminal_agents": terminal_agents,
    }
    event_id = f"codex-collab-completed:{stable_hash(json.dumps(event_key, sort_keys=True), 24)}"
    return {
        "id": event_id,
        "kind": "child-completed",
        "source": "codex",
        "target_thread_id": target_thread_id,
        "sender_thread_id": target_thread_id,
        "tool": bounded_meta(item.get("tool"), 24),
        "item_id": bounded_meta(item_id, 64),
        "terminal_agent_count": len(terminal_agents),
        "status_summary": _status_summary(terminal_agents),
        "prompt_token": stable_hash(event_id, 12),
    }


def parse_collab_item_completed_event(notification: dict[str, Any], target_thread_id: str) -> dict[str, Any] | None:
    if not target_thread_id:
        return None
    if notification.get("method") != "item/completed":
        return None
    params = notification.get("params")
    if not isinstance(params, dict):
        return None
    thread_id = str(params.get("threadId") or "").strip()
    if thread_id != target_thread_id:
        return None
    item = params.get("item")
    if not isinstance(item, dict):
        return None
    return parse_collab_completion_item(item, target_thread_id)


def enqueue_event(state: dict[str, Any], event: dict[str, Any], logger: Logger | None = None) -> bool:
    event_id = event["id"]
    if event_id in queue_event_ids(state) or event_id in delivered_event_ids(state):
        return False
    state.setdefault("queue", []).append(event)
    if logger is not None:
        logger.log(f"queued {event['kind']} {event_id}")
    return True


def enqueue_collab_completion_notification(
    notification: dict[str, Any],
    *,
    target_thread_id: str | None,
    state: dict[str, Any],
    logger: Logger,
) -> bool:
    if target_thread_id is None:
        # Before delivery has resolved a live parent thread, an
        # item/completed notification is still safely routable only when its
        # own attested params.threadId agrees with the item's sender thread.
        # Reuse the ordinary parser for both checks rather than trusting the
        # notification field by itself.
        params = notification.get("params")
        if not isinstance(params, dict):
            return False
        attested_thread_id = str(params.get("threadId") or "").strip()
        if not attested_thread_id:
            return False
        target_thread_id = attested_thread_id
    event = parse_collab_item_completed_event(notification, target_thread_id)
    if event is None:
        return False
    recovery = monitor_recovery_state(state)
    if recovery.get("thread_id") == target_thread_id:
        remember_seen_terminal_event_id(recovery, event["id"])
    return enqueue_event(state, event, logger=logger)


def drain_buffered_collab_completion_notifications(
    rpc: Any,
    *,
    target_thread_id: str | None,
    state: dict[str, Any],
    logger: Logger,
) -> int:
    drain = getattr(rpc, "drain_buffered_notifications", None)
    if not callable(drain):
        return 0
    enqueued = 0
    for notification in drain():
        if enqueue_collab_completion_notification(
            notification,
            target_thread_id=target_thread_id,
            state=state,
            logger=logger,
        ):
            enqueued += 1
    return enqueued


def event_source(event: dict[str, Any]) -> str:
    source = event.get("source")
    if isinstance(source, str) and source:
        return source
    return "umwelt"


def _batch_places(events: list[dict[str, Any]], limit: int = 4) -> str:
    seen: list[str] = []
    for event in events:
        place_id = bounded_meta(event.get("place_id"))
        if place_id not in seen:
            seen.append(place_id)
    shown = seen[:limit]
    suffix = ""
    if len(seen) > limit:
        suffix = f", +{len(seen) - limit} more"
    return ", ".join(shown) + suffix


def _batch_kinds(events: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for event in events:
        kind = bounded_meta(event.get("kind"), 24)
        counts[kind] = counts.get(kind, 0) + 1
    return ",".join(f"{kind}={counts[kind]}" for kind in sorted(counts))


def render_codex_batch_prompt(events: list[dict[str, Any]], *, active_followup: bool) -> str:
    batch_token = stable_hash("|".join(str(event.get("id")) for event in events), 12)
    count = len(events)
    noun = "event" if count == 1 else "events"
    agents = sum(int(event.get("terminal_agent_count") or 0) for event in events)
    statuses = sorted({bounded_meta(event.get("status_summary"), 48) for event in events})
    intro = "Codex child completion batch" if not active_followup else "Codex child completion follow-up"
    action = (
        "Read the attested child-agent completion notification(s) in this thread and continue from there."
        if not active_followup
        else "Additional child-agent completions arrived while you were already handling the earlier wake. Stay in the same turn, read the attested completion notification(s), and continue from there."
    )
    return (
        f"[{intro} {batch_token}: count={count} {noun}; agents={agents}; statuses={'; '.join(statuses)}. "
        f"{action} This notification is only a bounded batch summary; do not infer or repeat task results from it.]"
    )


def render_mixed_batch_prompt(events: list[dict[str, Any]], *, active_followup: bool) -> str:
    batch_token = stable_hash("|".join(str(event.get("id")) for event in events), 12)
    count = len(events)
    noun = "event" if count == 1 else "events"
    kinds = _batch_kinds(events)
    sources = ",".join(sorted({event_source(event) for event in events}))
    action = (
        "Sweep the attested source notifications across Codex and Umwelt, then continue from there."
        if not active_followup
        else "Additional Codex/Umwelt wake signals arrived while you were already handling the earlier wake. Stay in the same turn, sweep the attested source notifications, and continue from there."
    )
    return (
        f"[Mixed wake batch {batch_token}: count={count} {noun}; sources={sources}; kinds={kinds}. "
        f"{action} This notification is only a bounded batch summary; do not infer or repeat message or task contents from it.]"
    )


def render_batch_prompt(events: list[dict[str, Any]]) -> str:
    if not events:
        raise ValueError("cannot render empty wake batch")
    sources = {event_source(event) for event in events}
    if sources == {"umwelt"}:
        batch_token = stable_hash("|".join(str(event.get("id")) for event in events), 12)
        count = len(events)
        kinds = _batch_kinds(events)
        places = _batch_places(events)
        noun = "event" if count == 1 else "events"
        return (
            f"[Umwelt wake batch {batch_token}: count={count} {noun}; kinds={kinds}; places={places}. "
            "Enter the world through the umwelt-login/world skills, sweep the attested source crossings in Umwelt, "
            "and continue from there. This notification is only a bounded batch summary; do not infer or repeat "
            "message contents from it.]"
        )
    if sources == {"codex"}:
        return render_codex_batch_prompt(events, active_followup=False)
    return render_mixed_batch_prompt(events, active_followup=False)


def render_prompt(event: dict[str, Any]) -> str:
    return render_batch_prompt([event])


def failed_tries(event: dict[str, Any]) -> int:
    """How many failed turns this event was in; 0 for an event that was in none."""
    tries = event.get("failed_tries")
    return tries if type(tries) is int and tries > 0 else 0


def batch_token(events: list[dict[str, Any]]) -> str:
    """Text the client message id is made from. An event that was in a failed turn
    carries its number of tries, so that each try has its own id and a search for
    one try cannot find the turn of an earlier one."""
    parts = []
    for event in events:
        tries = failed_tries(event)
        parts.append(f"{event['id']}#{tries}" if tries else event["id"])
    return "|".join(parts)


def build_inflight_batch(queue: list[dict[str, Any]], thread_id: str) -> dict[str, Any]:
    captured_events = [event for event in queue if isinstance(event, dict) and isinstance(event.get("id"), str)]
    if not captured_events:
        raise ValueError("cannot build in-flight batch from empty queue")
    event_ids = [event["id"] for event in captured_events]
    return {
        "thread_id": thread_id,
        "event_ids": event_ids,
        "client_user_message_id": f"engram-umwelt-{stable_hash(batch_token(captured_events), 24)}",
        "prompt": render_batch_prompt(captured_events),
        "captured_at": utc_now(),
    }


def build_active_steer_batch(queue: list[dict[str, Any]], active_wake: dict[str, Any]) -> dict[str, Any]:
    captured_events = [event for event in queue if isinstance(event, dict) and isinstance(event.get("id"), str)]
    if not captured_events:
        raise ValueError("cannot build active steer batch from empty queue")
    event_ids = [event["id"] for event in captured_events]
    return {
        "thread_id": active_wake["thread_id"],
        "wake_turn_id": active_wake["wake_turn_id"],
        "event_ids": event_ids,
        "client_user_message_id": f"engram-umwelt-steer-{stable_hash(batch_token(captured_events), 24)}",
        "prompt": render_active_wake_prompt(captured_events),
        "captured_at": utc_now(),
    }


def queue_without_event_ids(queue: list[dict[str, Any]], event_ids: set[str]) -> list[dict[str, Any]]:
    return [
        item
        for item in queue
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] in event_ids)
    ]


def queued_events_with_ids(state: dict[str, Any], event_ids: Any) -> list[dict[str, Any]]:
    wanted = {event_id for event_id in event_ids or [] if isinstance(event_id, str)}
    return [event for event in state.get("queue", []) if isinstance(event, dict) and event.get("id") in wanted]


def return_failed_events(state: dict[str, Any], events: Any) -> int:
    """Put the events of a failed turn back in front of the queue."""
    events = [event for event in events or [] if isinstance(event, dict) and isinstance(event.get("id"), str)]
    ids = {event["id"] for event in events}
    returned = [{**event, "failed_tries": failed_tries(event) + 1} for event in events]
    state["queue"] = returned + queue_without_event_ids(state.get("queue", []), ids)
    state["delivered_event_ids"] = [x for x in state.get("delivered_event_ids", []) if x not in ids]
    return len(returned)


def drop_returned_notices_of_other_threads(state: dict[str, Any], thread_id: str, logger: Logger) -> None:
    """A child-completion notice only says "read on in this thread", so it is of no use in another one. One that came
    back from a failed turn is dropped when the bridge goes on to another thread."""
    ids = {
        event["id"]
        for event in state.get("queue", [])
        if isinstance(event, dict) and isinstance(event.get("id"), str)
        and event_source(event) == "codex" and failed_tries(event)
        and str(event.get("target_thread_id") or "").strip() not in {"", thread_id}
    }
    if ids:
        ack_event_ids(state, ids)
        logger.log(f"dropped {len(ids)} child-completion notices of a failed turn: now on thread {thread_id}")


def ack_event_ids(
    state: dict[str, Any],
    event_ids: list[str] | set[str],
    *,
    logger: Logger | None = None,
    log_label: str | None = None,
) -> None:
    event_ids = {
        event_id
        for event_id in event_ids
        if isinstance(event_id, str)
    }
    state["queue"] = queue_without_event_ids(state.get("queue", []), event_ids)
    for event_id in event_ids:
        if isinstance(event_id, str):
            remember_delivered_id(state, event_id)
    if logger is not None and event_ids and log_label:
        logger.log(f"acknowledged {log_label} with {len(event_ids)} events")


def commit_inflight_batch(state: dict[str, Any], inflight: dict[str, Any], logger: Logger | None = None) -> None:
    ack_event_ids(
        state,
        inflight.get("event_ids", []),
        logger=logger,
        log_label=f"wake batch {inflight.get('client_user_message_id')}",
    )
    state["inflight_batch"] = None


def render_active_wake_prompt(events: list[dict[str, Any]]) -> str:
    if not events:
        raise ValueError("cannot render empty active-wake batch")
    sources = {event_source(event) for event in events}
    if sources == {"umwelt"}:
        batch_token = stable_hash("|".join(str(event.get("id")) for event in events), 12)
        count = len(events)
        kinds = _batch_kinds(events)
        places = _batch_places(events)
        noun = "event" if count == 1 else "events"
        return (
            f"[Umwelt wake follow-up {batch_token}: count={count} {noun}; kinds={kinds}; places={places}. "
            "Additional Umwelt wake signals arrived while you were already handling the earlier wake. "
            "Stay in the same turn, sweep the attested source crossings in Umwelt, and continue from there. "
            "This notification is only a bounded batch summary; do not infer or repeat message contents from it.]"
        )
    if sources == {"codex"}:
        return render_codex_batch_prompt(events, active_followup=True)
    return render_mixed_batch_prompt(events, active_followup=True)


def build_active_wake(
    inflight: dict[str, Any],
    *,
    wake_turn_id: str,
    wake_turn_status: str | None = None,
    accepted_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "thread_id": inflight["thread_id"],
        "wake_turn_id": wake_turn_id,
        "client_user_message_id": inflight["client_user_message_id"],
        "accepted_event_ids": list(inflight.get("event_ids", [])),
        # Kept until the turn has ended well; a failed turn gives them back.
        "accepted_events": list(accepted_events or []),
        "accepted_at": utc_now(),
        "accepted_batch_token": stable_hash("|".join(inflight.get("event_ids", [])), 24),
        "wake_turn_status": wake_turn_status,
        "steer_state": "ready",
        "steer_blocked_reason": None,
        "steer_inflight": None,
    }


def active_wake_from_turn(
    inflight: dict[str, Any],
    turn: dict[str, Any],
    accepted_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    turn_id = str(turn.get("id") or "").strip()
    if not turn_id:
        raise ValueError("cannot recover active wake without turn id")
    return build_active_wake(
        inflight,
        wake_turn_id=turn_id,
        wake_turn_status=bounded_meta(turn.get("status"), 24),
        accepted_events=accepted_events,
    )


def event_kind(event: dict[str, Any]) -> str:
    return bounded_meta(event.get("kind"), 24)


def has_non_heartbeat_event(events: list[dict[str, Any]]) -> bool:
    return any(event_kind(event) != "heartbeat" for event in events)


def load_umwelt_context(path: Path) -> UmweltContext | None:
    # #3796: a FIFO config would block a plain read forever. One os.stat (follows
    # symlinks, never opens) decides: an unstat-able path is "not configured"; a
    # non-regular one is raised (not folded into None) so run_cycle can report it
    # once, from that same result (a second stat could race a vanished path).
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise NotRegularFile(path, st.st_mode)
    try:
        data = json.loads(read_regular_text(path, encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    self_name = str(data.get("agent") or "").strip().casefold()
    world_url = str(data.get("world_url") or "").strip().rstrip("/")
    if not self_name or not world_url:
        return None
    return UmweltContext(self_name=self_name, world_url=world_url, config_path=path)


# The world client side of the umwelt plugin (#5571). WorldClient is rebuilt every cycle,
# so everything that must outlive a cycle is kept here, for the life of the process.
_AUTH_RETRY_DELAYS_S = (5.0, 15.0, 45.0, 120.0, 300.0)
_SESSIONS: dict[tuple[str, str], Any] = {}  # (world_url, self_name) -> client_auth.AgentSession
_AUTH_BACKOFF: dict[tuple[str, str], tuple[int, float, "WorldAuthUnavailable"]] = {}  # (streak, not before, failure)
_REFUSED_PLACES: dict[tuple[str | None, str, str], int] = {}  # -> last HTTP status
_LOGGED_ONCE: set[str] = set()


class WorldAuthUnavailable(RuntimeError):
    """Authentication is unavailable, so nothing is sent. The text names the failure
    class only: the original message can hold a key path or other values."""

    def __init__(self, failure_class: str, *, log_once: bool) -> None:
        super().__init__(f"authentication unavailable ({failure_class})")
        self.log_once = log_once  # True: one log line per outage, not one per cycle
        self.already_logged = False


class EveryPlaceRefused(RuntimeError):
    """No place of the sweep could be read. The status shows it on every cycle;
    the log already has one line per place."""

    already_logged = True


def _log_once(logger: Logger | None, key: str, message: str) -> None:
    if key in _LOGGED_ONCE:
        return
    _LOGGED_ONCE.add(key)
    if logger is not None:
        logger.log(message)
    else:
        print(f"codex-umwelt-wake: {message}", file=sys.stderr, flush=True)


def _umwelt_package_root(config_path: Path) -> Path | None:
    for base in (config_path.parent, Path.home() / ".umwelt"):
        root = base / "marketplace" / "plugins" / "umwelt"
        if (root / "umwelt" / "client_auth.py").is_file() and (root / "umwelt" / "engine_api.py").is_file():
            return root
    return None


def _import_umwelt(name: str, config_path: Path) -> tuple[Any, str | None]:
    """(module, None), or (None, failure class name). A failed import is tried again next call."""
    try:
        root = _umwelt_package_root(config_path)
        if root is None:
            return None, "ModuleNotFoundError"
        if str(root) not in sys.path:
            sys.path.append(str(root))  # never insert: its `tools` must not shadow engram's
        return importlib.import_module(f"umwelt.{name}"), None
    except (Exception, SystemExit) as exc:  # a broken install must not end the watcher
        return None, type(exc).__name__


def _identity_key_present() -> bool:
    """The test client_auth._key_path makes, for when client_auth cannot be imported."""
    env = os.environ.get("UMWELT_IDENTITY_KEY", "").strip()
    return os.path.exists(env or os.path.expanduser("~/.umwelt/identity_key"))


def _auth_failed(key: tuple[str, str], failure_class: str, *, log_once: bool = False) -> WorldAuthUnavailable:
    """Record a failed attempt and return the failure to raise."""
    streak, _, previous = _AUTH_BACKOFF.get(key, (0, 0.0, None))
    failure = WorldAuthUnavailable(failure_class, log_once=log_once)
    if log_once and previous is not None and previous.log_once:
        failure.already_logged = previous.already_logged
    delay = _AUTH_RETRY_DELAYS_S[min(streak, len(_AUTH_RETRY_DELAYS_S) - 1)]
    _AUTH_BACKOFF[key] = (streak + 1, time.monotonic() + delay, failure)
    return failure


def _auth_headers(client_auth: Any, key: tuple[str, str], session: Any) -> dict[str, str]:
    try:
        headers = client_auth.get_auth_header(key[0], key[1], session)
        if any("\r" in value or "\n" in value for value in headers.values()):
            # http.client would quote the whole value, token included, in its error.
            session.invalidate()
            raise ValueError("unusable header value")
    except Exception as exc:
        reason = getattr(getattr(exc, "reason", None), "name", None)
        raise _auth_failed(key, reason or type(exc).__name__) from None
    return headers  # the delay is reset by an accepted read, not by a login alone


class WorldClient:
    def __init__(self, context: UmweltContext, logger: Logger | None = None):
        self.context = context
        self.logger = logger

    def _client_modules(self, key: tuple[str, str]) -> tuple[Any, Any]:
        """(engine_api, client_auth), either of them None. Raises when nothing may be sent."""
        config_path = self.context.config_path or DEFAULT_UMWELT_CONFIG
        backoff = _AUTH_BACKOFF.get(key)
        if backoff is not None and time.monotonic() < backoff[1]:
            raise backoff[2].with_traceback(None)
        engine_api, engine_failure = _import_umwelt("engine_api", config_path)
        client_auth, auth_failure = _import_umwelt("client_auth", config_path)
        if client_auth is None:
            if _identity_key_present():
                raise _auth_failed(key, auth_failure, log_once=True)
            _AUTH_BACKOFF.pop(key, None)
        if _umwelt_package_root(config_path) is None:
            _log_once(self.logger, "package", "umwelt client package not found; "
                      "requests go out without the engine and auth headers")
        else:
            if engine_api is None:
                _log_once(self.logger, "engine_api", f"umwelt engine_api cannot be imported "
                          f"({engine_failure}); requests go out without the engine header")
            if client_auth is None:
                _log_once(self.logger, "client_auth", f"umwelt client_auth cannot be imported "
                          f"({auth_failure}); requests go out without authentication")
        return engine_api, client_auth

    def _request(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.context.world_url + path
        key = (self.context.world_url, self.context.self_name)
        engine_api, client_auth = self._client_modules(key)
        session = None
        if client_auth is not None:
            # The same guard as the other clients, before any token is attached.
            try:
                client_auth.resolve_world_url(explicit=self.context.world_url)
            except client_auth.WorldUrlError as exc:
                raise RuntimeError(f"world URL refused ({type(exc).__name__})") from None
            session = _SESSIONS.get(key)
            if session is None:
                session = _SESSIONS[key] = client_auth.AgentSession()
        data_bytes = None if payload is None else json.dumps(payload).encode("utf-8")
        for attempt in (0, 1):
            auth = {} if client_auth is None else _auth_headers(client_auth, key, session)
            headers = dict(auth)
            if engine_api is not None:
                headers.update(engine_api.client_headers())
            if data_bytes is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data_bytes, headers=headers)
            try:
                if client_auth is not None:  # follows no redirect: a token stays on this host
                    opened = client_auth.urlopen_with_cert_fallback(req, 10)
                else:
                    opened = urllib.request.urlopen(req, timeout=10)
                with opened as response:
                    data = json.load(response)
                if data_bytes is not None:  # the plain place list does not prove the token
                    _AUTH_BACKOFF.pop(key, None)
                break
            except urllib.error.HTTPError as exc:
                if exc.code != 401 or not auth:
                    line = engine_api.mismatch_line_from_http_error(exc) if engine_api is not None else None
                    if line:
                        _log_once(self.logger, "engine_mismatch", " ".join(line.split())[:400]
                                  + " (after an umwelt upgrade, restart this bridge)")
                    raise
                if attempt == 0:
                    session.invalidate()
                    continue
                # A fresh token was rejected too. The world judges the token, not the place, so
                # this is a failed login: it ends the poll, and the next login waits.
                raise _auth_failed(key, "TokenRejected, HTTP 401") from None
        if not isinstance(data, dict):
            raise RuntimeError(f"unexpected Umwelt payload shape from {path}")
        return data

    def places(self) -> list[str]:
        payload = self._request("/umwelt/places")
        places = payload.get("places") or []
        return [str(p["id"]) for p in places if isinstance(p, dict) and p.get("id")]

    def crossings(self, place_id: str, since: int | str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"agent": self.context.self_name, "place": place_id, "limit": 200}
        if since is not None:
            payload["since"] = since
        return self._request("/umwelt/crossings_here", payload)

    def crossings_for_agent(self, since: int | str | None = None) -> dict[str, Any]:
        """Read this agent's crossings across all places through one cursor.

        Only route-unavailable responses select the compatibility fallback.
        Other HTTP failures still mean that this poll failed and must stay
        visible to the managed bridge's ordinary outage handling.
        """
        payload: dict[str, Any] = {
            "viewer": self.context.self_name,
            "agent": self.context.self_name,
        }
        if since is not None:
            payload["since"] = since
        try:
            return self._request("/umwelt/crossings_for_agent", payload)
        except urllib.error.HTTPError as exc:
            if exc.code in _AGENT_ENDPOINT_FALLBACK_CODES:
                raise AgentCrossingsUnavailable(
                    f"HTTP {exc.code} from crossings_for_agent"
                ) from exc
            raise


def newer_cursor(*candidates: int | str | None) -> int | str | None:
    """Return the latest valid Umwelt sequence from cursor candidates.

    The world API documents positions as integer sequence numbers.  Preserve
    the originally persisted value so a legacy numeric-string cursor is still
    sent back unchanged, but fail loudly rather than ordering opaque tokens
    lexically and silently replaying or dropping crossings.
    """
    known = [candidate for candidate in candidates if candidate is not None]
    if not known:
        return None
    try:
        return max(known, key=int)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Umwelt cursor must be an integer sequence") from exc


def older_cursor(*candidates: int | str | None) -> int | str | None:
    """Return the earliest cursor, treating a present null as the origin."""
    if any(candidate is None for candidate in candidates):
        return None
    try:
        return min(candidates, key=int)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Umwelt cursor must be an integer sequence") from exc


def fallback_reconciliation_since(cursors: dict[str, Any]) -> int | str | None:
    """Return the safe agent-stream lower bound after per-place polling.

    Per-place reads are not an atomic snapshot.  Resume the agent stream from
    the oldest position and suppress crossings already covered by their own
    place cursor below.  Starting at the newest place cursor would skip a
    crossing written to an earlier-polled place during the fallback cycle.
    """
    bounds = [
        cursor
        for key, cursor in cursors.items()
        if key == _AGENT_CURSOR_KEY or key.startswith("place_")
    ]
    return older_cursor(*bounds) if bounds else None


def crossing_is_after_place_cursor(crossing: dict[str, Any], place_cursor: Any) -> bool:
    """Whether a reconciled agent crossing was not already read per-place."""
    if place_cursor is None:
        return True
    sequence = crossing.get("seq")
    try:
        return int(sequence) > int(place_cursor)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "cannot reconcile agent crossing without an integer sequence"
        ) from exc


def _read_place(world: WorldClient, place_id: str, since: int | str | None, logger: Logger) -> dict[str, Any] | None:
    """One place of the sweep. None when the world answered with an HTTP error: the
    place is skipped. Logged once per change. A rejected token is not an answer
    about the place: it ends the poll as WorldAuthUnavailable."""
    key = (getattr(world.context, "world_url", None), world.context.self_name, place_id)
    try:
        response = world.crossings(place_id, since)
    except urllib.error.HTTPError as exc:
        if _REFUSED_PLACES.get(key) != exc.code:
            _REFUSED_PLACES[key] = exc.code
            logger.log(f"umwelt place {bounded_meta(place_id)} refused (HTTP {exc.code}); skipping it")
        return None
    if _REFUSED_PLACES.pop(key, None) is not None:
        logger.log(f"umwelt place {bounded_meta(place_id)} reads again")
    return response


def poll_umwelt_places(world: WorldClient, state: dict[str, Any], logger: Logger) -> str:
    """Run the pre-agent-stream poller as a one-cycle compatibility fallback.

    When an agent-wide cursor exists, it is the lower bound for a newly seen
    place.  A retained per-place cursor can only narrow that read further.
    """
    places = world.places()
    cursors = state.setdefault("cursors", {})
    agent_cursor_present = _AGENT_CURSOR_KEY in cursors
    agent_cursor = cursors.get(_AGENT_CURSOR_KEY)
    if not state.get("seeded"):
        seeded = 0
        for place_id in places:
            resp = _read_place(world, place_id, None, logger)
            if resp is None:
                continue
            cursors[place_id] = resp.get("to_position")
            seeded += 1
        if places and not seeded:
            # No place gave a position: seed again next cycle. Marked as seeded without any
            # cursor, a later agent-wide read would start at the origin and replay old crossings.
            raise EveryPlaceRefused("every place refused the read")
        state["seeded"] = True
        state["umwelt_coverage"] = "per-place-fallback"
        logger.log(f"armed for {world.context.self_name}: seeded {seeded} places")
        return "seeded"

    read = 0
    for place_id in places:
        place_cursor_present = place_id in cursors
        effective_since = newer_cursor(agent_cursor, cursors.get(place_id))
        # Without either cursor there is no safe lower bound, so retain the
        # original forward-only per-place seed.  Once the agent stream has a
        # real position, a missing place cursor must NOT become a new seed: it
        # could otherwise swallow crossings newer than that agent-wide point.
        if not place_cursor_present and (not agent_cursor_present or effective_since is None):
            resp = _read_place(world, place_id, None, logger)
            if resp is not None:
                cursors[place_id] = resp.get("to_position")
                read += 1
            continue

        resp = _read_place(world, place_id, effective_since, logger)
        if resp is None:
            # Everything up to effective_since was handled already. Keeping an older place
            # cursor would deliver it again when the agent-wide stream is back.
            cursors[place_id] = effective_since
            continue
        read += 1
        for crossing in resp.get("crossings", []) or []:
            if not isinstance(crossing, dict):
                continue
            event = build_event(place_id, crossing, world.context.self_name)
            if event is not None:
                enqueue_event(state, event, logger)
        if "to_position" in resp:
            cursors[place_id] = resp.get("to_position")
    state["umwelt_coverage"] = "per-place-fallback"
    if places and not read:
        raise EveryPlaceRefused("every place refused the read")
    return "polled"


def agent_crossing_place(crossing: dict[str, Any]) -> str:
    """Return the same place identity used by the old per-place event IDs."""
    return bounded_meta(crossing.get("destination") or crossing.get("place_id"))


def poll_umwelt(world: WorldClient, state: dict[str, Any], logger: Logger) -> str:
    """Poll one agent-wide stream, falling back only for a missing endpoint.

    A state created by the v6 per-place fallback resumes through the oldest
    fallback cursor, then uses the individual place cursors to suppress the
    overlap.  That preserves crossings written while the fallback walked its
    places without relying on the bounded delivery-ID dedupe cache.  A legacy
    pre-v6 per-place-only state has no fallback coverage marker and still
    migrates forward-only, without replaying its historical crossings.
    """
    cursors = state.setdefault("cursors", {})
    agent_seeded = _AGENT_CURSOR_KEY in cursors
    reconciling_fallback = state.get("umwelt_coverage") == "per-place-fallback"
    since = (
        fallback_reconciliation_since(cursors)
        if reconciling_fallback
        else cursors.get(_AGENT_CURSOR_KEY)
    )
    try:
        response = world.crossings_for_agent(since)
    except AgentCrossingsUnavailable:
        return poll_umwelt_places(world, state, logger)

    if not agent_seeded and not reconciling_fallback:
        # Presence is the seed-complete marker; the legitimate cursor value
        # may be None when the world has no crossings yet.  On the next poll
        # we must process a newly appeared first crossing, not seed it away.
        cursors[_AGENT_CURSOR_KEY] = response.get("to_position")
        state["seeded"] = True
        state["umwelt_coverage"] = "agent-wide"
        logger.log(f"armed for {world.context.self_name}: seeded 1 agent-wide stream")
        return "seeded"

    for crossing in response.get("crossings", []) or []:
        if not isinstance(crossing, dict):
            continue
        place_id = agent_crossing_place(crossing)
        if reconciling_fallback and not crossing_is_after_place_cursor(
            crossing, cursors.get(place_id)
        ):
            continue
        event = build_event(place_id, crossing, world.context.self_name)
        if event is not None:
            enqueue_event(state, event, logger)
    # Fallback recovery must establish the agent-stream marker even when the
    # endpoint has no sequence yet.  Key presence, rather than a non-null
    # cursor value, distinguishes that recovered empty stream from no stream.
    if reconciling_fallback or response.get("to_position") is not None:
        cursors[_AGENT_CURSOR_KEY] = response.get("to_position")
    state["seeded"] = True
    state["umwelt_coverage"] = "agent-wide"
    return "polled"


def parse_started_at(marker: dict[str, Any]) -> float:
    started_at = marker.get("started_at")
    if not isinstance(started_at, str):
        return 0.0
    try:
        return datetime.fromisoformat(started_at).timestamp()
    except ValueError:
        return 0.0


def list_session_candidates(sessions_dir: Path) -> list[SessionCandidate]:
    candidates: list[SessionCandidate] = []
    for path in sessions_dir.glob("*.json"):
        try:
            marker = json.loads(read_regular_text(path, encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(marker, dict):
            continue
        session_id = marker.get("session_id")
        transcript_path = marker.get("transcript_path")
        if marker.get("role") != "interactive":
            continue
        if not isinstance(session_id, str) or not session_id:
            continue
        if not isinstance(transcript_path, str) or "/.codex/sessions/" not in transcript_path.replace("\\", "/"):
            continue
        transcript = Path(transcript_path)
        try:
            transcript_mtime = transcript.stat().st_mtime
        except OSError:
            transcript_mtime = 0.0
        try:
            marker_mtime = path.stat().st_mtime
        except OSError:
            continue  # the marker itself vanished after the read: nothing to list
        candidates.append(
            SessionCandidate(
                thread_id=session_id,
                marker_path=path,
                transcript_path=transcript,
                recency=(parse_started_at(marker), transcript_mtime, marker_mtime),
            )
        )
    candidates.sort(key=lambda item: item.recency, reverse=True)
    return candidates


def discover_codex_thread_id(sessions_dir: Path, override: str | None = None) -> str | None:
    if override:
        return override
    candidates = list_session_candidates(sessions_dir)
    if not candidates:
        return None
    return candidates[0].thread_id


def _thread_status(thread_read_result: dict[str, Any]) -> str:
    return str((((thread_read_result.get("thread") or {}).get("status") or {}).get("type") or "")).strip()


def resolve_live_thread(
    rpc: BaseRpc,
    sessions_dir: Path,
    override: str | None = None,
) -> ThreadResolution | None:
    candidates = (
        [SessionCandidate(thread_id=override, marker_path=None, transcript_path=None, recency=(float("inf"), float("inf"), float("inf")))]
        if override
        else list_session_candidates(sessions_dir)
    )
    for candidate in candidates:
        try:
            result = rpc.call("thread/read", {"threadId": candidate.thread_id, "includeTurns": False})
        except RpcProtocolError:
            raise
        except Exception:
            continue
        status = _thread_status(result)
        # The newest loaded thread is the one in use, also after an error: going
        # on to an older idle one would wake the wrong session (#5609).
        if status in {"active", "idle", "systemError"}:
            return ThreadResolution(thread_id=candidate.thread_id, status=status)
    return None


def thread_contains_client_message(thread_read_result: dict[str, Any], client_user_message_id: str) -> bool:
    turns = ((thread_read_result.get("thread") or {}).get("turns") or [])
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        for item in turn.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "userMessage" and item.get("clientId") == client_user_message_id:
                return True
    return False


def thread_turns(thread_read_result: dict[str, Any]) -> list[dict[str, Any]]:
    return [turn for turn in (((thread_read_result.get("thread") or {}).get("turns") or [])) if isinstance(turn, dict)]


def _turn_items(turn: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in (turn.get("items") or []) if isinstance(item, dict)]


def _latest_turn_boundary(turns: list[dict[str, Any]]) -> tuple[str | None, int]:
    for turn in reversed(turns):
        turn_id = str(turn.get("id") or "").strip() or None
        items = _turn_items(turn)
        if turn_id is not None:
            return turn_id, len(items) - 1
    return None, -1


def recover_collab_completion_events(
    thread_read_result: dict[str, Any],
    *,
    target_thread_id: str,
    state: dict[str, Any],
    logger: Logger | None = None,
) -> int:
    recovery = monitor_recovery_state(state)
    if recovery.get("thread_id") != target_thread_id:
        recovery.clear()
        recovery.update(default_monitor_recovery())
        recovery["thread_id"] = target_thread_id

    turns = thread_turns(thread_read_result)
    recent_turns = turns[-MAX_MONITOR_RECOVERY_TURNS:]
    latest_turn_id, _latest_item_index = _latest_turn_boundary(recent_turns)
    thread_status = _thread_status(thread_read_result)
    if recent_turns and latest_turn_id is None:
        raise RuntimeError("codex monitor recovery requires turn ids in thread/read includeTurns snapshots")

    if not recent_turns:
        recovery["armed"] = True
        return 0

    entries_by_turn: dict[str, list[dict[str, Any]]] = {}
    terminal_count = 0
    for turn in recent_turns:
        turn_id = str(turn.get("id") or "").strip()
        if not turn_id:
            continue
        turn_entries: list[dict[str, Any]] = []
        for item in _turn_items(turn):
            event = parse_collab_completion_item(item, target_thread_id)
            if event is None:
                continue
            terminal_count += 1
            turn_entries.append(event)
        if turn_entries:
            entries_by_turn[turn_id] = turn_entries

    if terminal_count > MAX_MONITOR_RECOVERY_ITEMS:
        raise RuntimeError(
            "codex monitor recovery exceeded bounded terminal-item scan "
            f"({terminal_count}>{MAX_MONITOR_RECOVERY_ITEMS})"
        )

    seen_ids = seen_terminal_event_ids(recovery)
    enqueued = 0
    if not recovery.get("armed"):
        replay_ids: set[str] = set()
        # Brand-new watcher bootstrap: when the parent thread is already idle,
        # replay only completions from the latest visible turn so we can wake for
        # the outstanding idle child result without flooding older history.
        if thread_status == "idle" and latest_turn_id is not None:
            replay_ids = {event["id"] for event in entries_by_turn.get(latest_turn_id, [])}
        for turn_id, turn_events in entries_by_turn.items():
            for event in turn_events:
                event_id = event["id"]
                if event_id in seen_ids:
                    continue
                remember_seen_terminal_event_id(recovery, event_id)
                seen_ids.add(event_id)
                if turn_id == latest_turn_id and event_id in replay_ids and enqueue_event(state, event, logger=logger):
                    enqueued += 1
        recovery["armed"] = True
        return enqueued

    for turn in recent_turns:
        turn_id = str(turn.get("id") or "").strip()
        if not turn_id:
            continue
        for event in entries_by_turn.get(turn_id, []):
            event_id = event["id"]
            if event_id in seen_ids:
                continue
            remember_seen_terminal_event_id(recovery, event_id)
            seen_ids.add(event_id)
            if enqueue_event(state, event, logger=logger):
                enqueued += 1

    return enqueued


def turn_contains_client_message(turn: dict[str, Any], client_user_message_id: str) -> bool:
    for item in turn.get("items") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "userMessage" and item.get("clientId") == client_user_message_id:
            return True
    return False


def locate_turn(thread_read_result: dict[str, Any], *, turn_id: str | None = None, client_user_message_id: str | None = None) -> dict[str, Any] | None:
    turns = thread_turns(thread_read_result)
    if turn_id:
        for turn in turns:
            if str(turn.get("id") or "") == turn_id:
                return turn
    if client_user_message_id:
        for turn in turns:
            if turn_contains_client_message(turn, client_user_message_id):
                return turn
    return None


def turn_status_text(turn: dict[str, Any] | None) -> str | None:
    if not isinstance(turn, dict):
        return None
    status = turn.get("status")
    if isinstance(status, str):
        return status
    if status is None:
        return None
    return str(status)


def turn_is_active(turn: dict[str, Any] | None) -> bool:
    if not isinstance(turn, dict):
        return False
    status = (turn_status_text(turn) or "").casefold()
    if status in {"inprogress", "active", "queued"}:
        return True
    return turn.get("completedAt") is None and status not in {"completed", "failed", "cancelled"}


def turn_failed(turn: dict[str, Any] | None) -> bool:
    """True for a turn that ended with an error, also one Codex calls interrupted."""
    status = (turn_status_text(turn) or "").casefold()
    return status == "failed" or (status == "interrupted" and bool((turn or {}).get("error")))


def turn_ended_well(turn: dict[str, Any] | None) -> bool:
    """Not true for a turn a person stopped: it does not show that turns work again."""
    return (turn_status_text(turn) or "").casefold() == "completed"


def turn_error_name(turn: dict[str, Any] | None) -> str | None:
    """The kind of error, never its message, which can hold text of the session."""
    error = (turn or {}).get("error")
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if isinstance(info, dict):
        info = next(iter(info), None)
    return bounded_meta(info, 48) if isinstance(info, str) and info else None


def error_wait_text(wait: dict[str, Any]) -> str:
    cause = f" ({wait['error']})" if wait.get("error") else ""
    return f"thread is in system error{cause}, failure {wait['failures']}, next try at {utc_text(wait['next_try_at'])}"


def note_thread_failure(
    state: dict[str, Any],
    thread_id: str,
    turn: dict[str, Any] | None,
    logger: Logger,
) -> dict[str, Any]:
    previous = state.get("error_wait") or {}
    if previous.get("thread_id") != thread_id:
        previous = {}
    failures = previous.get("failures", 0) + 1
    delay = min(ERROR_RETRY_FIRST_S * 2 ** min(failures - 1, 16), ERROR_RETRY_MAX_S)
    wait = {
        "thread_id": thread_id,
        "failures": failures,
        "next_try_at": _now() + delay,
        "failed_turn_id": (turn or {}).get("id") or previous.get("failed_turn_id"),
        "error": turn_error_name(turn) if turn else previous.get("error"),
    }
    state["error_wait"] = wait
    logger.log(f"thread {thread_id}: {error_wait_text(wait)}")
    return wait


def end_error_wait(state: dict[str, Any], thread_id: str, reason: str, logger: Logger) -> None:
    if state.get("error_wait") is not None:
        logger.log(f"error wait of thread {thread_id} ended: {reason}")
        state["error_wait"] = None


def good_turn_since_failure(turns: list[dict[str, Any]], failed_turn_id: str | None) -> bool:
    """A turn that ended well after the failed one. If the failed turn is not in the
    list, only the latest turn can tell."""
    ids = [turn.get("id") for turn in turns]
    later = turns[ids.index(failed_turn_id) + 1:] if failed_turn_id in ids else turns[-1:]
    return any(turn_ended_well(turn) for turn in later)


def missing_long_enough(active_wake: dict[str, Any]) -> bool:
    """True when the wake turn has been missing from a thread in system error for ERROR_RETRY_FIRST_S."""
    now, since = _now(), active_wake.get("missing_since")
    if type(since) not in (int, float) or not 0 <= since <= now:
        since = active_wake["missing_since"] = now
    return now - since >= ERROR_RETRY_FIRST_S


def hold_after_error(
    state: dict[str, Any],
    rpc: BaseRpc,
    thread_id: str,
    thread_status: str,
    logger: Logger,
) -> DeliveryResult | None:
    """None when a turn may start now; otherwise the wait, by its name."""
    wait = state.get("error_wait")
    if wait is not None and wait["thread_id"] != thread_id:
        end_error_wait(state, wait["thread_id"], "another thread is in use", logger)
        wait = None
    if wait is None and thread_status != "systemError":
        return None
    if wait is not None:
        # A clock that was set back must not stretch the wait.
        wait["next_try_at"] = min(wait["next_try_at"], _now() + ERROR_RETRY_MAX_S)
    # The turns are read only when they can change the answer: this runs each cycle.
    if wait is None or thread_status != "systemError" or _now() >= wait["next_try_at"]:
        turns = thread_turns(rpc.call("thread/read", {"threadId": thread_id, "includeTurns": True}))
        if wait is not None and good_turn_since_failure(turns, wait.get("failed_turn_id")):
            end_error_wait(state, thread_id, "a later turn ended well", logger)
            wait = None
        if wait is None:
            if thread_status != "systemError":
                return None
            wait = note_thread_failure(state, thread_id, turns[-1] if turns else None, logger)
    if _now() < wait["next_try_at"]:
        return DeliveryResult(status="waiting_after_error", detail=error_wait_text(wait), thread_id=thread_id)
    logger.log(f"thread {thread_id}: trying again after failure {wait['failures']}")
    return None


def reconcile_inflight_batch(
    rpc: BaseRpc,
    inflight: dict[str, Any],
) -> tuple[str, bool]:
    result = rpc.call("thread/read", {"threadId": inflight["thread_id"], "includeTurns": True})
    status = _thread_status(result)
    return status, thread_contains_client_message(result, inflight["client_user_message_id"])


def reconcile_inflight_batch_detail(
    rpc: BaseRpc,
    inflight: dict[str, Any],
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    result = rpc.call("thread/read", {"threadId": inflight["thread_id"], "includeTurns": True})
    status = _thread_status(result)
    turn = locate_turn(result, client_user_message_id=inflight["client_user_message_id"])
    return result, status, turn


def close_active_wake_interval(
    state: dict[str, Any],
    active_wake: dict[str, Any],
    *,
    logger: Logger | None = None,
) -> None:
    state["active_wake"] = None
    if logger is not None:
        logger.log(f"closed active wake interval {active_wake.get('client_user_message_id')}")


def clear_unconfirmed_steer(
    active_wake: dict[str, Any],
    *,
    logger: Logger | None = None,
) -> None:
    steer = active_wake.get("steer_inflight")
    if not isinstance(steer, dict):
        return
    if logger is not None:
        logger.log(
            "steer acceptance not confirmed; retaining queued follow-up batch "
            f"{steer.get('client_user_message_id')} for post-idle delivery"
        )
    active_wake["steer_inflight"] = None


def active_wake_wait_detail(active_wake: dict[str, Any], *, default: str) -> str:
    if active_wake.get("steer_inflight"):
        return "active wake steer batch pending reconciliation"
    if active_wake.get("steer_state") == "unsupported":
        reason = bounded_meta(active_wake.get("steer_blocked_reason"), 120)
        return f"active wake follow-up deferred until idle ({reason})"
    return default


def mark_active_wake_nonsteerable(active_wake: dict[str, Any], detail: str) -> None:
    active_wake["steer_state"] = "unsupported"
    active_wake["steer_blocked_reason"] = detail
    active_wake["steer_inflight"] = None


def steer_error_is_nonsteerable(exc: Exception) -> bool:
    return isinstance(exc, RpcError)


def daemon_socket_path() -> str | None:
    try:
        out = subprocess.run(
            ["codex", "app-server", "daemon", "version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    try:
        data = json.loads(out.stdout)
    except Exception:
        return None
    socket_path = data.get("socketPath")
    return socket_path if isinstance(socket_path, str) and socket_path else None


def resolve_transport_target(app_server: str) -> TransportTarget:
    parsed = urllib.parse.urlparse(app_server)
    if parsed.scheme in {"ws", "wss"}:
        return TransportTarget(kind="websocket", value=app_server)
    if parsed.scheme in {"proxy", "unix"}:
        sock = parsed.path or daemon_socket_path()
        if not sock:
            raise RuntimeError("managed app-server socket unavailable")
        return TransportTarget(kind=parsed.scheme, value=sock)
    raise RuntimeError(f"unsupported app-server transport: {app_server}")


class BaseRpc:
    def __init__(self) -> None:
        self._pending_notifications: deque[dict[str, Any]] = deque()

    def initialize(self) -> None:
        self.call(
            "initialize",
            {
                "clientInfo": {
                    "name": "engram_codex_umwelt_wake",
                    "title": "ENGRAM Codex Umwelt Wake",
                    "version": "0.1.0",
                }
            },
        )
        self.notify("initialized", {})

    def notify(self, method: str, params: dict[str, Any]) -> None:
        raise NotImplementedError

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def _recv_json(self, timeout: float) -> dict[str, Any]:
        raise NotImplementedError

    @staticmethod
    def _validate_notification(msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            raise RpcProtocolError("unexpected id-less RPC message without a valid notification method")

    def _preserve_notification(self, msg: dict[str, Any]) -> None:
        self._validate_notification(msg)
        if len(self._pending_notifications) >= MAX_PENDING_RPC_NOTIFICATIONS:
            raise RuntimeError("pending websocket notification queue exceeded limit")
        self._pending_notifications.append(msg)

    def drain_buffered_notifications(self) -> list[dict[str, Any]]:
        notifications = list(self._pending_notifications)
        self._pending_notifications.clear()
        return notifications

    def _recv_response(self, request_id: int, method: str) -> dict[str, Any]:
        deadline = time.monotonic() + REPLY_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timeout waiting for {method} reply")
            msg = self._recv_json(remaining)
            if "id" not in msg:
                self._preserve_notification(msg)
                continue
            if msg.get("id") != request_id:
                raise RpcProtocolError(
                    f"unexpected response id while waiting for {method}: "
                    f"expected {request_id}, got {msg.get('id')!r}"
                )
            return msg

    def recv_notification(self, timeout: float) -> dict[str, Any]:
        if self._pending_notifications:
            return self._pending_notifications.popleft()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timeout waiting for websocket notification")
            msg = self._recv_json(remaining)
            if "id" in msg:
                raise RpcProtocolError("unexpected response while waiting for RPC notification")
            self._validate_notification(msg)
            return msg


class WebsocketRpc(BaseRpc):
    def __init__(self, endpoint: str):
        super().__init__()
        self.endpoint = endpoint
        self.conn = None
        self.request_id = 0

    def __enter__(self) -> "WebsocketRpc":
        self.conn = ws_connect(
            self.endpoint,
            open_timeout=WS_OPEN_TIMEOUT,
            close_timeout=WS_OPEN_TIMEOUT,
            ping_interval=None,
            max_size=WS_MESSAGE_LIMIT,
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def notify(self, method: str, params: dict[str, Any]) -> None:
        assert self.conn is not None
        self.conn.send(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}))

    def _recv_json(self, timeout: float) -> dict[str, Any]:
        assert self.conn is not None
        self.conn.socket.settimeout(timeout)
        raw = self.conn.recv()
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            raise RuntimeError("unexpected websocket JSON message shape")
        return msg

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.conn is not None
        self.request_id += 1
        req_id = self.request_id
        self.conn.send(json.dumps({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }))
        msg = self._recv_response(req_id, method)
        if "error" in msg:
            raise RpcError(json.dumps(msg["error"], ensure_ascii=False, sort_keys=True))
        result = msg.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"unexpected result shape for {method}: {type(result).__name__}")
        return result


class StreamIo:
    def read(self, size: int, timeout: float) -> bytes:
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class SocketStreamIo(StreamIo):
    def __init__(self, sock: socket.socket):
        self.sock = sock

    def read(self, size: int, timeout: float) -> bytes:
        self.sock.settimeout(timeout)
        return self.sock.recv(size)

    def write(self, data: bytes) -> None:
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()


class ProcessStreamIo(StreamIo):
    def __init__(self, proc: subprocess.Popen[bytes]):
        self.proc = proc

    def read(self, size: int, timeout: float) -> bytes:
        assert self.proc.stdout is not None
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            raise TimeoutError("timeout waiting for proxy stream data")
        if hasattr(self.proc.stdout, "read1"):
            return self.proc.stdout.read1(size)
        return self.proc.stdout.read(size)

    def write(self, data: bytes) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def close(self) -> None:
        if self.proc.stdin is not None:
            self.proc.stdin.close()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)

    def stderr_text(self) -> str:
        if self.proc.stderr is None:
            return ""
        return self.proc.stderr.read().decode("utf-8", errors="replace").strip()


class StreamWebSocketRpc(BaseRpc):
    def __init__(self):
        super().__init__()
        self.io: StreamIo | None = None
        self.request_id = 0
        self._read_buffer = bytearray()
        self._close_sent = False

    def _connect(self) -> StreamIo:
        raise NotImplementedError

    def __enter__(self):
        self.io = self._connect()
        self._handshake()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self.io is not None and not self._close_sent:
                self._send_frame(0x8, b"")
        except Exception:
            pass
        if self.io is not None:
            self.io.close()
            self.io = None

    def _read_more(self, timeout: float) -> None:
        assert self.io is not None
        chunk = self.io.read(65536, timeout)
        if not chunk:
            extra = ""
            if isinstance(self.io, ProcessStreamIo):
                stderr = self.io.stderr_text()
                if stderr:
                    extra = f": {stderr}"
            raise RuntimeError(f"websocket stream closed before reply{extra}")
        self._read_buffer.extend(chunk)
        if len(self._read_buffer) > WS_MESSAGE_LIMIT:
            raise RuntimeError("websocket buffer exceeded configured limit")

    def _read_exact(self, size: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._read_buffer) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timeout reading websocket stream")
            self._read_more(remaining)
        data = bytes(self._read_buffer[:size])
        del self._read_buffer[:size]
        return data

    def _handshake(self) -> None:
        assert self.io is not None
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.io.write(
            (
                "GET /rpc HTTP/1.1\r\n"
                "Host: localhost\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "\r\n"
            ).encode("ascii")
        )
        deadline = time.monotonic() + HTTP_OPEN_TIMEOUT
        while b"\r\n\r\n" not in self._read_buffer:
            if len(self._read_buffer) > HTTP_READ_LIMIT:
                raise RuntimeError("websocket handshake headers exceeded limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timeout waiting for websocket handshake")
            self._read_more(remaining)
        header_bytes, rest = bytes(self._read_buffer).split(b"\r\n\r\n", 1)
        self._read_buffer = bytearray(rest)
        lines = header_bytes.decode("latin-1").split("\r\n")
        if not lines or not lines[0].startswith("HTTP/1.1 101"):
            raise RuntimeError(f"websocket upgrade failed: {lines[0] if lines else 'missing status line'}")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" not in line:
                continue
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise RuntimeError("websocket upgrade returned unexpected accept key")
        if headers.get("upgrade", "").casefold() != "websocket":
            raise RuntimeError("websocket upgrade missing Upgrade: websocket")
        if "upgrade" not in headers.get("connection", "").casefold():
            raise RuntimeError("websocket upgrade missing Connection: Upgrade")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self.io is not None
        mask = secrets.token_bytes(4)
        out = bytearray([(0x80 | opcode), 0x80])
        length = len(payload)
        if length < 126:
            out[1] |= length
        elif length < 65536:
            out[1] |= 126
            out.extend(struct.pack("!H", length))
        else:
            out[1] |= 127
            out.extend(struct.pack("!Q", length))
        out.extend(mask)
        out.extend(bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload)))
        if opcode == 0x8:
            self._close_sent = True
        self.io.write(bytes(out))

    def _recv_frame(self, timeout: float) -> tuple[int, bool, bytes]:
        first_two = self._read_exact(2, timeout)
        first, second = first_two[0], first_two[1]
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2, timeout))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8, timeout))[0]
        masked = bool(second & 0x80)
        mask = self._read_exact(4, timeout) if masked else b""
        if length > WS_MESSAGE_LIMIT:
            raise RuntimeError("websocket frame exceeded configured limit")
        payload = self._read_exact(length, timeout)
        if masked:
            payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
        return opcode, fin, payload

    def _recv_json(self, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timeout waiting for websocket message")
            opcode, fin, payload = self._recv_frame(remaining)
            if not fin:
                raise RuntimeError("fragmented websocket messages are unsupported")
            if opcode == 0x1:
                msg = json.loads(payload.decode("utf-8"))
                if not isinstance(msg, dict):
                    raise RuntimeError("unexpected websocket JSON message shape")
                return msg
            if opcode == 0x8:
                detail = payload.decode("utf-8", errors="replace")
                raise RuntimeError(f"websocket peer closed connection: {detail}")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            raise RuntimeError(f"unsupported websocket opcode: {opcode}")

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps({"method": method, "params": params}, separators=(",", ":")).encode("utf-8"))

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.request_id += 1
        req_id = self.request_id
        self._send_frame(
            0x1,
            json.dumps({"id": req_id, "method": method, "params": params}, separators=(",", ":")).encode("utf-8"),
        )
        msg = self._recv_response(req_id, method)
        if "error" in msg:
            raise RpcError(json.dumps(msg["error"], ensure_ascii=False, sort_keys=True))
        result = msg.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"unexpected result shape for {method}: {type(result).__name__}")
        return result


class UnixSocketRpc(StreamWebSocketRpc):
    def __init__(self, socket_path: str):
        super().__init__()
        self.socket_path = socket_path

    def _connect(self) -> StreamIo:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(HTTP_OPEN_TIMEOUT)
        sock.connect(self.socket_path)
        return SocketStreamIo(sock)


class ProxyRpc(StreamWebSocketRpc):
    def __init__(self, socket_path: str):
        super().__init__()
        self.socket_path = socket_path

    def _connect(self) -> StreamIo:
        proc = subprocess.Popen(
            ["codex", "app-server", "proxy", "--sock", self.socket_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        return ProcessStreamIo(proc)


def open_rpc(transport: TransportTarget):
    if transport.kind == "websocket":
        return WebsocketRpc(transport.value)
    if transport.kind == "unix":
        return UnixSocketRpc(transport.value)
    if transport.kind == "proxy":
        return ProxyRpc(transport.value)
    raise RuntimeError(f"unsupported transport kind: {transport.kind}")


def queued_codex_target_thread_ids(state: dict[str, Any]) -> set[str]:
    thread_ids: set[str] = set()
    for event in state.get("queue", []):
        if not isinstance(event, dict):
            continue
        if event_source(event) != "codex":
            continue
        # Back from a failed turn: it must not hold the queue to a thread that may be gone (#5609).
        if failed_tries(event):
            continue
        thread_id = str(event.get("target_thread_id") or "").strip()
        if thread_id:
            thread_ids.add(thread_id)
    return thread_ids


def delivery_target_thread_id(
    state: dict[str, Any],
    sessions_dir: Path,
    thread_override: str | None,
) -> tuple[str | None, str | None]:
    # Persisted work is an unresolved delivery interval, so it owns recovery
    # before a live override can select a different thread. Inflight precedes
    # active because it is the earlier unresolved boundary when both survive.
    for key in ("inflight_batch", "active_wake"):
        item = state.get(key)
        if isinstance(item, dict):
            thread_id = str(item.get("thread_id") or "").strip()
            if thread_id:
                return thread_id, None
    queued_target_ids = queued_codex_target_thread_ids(state)
    if len(queued_target_ids) > 1:
        return None, "queued Codex completion events span multiple target threads"
    if queued_target_ids:
        return next(iter(queued_target_ids)), None
    if thread_override:
        return thread_override, None
    return None, None


def notification_target_thread_id(
    state: dict[str, Any],
    ordinary_target_thread_id: str | None,
) -> str | None:
    """Return the thread that owns notifications during persisted wake recovery."""
    # A persisted batch represents a concrete delivery interval. It must own
    # notifications before any current override can select a different live
    # thread. Inflight wins over active because it is the earlier unresolved
    # delivery boundary when a state snapshot contains both.
    for key in ("inflight_batch", "active_wake"):
        item = state.get(key)
        if isinstance(item, dict):
            thread_id = str(item.get("thread_id") or "").strip()
            if thread_id:
                return thread_id
    return ordinary_target_thread_id


def monitor_target_thread_id(
    state: dict[str, Any],
    sessions_dir: Path,
    thread_override: str | None,
) -> tuple[str | None, str | None]:
    target_thread_id, target_error = delivery_target_thread_id(state, sessions_dir, thread_override)
    if target_thread_id or target_error:
        return target_thread_id, target_error
    return discover_codex_thread_id(sessions_dir, thread_override), None


class CodexItemCompletedMonitor:
    def __init__(
        self,
        *,
        app_server: str,
        logger: Logger,
        transport_resolver=resolve_transport_target,
        rpc_opener=open_rpc,
    ) -> None:
        self.app_server = app_server
        self.logger = logger
        self.transport_resolver = transport_resolver
        self.rpc_opener = rpc_opener
        self._rpc_context = None
        self._rpc: BaseRpc | None = None
        self._reconciled_thread_id: str | None = None

    def close(self) -> None:
        if self._rpc_context is None:
            self._rpc = None
            self._reconciled_thread_id = None
            return
        try:
            self._rpc_context.__exit__(None, None, None)
        finally:
            self._rpc_context = None
            self._rpc = None
            self._reconciled_thread_id = None

    def _salvage_buffered_notifications(
        self,
        *,
        state: dict[str, Any],
        target_thread_id: str,
        persist_state=None,
    ) -> int:
        if self._rpc is None:
            return 0
        enqueued = drain_buffered_collab_completion_notifications(
            self._rpc,
            target_thread_id=target_thread_id,
            state=state,
            logger=self.logger,
        )
        if enqueued and persist_state is not None:
            persist_state(state)
        return enqueued

    def _ensure_connected(self) -> None:
        if self._rpc is not None:
            return
        transport = self.transport_resolver(self.app_server)
        rpc_context = self.rpc_opener(transport)
        rpc = rpc_context.__enter__()
        # Keep the just-opened transport reachable while initialize() runs:
        # JSON-RPC notifications can legitimately arrive before its response.
        # drain() salvages the pending, attested notifications if initialize
        # then fails (for example on a mismatched response id).
        self._rpc_context = rpc_context
        self._rpc = rpc
        rpc.initialize()
        self.logger.log(f"connected Codex item/completed monitor via {transport.kind}:{transport.value}")

    def drain(
        self,
        *,
        state: dict[str, Any],
        sessions_dir: Path,
        thread_override: str | None,
        persist_state=None,
    ) -> int:
        target_thread_id, target_error = monitor_target_thread_id(state, sessions_dir, thread_override)
        if target_error:
            self.logger.log(target_error)
            return 0
        if not target_thread_id:
            return 0
        enqueued = 0
        try:
            self._ensure_connected()
        except Exception as exc:
            enqueued += self._salvage_buffered_notifications(
                state=state,
                target_thread_id=target_thread_id,
                persist_state=persist_state,
            )
            self.close()
            self.logger.log(f"Codex item/completed monitor unavailable: {exc}")
            return enqueued

        if self._reconciled_thread_id != target_thread_id:
            assert self._rpc is not None
            try:
                thread_result = self._rpc.call("thread/read", {"threadId": target_thread_id, "includeTurns": True})
                enqueued += recover_collab_completion_events(
                    thread_result,
                    target_thread_id=target_thread_id,
                    state=state,
                    logger=self.logger,
                )
            except Exception:
                self._salvage_buffered_notifications(
                    state=state,
                    target_thread_id=target_thread_id,
                    persist_state=persist_state,
                )
                self.close()
                raise
            self._reconciled_thread_id = target_thread_id
        # recv_notification() drains notifications buffered by the successful
        # thread/read call before it reads the transport. Reaching TimeoutError
        # therefore means that pending buffer is already empty, not discarded.
        while True:
            assert self._rpc is not None
            try:
                notification = self._rpc.recv_notification(CODEX_NOTIFICATION_DRAIN_TIMEOUT)
            except TimeoutError:
                break
            except Exception as exc:
                enqueued += self._salvage_buffered_notifications(
                    state=state,
                    target_thread_id=target_thread_id,
                    persist_state=persist_state,
                )
                self.logger.log(f"Codex item/completed monitor disconnected: {exc}")
                self.close()
                break
            if enqueue_collab_completion_notification(
                notification,
                target_thread_id=target_thread_id,
                state=state,
                logger=self.logger,
            ):
                enqueued += 1
        return enqueued


def attempt_delivery(
    state: dict[str, Any],
    *,
    app_server: str,
    sessions_dir: Path,
    thread_override: str | None,
    logger: Logger,
    transport_resolver=resolve_transport_target,
    rpc_opener=open_rpc,
    persist_state=None,
    after_inflight_persist=None,
    after_active_wake_persist=None,
    after_steer_inflight_persist=None,
) -> DeliveryResult:
    queue = state.get("queue", [])
    inflight = state.get("inflight_batch")
    active_wake = state.get("active_wake")
    if not queue and not inflight and not active_wake:
        return DeliveryResult(status="idle", detail="queue empty")

    target_thread_id, target_thread_error = delivery_target_thread_id(state, sessions_dir, thread_override)
    if target_thread_error is not None:
        return DeliveryResult(status="waiting_for_thread", detail=target_thread_error)
    status_thread_id = target_thread_id or discover_codex_thread_id(sessions_dir, thread_override)
    # Notifications can arrive while initialize() is waiting for its reply.
    # When recovering persisted work, that work owns the transport interval
    # even if an explicit override now points at a different live thread.
    # Select this before opening the RPC so teardown salvages an initialize-
    # time notification against the thread that actually attests it.
    delivery_notification_thread_id = notification_target_thread_id(state, target_thread_id)

    try:
        transport = transport_resolver(app_server)
    except Exception as exc:
        return DeliveryResult(status="waiting_for_app_server", detail=str(exc), thread_id=status_thread_id)

    def persist_buffered_delivery_notifications(rpc: Any) -> None:
        if drain_buffered_collab_completion_notifications(
            rpc,
            target_thread_id=delivery_notification_thread_id,
            state=state,
            logger=logger,
        ) and persist_state is not None:
            persist_state(state)

    try:
        with contextlib.ExitStack() as stack:
            rpc = stack.enter_context(rpc_opener(transport))
            stack.callback(persist_buffered_delivery_notifications, rpc)
            rpc.initialize()
            if inflight is not None:
                delivery_notification_thread_id = inflight["thread_id"]
                try:
                    thread_result, status, found_turn = reconcile_inflight_batch_detail(rpc, inflight)
                except Exception as exc:
                    return DeliveryResult(
                        status="waiting_for_thread",
                        detail=f"in-flight batch thread unavailable: {exc}",
                        thread_id=inflight["thread_id"],
                    )
                if found_turn is not None and turn_failed(found_turn):
                    # Its events are still queued; the next try is a new batch.
                    return_failed_events(state, queued_events_with_ids(state, inflight.get("event_ids")))
                    note_thread_failure(state, inflight["thread_id"], found_turn, logger)
                    state["inflight_batch"] = None
                    if persist_state is not None:
                        persist_state(state)
                    inflight = None
                elif found_turn is not None:
                    accepted_events = queued_events_with_ids(state, inflight.get("event_ids"))
                    commit_inflight_batch(state, inflight, logger)
                    state["inflight_batch"] = None
                    if turn_is_active(found_turn):
                        state["active_wake"] = active_wake_from_turn(inflight, found_turn, accepted_events)
                    elif turn_ended_well(found_turn):
                        end_error_wait(state, inflight["thread_id"], "the wake turn ended", logger)
                    if persist_state is not None:
                        persist_state(state)
                    return DeliveryResult(
                        status="delivered",
                        detail=inflight["client_user_message_id"],
                        thread_id=inflight["thread_id"],
                    )
                elif status not in {"idle", "systemError"}:
                    if status in {"active"}:
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail=f"in-flight batch pending; thread status is {status}",
                            thread_id=inflight["thread_id"],
                        )
                    return DeliveryResult(
                        status="waiting_for_thread",
                        detail=f"in-flight batch pinned to unavailable thread status {status or 'unknown'}",
                        thread_id=inflight["thread_id"],
                    )
                if inflight is not None:
                    held = hold_after_error(state, rpc, inflight["thread_id"], status, logger)
                    if held is not None:
                        return held
            if active_wake is not None:
                delivery_notification_thread_id = active_wake["thread_id"]
                try:
                    thread_result = rpc.call("thread/read", {"threadId": active_wake["thread_id"], "includeTurns": True})
                except Exception as exc:
                    return DeliveryResult(
                        status="waiting_for_thread",
                        detail=f"active wake thread unavailable: {exc}",
                        thread_id=active_wake["thread_id"],
                    )

                thread_status = _thread_status(thread_result)
                wake_turn = locate_turn(
                    thread_result,
                    turn_id=str(active_wake.get("wake_turn_id") or ""),
                    client_user_message_id=str(active_wake.get("client_user_message_id") or ""),
                )
                steer_inflight = active_wake.get("steer_inflight")
                if isinstance(steer_inflight, dict):
                    if thread_contains_client_message(thread_result, steer_inflight["client_user_message_id"]):
                        active_wake.setdefault("accepted_events", []).extend(
                            queued_events_with_ids(state, steer_inflight.get("event_ids"))
                        )
                        ack_event_ids(
                            state,
                            steer_inflight.get("event_ids", []),
                            logger=logger,
                            log_label=f"active wake steer {steer_inflight.get('client_user_message_id')}",
                        )
                        active_wake["steer_inflight"] = None
                        if persist_state is not None:
                            persist_state(state)
                    elif wake_turn is None or not turn_is_active(wake_turn):
                        clear_unconfirmed_steer(active_wake, logger=logger)
                        if persist_state is not None:
                            persist_state(state)

                if wake_turn is not None:
                    active_wake.pop("missing_since", None)
                elif thread_status == "systemError" and not missing_long_enough(active_wake):
                    # The mark of the turn before can still stand just after a start.
                    if persist_state is not None:
                        persist_state(state)
                    return DeliveryResult(
                        status="waiting_for_idle",
                        detail="the wake turn is not in the thread yet",
                        thread_id=active_wake["thread_id"],
                    )
                if turn_failed(wake_turn) or (wake_turn is None and thread_status == "systemError"):
                    count = return_failed_events(state, active_wake.get("accepted_events"))
                    logger.log(f"wake turn {active_wake.get('wake_turn_id')} failed; {count} events back in the queue")
                    note_thread_failure(
                        state,
                        active_wake["thread_id"],
                        wake_turn or {"id": active_wake.get("wake_turn_id")},
                        logger,
                    )
                    close_active_wake_interval(state, active_wake, logger=logger)
                    if persist_state is not None:
                        persist_state(state)
                    active_wake = None
                elif wake_turn is None:
                    if thread_status == "idle":
                        close_active_wake_interval(state, active_wake, logger=logger)
                        if persist_state is not None:
                            persist_state(state)
                        active_wake = None
                    else:
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail=active_wake_wait_detail(
                                active_wake,
                                default="active wake turn not recoverable while thread remains active",
                            ),
                            thread_id=active_wake["thread_id"],
                        )
                elif turn_is_active(wake_turn):
                    active_wake["wake_turn_status"] = turn_status_text(wake_turn)
                    if not queue:
                        if persist_state is not None:
                            persist_state(state)
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail=active_wake_wait_detail(active_wake, default="wake-owned turn still active"),
                            thread_id=active_wake["thread_id"],
                        )
                    captured_events = [
                        event for event in state.get("queue", [])
                        if isinstance(event, dict) and isinstance(event.get("id"), str)
                    ]
                    if not captured_events:
                        if persist_state is not None:
                            persist_state(state)
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail=active_wake_wait_detail(active_wake, default="wake-owned turn still active"),
                            thread_id=active_wake["thread_id"],
                        )
                    if not has_non_heartbeat_event(captured_events):
                        if persist_state is not None:
                            persist_state(state)
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail="heartbeat-only wake batch is subsumed by the active wake interval",
                            thread_id=active_wake["thread_id"],
                        )
                    if active_wake.get("steer_state") == "unsupported":
                        if persist_state is not None:
                            persist_state(state)
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail=active_wake_wait_detail(active_wake, default="active wake follow-up deferred until idle"),
                            thread_id=active_wake["thread_id"],
                        )
                    if active_wake.get("steer_inflight") is not None:
                        if persist_state is not None:
                            persist_state(state)
                        return DeliveryResult(
                            status="waiting_for_idle",
                            detail=active_wake_wait_detail(active_wake, default="active wake steer batch pending reconciliation"),
                            thread_id=active_wake["thread_id"],
                        )

                    steer_batch = build_active_steer_batch(captured_events, active_wake)
                    active_wake["steer_inflight"] = steer_batch
                    if persist_state is not None:
                        persist_state(state)
                    if after_steer_inflight_persist is not None:
                        after_steer_inflight_persist(state, steer_batch)
                    try:
                        rpc.call(
                            "turn/steer",
                            {
                                "threadId": active_wake["thread_id"],
                                "expectedTurnId": active_wake["wake_turn_id"],
                                "clientUserMessageId": steer_batch["client_user_message_id"],
                                "input": [{"type": "text", "text": steer_batch["prompt"]}],
                            },
                        )
                    except Exception as exc:
                        if steer_error_is_nonsteerable(exc):
                            mark_active_wake_nonsteerable(active_wake, str(exc))
                            if persist_state is not None:
                                persist_state(state)
                            return DeliveryResult(
                                status="waiting_for_idle",
                                detail=active_wake_wait_detail(
                                    active_wake,
                                    default="active wake follow-up deferred until idle",
                                ),
                                thread_id=active_wake["thread_id"],
                            )
                        return DeliveryResult(
                            status="wake_failed",
                            detail=str(exc),
                            thread_id=active_wake["thread_id"],
                        )

                    active_wake.setdefault("accepted_events", []).extend(
                        queued_events_with_ids(state, steer_batch.get("event_ids"))
                    )
                    ack_event_ids(
                        state,
                        steer_batch.get("event_ids", []),
                        logger=logger,
                        log_label=f"active wake steer {steer_batch.get('client_user_message_id')}",
                    )
                    active_wake["steer_inflight"] = None
                    if persist_state is not None:
                        persist_state(state)
                    logger.log(f"steered active wake turn for {steer_batch['client_user_message_id']}")
                    return DeliveryResult(
                        status="delivered",
                        detail=steer_batch["client_user_message_id"],
                        thread_id=active_wake["thread_id"],
                    )
                else:
                    if turn_ended_well(wake_turn):
                        end_error_wait(state, active_wake["thread_id"], "the wake turn ended", logger)
                    close_active_wake_interval(state, active_wake, logger=logger)
                    if persist_state is not None:
                        persist_state(state)
                    active_wake = None

            if inflight is None and state.get("active_wake") is None and not state.get("queue"):
                return DeliveryResult(status="idle", detail="queue empty")

            if inflight is None:
                resolution = resolve_live_thread(rpc, sessions_dir, target_thread_id)
                if resolution is None:
                    return DeliveryResult(
                        status="waiting_for_thread",
                        detail="no loaded interactive Codex thread discovered",
                        thread_id=target_thread_id,
                    )
                delivery_notification_thread_id = resolution.thread_id
                if resolution.status not in {"idle", "systemError"}:
                    return DeliveryResult(
                        status="waiting_for_idle",
                        detail=f"thread status is {resolution.status or 'unknown'}",
                        thread_id=resolution.thread_id,
                    )
                drop_returned_notices_of_other_threads(state, resolution.thread_id, logger)
                if not state.get("queue"):
                    if persist_state is not None:
                        persist_state(state)
                    return DeliveryResult(status="idle", detail="queue empty")
                held = hold_after_error(state, rpc, resolution.thread_id, resolution.status, logger)
                if held is not None:
                    return held
                inflight = build_inflight_batch(state.get("queue", []), resolution.thread_id)
                state["inflight_batch"] = inflight
                if persist_state is not None:
                    persist_state(state)
                if after_inflight_persist is not None:
                    after_inflight_persist(state, inflight)

            try:
                turn_start_result = rpc.call(
                    "turn/start",
                    {
                        "threadId": inflight["thread_id"],
                        "clientUserMessageId": inflight["client_user_message_id"],
                        "input": [{"type": "text", "text": inflight["prompt"]}],
                    },
                )
            except Exception as exc:
                if state.get("error_wait") is not None:
                    note_thread_failure(state, inflight["thread_id"], None, logger)
                    if isinstance(exc, RpcError):
                        # Refused, so no turn has started: the next try may go to another
                        # thread. After any other error the turn may be running.
                        state["inflight_batch"] = None
                raise
    except Exception as exc:
        return DeliveryResult(
            status="wake_failed",
            detail=str(exc),
            thread_id=inflight["thread_id"] if inflight else status_thread_id,
        )

    assert inflight is not None
    turn_id = str(((turn_start_result.get("turn") or {}).get("id") or "")).strip()
    if not turn_id:
        return DeliveryResult(
            status="wake_failed",
            detail="turn/start response missing turn.id",
            thread_id=inflight["thread_id"],
        )
    accepted_events = queued_events_with_ids(state, inflight.get("event_ids"))
    commit_inflight_batch(state, inflight, logger)
    state["inflight_batch"] = None
    state["active_wake"] = build_active_wake(
        inflight,
        accepted_events=accepted_events,
        wake_turn_id=turn_id,
        wake_turn_status=turn_status_text((turn_start_result.get("turn") or {})),
    )
    if persist_state is not None:
        persist_state(state)
    if after_active_wake_persist is not None:
        after_active_wake_persist(state, state["active_wake"])
    logger.log(f"started same-thread turn for {inflight['client_user_message_id']}")
    return DeliveryResult(status="delivered", detail=inflight["client_user_message_id"], thread_id=inflight["thread_id"])


def proc_cmdline(pid: int) -> tuple[str, str]:
    try:
        out = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "args="],  # -ww: args= truncates to $COLUMNS otherwise (#4227)
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return ("unknown", "")
    if out.returncode != 0:
        return ("gone", "")
    return ("ok", out.stdout.strip())


def _is_our_process(cmdline: str) -> bool:
    return "codex-umwelt-wake.py" in cmdline


def reap_prior(paths: RuntimePaths, logger: Logger | None = None) -> None:
    if os.environ.get("CODEX_UMWELT_WAKE_NO_REAP"):
        return
    try:
        old = int(read_regular_text(paths.pid_path, encoding="utf-8").strip())
    except Exception:
        # #3773: a pidfile that is a FIFO / directory / socket is named once
        # and nothing is killed.
        kind = kind_of_path(paths.pid_path)
        if kind is not None:
            note = f"pidfile {paths.pid_path} is a {kind}, not a regular file; not reaping"
            if logger is not None:
                logger.log(note)
            else:
                print(f"codex-umwelt-wake: {note}", file=sys.stderr)
        return
    if old == os.getpid():
        return
    status, cmd = proc_cmdline(old)
    if status == "ok" and _is_our_process(cmd):
        try:
            os.kill(old, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if logger is not None:
            logger.log(f"reaped prior instance pid={old}")
    elif status == "unknown" and logger is not None:
        logger.log(f"could not verify prior pid={old}; leaving it untouched")


def write_pid(paths: RuntimePaths) -> None:
    """Write this pid through the shared non-blocking, symlink- and hard-link-
    refusing write (#3773). Lets NotRegularFile propagate."""
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    write_pidfile(paths.pid_path, f"{os.getpid()}\n".encode("ascii"))


def _refusal_recheck_seconds() -> float:
    """Seconds between rechecks while the pidfile path is refused; read at call
    time so a test can shorten it. Unparseable or non-positive -> the default."""
    try:
        value = float(os.environ.get("CODEX_UMWELT_WAKE_REFUSAL_RECHECK_S", DEFAULT_REFUSAL_RECHECK_S))
    except ValueError:
        return DEFAULT_REFUSAL_RECHECK_S
    # time.sleep(inf) raises OverflowError: a non-finite value is a bad value.
    return value if math.isfinite(value) and value > 0 else DEFAULT_REFUSAL_RECHECK_S


def wait_for_acceptable_pidfile(paths: RuntimePaths, logger: Logger | None, sleep=time.sleep) -> None:
    """write_pid, and while the pidfile path is refused: report ONCE (stderr and
    the log), then sleep and try again, forever. Never exits on its own: the
    watcher's unit restarts on exit, so an exit would be relaunched every few
    seconds. Returns once write_pid succeeds."""
    reported = False
    while True:
        try:
            write_pid(paths)
            return
        except NotRegularFile as exc:
            interval = _refusal_recheck_seconds()
            if not reported:
                line = (f"codex-umwelt-wake: refusing to start: the pidfile path {exc}; "
                        f"will recheck every {interval:g}s. Remove it to start")
                if logger is not None:
                    logger.log(line)
                # A degraded logger already put the line on stderr (#3781).
                if logger is None or not getattr(logger, "degraded", False):
                    print(line, file=sys.stderr, flush=True)
                reported = True
            sleep(interval)


def remove_pid(paths: RuntimePaths) -> None:
    try:
        pid = int(read_regular_text(paths.pid_path, encoding="utf-8").strip())
    except Exception:
        return  # absent, unreadable, or not a regular file: leave the path alone
    if pid == os.getpid():
        try:
            paths.pid_path.unlink()
        except OSError:
            pass


_STATUS_REFUSAL_REPORTED = False


def update_status(paths: RuntimePaths, payload: dict[str, Any]) -> None:
    """status.json is a DIAGNOSTIC sink (#3781): any OSError writing it (a temp
    path that is not ONE regular file, a directory at the destination, EACCES,
    ENOSPC) skips the write and reports once per transition on stderr; it never
    ends the watcher."""
    global _STATUS_REFUSAL_REPORTED
    try:
        atomic_write_json(paths.status_path, payload)
        _STATUS_REFUSAL_REPORTED = False
    except OSError as exc:
        if not _STATUS_REFUSAL_REPORTED:
            _STATUS_REFUSAL_REPORTED = True
            print(f"codex-umwelt-wake: status not written: {exc}", file=sys.stderr, flush=True)


def _read_regular_or_note(path: Path, what: str) -> str | None:
    """The text of a regular file, or None; when the path is a FIFO / directory /
    socket, ONE stderr line names it (#3773) instead of blocking on it."""
    try:
        return read_regular_text(path, encoding="utf-8")
    except Exception:
        kind = kind_of_path(path)
        if kind is not None:
            print(f"codex-umwelt-wake: {what} {path} is a {kind}, not a regular file",
                  file=sys.stderr)
        return None


def current_status(paths: RuntimePaths) -> dict[str, Any]:
    status = default_status(paths)
    status_text = _read_regular_or_note(paths.status_path, "status file")
    if status_text is not None:
        try:
            data = json.loads(status_text)
            if isinstance(data, dict):
                status = data
        except Exception:
            pass
    try:
        pid_text = _read_regular_or_note(paths.pid_path, "pidfile")
        pid = int(pid_text.strip()) if pid_text is not None else None
    except Exception:
        pid = None
    running = False
    if pid:
        proc_status, cmdline = proc_cmdline(pid)
        running = proc_status == "ok" and _is_our_process(cmdline)
    status["running"] = running
    status["pid"] = pid if running else None
    return status


def run_cycle(
    *,
    paths: RuntimePaths,
    umwelt_config: Path,
    app_server: str,
    sessions_dir: Path,
    thread_override: str | None,
    logger: Logger,
    started_at: str,
    codex_monitor: CodexItemCompletedMonitor | None = None,
    refusal_flags: set[str] | None = None,
) -> dict[str, Any]:
    # refusal_flags: per-SUBJECT "already reported" marks, carried across cycles by
    # cmd_run; None (a one-off call) reports on every call.
    if refusal_flags is None:
        refusal_flags = set()
    try:
        loaded_state = load_json(paths.state_path, default_state())
    except NotRegularFile as exc:
        raise StateRefused("read", exc) from exc
    state = normalize_state(loaded_state)
    base_status = default_status(paths)
    try:
        transport = resolve_transport_target(app_server)
        transport_desc = f"{transport.kind}:{transport.value}"
    except Exception:
        transport_desc = None

    base_status.update(
        {
            "running": True,
            "pid": os.getpid(),
            "started_at": started_at,
            "last_cycle_at": utc_now(),
            "app_server": app_server,
            "transport": transport_desc,
            "queue_depth": len(state.get("queue", [])),
            "seeded": bool(state.get("seeded")),
            "umwelt_coverage": state.get("umwelt_coverage", "not-yet-polled"),
        }
    )

    try:
        context = load_umwelt_context(umwelt_config)
    except NotRegularFile as exc:
        # #3796: a non-regular umwelt config is "umwelt not configured", reported
        # once per transition; the cycle continues as for a missing config.
        context = None
        umwelt_detail = f"umwelt config {exc.path} is not a regular file ({exc.kind})"
        if "umwelt_config" not in refusal_flags:
            refusal_flags.add("umwelt_config")
            logger.log(f"codex-umwelt-wake: {umwelt_detail}; treating umwelt as not configured")
    else:
        refusal_flags.discard("umwelt_config")
        umwelt_detail = None if context is not None else f"missing or invalid {umwelt_config}"

    try:
        if codex_monitor is not None:
            codex_monitor.drain(
                state=state,
                sessions_dir=sessions_dir,
                thread_override=thread_override,
                persist_state=lambda current_state: write_state(paths, current_state),
            )
        if context is not None:
            try:
                poll_umwelt(WorldClient(context, logger), state, logger)
            except Exception as exc:
                umwelt_detail = f"poll failed: {exc}"
                if not getattr(exc, "already_logged", False):
                    logger.log(f"umwelt poll failed: {exc}")
                if getattr(exc, "log_once", False):
                    exc.already_logged = True
        write_state(paths, state)
        result = attempt_delivery(
            state,
            app_server=app_server,
            sessions_dir=sessions_dir,
            thread_override=thread_override,
            logger=logger,
            persist_state=lambda current_state: write_state(paths, current_state),
            after_inflight_persist=lambda current_state, _inflight: write_state(paths, current_state),
        )
        write_state(paths, state)
        status_mode = result.status
        status_detail = result.detail
        if umwelt_detail is not None:
            if result.status == "idle":
                status_mode = "waiting_for_umwelt"
                status_detail = umwelt_detail
            else:
                degrade_note = f"umwelt degraded: {umwelt_detail}"
                status_detail = f"{status_detail}; {degrade_note}" if status_detail else degrade_note
        base_status.update(
            {
                "mode": status_mode,
                "detail": status_detail,
                "thread_id": result.thread_id
                or (state.get("active_wake") or {}).get("thread_id")
                or (state.get("inflight_batch") or {}).get("thread_id")
                or monitor_target_thread_id(state, sessions_dir, thread_override)[0],
                "queue_depth": len(state.get("queue", [])),
                "seeded": bool(state.get("seeded")),
                "umwelt_coverage": state.get("umwelt_coverage", "not-yet-polled"),
            }
        )
        update_status(paths, base_status)
        return base_status
    except Exception as exc:
        base_status.update(
            {
                "mode": "cycle_failed",
                "detail": str(exc),
                "queue_depth": len(state.get("queue", [])),
                "seeded": bool(state.get("seeded")),
                "umwelt_coverage": state.get("umwelt_coverage", "not-yet-polled"),
            }
        )
        update_status(paths, base_status)
        logger.log(f"cycle failed: {exc}")
        return base_status


def install_signal_handlers(paths: RuntimePaths, started_at: str) -> None:
    """Request shutdown from a signal; normal ``cmd_run`` finalization writes status.

    A signal can interrupt ``atomic_write_json`` at its replace boundary, so the
    handler must not perform status I/O that could consume the in-flight temp file.
    ``paths`` and ``started_at`` remain parameters for call compatibility.
    """
    def _handle(signum, _frame):
        global _STOP_REQUESTED
        _STOP_REQUESTED = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


def build_paths(state_dir: Path) -> RuntimePaths:
    return RuntimePaths(
        state_dir=state_dir,
        state_path=state_dir / "state.json",
        status_path=state_dir / "status.json",
        log_path=state_dir / "watcher.log",
        pid_path=state_dir / "watcher.pid",
    )


def _idle_wait(seconds: float) -> None:
    """Sleep up to `seconds`, returning early once a stop is requested (the
    signal handlers only set a flag, and time.sleep resumes after one)."""
    deadline = time.monotonic() + seconds
    while not _STOP_REQUESTED:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.2, remaining))


def cmd_run(args: argparse.Namespace) -> int:
    global _STOP_REQUESTED
    _STOP_REQUESTED = False
    paths = build_paths(args.state_dir)
    logger = Logger(paths.log_path, stdout=not args.quiet_stdout)
    started_at = utc_now()

    if not args.once:
        reap_prior(paths, logger)
        try:
            wait_for_acceptable_pidfile(paths, logger)
        except KeyboardInterrupt:
            return 130  # SIGINT while idling on a refused pidfile: no traceback
        install_signal_handlers(paths, started_at)

    codex_monitor = CodexItemCompletedMonitor(app_server=args.app_server, logger=logger)

    exit_code = 0
    state_refusal_reported = False
    refusal_flags: set[str] = set()
    try:
        while True:
            try:
                run_cycle(
                    paths=paths,
                    umwelt_config=args.umwelt_config,
                    app_server=args.app_server,
                    sessions_dir=args.sessions_dir,
                    thread_override=args.thread_id,
                    logger=logger,
                    started_at=started_at,
                    codex_monitor=codex_monitor,
                    refusal_flags=refusal_flags,
                )
                state_refusal_reported = False
            except StateRefused as refused:
                # #3781: the state file (or its temp file) is not ONE regular
                # file. Report ONCE through the (degraded-safe) logger, then idle
                # and recheck; never fall back to default_state(), never exit.
                interval = _refusal_recheck_seconds()
                if not state_refusal_reported:
                    logger.log(f"codex-umwelt-wake: refusing to {refused.op} the state file: "
                               f"{refused.exc}; idling, will recheck every {interval:g}s. "
                               f"{state_refusal_advice(refused)}")
                    state_refusal_reported = True
                if args.once:
                    exit_code = 1
                    break
                _idle_wait(interval)
                if _STOP_REQUESTED:
                    break
                continue
            if args.once or _STOP_REQUESTED:
                break
            time.sleep(args.interval)
    finally:
        codex_monitor.close()
        if not args.once:
            remove_pid(paths)
            stopped = current_status(paths)
            stopped.update(
                {
                    "status_version": STATUS_VERSION,
                    "running": False,
                    "pid": None,
                    "started_at": started_at,
                    "last_cycle_at": utc_now(),
                    "mode": "stopped",
                    "detail": "process exited",
                }
            )
            update_status(paths, stopped)
    return exit_code


def cmd_start(args: argparse.Namespace) -> int:
    paths = build_paths(args.state_dir)
    logger = Logger(paths.log_path, stdout=True)
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "run",
        "--state-dir",
        str(args.state_dir),
        "--sessions-dir",
        str(args.sessions_dir),
        "--umwelt-config",
        str(args.umwelt_config),
        "--app-server",
        args.app_server,
        "--interval",
        str(args.interval),
        "--quiet-stdout",
    ]
    if args.thread_id:
        cmd.extend(["--thread-id", args.thread_id])
    # #3781: an interactive one-shot. A watcher.log that is not ONE regular file
    # is refused LOUDLY before anything is spawned (the same strict open gives
    # the handle Popen takes as the child's stdout).
    try:
        log_handle = open_regular_append_strict(paths.log_path)
    except NotRegularFile as exc:
        print(f"codex-umwelt-wake: refusing to start: the log path {exc}; "
              f"nothing was started. Remove it and start again",
              file=sys.stderr, flush=True)
        return EXIT_LOG_NOT_REGULAR
    try:
        subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        log_handle.close()
    logger.log("spawned background watcher")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    paths = build_paths(args.state_dir)
    try:
        pid = int(read_regular_text(paths.pid_path, encoding="utf-8").strip())
    except Exception:
        kind = kind_of_path(paths.pid_path)
        if kind is not None:
            print(f"codex-umwelt-wake: pidfile is a {kind}, not a regular file", file=sys.stderr)
            return 1
        print("codex-umwelt-wake: no pidfile", file=sys.stderr)
        return 1
    status, cmdline = proc_cmdline(pid)
    if status != "ok" or not _is_our_process(cmdline):
        print("codex-umwelt-wake: pidfile is stale", file=sys.stderr)
        return 1
    os.kill(pid, signal.SIGTERM)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    paths = build_paths(args.state_dir)
    print(json.dumps(current_status(paths), indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
        p.add_argument("--sessions-dir", type=Path, default=ENGRAM_HOME / "sessions")
        p.add_argument("--umwelt-config", type=Path, default=DEFAULT_UMWELT_CONFIG)
        p.add_argument("--app-server", default=DEFAULT_APP_SERVER)
        p.add_argument("--thread-id", default=DEFAULT_THREAD_OVERRIDE)
        p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)

    run = sub.add_parser("run", help="run the wake bridge in the foreground")
    add_common(run)
    run.add_argument("--once", action="store_true", help="run one cycle and exit")
    run.add_argument("--quiet-stdout", action="store_true", help="write logs only to the log file")
    run.set_defaults(func=cmd_run)

    start = sub.add_parser("start", help="spawn the wake bridge in the background")
    add_common(start)
    start.set_defaults(func=cmd_start)

    stop = sub.add_parser("stop", help="stop the running wake bridge")
    stop.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    stop.set_defaults(func=cmd_stop)

    status = sub.add_parser("status", help="print the current watcher status JSON")
    status.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    status.set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if _HOME_REFUSAL is not None:  # a relative ENGRAM_HOME: refuse every subcommand before doing anything (#3863)
        print(f"codex-umwelt-wake: {_HOME_REFUSAL}", file=sys.stderr)
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
