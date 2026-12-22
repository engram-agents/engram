#!/usr/bin/env python3
"""selfreload_replace.py: the process half of the self-reload mod's `replace` step (#5326). Linux and macOS.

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

macOS (darwin) reads the same facts from the kernel instead of /proc, with ctypes and libc only: `proc_pidinfo`
(PROC_PIDTBSDINFO) gives uid, parent, state and start time; `sysctl` KERN_PROCARGS2 gives the argv; `proc_listallpids`
gives the pids. The rule above is unchanged. The order inside `identity` is: uid first, then state and parent, then
argv, so the argument read is only ever asked about this account's live children of the helper's parent. EPERM (a
process of another account, or root's) means "not ours, skip" ONLY in the pid enumeration; everywhere else it is
"unreadable" and refuses, so an exit check never takes it for "gone". ESRCH means gone, and a zombie answers ESRCH.
Every read must return the whole record, the argv parse takes exactly `argc` strings and never reads the
environment, and a pid list that may be truncated refuses. The start tick on macOS is the start time in microseconds
(wall clock, not a count since boot): a clock stepped back by more than the old server's age between `stop` and
`confirm` makes `confirm` report no new server. That fails closed (no wrong signal).

`<home>/selfreload/last-replace.txt` (one JSON object: outcome, stopped_pid, new_pid, time) is written by every run
that signalled or tried to (indented JSON, temp file and rename), so it can be read when no memory server exists.
"""
from __future__ import annotations

import calendar
import ctypes
import errno
import importlib.util
import json
import os
import signal
import struct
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
PLATFORMS = ("linux", "darwin")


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


def _darwin() -> bool:
    return sys.platform == "darwin"


def _stat(pid: int, matcher) -> tuple[str, int, int] | None:
    """(state, ppid, start tick), or None when there is no such process. Anything unreadable refuses."""
    return _stat_darwin(pid) if _darwin() else _stat_linux(pid, matcher)


def _stat_linux(pid: int, matcher) -> tuple[str, int, int] | None:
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


# --------------------------------------------------------------------------- the macOS reader (libproc + sysctl)

PROC_PIDTBSDINFO = 3
CTL_KERN, KERN_ARGMAX, KERN_PROCARGS2 = 1, 8, 49
SZOMB = 5
STATE_LETTER = {1: "I", 2: "R", 3: "S", 4: "T", SZOMB: "Z"}  # SIDL SRUN SSLEEP SSTOP SZOMB
PID_HEADROOM = 256


class _BsdInfo(ctypes.Structure):
    """struct proc_bsdinfo of <sys/proc_info.h>."""
    _fields_ = [("pbi_flags", ctypes.c_uint32), ("pbi_status", ctypes.c_uint32), ("pbi_xstatus", ctypes.c_uint32),
                ("pbi_pid", ctypes.c_uint32), ("pbi_ppid", ctypes.c_uint32), ("pbi_uid", ctypes.c_uint32),
                ("pbi_gid", ctypes.c_uint32), ("pbi_ruid", ctypes.c_uint32), ("pbi_rgid", ctypes.c_uint32),
                ("pbi_svuid", ctypes.c_uint32), ("pbi_svgid", ctypes.c_uint32), ("rfu_1", ctypes.c_uint32),
                ("pbi_comm", ctypes.c_char * 16), ("pbi_name", ctypes.c_char * 32),
                ("pbi_nfiles", ctypes.c_uint32), ("pbi_pgid", ctypes.c_uint32), ("pbi_pjobc", ctypes.c_uint32),
                ("e_tdev", ctypes.c_uint32), ("e_tpgid", ctypes.c_uint32), ("pbi_nice", ctypes.c_int32),
                ("pbi_start_tvsec", ctypes.c_uint64), ("pbi_start_tvusec", ctypes.c_uint64)]


class Unreadable(Refused):
    """The process table would not show this pid (EPERM). Only the pid enumeration may skip it; every other
    reader lets it refuse, so it is never taken for "gone"."""


_libc_handle = None


def _libc():
    """libSystem with argtypes, restype and errno capture set on every call this file makes."""
    global _libc_handle
    if _libc_handle is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        lib.proc_pidinfo.restype = ctypes.c_int
        lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.proc_listallpids.restype = ctypes.c_int
        lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                               ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        lib.sysctl.restype = ctypes.c_int
        _libc_handle = lib
    return _libc_handle


# The four raw calls below are the only places libc is touched; each returns what it saw and decides nothing.


def _pidinfo_call(pid: int) -> tuple[int, _BsdInfo, int]:
    """(return value, the buffer, errno)."""
    info = _BsdInfo()
    lib = _libc()
    ctypes.set_errno(0)
    n = lib.proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
    return n, info, ctypes.get_errno()


def _procargs_call(pid: int, size: int) -> tuple[int, bytes, int]:
    """(return value, the bytes the call filled, errno)."""
    lib = _libc()
    buf = ctypes.create_string_buffer(size)
    length = ctypes.c_size_t(size)
    mib = (ctypes.c_int * 3)(CTL_KERN, KERN_PROCARGS2, pid)
    ctypes.set_errno(0)
    rc = lib.sysctl(mib, 3, buf, ctypes.byref(length), None, 0)
    err = ctypes.get_errno()
    return rc, (buf.raw[:min(length.value, size)] if rc == 0 else b""), err


def _argmax_call() -> tuple[int, int, int]:
    """(return value, KERN_ARGMAX, errno)."""
    lib = _libc()
    value = ctypes.c_int(0)
    length = ctypes.c_size_t(ctypes.sizeof(value))
    mib = (ctypes.c_int * 2)(CTL_KERN, KERN_ARGMAX)
    ctypes.set_errno(0)
    rc = lib.sysctl(mib, 2, ctypes.byref(value), ctypes.byref(length), None, 0)
    return rc, value.value, ctypes.get_errno()


def _listpids_call(capacity: int) -> tuple[int, list[int], int]:
    """(count or -1, the pids, errno). Capacity 0 passes a NULL buffer: the count to expect."""
    lib = _libc()
    ctypes.set_errno(0)
    if capacity == 0:
        return lib.proc_listallpids(None, 0), [], ctypes.get_errno()
    buf = (ctypes.c_int * capacity)()
    n = lib.proc_listallpids(buf, ctypes.sizeof(buf))
    return n, (list(buf[:n]) if n > 0 else []), ctypes.get_errno()


def read_bsdinfo(pid: int) -> _BsdInfo | None:
    """The record, or None for ESRCH (no such process, or a zombie). EPERM raises Unreadable; anything else that
    is not a whole record raises Refused. A buffer the call did not fill is never read (zeroed, it says uid 0)."""
    n, info, err = _pidinfo_call(pid)
    if n == ctypes.sizeof(_BsdInfo):
        return info
    if n <= 0 and err == errno.ESRCH:
        return None
    if n <= 0 and err == errno.EPERM:
        raise Unreadable(f"pid {pid} cannot be read ({os.strerror(err)})")
    raise Refused(f"pid {pid} could not be read (proc_pidinfo returned {n}, errno {err})")


def _fields_darwin(info: _BsdInfo) -> tuple[str, int, int]:
    """(state letter, ppid, start tick). The tick is the start time in microseconds: wall clock, not a count
    since boot."""
    return (STATE_LETTER.get(info.pbi_status, "?"), info.pbi_ppid,
            info.pbi_start_tvsec * 10**6 + info.pbi_start_tvusec)


def _stat_darwin(pid: int) -> tuple[str, int, int] | None:
    info = read_bsdinfo(pid)
    return None if info is None else _fields_darwin(info)


def parse_procargs2(raw: bytes) -> list[str]:
    """The argv of a KERN_PROCARGS2 buffer: int argc, the exec path and its NUL padding, then exactly argc
    NUL-terminated strings (an empty one is still one). The environment after them is never read. A buffer with
    fewer than argc terminated strings refuses."""
    if len(raw) < 4:
        raise Refused("the argument buffer is too short")
    (argc,) = struct.unpack("i", raw[:4])
    if argc < 0:
        raise Refused("the argument buffer has a negative argument count")
    end = raw.find(b"\0", 4)
    if end < 0:
        raise Refused("the argument buffer has no end to the executable path")
    pos = end
    while pos < len(raw) and raw[pos] == 0:
        pos += 1  # the padding after the path
    argv = []
    for _ in range(argc):
        end = raw.find(b"\0", pos)
        if end < 0:
            raise Refused("the argument buffer has fewer arguments than its count")
        argv.append(os.fsdecode(raw[pos:end]))
        pos = end + 1
    return argv


def read_argv(pid: int) -> list[str] | None:
    """The argv of `pid`, or None for ESRCH. A failed or short read refuses; ENOMEM is retried once, larger."""
    rc, argmax, err = _argmax_call()
    if rc != 0 or argmax <= 0:
        raise Refused(f"the argument size limit cannot be read ({os.strerror(err)})")
    size = argmax
    for attempt in (0, 1):
        rc, raw, err = _procargs_call(pid, size)
        if rc == 0:
            return parse_procargs2(raw)
        if err == errno.ESRCH:
            return None
        if err == errno.ENOMEM and attempt == 0:
            size *= 2
            continue
        raise Refused(f"the arguments of pid {pid} cannot be read ({os.strerror(err)})")
    raise Refused(f"the arguments of pid {pid} did not fit the buffer")  # not reached: the loop returns or raises


def _list_pids_darwin() -> list[int]:
    """Every pid, or a refusal: a list that may have been cut short is never returned."""
    n, _, err = _listpids_call(0)
    if n < 0:
        raise Refused(f"the process table cannot be read ({os.strerror(err)})")
    capacity = n + PID_HEADROOM
    for _ in range(2):
        n, pids, err = _listpids_call(capacity)
        if n < 0:
            raise Refused(f"the process table cannot be read ({os.strerror(err)})")
        if n < capacity:
            return [pid for pid in pids[:n] if pid > 0]
        capacity *= 2  # it filled the buffer, so it may have been cut short: ask again, larger
    raise Refused("the process table did not fit the buffer it was read into")


def _identity_darwin(pid: int, parent: int, plugin_root: str, matcher) -> Found | None:
    """The Linux rule, read from libproc: uid first, then state and parent, then argv."""
    try:
        info = read_bsdinfo(pid)
    except Unreadable:
        return None  # another account's or root's process: not ours. The one place EPERM is a skip.
    if info is None or info.pbi_uid != os.getuid():
        return None
    state, ppid, ticks = _fields_darwin(info)
    if ppid != parent or state in ("Z", "X"):
        return None
    argv = read_argv(pid)
    if argv is None:
        return None
    if len(argv) != 2 or not matcher.identity_ok(argv, "server.py") or not os.path.isabs(argv[1]):
        return None
    if os.path.realpath(argv[1]) != os.path.realpath(os.path.join(plugin_root, "server.py")):
        return None
    return Found(pid, ticks)


def identity(pid: int, parent: int, plugin_root: str, matcher) -> Found | None:
    """`pid` as this seat's memory server under `parent`, or None when it is some other process."""
    if _darwin():
        return _identity_darwin(pid, parent, plugin_root, matcher)
    return _identity_linux(pid, parent, plugin_root, matcher)


def _identity_linux(pid: int, parent: int, plugin_root: str, matcher) -> Found | None:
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


def _list_pids() -> list[int]:
    if _darwin():
        return _list_pids_darwin()
    try:
        return [int(name) for name in os.listdir("/proc") if name.isdigit()]
    except OSError as err:
        raise Refused(f"the process table cannot be read ({err.strerror})") from err


def matches(plugin_root: str, matcher) -> list[Found]:
    parent = os.getppid()
    if parent <= 1:
        raise Refused("this helper has no launching parent process")
    pids = _list_pids()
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
        if sys.platform not in PLATFORMS:
            raise Refused(f"this step runs on Linux and macOS only, not on {sys.platform}")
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
