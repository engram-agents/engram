#!/usr/bin/env python3
"""Stop hook: block the turn when the monitor-supervisor THIS session armed is down.

Origin (#4967): the supervisor runs inside a Claude Code Monitor with a
30-minute timeout. At expiry the harness SIGTERMs it, it tears down cleanly
(pidfile removed), and the harness delivers an expiry notice as a new turn. If
that turn ends without a re-arm the seat is deaf for hours, and nothing outside
the supervisor notices. A harness status row can even say "still running".
The end of every turn is the one place that cannot miss the expiry notice, and a
Stop hook runs outside both the supervisor and the harness row.

What it does:
  1. Reads only the transcript bytes written since this hook's last run (a
     per-session state file holds the offset; real transcripts exceed 100 MB).
  2. Finds arms. An ARM is an assistant `tool_use` named `Monitor` whose
     `input.command` runs `monitor-supervisor.py` and does not contain
     `--check`. The matching `tool_result` ("Monitor started (task <id>, ...")
     names the task. A `TaskStop` whose `input.task_id` equals the current
     arm's task id is a DELIBERATE stop (e.g. sleep's teardown). A `--check`
     run, in Bash or in a Monitor, is never an arm.
  3. Gate: run the check only when there is a current arm, it is not stopped,
     and this arm has not already been blocked on. Seats that never arm the
     supervisor are untouched (exit 0, silent).
  4. Check: `monitor-supervisor.py --check` with the seat's defaults, as a
     subprocess with a 3 s timeout (the hook's own budget is 5 s). Exit 0 is
     PASS: silent.
  5. On FAIL (nonzero exit, timeout, script not found, OSError): emit
     `{"decision": "block", "reason": ...}` -- the shape engram-loop-arm-stop-
     hook.py uses -- and record blocked_for_arm so the same arm never blocks
     twice. A check that could not run says "could not verify": never silent.
     A NEW arm (re-arm) replaces the current one and clears `stopped` and
     `blocked_for_arm`.

Bounded scans: the hook's harness timeout is 5 s, and a first scan from byte 0
of a long transcript (hundreds of MB) overruns it, is killed before it saves its
offset, and so repeats forever. So a scan that would start at 0 (no state, a
changed path, or a shrunk file) starts at the last FIRST_SCAN_BYTES (16 MiB)
instead, skipping to the first newline. The trade: an arm older than the last
16 MiB of transcript at the hook's first run in a session is not seen, so that
session gets no check until its next arm (the same as no hook); any arm since
then is seen. A later delta larger than FIRST_SCAN_BYTES (the hook did not run
for a long time) gets the same bound: only its last FIRST_SCAN_BYTES are read,
and the arm state already held is kept.

Not covered: a seat that receives no turn at all after the supervisor dies (a
Stop hook needs a turn to run). An expiry notice is itself a turn, so this
matters only for a death that is not an expiry.

Fail-safe: any unexpected exception exits 0 without blocking, with one line on
stderr. State is saved BEFORE the block is printed, so a state-write failure
means no block rather than a block repeated every turn. A hook crash must never
block a turn.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_this_dir = str(Path(__file__).resolve().parent)
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)

try:
    from _hooklib import atomic_write_json, engram_home_or_exit, open_regular_text
    from _stophooklib import (
        parse_jsonl_records,
        read_delta,
        resolve_transcript_path,
        walk_content_blocks,
    )
except Exception as _exc:  # noqa: BLE001 -- a hook that cannot import its libs must not block a turn
    sys.stderr.write("engram supervisor-liveness hook: import failed (%s); doing nothing\n" % (_exc,))
    sys.exit(0)

CHECK_TIMEOUT_SECONDS = 3.0
FIRST_SCAN_BYTES = 16 * 1024 * 1024  # upper bound on the transcript bytes read in one run
_MAX_QUOTED_LINES = 3
_MAX_LINE_CHARS = 200
_ARM_TASK_ID_RE = re.compile(r"Monitor started \(task (\S+?)[,)]")
_SUPERVISOR_NAME = "monitor-supervisor.py"
# Test seam: point the hook at a stub instead of the real supervisor.
_SCRIPT_ENV = "ENGRAM_MONITOR_SUPERVISOR_SCRIPT"
_SESSION_ID_OK = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")


def _supervisor_script() -> str | None:
    """Path of monitor-supervisor.py: the env override, else installed layout
    ($CLAUDE_PLUGIN_ROOT/tools, then hooks/../tools) or source layout
    (hooks/claude/../../tools). None when none exists."""
    override = os.environ.get(_SCRIPT_ENV, "").strip()
    if override:
        return override if os.path.isfile(override) else None
    here = Path(__file__).resolve().parent
    candidates = []
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if plugin_root:
        candidates.append(Path(plugin_root) / "tools" / _SUPERVISOR_NAME)
    candidates.append(here.parent / "tools" / _SUPERVISOR_NAME)
    candidates.append(here.parent.parent / "tools" / _SUPERVISOR_NAME)
    for c in candidates:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return None


def _fresh_state() -> dict:
    return {
        "transcript_path": None,
        "byte_offset": 0,
        "arm": None,  # {"tool_use_id": str, "task_id": str | None}
        "stopped": False,
        "blocked_for_arm": None,
    }


def _state_path(home: Path, session_id: str) -> str:
    sid = session_id if _SESSION_ID_OK.match(session_id or "") else "unknown"
    return str(home / (".supervisor-liveness-%s.json" % sid))


def _load_state(path: str) -> dict:
    """Missing or corrupt state is a fresh state. An unreadable path (e.g. a
    directory) raises, which the fail-safe turns into a silent exit."""
    state = _fresh_state()
    if not os.path.lexists(path):
        return state
    with open_regular_text(path, encoding="utf-8") as f:
        try:
            raw = json.load(f)
        except ValueError:
            return state
    if not isinstance(raw, dict):
        return state
    tp = raw.get("transcript_path")
    state["transcript_path"] = tp if isinstance(tp, str) else None
    off = raw.get("byte_offset")
    state["byte_offset"] = off if isinstance(off, int) and not isinstance(off, bool) and off >= 0 else 0
    arm = raw.get("arm")
    if isinstance(arm, dict) and isinstance(arm.get("tool_use_id"), str):
        tid = arm.get("task_id")
        state["arm"] = {"tool_use_id": arm["tool_use_id"], "task_id": tid if isinstance(tid, str) else None}
    state["stopped"] = raw.get("stopped") is True
    bl = raw.get("blocked_for_arm")
    state["blocked_for_arm"] = bl if isinstance(bl, str) else None
    return state


def _is_arm_command(command) -> bool:
    return isinstance(command, str) and _SUPERVISOR_NAME in command and "--check" not in command


def _tool_result_text(block: dict) -> str:
    parts = []
    for inner in walk_content_blocks(block.get("content")):
        if inner.get("type") == "text" and isinstance(inner.get("text"), str):
            parts.append(inner["text"])
    return "\n".join(parts)


def _apply_records(state: dict, records: list[dict]) -> None:
    """Fold transcript records, in order, into `state` (arm / stopped / blocked)."""
    for rec in records:
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        for block in walk_content_blocks(msg.get("content")):
            btype = block.get("type")
            if btype == "tool_use":
                name = block.get("name")
                inp = block.get("input")
                inp = inp if isinstance(inp, dict) else {}
                tid = block.get("id")
                if name == "Monitor" and _is_arm_command(inp.get("command")) and isinstance(tid, str):
                    arm = state["arm"]
                    if arm is None or arm["tool_use_id"] != tid:
                        state["arm"] = {"tool_use_id": tid, "task_id": None}
                        state["stopped"] = False
                        state["blocked_for_arm"] = None
                elif name == "TaskStop":
                    arm = state["arm"]
                    task = inp.get("task_id")
                    if arm is not None and arm["task_id"] is not None and task == arm["task_id"]:
                        state["stopped"] = True
            elif btype == "tool_result":
                arm = state["arm"]
                if arm is not None and arm["task_id"] is None and block.get("tool_use_id") == arm["tool_use_id"]:
                    m = _ARM_TASK_ID_RE.search(_tool_result_text(block))
                    if m:
                        arm["task_id"] = m.group(1)


def _read_new_records(state: dict, transcript_path: str) -> list[dict]:
    """The records written since state's offset. Advances state's offset to the
    end of the last COMPLETE line scanned (a half-flushed final line is left for
    the next run). A different transcript, or one that shrank, restarts at 0.
    Any scan longer than FIRST_SCAN_BYTES is cut to the last FIRST_SCAN_BYTES."""
    size = os.path.getsize(transcript_path)
    offset = state["byte_offset"]
    if state["transcript_path"] != transcript_path or offset > size:
        offset = 0
    state["transcript_path"] = transcript_path
    if size == offset:
        state["byte_offset"] = offset
        return []
    skip_partial = False
    if size - offset > FIRST_SCAN_BYTES:
        offset = size - FIRST_SCAN_BYTES  # > 0, since size - offset > FIRST_SCAN_BYTES
        skip_partial = True
    data = read_delta(transcript_path, offset, size)
    if skip_partial:
        # The bytes before the first newline may be the tail of a record we did not read.
        nl = data.find(b"\n")
        cut = len(data) if nl < 0 else nl + 1
        offset += cut
        data = data[cut:]
        if not data:
            state["byte_offset"] = offset
            return []
    if not data.endswith(b"\n"):
        cut = data.rfind(b"\n") + 1
        tail = data[cut:]
        try:
            json.loads(tail.decode("utf-8", errors="replace"))
        except ValueError:
            data = data[:cut]
    state["byte_offset"] = offset + len(data)
    records, _ = parse_jsonl_records(data)
    return records


def _run_check() -> tuple[bool, str, str]:
    """(passed, kind, detail). kind is "fail" (the check ran and failed) or
    "unverified" (it could not run); detail is the quoted failing line(s)."""
    script = _supervisor_script()
    if script is None:
        return False, "unverified", "monitor-supervisor.py was not found next to this hook"
    try:
        cp = subprocess.run(
            [sys.executable, script, "--check"],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return False, "unverified", "the check did not finish within %.0f s" % CHECK_TIMEOUT_SECONDS
    except OSError as exc:
        return False, "unverified", "the check could not be started (%s)" % exc.__class__.__name__
    if cp.returncode == 0:
        return True, "pass", ""
    lines = [ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip()]
    failing = [ln for ln in lines if "FAIL" in ln] or lines or [
        ln.strip() for ln in (cp.stderr or "").splitlines() if ln.strip()
    ]
    quoted = [ln[:_MAX_LINE_CHARS] for ln in failing[-_MAX_QUOTED_LINES:]]
    if not quoted:
        quoted = ["(no output; exit status %d)" % cp.returncode]
    return False, "fail", "\n".join(quoted)


_REARM_STEP = (
    "Re-arm the same Monitor command now (prefix UMWELT_BELL_QUIET_ARM=1 on an expiry re-arm), "
    "then run `monitor-supervisor.py --check` and see CHECK PASS. If you chose not to re-arm, "
    "say so and carry on; this hook will not block again for this arm."
)


def _reason(kind: str, detail: str) -> str:
    if kind == "unverified":
        return (
            "I could not verify the monitor-supervisor this session armed: %s. "
            "Treat it as possibly not running. %s" % (detail, _REARM_STEP)
        )
    return (
        "The monitor-supervisor this session armed is not running (its `--check` failed):\n%s\n%s"
        % (detail, _REARM_STEP)
    )


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw else {}
        if not isinstance(payload, dict) or payload.get("stop_hook_active", False):
            return
        sid = payload.get("session_id")
        session_id = sid if isinstance(sid, str) else ""
        tp = payload.get("transcript_path")
        transcript = resolve_transcript_path(tp if isinstance(tp, str) and tp else None, session_id or None)
        if not transcript:
            return
        home = engram_home_or_exit()
        state_file = _state_path(home, session_id)
        state = _load_state(state_file)
        _apply_records(state, _read_new_records(state, transcript))

        arm = state["arm"]
        run = arm is not None and not state["stopped"] and state["blocked_for_arm"] != arm["tool_use_id"]
        message = None
        if run:
            passed, kind, detail = _run_check()
            if not passed:
                state["blocked_for_arm"] = arm["tool_use_id"]
                message = _reason(kind, detail)
        # Save BEFORE emitting: if this write fails the exception below means no block,
        # never a block repeated every turn.
        atomic_write_json(state_file, state, encoding="utf-8")
        if message is not None:
            print(json.dumps({"decision": "block", "reason": message}))
    except Exception as exc:  # noqa: BLE001 -- a hook crash must never block a turn
        sys.stderr.write("engram supervisor-liveness hook: %s: %s; not blocking\n" % (exc.__class__.__name__, exc))


if __name__ == "__main__":
    main()
    sys.exit(0)
