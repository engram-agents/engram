#!/usr/bin/env python3
"""selfreload_replace.py: the process half of the self-reload mod's `replace` step (#5326). Linux only.

The mod runs this by argument vector (never a shell string), from the installed plugin tree only. It finds the
memory server that belongs to THIS seat home and to THIS helper's own parent (the harness process that launched
it), sends it TERM, confirms it exited, and later confirms that a new one was born. The mod issues the
reconnect itself; this file never does.

These checks live in files the agent can edit. They prevent accidents and leave a record; they are no control
against an agent that edits the plugin tree.

The stop and reconnect sequence was measured by hand and with a dummy server on a Linux terminal seat; the replace step itself has not been run on a live seat.

Saved first (`check`, `stop`): this session has an ok `update` row; the checkpoint record is newer, says its backup
is ok and its queue status is clear; and the installed tree's `engram_snapshot_backlog.read_backlog` reads the
queue itself with no pending job (the record holds no count, so a young job shows only there).

Subcommands (every one also needs `--seat-home <absolute dir> --mod-root <absolute dir>`)
  check    --session <id>                 every precondition and the identity; signals nothing
  stop     --session <id> --wait-s <s>    the same, then TERM to the one server; prints `stopped_pid=`, `stopped_ticks=`
  confirm  --stopped-pid <pid> --after-tick <ticks> --wait-s <s>
                                          a server of the same identity born after that tick; prints `new_pid=`

Exit 0: done. Exit 1: refused (`check`, `stop`: nothing was signalled), or `confirm` saw no new server.
Exit 2: `stop` tried and failed (identity changed before the signal, or the exit was not confirmed).

Identity, all of: argv is exactly two elements; it passes `identity_ok` of tools/check_stale_processes.py (the one
matcher in this repo, imported from the installed tree); `realpath(argv[1])` equals the realpath of
`<home>/marketplace/plugins/engram/server.py`; the process's uid is this helper's; its parent is this helper's own
parent. Exactly one process must match. The parent is read from the helper itself, never from an argument or the
environment. A process is "the same" one while its (pid, start tick from /proc/<pid>/stat) pair is.

`<home>/selfreload/last-replace.txt` (one JSON object: outcome, stopped_pid, new_pid, time) is written by every run
that signalled or tried to (indented JSON, temp file and rename), so it can be read when no memory server exists.
"""
from __future__ import annotations

import calendar
import importlib.util
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import NamedTuple

PREFIX = "selfreload_replace"
PLUGIN = ("marketplace", "plugins", "engram")
INSTALLED_MOD = PLUGIN + ("tools", "engram-selfreload")
REMEDY = "checkpoint, then call replace again"
# A checkpoint normally queues a new snapshot job, so for a pending one the remedy is to wait. A job that keeps
# failing can stay pending, so the wait has an end.
PENDING_REMEDY = ("wait a few seconds, then call replace again; do not checkpoint again; if this repeats after a "
                  "few minutes, stop retrying and use the typed reconnect command")
POLL_S = 0.05


class Refused(Exception):
    """Nothing was signalled; the message is the reason."""


class Failed(Exception):
    """The stop was tried and did not finish; the message is the reason."""


class Found(NamedTuple):
    pid: int
    ticks: int


# --------------------------------------------------------------------------- position and the shared matcher


def check_position(seat_home: str, mod_root: str) -> str:
    """The same rule as selfreload_check.py gate step 2b. Returns the installed plugin root."""
    if not os.path.isabs(seat_home):
        raise Refused("the seat home is not an absolute path")
    if not os.path.isdir(seat_home):
        raise Refused("the seat home does not exist or cannot be read")
    if not os.path.isabs(mod_root):
        raise Refused("the mod root is not an absolute path")
    installed_mod = os.path.realpath(os.path.join(seat_home, *INSTALLED_MOD))
    if os.path.realpath(mod_root) != installed_mod:
        raise Refused(f"the mod runs from {os.path.realpath(mod_root)}, not from the installed tree ({installed_mod})")
    own = os.path.realpath(__file__)
    want = os.path.realpath(os.path.join(installed_mod, "bin", "selfreload_replace.py"))
    if own != want:
        raise Refused(f"the helper runs from {own}, not from the installed tree ({want})")
    return os.path.join(seat_home, *PLUGIN)


def load_matcher(plugin_root: str):
    """tools/check_stale_processes.py of the installed tree: `identity_ok`, the start-tick parser and the
    bounded regular-file reader. Also loads the installed tree's engram_config_io and engram_snapshot_backlog."""
    path = os.path.join(plugin_root, "tools", "check_stale_processes.py")
    sys.dont_write_bytecode = True
    sys.path.insert(0, plugin_root)
    try:
        spec = importlib.util.spec_from_file_location("engram_check_stale_processes", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        importlib.import_module("engram_config_io")  # the writer of last-replace.txt; fail here, before any signal
        backlog = importlib.util.spec_from_file_location(
            "engram_snapshot_backlog", os.path.join(plugin_root, "engram_snapshot_backlog.py"))
        reader = importlib.util.module_from_spec(backlog)
        sys.modules[backlog.name] = reader
        backlog.loader.exec_module(reader)
    except (Exception, SystemExit) as err:  # it exits 4 on a partial install
        raise Refused(f"the process matcher cannot be loaded from {path} ({type(err).__name__})") from err
    return module


# --------------------------------------------------------------------------- the process table


def _stat(pid: int, matcher) -> tuple[str, int, int] | None:
    """(state, ppid, start tick), or None when there is no such process. Anything unreadable refuses."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as err:
        raise Refused(f"/proc/{pid}/stat cannot be read ({err.strerror})") from err
    fields = text[text.rfind(")") + 1 :].split()
    ticks = matcher.parse_proc_stat_starttime_ticks(text)
    try:
        state, ppid = fields[0], int(fields[1])
    except (IndexError, ValueError) as err:
        raise Refused(f"/proc/{pid}/stat has no readable parent") from err
    if ticks is None:
        raise Refused(f"/proc/{pid}/stat has no readable start tick")
    return state, ppid, ticks


def identity(pid: int, parent: int, plugin_root: str, matcher) -> Found | None:
    """`pid` as this seat's memory server under `parent`, or None when it is some other process."""
    try:
        uid = os.stat(f"/proc/{pid}").st_uid
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as err:
        raise Refused(f"the owner of pid {pid} cannot be read ({err.strerror})") from err
    if uid != os.getuid():
        return None
    read = _stat(pid, matcher)
    if read is None:
        return None
    state, ppid, ticks = read
    if ppid != parent or state in ("Z", "X"):
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as err:
        raise Refused(f"the arguments of pid {pid} cannot be read ({err.strerror})") from err
    # exact split: an empty argument is still an argument
    argv = [os.fsdecode(part) for part in raw[:-1].split(b"\0")] if raw.endswith(b"\0") else []
    if len(argv) != 2 or not matcher.identity_ok(argv, "server.py") or not os.path.isabs(argv[1]):
        return None
    if os.path.realpath(argv[1]) != os.path.realpath(os.path.join(plugin_root, "server.py")):
        return None
    return Found(pid, ticks)


def matches(plugin_root: str, matcher) -> list[Found]:
    parent = os.getppid()
    if parent <= 1:
        raise Refused("this helper has no launching parent process")
    try:
        pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
    except OSError as err:
        raise Refused(f"the process table cannot be read ({err.strerror})") from err
    found = (identity(pid, parent, plugin_root, matcher) for pid in pids)
    return [f for f in found if f is not None]


def find_server(plugin_root: str, matcher) -> Found:
    found = matches(plugin_root, matcher)
    if len(found) != 1:
        raise Refused(f"{len(found)} processes match this seat's memory server under this session's process; "
                      "exactly one is needed")
    return found[0]


def gone(found: Found, matcher) -> bool:
    try:
        read = _stat(found.pid, matcher)
    except Refused:
        return False  # unreadable is not gone
    return read is None or read[2] != found.ticks or read[0] in ("Z", "X")


# --------------------------------------------------------------------------- saved first


def check_saved(seat_home: str, session: str, matcher) -> None:
    """A checkpoint with a good backup, newer than this session's latest ok `update` row, and nothing pending in
    the snapshot queue."""

    def no(why: str) -> Refused:
        return Refused(f"{why}; {REMEDY}")

    def read_object(path: str, what: str) -> dict:
        try:
            value = json.loads(matcher.read_regular_text(Path(path)))
        except (OSError, ValueError) as err:
            raise no(f"{what} is missing or unreadable") from err
        if not isinstance(value, dict):
            raise no(f"{what} is not a JSON object")
        return value

    rows = os.path.join(seat_home, "selfreload", "rows")
    try:
        names = [n for n in os.listdir(rows) if n.endswith(".json")]
    except OSError as err:
        raise no("there is no record of an update in this session (run update first)") from err
    updated = None
    for name in names:
        row = read_object(os.path.join(rows, name), "a record row")
        if row.get("session_id") != session or row.get("step") != "update" or row.get("outcome") != "ok":
            continue
        when = row.get("t")
        if not isinstance(when, int) or isinstance(when, bool):
            raise no("an update row has no readable time")
        updated = when if updated is None else max(updated, when)
    if not session or updated is None:
        raise no("there is no record of an update that ran ok in this session (run update first)")

    record = read_object(os.path.join(seat_home, "compact", "last-checkpoint.json"), "the checkpoint record")
    if record.get("backup_ok") is not True:
        raise no("the last checkpoint does not say its backup is ok")
    backlog = record.get("snapshot_backlog")
    status = backlog.get("status") if isinstance(backlog, dict) else None
    # set_aside: a job the worker gave up on is no longer pending.
    if status not in ("ok", "set_aside"):
        raise no("the last checkpoint does not say the snapshot queue is clear")
    try:
        # engram_lifecycle writes UTC without a zone, to the second
        at = calendar.timegm(time.strptime(record.get("checkpoint_at"), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError) as err:
        raise no("the checkpoint record has no readable time") from err
    if at * 1000 <= updated:
        raise no("the last checkpoint is older than this session's update")

    # The record holds a status, not a count: read the queue itself, with the installed tree's reader.
    try:
        queue = sys.modules["engram_snapshot_backlog"].read_backlog(seat_home)
        state, pending = queue["status"], queue["pending"]
    except Exception as err:
        raise no(f"the snapshot queue cannot be read ({type(err).__name__})") from err
    if state not in ("ok", "backlog", "set_aside") or type(pending) is not int:
        raise no("the snapshot queue cannot be read")
    if pending != 0:
        raise Refused(f"the snapshot queue has {pending} pending job(s); {PENDING_REMEDY}")


# --------------------------------------------------------------------------- last-replace.txt


def write_last(seat_home: str, outcome: str, stopped_pid: int, new_pid: int | None = None) -> None:
    import engram_config_io  # the installed tree's shared temp-file + rename writer (keeps mode and group)

    directory = os.path.join(seat_home, "selfreload")
    os.makedirs(directory, exist_ok=True)
    engram_config_io.write_config_json(os.path.join(directory, "last-replace.txt"), {
        "outcome": outcome, "stopped_pid": stopped_pid, "new_pid": new_pid,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})


def _try_write_last(seat_home: str, outcome: str, stopped_pid: int, new_pid: int | None = None) -> None:
    """After the signal a failed record must not change what happened; it costs one stderr line."""
    try:
        write_last(seat_home, outcome, stopped_pid, new_pid)
    except OSError as err:
        sys.stderr.write(f"{PREFIX}: last-replace.txt could not be written ({err.strerror})\n")


# --------------------------------------------------------------------------- the steps


def stop(seat_home: str, plugin_root: str, matcher, wait_s: float) -> str:
    found = find_server(plugin_root, matcher)
    try:
        write_last(seat_home, "stopping", found.pid)
    except OSError as err:
        raise Refused(f"last-replace.txt cannot be written ({err.strerror})") from err
    # Read the identity again, immediately before the signal.
    try:
        again = identity(found.pid, os.getppid(), plugin_root, matcher)
        if again != found:
            raise Failed("the process changed between the listing and the signal; no signal was sent")
        os.kill(found.pid, signal.SIGTERM)  # TERM only, never KILL
        deadline = time.monotonic() + wait_s
        while not gone(found, matcher):
            if time.monotonic() >= deadline:
                raise Failed(f"TERM was sent to pid {found.pid} and its exit was not confirmed within {wait_s:g}s")
            time.sleep(POLL_S)
    except Exception as err:  # whatever it is, the stop was tried
        _try_write_last(seat_home, "error", found.pid)
        raise Failed(str(err)) from err
    _try_write_last(seat_home, "stopped", found.pid)
    return f"stopped_pid={found.pid}\nstopped_ticks={found.ticks}\n"


def confirm(seat_home: str, plugin_root: str, matcher, stopped_pid: int, after_tick: int, wait_s: float) -> str:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            newer = [f for f in matches(plugin_root, matcher) if f.ticks > after_tick]
        except Refused:
            newer = []  # a process that cannot be read confirms nothing; look again
        if len(newer) == 1:
            _try_write_last(seat_home, "ok", stopped_pid, newer[0].pid)
            return f"new_pid={newer[0].pid}\n"
        if time.monotonic() >= deadline:
            _try_write_last(seat_home, "no_server", stopped_pid)
            raise Refused(f"no new memory server was seen within {wait_s:g}s")
        time.sleep(POLL_S)


# --------------------------------------------------------------------------- CLI


SHARED = {"--seat-home", "--mod-root"}
OPTIONS = {
    "check": SHARED | {"--session"},
    "stop": SHARED | {"--session", "--wait-s"},
    "confirm": SHARED | {"--stopped-pid", "--after-tick", "--wait-s"},
}


def _parse(argv: list[str]) -> tuple[str, dict[str, str]]:
    command, rest = (argv[0], argv[1:]) if argv else ("", [])
    if command not in OPTIONS or len(rest) != 2 * len(OPTIONS[command]):
        raise Refused("usage: selfreload_replace.py check|stop|confirm --seat-home <dir> --mod-root <dir> ...")
    given = dict(zip(rest[::2], rest[1::2]))
    if set(given) != OPTIONS[command]:
        raise Refused(f"usage: {command} takes exactly {' '.join(sorted(OPTIONS[command]))}")
    return command, given


def main(argv: list[str]) -> int:
    try:
        if sys.platform != "linux":
            raise Refused(f"this step runs on Linux only, not on {sys.platform}")
        command, given = _parse(argv)
        home = given["--seat-home"]
        plugin_root = check_position(home, given["--mod-root"])
        matcher = load_matcher(plugin_root)
        if command == "confirm":
            sys.stdout.write(confirm(home, plugin_root, matcher, int(given["--stopped-pid"]),
                                     int(given["--after-tick"]), float(given["--wait-s"])))
            return 0
        check_saved(home, given["--session"], matcher)
        if command == "check":
            find_server(plugin_root, matcher)
        else:
            sys.stdout.write(stop(home, plugin_root, matcher, float(given["--wait-s"])))
    except Refused as why:
        sys.stderr.write(f"{PREFIX}: refused: {why}\n")
        return 1
    except Failed as why:
        sys.stderr.write(f"{PREFIX}: error: {why}\n")
        return 2
    except Exception as err:  # fail closed; `stop` turns everything after its first record into Failed
        sys.stderr.write(f"{PREFIX}: refused: unexpected {type(err).__name__}: {err}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
