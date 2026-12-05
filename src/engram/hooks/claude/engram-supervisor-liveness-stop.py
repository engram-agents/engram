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
  3. Gate: run the check only when there is a current arm and it is not stopped.
     An arm whose tool_use appeared in THIS run's delta is recorded but NOT
     checked this Stop: the Monitor was only just started and its children may
     not be up yet, so the next Stop does the first check. Seats that never arm
     the supervisor are untouched: with no arm held and none in the delta the
     hook exits without writing any file (the next run rescans the bounded
     tail, which is cheap).
  4. Check: `monitor-supervisor.py --check` as a subprocess with a 3 s timeout
     (the hook's own budget is 5 s). It checks WHAT WAS ARMED: a `--pidfile P`
     or `--status-file S` on the arm command (`--x v` or `--x=v`, parsed with
     shlex, env-var prefixes tolerated) is passed to `--check` too and kept in
     the arm state; otherwise the supervisor's defaults apply. Exit 0 is PASS.
  5. Block on TRANSITIONS: each check's result is recorded as `last_check`
     ("pass" / "fail" / "unverified"; unverified = timeout, script not found,
     OSError). A FAIL or UNVERIFIED blocks unless the previous recorded result
     for this arm is the SAME kind: first result, after a PASS, or a change of
     kind (unverified -> fail, fail -> unverified) blocks; fail -> fail and
     unverified -> unverified stay silent; a PASS clears the state so a later
     death blocks again. Output is `{"decision": "block", "reason": ...}` (the
     shape engram-loop-arm-stop-hook.py uses); a check that could not run says
     "could not verify": never silent. A NEW arm (re-arm) replaces the current
     one and resets `stopped` and `last_check`. Once the current arm is stopped
     and no new arm appears in the delta, the hook exits without writing state
     or pruning (like an unarmed session); a later re-arm is still found, since
     the offset stays put and the bounded tail rescan reads it.
  6. State files `.supervisor-liveness-<session>.json` are listed in
     engram_core.ENGRAM_GITIGNORE_PATTERNS (never committed by the data-dir
     auto-commit). A run that writes state also deletes such files in the same
     directory older than STATE_MAX_AGE_SECONDS (7 days), never the current
     session's, regular files only (os.unlink, no symlink follow), errors
     ignored.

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

import fnmatch
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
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
STATE_MAX_AGE_SECONDS = 7 * 24 * 3600  # per-session state files older than this are pruned
_STATE_GLOB = ".supervisor-liveness-*.json"
_ARM_PATH_FLAGS = ("--pidfile", "--status-file")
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
        "arm": None,  # {"tool_use_id": str, "task_id": str | None, "args": [str, ...]}
        "stopped": False,
        "last_check": None,  # "pass" | "fail" | "unverified" | None (no check yet for this arm)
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
        args = arm.get("args")
        args = [a for a in args if isinstance(a, str)] if isinstance(args, list) else []
        state["arm"] = {
            "tool_use_id": arm["tool_use_id"],
            "task_id": tid if isinstance(tid, str) else None,
            "args": args,
        }
    state["stopped"] = raw.get("stopped") is True
    lc = raw.get("last_check")
    state["last_check"] = lc if lc in ("pass", "fail", "unverified") else None
    return state


def _is_arm_command(command) -> bool:
    return isinstance(command, str) and _SUPERVISOR_NAME in command and "--check" not in command


def _expand(value: str) -> str:
    """The arm ran in a shell that expanded `$HOME` / `~`; the check runs without one."""
    return os.path.expanduser(os.path.expandvars(value))


def _armed_path_args(command) -> list[str]:
    """`--pidfile`/`--status-file` flags of an arm command, normalised to
    ["--flag", value, ...] in the order found. shlex handles quoting and leaves
    env-var prefixes as plain tokens; values get expanduser(expandvars()); unparseable
    input yields []."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        for flag in _ARM_PATH_FLAGS:
            if tok == flag and i + 1 < len(tokens):
                out += [flag, _expand(tokens[i + 1])]
                i += 1
                break
            if tok.startswith(flag + "=") and len(tok) > len(flag) + 1:
                out += [flag, _expand(tok[len(flag) + 1:])]
                break
        i += 1
    return out


def _tool_result_text(block: dict) -> str:
    parts = []
    for inner in walk_content_blocks(block.get("content")):
        if inner.get("type") == "text" and isinstance(inner.get("text"), str):
            parts.append(inner["text"])
    return "\n".join(parts)


def _apply_records(state: dict, records: list[dict]) -> bool:
    """Fold transcript records, in order, into `state` (arm / stopped / last_check).
    Returns True when a NEW arm appeared in these records."""
    new_arm = False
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
                        state["arm"] = {
                            "tool_use_id": tid,
                            "task_id": None,
                            "args": _armed_path_args(inp.get("command")),
                        }
                        state["stopped"] = False
                        state["last_check"] = None
                        new_arm = True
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
    return new_arm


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


def _run_check(extra_args: list[str]) -> tuple[bool, str, str]:
    """(passed, kind, detail). kind is "fail" (the check ran and failed) or
    "unverified" (it could not run); detail is the quoted failing line(s)."""
    script = _supervisor_script()
    if script is None:
        return False, "unverified", "monitor-supervisor.py was not found next to this hook"
    try:
        cp = subprocess.run(
            [sys.executable, script, "--check", *extra_args],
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
    # A terminal child stop renders as a STOPPED item line, which carries no
    # "FAIL"; include it so the detail names the stopped child rather than only
    # the tally line.
    failing = [ln for ln in lines if "FAIL" in ln or "STOPPED" in ln] or lines or [
        ln.strip() for ln in (cp.stderr or "").splitlines() if ln.strip()
    ]
    quoted = [ln[:_MAX_LINE_CHARS] for ln in failing[-_MAX_QUOTED_LINES:]]
    if not quoted:
        quoted = ["(no output; exit status %d)" % cp.returncode]
    return False, "fail", "\n".join(quoted)


_REARM_STEP = (
    "Re-arm the same Monitor command now (prefix UMWELT_BELL_QUIET_ARM=1 on an expiry re-arm), "
    "then run `monitor-supervisor.py --check` and see CHECK PASS. If you chose not to re-arm, "
    "say so and carry on; this hook stays quiet while the same result repeats, and speaks again when it changes."
)
# A `--check` item line for a child that stopped on a terminal exit renders as
# `<name>: STOPPED terminal exit <code>` (monitor-supervisor._emit_verdict); it
# is neither a FAIL reason nor the tally line.
_STOPPED_ITEM_RE = re.compile(r"^([^\s:]+):\s+STOPPED terminal exit (\d+)\s*$")


def _stopped_items(detail: str) -> list[tuple[str, int]]:
    """(name, exit code) for each STOPPED item line in a check's quoted detail.
    Line-anchored to the item grammar, so the tally (`CHECK FAIL n/4 failed`)
    never matches."""
    out = []
    for line in detail.splitlines():
        m = _STOPPED_ITEM_RE.match(line.strip())
        if m:
            out.append((m.group(1), int(m.group(2))))
    return out


def _reason(kind: str, detail: str) -> str:
    if kind == "unverified":
        return (
            "I could not verify the monitor-supervisor this session armed: %s. "
            "Treat it as possibly not running. %s" % (detail, _REARM_STEP)
        )
    stopped = _stopped_items(detail)
    if stopped:
        # A terminal child stop leaves the supervisor RUNNING: it just answered
        # --check. Re-arming cannot fix the child's own authentication exit.
        names = ", ".join(name for name, _code in stopped)
        codes = "/".join(str(code) for code in sorted({code for _name, code in stopped}))
        if len(stopped) == 1:
            subject, pronoun, fresh = "The child %s" % names, "it", "a fresh child"
        else:
            subject, pronoun, fresh = "The children %s" % names, "they", "fresh children"
        return (
            "The monitor-supervisor this session armed is running: its `--check` "
            "answered, so this is not a dead supervisor.\n%s\n"
            "%s stopped on a terminal authentication exit (exit %s), and %s will keep "
            "stopping until the cause is fixed. Re-arming helps only after the cause "
            "is fixed; a re-arm before that starts %s that fails the same login and "
            "stops again. Look at the child's last line in the supervisor status file "
            "(`stopped_terminal.last_line`) and at whether the world is reachable."
            % (detail, subject, codes, pronoun, fresh)
        )
    return (
        "The monitor-supervisor this session armed is not running (its `--check` failed):\n%s\n%s"
        % (detail, _REARM_STEP)
    )


def _prune_old_state(home: Path, current: str) -> None:
    """Delete other sessions' state files older than STATE_MAX_AGE_SECONDS.
    Regular files only (lstat, so a symlink is never followed or removed);
    every failure is ignored."""
    try:
        cutoff = time.time() - STATE_MAX_AGE_SECONDS
        for entry in os.scandir(str(home)):
            try:
                if entry.path == current or not fnmatch.fnmatchcase(entry.name, _STATE_GLOB):
                    continue
                st = os.lstat(entry.path)
                if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                    os.unlink(entry.path)
            except OSError:
                continue
    except OSError:
        return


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
        stopped_before = state["stopped"]
        new_arm = _apply_records(state, _read_new_records(state, transcript))

        arm = state["arm"]
        if arm is None:
            return  # an unarmed seat: write nothing
        if stopped_before and not new_arm:
            return  # a deliberately stopped arm: write nothing (a later re-arm is still found)
        message = None
        if not state["stopped"] and not new_arm:
            passed, kind, detail = _run_check(arm["args"])
            prev = state["last_check"]
            state["last_check"] = "pass" if passed else kind
            if not passed and prev != kind:
                message = _reason(kind, detail)
        # Save BEFORE emitting: if this write fails the exception below means no block,
        # never a block repeated every turn.
        atomic_write_json(state_file, state, encoding="utf-8")
        _prune_old_state(home, state_file)
        if message is not None:
            print(json.dumps({"decision": "block", "reason": message}))
    except Exception as exc:  # noqa: BLE001 -- a hook crash must never block a turn
        sys.stderr.write("engram supervisor-liveness hook: %s: %s; not blocking\n" % (exc.__class__.__name__, exc))


if __name__ == "__main__":
    main()
    sys.exit(0)
