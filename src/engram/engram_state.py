"""Read and write ENGRAM's internal state: one home for the seat, one for each mind (engram 5368).

The states are declared in `engram_state_list.py`. This module serves the entries whose `where` is
`state/`; asking for a listed state that still lives at its old path raises `NotMoved`. Five registered hooks
use it: `hooks/claude/engram-state-start-hook.py`, for the transcript record and `cleanup` at session
start; `hooks/claude/engram-lesson-tripwire-hook.py`, for the in-turn recall memory of each mind; and
that hook and `hooks/claude/engram-surface-hook.py`, through `hooks/claude/_hooklib.py`, for the record
of the nodes that each mind was shown; and `hooks/claude/engram-deference-detector-stop.py` and
`hooks/claude/engram-deference-detector-prompt.py`, through `_hooklib.py` too, for the note of each
main mind. A sixth, `hooks/claude/engram-seat-stamp-hook.py`, writes the seat's stamp through
`engram_seat_stamp.py` and is not registered yet.

Layout under the data directory (folders 0700, files 0600)::

    state/seat/<name>.json|.jsonl
    state/minds/<session id>/main/<name>.json|.jsonl
    state/minds/<session id>/helper-<agent id>/<name>.json|.jsonl

Every folder is opened one level at a time, relative to its parent's descriptor, and no link is
followed below the data directory. Writers hold a lock file per state. Readers take no lock, except
the first read of a state with `starts_from`, which saves the copy it makes.

`cleanup` removes the folders of quiet sessions. It does not remove one when it first finds it due: it
notes it in the seat state `cleanup-seen`, and removes it once it has found it due and unchanged on
CLEANUP_LOOK_DATES later dates. `mind_state_health` counts the leaves with no record, a
transcript that is gone or a corrupt record, and the folders over their bound. It does not count an
unreadable record or a transcript that cannot be checked. Nothing calls `mind_state_health` yet.

For mind state, five paths also take a shared lock on the session folder itself and keep it until
the whole operation has ended: `write`, `update`, `append`, the first read of a state with
`starts_from`, and `on_compact`. A plain read and seat state do not take it. The order is always:
the session folder, its shared lock, a check that the name in `minds/` still is that folder, the
main or helper folder below it, and then the lock file of the state. `cleanup` takes the exclusive
lock on the session folder instead, and no lock file of a mind state. It holds the lock of its own note
over all folders: that lock is always taken first, and no holder of a folder lock asks for it.

Known limit: the function given to `update` and those in `REBUILDERS` must not fork. A child made by
`fork` shares the locks that are held at that moment, and writers of that state get `busy` while it
keeps them. A child that returns from the function goes on like the parent, so in a call that writes,
the value of the parent or of the child is lost.

A call for a mind state passes a `Mind` (or None, which means the caller does not know who it is);
a call for a seat state passes `SEAT`.

Core module: it must not import from hooks/. `python3 engram_state.py --readme` prints the text of
docs/ENGRAM_STATE.md.
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from dataclasses import dataclass

from engram_config_io import atomic_write_text
from engram_state_list import STATES

STATUSES = ("ok", "missing", "trimmed", "no_mind", "unreadable", "corrupt", "too_large", "busy")

DEFAULT_MAX_BYTES = 64 * 1024
MAX_HELPER_FOLDERS = 1000
COMPACT_WAIT_SECONDS = 1.0

CLEANUP_BUDGET = 5000  # entries for one run of cleanup, checked between session folders
CLEANUP_QUIET_DAYS = 14  # when every leaf has a transcript that is there and unchanged that long
CLEANUP_NO_TRANSCRIPT_DAYS = 90  # when a leaf has no usable transcript and no other one is newer than 14 days
TRANSCRIPT_STATE = "transcript-path"
CLEANUP_LOOK_DATES = 7  # later dates on which a due folder must be found unchanged before it goes
CLEANUP_SEEN_STATE = "cleanup-seen"  # the seat state that notes those looks
CLEANUP_SEEN_MAX = 5000  # entries in that note
PREPARE_WAIT_SECONDS = 0.2  # how long `prepare` tries again while the transcript record is busy
_DAY = 86400
_MARK = re.compile(r"[0-9a-f]{64}")

# Functions named by an entry's `rebuild` field: fn(store, mind) -> value.
REBUILDERS = {}

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_EXT = {"json": "json", "rows": "jsonl"}
_QUIET_STATUSES = ("ok", "missing", "trimmed")


class UndeclaredState(Exception):
    """The name is not in the list."""


class WrongScope(Exception):
    """A seat state was asked for with a mind, or a mind state as seat state."""


class NotMoved(Exception):
    """The state is listed but still lives at its old path."""


class StateNotWritten(Exception):
    """The write did not happen. `.status` says why."""

    def __init__(self, name, status):
        self.status = status
        super().__init__("state %s not written: %s" % (name, status))


class NoValue(Exception):
    """A result with a bad status has no value. `.status` says which."""

    def __init__(self, name, status):
        self.status = status
        super().__init__("state %s has no value: %s" % (name, status))


class _Seat:
    def __repr__(self):
        return "SEAT"


SEAT = _Seat()


class _Status(Exception):
    """Internal: stop this operation with a status."""

    def __init__(self, status, err=None):
        self.status = status
        self.name = None  # set when the trouble is in another state than the one asked for
        self.err = errno.errorcode.get(err, "OSError") if err is not None else None
        super().__init__(status)


def _good_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None and value != "unknown"


@dataclass(frozen=True)
class Mind:
    """One context window: a main session, or one helper (`agent_id` set)."""

    session_id: str
    agent_id: str = None

    @classmethod
    def from_hook(cls, payload):
        """The mind of a hook payload, or None when an id is missing or bad. A payload that has an
        `agent_id` key is a helper's; a bad one never falls back to the main mind."""
        if not isinstance(payload, dict):
            return None
        sid = payload.get("session_id")
        if not _good_id(sid):
            return None
        if "agent_id" not in payload:
            return cls(sid)
        aid = payload["agent_id"]
        return cls(sid, aid) if _good_id(aid) else None

    @classmethod
    def from_server(cls):
        """The main mind of the memory server's session, or None. The server cannot see helpers."""
        try:
            import engram_core  # imported here: it is heavy and only the server needs this call
            sid = engram_core.harness_session_id()
        except Exception:
            return None
        return cls(sid) if _good_id(sid) else None


def _usable(path):
    """Is this a path that a transcript record can hold?"""
    return isinstance(path, str) and os.path.isabs(path) and "\0" not in path


def _resolved_below(path, base):
    """`path` with its links resolved, when it then lies strictly below `base` with its links resolved;
    else None. A string that no file system call takes (a NUL, a lone surrogate) gives None."""
    try:
        path, base = os.path.realpath(path), os.path.realpath(base)
        if path != base and os.path.commonpath((path, base)) == base:  # by components
            return path
    except Exception:
        pass
    return None


def transcript_path_of(payload, harness):
    """The path of the transcript of the mind of a hook payload, or None. It opens and stats no file,
    resolves links only to check an `agent_transcript_path`, and never raises for a payload. `harness`
    is the caller's word for the harness; nothing is guessed from the payload.

    A main mind (no `agent_id` key) has `transcript_path`. A helper needs a good session and agent id,
    and has the first of these that fits:
    (a) `agent_transcript_path`. On "claude-code" only when, with links resolved, it lies below the
    folder that `transcript_path` names without its `.jsonl`; the resolved path is given. Elsewhere it
    is given as it came.
    (b) `<that folder>/subagents/agent-<agent id>.jsonl`, when `transcript_path` is named
    `<session id>.jsonl`.
    (c) `transcript_path`. On "claude-code" this says so on stderr."""
    if not isinstance(payload, dict):
        return None
    given = payload.get("transcript_path")
    if not _usable(given):
        given = None
    if "agent_id" not in payload:
        return given
    mind = Mind.from_hook(payload)
    if mind is None:
        return None
    claude = harness == "claude-code"
    own = payload.get("agent_transcript_path")
    if _usable(own):
        if not claude:
            return own
        # a file name with nothing, "." or ".." before the ending names no folder of a session
        if given is not None and given.endswith(".jsonl") and \
                os.path.basename(given) not in (".jsonl", "..jsonl", "...jsonl"):
            found = _resolved_below(own, given[:-len(".jsonl")])
            if found is not None:
                return found
    if given is None:
        return None
    if os.path.basename(given) == mind.session_id + ".jsonl":
        return os.path.join(given[:-len(".jsonl")], "subagents", "agent-%s.jsonl" % mind.agent_id)
    if claude:
        _say("%s: a helper has no path of its own here; transcript_path is taken" % TRANSCRIPT_STATE)
    return given


class Result:
    """What a read found. `value` exists only for ok, missing and trimmed."""

    def __init__(self, name, status, value=None, skipped_rows=0):
        self.name = name
        self.status = status
        self.skipped_rows = skipped_rows
        self._value = value

    @property
    def value(self):
        if self.status not in _QUIET_STATUSES:
            raise NoValue(self.name, self.status)
        return self._value


def _say(text):
    try:
        # Not print(): with stderr closed sys.stderr is None, and print would write into a hook's response.
        sys.stderr.write("[engram state] " + text + "\n")
    except Exception:
        pass


def _report(name, status, err=None):
    """One line: the state's name, the status, an errno name. Never a value or a path."""
    _say("%s: %s%s" % (name, status, " (%s)" % err if err else ""))


def _say_lost_rows(name, count):
    """A rewrite keeps only the rows that parse. Say how many it lost, never what was in them."""
    if count:
        _say("%s: %d unreadable rows dropped" % (name, count))


def _max_bytes(entry):
    return entry.get("max_bytes", DEFAULT_MAX_BYTES)


def _on_corrupt(entry):
    return entry.get("on_corrupt", "set_aside" if entry["scope"] == "mind" else "refuse")


def _file_name(entry):
    return "%s.%s" % (entry["name"], _EXT[entry["shape"]])


def _default(entry):
    return {} if entry["shape"] == "json" else []


def _check_value(entry, value):
    want = dict if entry["shape"] == "json" else list
    if not isinstance(value, want):
        raise TypeError("state %s takes a %s" % (entry["name"], want.__name__))


# ---------------------------------------------------------------- folders and files

def _strip_default_acl(fd):
    if not hasattr(os, "removexattr"):
        return  # no call for it on this platform; the mode bits stand alone
    try:
        os.removexattr(fd, "system.posix_acl_default")
    except OSError as exc:
        absent = [getattr(errno, n, None) for n in ("ENODATA", "ENOATTR", "ENOTSUP", "EOPNOTSUPP", "ENOSYS")]
        if exc.errno not in absent:
            raise


def _open_folder(parent_fd, name, create):
    """Open one folder below the data dir: no link, ours, 0700, no default ACL."""
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            raise _Status("unreadable", errno.EPERM)
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
        _strip_default_acl(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _ours(st):
    return st.st_uid == os.geteuid()


def _check_file(fd, narrow=True):
    """The open descriptor must be one regular file of ours; narrow its mode to 0600."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        code = errno.EISDIR if stat.S_ISDIR(st.st_mode) else errno.EINVAL
        raise _Status("unreadable", code)
    if st.st_uid != os.geteuid():
        raise _Status("unreadable", errno.EPERM)
    if st.st_nlink > 1:  # 0 is a file that was replaced while we held it
        raise _Status("unreadable", errno.EMLINK)
    if narrow and stat.S_IMODE(st.st_mode) != 0o600:
        os.fchmod(fd, 0o600)
    return st


def _read_at_most(fd, count):
    chunks = []
    while count > 0:
        chunk = os.read(fd, min(count, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def _parse_rows(data):
    """(rows, number of lines that do not parse)."""
    rows, skipped = [], 0
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line.decode("utf-8")))
        except (ValueError, RecursionError):
            skipped += 1
    return rows, skipped


def _read_file(folder_fd, entry, narrow=True):
    """The bytes of the state's file, or None when there is none. Raises _Status."""
    try:
        fd = os.open(_file_name(entry), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=folder_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Status("unreadable", exc.errno) from None
    try:
        _check_file(fd, narrow)
        data = _read_at_most(fd, _max_bytes(entry) + 1)
    except OSError as exc:
        raise _Status("unreadable", exc.errno) from None
    finally:
        os.close(fd)
    if len(data) > _max_bytes(entry):
        raise _Status("too_large")
    return data


def _load(folder_fd, entry, narrow=True):
    """(status, value, skipped rows). Raises _Status for unreadable, corrupt and too_large."""
    data = _read_file(folder_fd, entry, narrow)
    if data is None:
        return "missing", None, 0
    if entry["shape"] == "rows":
        rows, skipped = _parse_rows(data)
        if skipped and not rows:
            raise _Status("corrupt")
        return "ok", rows, skipped
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _Status("corrupt") from None
    if not isinstance(value, dict):
        raise _Status("corrupt")
    return "ok", value, 0


def _flock_by(fd, how, deadline):
    """Take the lock `how`. Without a deadline, do not wait. Raises _Status("busy")."""
    while True:
        try:
            fcntl.flock(fd, how | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if deadline is None or time.monotonic() >= deadline:
                raise _Status("busy") from None
            time.sleep(0.01)


def _still_named(fd, parent_fd, name):
    """Is the folder open at `fd` still the one at `name`?"""
    held = os.fstat(fd)
    try:
        now = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (now.st_dev, now.st_ino) == (held.st_dev, held.st_ino)


def _take_lock(folder_fd, name, deadline=None):
    """The held lock file of `name`. None when it was removed under us (try again)."""
    lock_name = name + ".lock"
    fd = os.open(lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600,
                 dir_fd=folder_fd)
    try:
        held = _check_file(fd)
        _flock_by(fd, fcntl.LOCK_EX, deadline)
        try:
            now = os.stat(lock_name, dir_fd=folder_fd, follow_symlinks=False)
        except FileNotFoundError:
            now = None
        if now is None or (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino):
            os.close(fd)
            return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _set_aside(folder_fd, entry):
    """Copy a file that was read and found bad to <name>.corrupt.

    A copy, not a rename: the bad file stays until the new value replaces it, so a write that fails
    or is killed in between leaves `corrupt` behind, never `missing`, which would look like a first run.
    """
    data = _read_file(folder_fd, entry)
    if data is None:
        return
    try:
        # latin-1 maps every byte to one character and back
        atomic_write_text(entry["name"] + ".corrupt", data.decode("latin-1"), encoding="latin-1",
                          follow_symlinks=False, mode=0o600, dir_fd=folder_fd)
    except OSError as exc:
        raise _Status("corrupt", exc.errno) from None


def _encode_rows(rows):
    return [json.dumps(row) + "\n" for row in rows]


def _fit_rows(lines, limit):
    """(lines that fit, was anything dropped). Drops the oldest half until they fit; the newest
    line is never dropped."""
    dropped = False
    while sum(map(len, lines)) > limit:
        if len(lines) <= 1:
            raise _Status("too_large")
        lines = lines[min((len(lines) + 1) // 2, len(lines) - 1):]
        dropped = True
    return lines, dropped


def _serialise(entry, value):
    """(text to write, status of the write)."""
    _check_value(entry, value)
    if entry["shape"] == "json":
        text = json.dumps(value)
        if len(text) > _max_bytes(entry):  # json.dumps gives ASCII: characters are bytes
            raise _Status("too_large")
        return text, "ok"
    lines, dropped = _fit_rows(_encode_rows(value), _max_bytes(entry))
    return "".join(lines), "trimmed" if dropped else "ok"


def _put_file(folder_fd, entry, text):
    try:
        atomic_write_text(_file_name(entry), text, follow_symlinks=False, mode=0o600, dir_fd=folder_fd)
    except OSError as exc:
        raise _Status("unreadable", exc.errno) from None


# ---------------------------------------------------------------- looking at folders, for cleanup

class _Kept(Exception):
    """Internal: a session folder stays, for the reason in the message."""


def _unread(exc):
    return "cannot be read (%s)" % errno.errorcode.get(exc.errno, "OSError")


def _open_to_look(parent_fd, name):
    """Open a folder below the data dir and change nothing: no link, and ours."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    try:
        if not _ours(os.fstat(fd)):
            raise _Kept("another owner")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _entries(fd):
    """The names in the folder open at `fd`, one at a time, so that a scan can stop early."""
    with os.scandir(fd) as found:
        for item in found:
            yield item.name


def _mark(st):
    """What must not differ between the scan of a file and its removal."""
    return (st.st_dev, st.st_ino, st.st_uid, stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns)


def _good_entry(value):
    """Is this a note entry, [first, mark, count, date], of exactly that shape? A bool is no number."""
    if not (isinstance(value, list) and len(value) == 4):
        return False
    first, mark, count, date = value
    return ((type(first) is int or (type(first) is float and math.isfinite(first)))
            and isinstance(mark, str) and _MARK.fullmatch(mark) is not None
            and type(count) is int and 0 <= count < CLEANUP_LOOK_DATES
            and type(date) is int)


def _look(old, clock, mark):
    """The note entry of a due folder after a look at `clock`. `old` is its entry before, or None."""
    today = int(clock // _DAY)
    if not _good_entry(old) or old[0] > clock or old[3] > today or old[1] != mark:
        return [clock, mark, 0, today]
    if today > old[3]:
        return [old[0], mark, old[2] + 1, today]
    return old


def _folder_mark(scan):
    """What must be the same at each counted look: a sha256 over the names, times and sizes of a judged
    folder, and for each leaf the kind of its transcript record and the time and size of the transcript.
    As JSON, so that no name can pass for a part of the structure."""
    leaves = []
    for leaf in sorted(scan.leaves):
        kind, transcript = scan.records[leaf]
        files = sorted([name, st.st_mtime_ns, st.st_size] for name, st in scan.leaves[leaf].items())
        seen = None if transcript is None else [transcript.st_mtime_ns, transcript.st_size]
        leaves.append([leaf, scan.leaf_mtime_ns[leaf], files, kind, seen])
    return hashlib.sha256(json.dumps([scan.mtime_ns, leaves]).encode("ascii")).hexdigest()


class _Scan:
    """What one session folder holds. `count` is its entries, itself included."""

    def __init__(self, st):
        self.count = 1
        self.newest = st.st_mtime  # latest mtime of the folder, of each leaf listed and of its files
        self.mtime_ns = st.st_mtime_ns  # of the folder itself
        self.leaf_mtime_ns = {}  # leaf name -> of the leaf folder itself
        self.records = {}  # leaf name -> what `_record` gave, when the judge read the records
        self.clock = None  # the reading of the clock that found the folder due
        self.doubt = None  # the first reason to keep the folder with no time limit
        self.over = False  # more entries than the bound; the scan stopped
        self.failed = False  # a part of it could not be listed or opened
        self.leaves = {}  # leaf name -> {file name: its lstat}, for the leaves listed to the end
        self.leaf_newest = {}

    def keep(self, why):
        self.doubt = self.doubt or why


# ---------------------------------------------------------------- the store

class StateStore:
    """The state below `data_dir`, as `states` declares it."""

    def __init__(self, data_dir, states=None, rebuilders=None):
        self.data_dir = data_dir
        self.states = {e["name"]: e for e in (STATES if states is None else states)}
        self.rebuilders = REBUILDERS if rebuilders is None else rebuilders

    # -- who and where

    def _entry(self, name):
        entry = self.states.get(name)
        if entry is None:
            raise UndeclaredState(name)
        if entry["where"] != "state/":
            raise NotMoved("%s still lives at its old path" % name)
        return entry

    def _parts(self, entry, mind):
        """The folders from the data dir to this state's folder. The only path builder."""
        if entry["scope"] == "seat":
            if mind is not SEAT:
                raise WrongScope("%s is seat state: pass SEAT" % entry["name"])
            return ("state", "seat")
        if mind is SEAT:
            raise WrongScope("%s is mind state: pass a Mind" % entry["name"])
        if mind is None:
            raise _Status("no_mind")
        if not isinstance(mind, Mind):
            raise TypeError("mind must be a Mind, SEAT or None")
        if not _good_id(mind.session_id) or not (mind.agent_id is None or _good_id(mind.agent_id)):
            raise _Status("no_mind")
        leaf = "main" if mind.agent_id is None else "helper-" + mind.agent_id
        return ("state", "minds", mind.session_id, leaf)

    def _open_root(self):
        """The data dir itself may be reached by a link; nothing below it may."""
        try:
            real = os.path.realpath(os.fspath(self.data_dir))
            return os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            raise _Status("unreadable", exc.errno) from None
        except TypeError:
            raise _Status("unreadable") from None

    @contextlib.contextmanager
    def _folder(self, parts, create, under=None):
        """The descriptor of the last folder in `parts`, or None when it is absent and not made.
        `parts` start below `under`, a folder the caller holds, or below the data dir."""
        fd = self._open_root() if under is None else under
        try:
            for part in parts:
                try:
                    if part.startswith("helper-"):
                        self._check_helper_cap(fd, part)
                    nxt = _open_folder(fd, part, create)
                except FileNotFoundError:
                    if create:
                        raise
                    nxt = None
                except OSError as exc:
                    raise _Status("unreadable", exc.errno) from None
                if fd != under:
                    os.close(fd)
                fd = nxt
                if fd is None:
                    break
            yield fd
        finally:
            if fd is not None and fd != under:
                os.close(fd)

    def _check_helper_cap(self, session_fd, leaf):
        try:
            os.stat(leaf, dir_fd=session_fd, follow_symlinks=False)
        except FileNotFoundError:
            if sum(n.startswith("helper-") for n in os.listdir(session_fd)) >= MAX_HELPER_FOLDERS:
                raise _Status("too_large") from None

    @contextlib.contextmanager
    def _session(self, parts, create, deadline=None):
        """The session folder of the mind `parts`, open with its shared lock held until the block
        ends; None when it is absent and `create` is false. One that is removed or replaced before
        the lock is held is opened once more."""
        held = None
        try:
            for _ in range(2):
                try:
                    with self._folder(parts[:2], create) as minds_fd:
                        if minds_fd is None:
                            break
                        fd = _open_folder(minds_fd, parts[2], create)
                        try:
                            _flock_by(fd, fcntl.LOCK_SH, deadline)
                            if _still_named(fd, minds_fd, parts[2]):
                                held, fd = fd, None
                                break
                        finally:
                            if fd is not None:
                                os.close(fd)
                except FileNotFoundError:
                    if not create:
                        break
                except OSError as exc:
                    raise _Status("unreadable", exc.errno) from None
            else:
                raise _Status("busy")
            yield held
        finally:
            if held is not None:
                os.close(held)

    @contextlib.contextmanager
    def _locked(self, entry, parts):
        """The state's folder, with its locks held: for a mind the session folder's shared lock,
        then the state's own. Until that one is held, a main, helper or seat folder removed under us is
        made again once, and a removed session folder gives `busy`. A removal after that is not handled:
        the result can be `unreadable`, or `ok` with the value lost."""
        folder_fd = lock_fd = None
        mind = entry["scope"] == "mind"
        with self._session(parts, create=True) if mind else contextlib.nullcontext() as session_fd:
            try:
                for _ in range(2):
                    try:
                        with self._folder(parts[3:] if mind else parts, True, session_fd) as fd:
                            lock_fd = _take_lock(fd, entry["name"])
                            if lock_fd is not None:
                                folder_fd = os.dup(fd)
                                break
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        raise _Status("unreadable", exc.errno) from None
                else:
                    raise _Status("busy")
                yield folder_fd  # the body turns its own OSErrors into a status
            finally:
                for held in (lock_fd, folder_fd):
                    if held is not None:
                        os.close(held)

    def _start_value(self, entry, mind):
        """(value a new file begins with, is it a copy of an existing seat value)."""
        seat_name = entry.get("starts_from")
        if seat_name:
            seat = self._entry(seat_name)
            try:
                with self._folder(self._parts(seat, SEAT), create=False) as fd:
                    if fd is not None:
                        status, value, _ = _load(fd, seat)
                        if status == "ok":
                            return value, True
            except _Status as stop:
                stop.name = seat_name
                raise
        return self._fresh(entry, mind), False

    def _fresh(self, entry, mind):
        rebuild = entry.get("rebuild")
        if not rebuild:
            return _default(entry)
        try:
            return self.rebuilders[rebuild](self, mind)
        except Exception:
            raise _Status("unreadable") from None

    # -- calls

    def read(self, name, mind=SEAT):
        entry = self._entry(name)
        try:
            parts = self._parts(entry, mind)
            with self._folder(parts, create=False) as fd:
                status, value, skipped = ("missing", None, 0) if fd is None else _load(fd, entry)
            if status == "missing":
                if entry.get("starts_from"):
                    status, value, skipped = self._first_touch(entry, mind, parts)
                else:
                    value = self._fresh(entry, mind)
        except _Status as stop:
            if stop.status != "no_mind":
                _report(stop.name or name, stop.status, stop.err)
            return Result(name, stop.status)
        return Result(name, status, value, skipped)

    def _first_touch(self, entry, mind, parts):
        """Copy the seat value into a new mind and save it at once."""
        with self._locked(entry, parts) as fd:
            status, value, skipped = _load(fd, entry)
            if status != "missing":
                return status, value, skipped
            value, copied = self._start_value(entry, mind)
            text, _ = _serialise(entry, value)
            _put_file(fd, entry, text)
            # answer what was saved: rows may have been trimmed to fit
            if entry["shape"] == "rows":
                saved = _parse_rows(text.encode("ascii"))[0]
                if len(saved) < len(value):
                    _say("%s: %d rows dropped to fit the limit" % (entry["name"], len(value) - len(saved)))
            else:
                saved = json.loads(text)
            return ("ok" if copied else "missing"), saved, 0

    def write(self, name, mind, value, best_effort=False):
        """Replace the value, also of a file over the limit. Returns "ok" or "trimmed"."""
        entry = self._entry(name)

        def op(parts):
            text, status = _serialise(entry, value)
            with self._locked(entry, parts) as fd:
                skipped, oversize = 0, False
                try:
                    skipped = _load(fd, entry)[2]
                except _Status as stop:
                    if stop.status == "too_large":
                        oversize = True  # the whole value is replaced: the old one is not needed
                    elif stop.status == "corrupt":
                        self._found_corrupt(entry)
                        _set_aside(fd, entry)
                    else:
                        raise
                _put_file(fd, entry, text)
                if oversize:
                    _say("%s: the file over the limit was replaced" % name)
                _say_lost_rows(name, skipped)
            return status

        return self._writing(entry, mind, best_effort, op)

    def update(self, name, mind, fn, best_effort=False):
        """Read, change and write under the state's lock. `fn(value)` returns the new value."""
        entry = self._entry(name)

        def op(parts):
            with self._locked(entry, parts) as fd:
                aside, skipped = False, 0
                try:
                    found, value, skipped = _load(fd, entry)
                except _Status as stop:
                    if stop.status != "corrupt":
                        raise
                    self._found_corrupt(entry)
                    aside = True
                    value = self._fresh(entry, mind)
                else:
                    if found == "missing":
                        value, _ = self._start_value(entry, mind)
                text, status = _serialise(entry, fn(value))
                if aside:
                    _set_aside(fd, entry)
                _put_file(fd, entry, text)
                _say_lost_rows(name, skipped)
            return status

        return self._writing(entry, mind, best_effort, op)

    def append(self, name, mind, row, best_effort=False):
        """Add one row to a `rows` state."""
        entry = self._entry(name)
        if entry["shape"] == "rows" and entry.get("starts_from"):
            return self.update(name, mind, lambda rows: rows + [row], best_effort)

        def op(parts):
            if entry["shape"] != "rows":
                raise TypeError("state %s does not take rows" % name)
            line = (json.dumps(row) + "\n").encode("ascii")
            if len(line) > _max_bytes(entry):
                raise _Status("too_large")
            with self._locked(entry, parts) as fd:
                return self._append_line(entry, fd, line)

        return self._writing(entry, mind, best_effort, op)

    def _append_line(self, entry, folder_fd, line):
        limit = _max_bytes(entry)
        try:
            fd = os.open(_file_name(entry),
                         os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         0o600, dir_fd=folder_fd)
        except OSError as exc:
            raise _Status("unreadable", exc.errno) from None
        try:
            size = _check_file(fd).st_size
            if size <= limit:
                data = os.pread(fd, size, 0) if size else b""
            else:  # over the limit: only the newest tail is read, from a line start
                data = os.pread(fd, limit + 1, size - limit - 1).partition(b"\n")[2]
            rows, skipped = _parse_rows(data)
            if not rows and size > limit:
                raise _Status("too_large")  # no row in the tail: nothing shows what to keep
            bad = bool(skipped and not rows)
            if not bad:
                line_out = b"\n" + line if data and not data.endswith(b"\n") else line
                if size <= limit and size + len(line_out) <= limit:
                    try:
                        while True:  # the way out is in here, so that the whole loop lies inside this try
                            line_out = line_out[os.write(fd, line_out):]
                            if not line_out:
                                return "ok"
                    except BaseException:
                        # A part of the row may be in the file: cut it off, still under the lock.
                        # A cut that fails too must not hide the error of the write.
                        with contextlib.suppress(OSError):
                            os.ftruncate(fd, size)
                        raise
        except OSError as exc:
            raise _Status("unreadable", exc.errno) from None
        finally:
            os.close(fd)
        if bad:
            self._found_corrupt(entry)
            _set_aside(folder_fd, entry)
            _put_file(folder_fd, entry, line.decode("ascii"))
            return "ok"
        lines, _ = _fit_rows(_encode_rows(rows) + [line.decode("ascii")], limit)
        _put_file(folder_fd, entry, "".join(lines))
        _say_lost_rows(entry["name"], skipped)
        return "trimmed"

    def _found_corrupt(self, entry):
        """A write met a file that was read and found bad: refuse, or go on to set it aside."""
        if _on_corrupt(entry) == "refuse":
            raise _Status("corrupt")
        _report(entry["name"], "corrupt")

    def _writing(self, entry, mind, best_effort, op):
        name = entry["name"]
        try:
            return op(self._parts(entry, mind))
        except _Status as stop:
            status, err, at = stop.status, stop.err, stop.name or name
        if status not in ("no_mind", "busy"):
            _report(at, status, err)
        if best_effort:
            return status
        raise StateNotWritten(name, status)

    # -- the transcript record

    def prepare(self, payload, harness, name):
        """For a hook that is going to write the mind state `name`, before its first write: the mind of
        the payload, its transcript record in place; or None, and then nothing of the state is to be
        written. A wrong `name` raises as in the other calls; a payload never does.

        With a path (`transcript_path_of`) the record is written when it is missing, corrupt or holds
        another path, and left alone when it is right. A record that is unreadable or cannot be written
        gives None; `busy` is tried again for PREPARE_WAIT_SECONDS.

        Without a path a record with a usable path gives the mind. With no such record the mind is given
        only when the entry of `name` has `without_record`.

        When the answer is None no record was written. A folder made for a write that then failed may
        stay."""
        entry = self._entry(name)
        if entry["scope"] != "mind":
            raise WrongScope("%s is seat state: prepare is for mind state" % name)
        mind = Mind.from_hook(payload)
        if mind is None:
            return None
        path = transcript_path_of(payload, harness)
        until = time.monotonic() + PREPARE_WAIT_SECONDS
        while True:
            # read again after a wait: another writer may have put the right record there
            found = self.read(TRANSCRIPT_STATE, mind)
            recorded = found.value.get("path") if found.status == "ok" else None
            if path is None:
                return mind if _usable(recorded) or "without_record" in entry else None
            if found.status == "unreadable":
                return None
            if recorded == path:
                return mind
            try:
                self.write(TRANSCRIPT_STATE, mind, {"path": path})
                return mind
            except StateNotWritten as exc:
                if exc.status != "busy" or time.monotonic() >= until:
                    return None
            time.sleep(0.01)

    # -- compaction

    def on_compact(self, mind):
        """Clear every `on_compact: clear` state of this mind. Returns {name: status}; "ok" is
        cleared, "missing" had nothing to clear. The whole call waits at most one second."""
        deadline = time.monotonic() + COMPACT_WAIT_SECONDS
        clear = {name: entry for name, entry in self.states.items()
                 if (entry["scope"], entry.get("on_compact"), entry["where"]) == ("mind", "clear", "state/")}
        out, errs = {}, {}
        if clear:
            try:
                parts = self._parts(next(iter(clear.values())), mind)
                with self._session(parts, create=False, deadline=deadline) as session_fd:
                    for name, entry in clear.items():
                        try:
                            out[name] = ("missing" if session_fd is None
                                         else self._clear(entry, parts[3:], session_fd, deadline))
                        except _Status as stop:
                            out[name], errs[name] = stop.status, stop.err
            except _Status as stop:  # no mind, or no session lock: the same for every state
                for name in clear:
                    out[name], errs[name] = stop.status, stop.err
        for name, status in out.items():
            if status not in ("ok", "missing", "no_mind"):
                _report(name, status, errs.get(name))
        return out

    def _clear(self, entry, leaf, session_fd, deadline):
        with self._folder(leaf, False, session_fd) as folder_fd:
            if folder_fd is None:
                return "missing"
            try:
                lock_fd = _take_lock(folder_fd, entry["name"], deadline)
                if lock_fd is None:
                    return "busy"
                try:
                    fname = _file_name(entry)
                    try:
                        fd = os.open(fname, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                     dir_fd=folder_fd)
                    except FileNotFoundError:
                        return "missing"
                    try:
                        _check_file(fd)
                    finally:
                        os.close(fd)
                    os.unlink(fname, dir_fd=folder_fd)
                    return "ok"
                finally:
                    os.close(lock_fd)
            except OSError as exc:
                raise _Status("unreadable", exc.errno) from None

    # -- cleanup

    def _transcript_entry(self):
        """The declared transcript record, or None when the list has no usable one."""
        entry = self.states.get(TRANSCRIPT_STATE)
        if entry is None or (entry["scope"], entry["where"]) != ("mind", "state/"):
            return None
        return entry

    def _mind_states(self):
        return [e for e in self.states.values() if (e["scope"], e["where"]) == ("mind", "state/")]

    def folder_bound(self):
        """The most entries a session folder of lasting files can hold: in each of 1 +
        MAX_HELPER_FOLDERS leaves three files for each mind state (data, lock, set-aside copy), then
        the leaves, then the folder itself. Temp files left by killed writes are not in the bound, so a
        folder with very many of them can be over it."""
        leaves = 1 + MAX_HELPER_FOLDERS
        return leaves * len(self._mind_states()) * 3 + leaves + 1

    def _known_names(self):
        """A test: is this a file name that the module itself makes in a leaf?"""
        lasting, stems = set(), []
        for entry in self._mind_states():
            data, aside = _file_name(entry), entry["name"] + ".corrupt"
            lasting |= {data, aside, entry["name"] + ".lock"}
            stems += [data, aside]
        # a killed atomic write leaves <file>.<16 hex>.tmp
        temp = re.compile(r"(?:%s)\.[0-9a-f]{16}\.tmp" % "|".join(map(re.escape, stems)))
        return lambda name: name in lasting or (bool(stems) and temp.fullmatch(name) is not None)

    @contextlib.contextmanager
    def _minds(self):
        """The descriptor of state/minds, or None when it is absent. Changes nothing."""
        fd = self._open_root()
        try:
            for part in ("state", "minds"):
                try:
                    nxt = _open_to_look(fd, part)
                except FileNotFoundError:
                    nxt = None
                os.close(fd)
                fd = nxt
                if fd is None:
                    break
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    def _scan(self, session_fd, known, bound):
        """List one session folder, one leaf open at a time. Stops at bound + 1 entries."""
        scan = _Scan(os.fstat(session_fd))
        try:
            for leaf in _entries(session_fd):
                scan.count += 1
                if scan.count > bound:
                    scan.over = True
                    break
                st = os.stat(leaf, dir_fd=session_fd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    scan.keep("a link in place of a folder")
                elif not (stat.S_ISDIR(st.st_mode)
                          and (leaf == "main" or leaf.startswith("helper-") and _good_id(leaf[7:]))):
                    scan.keep("unknown file or folder")
                else:
                    self._scan_leaf(scan, session_fd, leaf, known, bound)
                    if scan.over:
                        break
        except OSError as exc:
            scan.failed = True
            scan.keep(_unread(exc))
        return scan

    def _scan_leaf(self, scan, session_fd, leaf, known, bound):
        try:
            fd = _open_to_look(session_fd, leaf)
            try:
                folder = os.fstat(fd)
                newest = folder.st_mtime
                files = {}
                for name in _entries(fd):
                    scan.count += 1
                    if scan.count > bound:
                        scan.over = True
                        return
                    st = files[name] = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    newest = max(newest, st.st_mtime)
                    if not known(name):
                        scan.keep("unknown file or folder")
                    elif not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                        scan.keep("not a file")
                    elif not _ours(st):
                        scan.keep("another owner")
            finally:
                os.close(fd)
        except _Kept as why:
            scan.failed = True
            scan.keep(str(why))
            return
        except OSError as exc:
            scan.failed = True
            scan.keep(_unread(exc))
            return
        scan.leaves[leaf] = files
        scan.leaf_mtime_ns[leaf] = folder.st_mtime_ns
        scan.leaf_newest[leaf] = newest
        scan.newest = max(scan.newest, newest)

    def _record(self, session_fd, leaf, entry):
        """What the transcript record of one leaf leads to: (kind, stat of the transcript, or None when
        the kind is not there). The kinds are there, gone, missing, corrupt, unchecked and unreadable. The
        transcript is only statted."""
        fd = _open_to_look(session_fd, leaf)
        try:
            status, value, _ = _load(fd, entry, narrow=False)
        except _Status as stop:
            return ("corrupt" if stop.status in ("corrupt", "too_large") else "unreadable"), None
        finally:
            os.close(fd)
        if status == "missing":
            return "missing", None
        path = value.get("path")  # _load gives an ok value only as a dict
        if not (isinstance(path, str) and os.path.isabs(path)):
            return "corrupt", None
        try:
            return "there", os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return "gone", None
        except OSError:
            return "unchecked", None
        except ValueError:  # a NUL; a lone surrogate raises UnicodeEncodeError, which is a ValueError
            return "corrupt", None

    def _judge(self, session_fd, scan, entry, now, bound):
        """(is the folder due, the words for its line). A due folder is not removed for that alone, see
        `cleanup`; `scan` gets the records and the clock that judged it. The words are None for a folder
        that only waits
        for its 14 or 90 days: that is the ordinary case, and a waiting folder gives no line.
        `mind_state_health` counts only leaves with no record, a transcript that is gone or a corrupt
        record, so a waiting folder with a good transcript, or with no leaf, is in none of its counts.
        With `now` None the clock is read here, after the scan, and again after the transcripts.
        Quiet time comes from mtime: of each file (of a link itself), of each leaf folder and of the
        session folder. A write changes the file's; making, renaming or removing a file changes the
        folder's. ctime is not used: narrowing a mode moves it."""
        if scan.over:
            return False, "over bound: %d entries seen, bound %d" % (scan.count, bound)
        if scan.doubt:
            return False, scan.doubt
        clock = time.time() if now is None else now
        if scan.newest > clock:
            return False, "an entry newer than the clock"
        quiet = clock - scan.newest
        if quiet < CLEANUP_QUIET_DAYS * _DAY:
            return False, None
        for leaf in sorted(scan.leaves):
            scan.records[leaf] = self._record(session_fd, leaf, entry)
        records = list(scan.records.values())
        kinds = {kind for kind, _ in records}
        if "unreadable" in kinds:
            return False, "transcript record unreadable"
        if "unchecked" in kinds:
            return False, "transcript cannot be checked"
        changed = [st.st_mtime for kind, st in records if kind == "there"]
        clock = time.time() if now is None else now
        if any(at > clock for at in changed):
            return False, "transcript newer than the clock"
        if any(clock - at < CLEANUP_QUIET_DAYS * _DAY for at in changed):
            return False, None
        days = CLEANUP_NO_TRANSCRIPT_DAYS
        if "gone" in kinds:
            why = "transcript gone"
        elif "missing" in kinds:
            why = "no transcript record"
        elif "corrupt" in kinds:
            why = "transcript record corrupt"
        elif records:
            why, days = "transcript unchanged", CLEANUP_QUIET_DAYS
        else:
            why = "no transcript record"  # no leaf at all, so no record
        if quiet < days * _DAY:
            return False, None
        scan.clock = clock
        return True, "%s, quiet %d days" % (why, quiet // _DAY)

    def _delete(self, minds_fd, session_fd, sid, scan, why):
        """Remove what the scan saw, one leaf open at a time. True when the folder is gone."""
        files = folders = 0
        stopped = "changed since the scan"
        try:
            if set(os.listdir(session_fd)) == set(scan.leaves):
                for leaf in sorted(scan.leaves):
                    seen = scan.leaves[leaf]
                    fd = _open_to_look(session_fd, leaf)
                    try:
                        if set(os.listdir(fd)) != set(seen):
                            raise _Kept(stopped)
                        for name in sorted(seen):
                            self._before_unlink(fd, name)
                            if _mark(os.stat(name, dir_fd=fd, follow_symlinks=False)) != _mark(seen[name]):
                                raise _Kept(stopped)
                            os.unlink(name, dir_fd=fd)
                            files += 1
                    finally:
                        os.close(fd)
                    os.rmdir(leaf, dir_fd=session_fd)
                    folders += 1
                os.rmdir(sid, dir_fd=minds_fd)
                _say("cleanup: removed a session folder: %s (%d files)" % (why, files))
                return True
        except _Kept as kept:
            stopped = str(kept)
        except FileNotFoundError:
            pass  # something the scan saw is gone: changed since the scan
        except OSError as exc:
            stopped = "cannot be removed (%s)" % errno.errorcode.get(exc.errno, "OSError")
        if files or folders:
            _say("cleanup: partly removed a session folder, %d files gone, %s" % (files, stopped))
        else:
            _say("cleanup: kept a session folder, %s (%d entries)" % (stopped, scan.count))
        return False

    def _after_scan(self):
        """Test seam: after a folder was found due on enough dates, before anything of it is removed."""

    def _before_unlink(self, folder_fd, name):
        """Test seam: just before one file is checked again and removed."""

    def _first(self, count):
        """The place where a run of cleanup begins, among `count` names; `count` is at least 1."""
        return int.from_bytes(os.urandom(8), "big") % count

    def _clean_one(self, minds_fd, sid, entry, now, known, bound, seen):
        """Judge one name in minds/, note the look or remove it: (entries looked at, was it removed).
        `seen` is the note's entries. The entry of this name is taken out, and put back only for a folder
        that is due and stays for its next date."""
        old = seen.pop(sid, None)
        count = 1
        try:
            if not _good_id(sid):
                raise _Kept("bad name")
            st = os.stat(sid, dir_fd=minds_fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise _Kept("a link in place of a folder")
            if not stat.S_ISDIR(st.st_mode):
                raise _Kept("unknown file or folder")
            fd = _open_to_look(minds_fd, sid)
            try:
                try:
                    _flock_by(fd, fcntl.LOCK_EX, None)
                except _Status:
                    raise _Kept("busy") from None
                # The tie, once: from here on only a holder of this lock may remove the name.
                if not _still_named(fd, minds_fd, sid):
                    raise _Kept("replaced or gone before the lock")
                scan = self._scan(fd, known, bound)
                count = scan.count
                go, why = self._judge(fd, scan, entry, now, bound)
                if go:
                    note = _look(old, scan.clock, _folder_mark(scan))
                    if note[2] >= CLEANUP_LOOK_DATES:
                        self._after_scan()
                        return count, self._delete(minds_fd, fd, sid, scan, why)
                    if old is not None or len(seen) < CLEANUP_SEEN_MAX:
                        seen[sid] = note
                    return count, False
            finally:
                os.close(fd)
        except FileNotFoundError:
            return count, False  # gone while we looked: nothing to keep or remove
        except _Kept as kept:
            why = str(kept)
        except OSError as exc:
            why = _unread(exc)
        if why is not None:
            _say("cleanup: kept a session folder, %s (%d entries)" % (why, count))
        return count, False

    def cleanup(self, starting_session_id, now=None):
        """Remove the folders of quiet sessions. A folder is judged as a whole; only an error, a change
        during the removal or a killed process can leave a part of one, and a killed process prints no
        line. Returns how many folders are gone.

        A quiet folder is due after CLEANUP_QUIET_DAYS when every leaf has a transcript that is there and
        unchanged that long. It is due after CLEANUP_NO_TRANSCRIPT_DAYS when a leaf has a transcript that
        is gone, or no record, or a corrupt one, and every other leaf's transcript is unchanged for
        CLEANUP_QUIET_DAYS; a folder with no leaf counts as one with no record. It stays however old for:
        a bad or unknown name, a link in place of a folder, something that is not a file, another owner, a
        read error, an unreadable record, a transcript that cannot be checked, a time newer than the
        clock, a lock that is not free, or more entries than the bound.

        A due folder is first only noted, in the seat state `cleanup-seen`: the clock, a mark of what was
        seen, a count of 0 and the UTC date. Each later run that finds it due with the same mark adds 1,
        only when its date is later than the last counted one. The run that makes the count
        CLEANUP_LOOK_DATES removes it. An entry that is not of the exact shape, or with a time or a date
        newer than the clock, is a first look. The entry goes when the folder is gone, or is looked at and
        not due or kept, or its removal does not succeed, and for the starting session's own id; it stays
        for a folder that the run did not reach. The note holds at most CLEANUP_SEEN_MAX entries; a folder
        above that is not noted until there is room.

        So four limits stay. (1) The clock is far ahead on all eight dates with a look: the folder of a
        session that was used recently can go. (2) It is wrong at some of those looks, ahead or behind, and
        right at one or more: the folder still needs its 14 or 90 quiet days by the right clock, but the wait
        after them can shrink to nothing, because a date counted by a wrong clock stays counted once the right
        clock is past it. (3) It was behind when a session was last used, and is right afterwards: the files
        look older by that much, so up to that much of the 14 or 90 quiet days is skipped, and when it skips
        them all, only the wait is left. (4) A session that is resumed only after eight dates on which it was
        found due has lost its folder. The same holds for a session that is left open and idle for so long,
        because only a start renews the folder. Its next start writes a new record. Dates count also when only
        automatic starts ran, on a computer that stays on.

        The note's lock is held from its read, over all folders, to its write, so two runs at one time
        cannot both count. A run that cannot lock or read the note removes nothing. A run that is killed
        leaves the note as it was.

        The starting session's own folder is taken out of the names in minds/ first and is not looked
        at. The other names are taken in sorted order, from a random place and round once. The starting
        id has no say in the place. In a run with N folders each one is the first with chance 1/N; no
        number of runs is sure to reach a given folder. One run stops before the next folder once it has
        looked at CLEANUP_BUDGET entries; a folder it began is judged whole. `folder_bound` says when a
        folder is too large to be judged. A run that does not reach a folder leaves its count standing. So
        with more folders than one run reaches, a right start in between does not always help against wrong
        dates.

        cleanup takes the exclusive lock on a session folder before it can know that the folder is young,
        so a live session gets `busy` if at that moment it writes a state, or reads one with `starts_from`
        for the first time, which saves a copy.

        A `now` that is passed is used everywhere. Without it the clock is read for each folder, after
        its scan and again after its transcripts; the second reading gives the date of the look.

        With no usable starting id, or a list without the transcript record or the note, nothing is
        removed. Such a run does not start anywhere: without the id nothing would protect the starting
        session's own folder."""
        if not _good_id(starting_session_id):
            _say("cleanup: no usable starting session id; nothing removed")
            return 0
        entry = self._transcript_entry()
        if entry is None:
            _say("cleanup: no transcript record in the list; nothing removed")
            return 0
        note = self.states.get(CLEANUP_SEEN_STATE)
        if note is None or (note["scope"], note["where"], note["shape"]) != ("seat", "state/", "json"):
            _say("cleanup: no note state in the list; nothing removed")
            return 0
        known, bound = self._known_names(), self.folder_bound()
        removed = []

        def visit(value):
            names = sorted(name for name in os.listdir(minds_fd) if name != starting_session_id)
            old = value.get("seen")
            present = set(names)
            # a folder that is gone leaves the note, and so does the starting session's own id
            seen = {sid: e for sid, e in old.items() if sid in present} if isinstance(old, dict) else {}
            start = self._first(len(names)) if names else 0
            looked = 0
            for sid in names[start:] + names[:start]:
                if looked >= CLEANUP_BUDGET:
                    break
                count, gone = self._clean_one(minds_fd, sid, entry, now, known, bound, seen)
                looked += count
                if gone:
                    removed.append(sid)
            return {"seen": seen}

        try:
            with self._minds() as minds_fd:
                if minds_fd is None:
                    return 0
                # best_effort: a status, not an error. All but busy have had their line.
                if self.update(CLEANUP_SEEN_STATE, SEAT, visit, best_effort=True) == "busy":
                    _say("cleanup: the note is busy; nothing removed")
        except _Status as stop:
            _report("cleanup", stop.status, stop.err)
        except _Kept as kept:
            _say("cleanup: %s; nothing removed" % kept)
        except OSError as exc:
            _say("cleanup: %s" % _unread(exc))
        return len(removed)

    def mind_state_health(self, now=None):
        """Numbers about the mind folders, for a health check. It only reads, and takes no lock.

        `declared`: does the list have the transcript record. `no_record`, `gone`, `corrupt`: how many
        leaves have no record, a transcript that is gone, or a corrupt record, each with the whole days
        since the oldest such leaf last changed. A leaf whose record is unreadable, or whose transcript
        cannot be checked, is in none of the three. `over_bound`: folders over `folder_bound`; their
        leaves are not counted. `not_read`: names in minds/ that are a bad name or no folder, or where
        something raised an error or a leaf had another owner. A link is not followed. A count is None
        when it is unknown: the three leaf counts without a declared record, and every count when
        minds/ itself cannot be read.

        It has no budget: it lists every session folder, up to the bound + 1 entries each, and for
        each leaf reads the record and stats the transcript."""
        now = time.time() if now is None else now
        entry = self._transcript_entry()
        kinds = {"missing": "no_record", "gone": "gone", "corrupt": "corrupt"}
        out = {"declared": entry is not None, "over_bound": 0, "not_read": 0}
        for key in kinds.values():
            out[key] = None if entry is None else {"leaves": 0, "oldest_days": None}
        known, bound = self._known_names(), self.folder_bound()
        try:
            with self._minds() as minds_fd:
                for sid in [] if minds_fd is None else os.listdir(minds_fd):
                    try:
                        if not _good_id(sid):
                            out["not_read"] += 1
                            continue
                        fd = _open_to_look(minds_fd, sid)
                        try:
                            scan = self._scan(fd, known, bound)
                            if scan.over:
                                out["over_bound"] += 1
                                continue
                            failed = scan.failed
                            for leaf in scan.leaves if entry is not None else ():
                                key = kinds.get(self._record(fd, leaf, entry)[0])
                                if key is None:
                                    continue
                                days = int(max(0, now - scan.leaf_newest[leaf]) // _DAY)
                                out[key]["leaves"] += 1
                                out[key]["oldest_days"] = max(days, out[key]["oldest_days"] or 0)
                            out["not_read"] += failed
                        finally:
                            os.close(fd)
                    except FileNotFoundError:
                        continue
                    except (_Kept, OSError):
                        out["not_read"] += 1
        except (_Status, _Kept, OSError):
            for key in ("over_bound", "not_read", *kinds.values()):
                out[key] = None
        return out


# ---------------------------------------------------------------- module-level calls

def _default_store():
    """The store of this seat. A refused ENGRAM_HOME gives no data dir: status unreadable."""
    from engram_home_resolver import engram_home_or_none
    return StateStore(engram_home_or_none(), states=STATES)


def read(name, mind=SEAT):
    return _default_store().read(name, mind)


def write(name, mind, value, best_effort=False):
    return _default_store().write(name, mind, value, best_effort)


def update(name, mind, fn, best_effort=False):
    return _default_store().update(name, mind, fn, best_effort)


def append(name, mind, row, best_effort=False):
    return _default_store().append(name, mind, row, best_effort)


def prepare(payload, harness, name):
    return _default_store().prepare(payload, harness, name)


def on_compact(mind):
    return _default_store().on_compact(mind)


def cleanup(starting_session_id, now=None):
    return _default_store().cleanup(starting_session_id, now)


def mind_state_health(now=None):
    return _default_store().mind_state_health(now)


# ---------------------------------------------------------------- the README

_README_HEAD = """# ENGRAM internal state

This file is generated from `src/engram/engram_state_list.py` by `engram_state.py --readme`.
Do not edit it by hand.

Five registered hooks use the state module. At session start the main mind's transcript record is written and then
cleanup runs. The in-turn recall hook keeps the memory of each mind (`in-turn-recall`) there. That hook
and the prompt hook keep the ids of the nodes that each mind was shown (`shown`). Both write that mind's
transcript record first. The deference detector's two hooks keep the note of each main mind
(`deference-detected`) there; its Stop hook writes the transcript record first. Those four states, the
note of cleanup's looks (`cleanup-seen`) and the seat's stamp (`seat-stamp`, whose hook is not registered
yet) are the only ones under `state/`; no other state has moved (engram 5368).

## The question

> Is this for the whole seat, or for one mind?

- **Seat**: every session and helper of this agent should see the value.
- **Mind**: it describes one context window: one main session or one helper.

A test for a hard case: if a second session started now, should it see this value?

## Layout

```
<data dir>/state/                              0700
  minds/<session id>/main/<name>.json|.jsonl
  minds/<session id>/helper-<agent id>/<name>.json|.jsonl
  seat/<name>.json|.jsonl
```

Files are 0600. Existing seat files stay where they are: they are listed here, not moved.

## The two kinds of echo

A **session echo** is a fresh session with its own session id: a main mind. A **sub-agent echo**
carries its parent's session id and its own agent id in hook calls: a helper mind, in its helper
folder. The memory server sees neither the agent id nor any other sign of a helper.

## Limits

- Cleanup removes the whole folder of a quiet session. It runs at each session start of a main
  session. A helper's fire starts none, and no transcript record is written for a helper.
- A folder is not removed when it is first found due. It is noted, and removed by the start that finds it
  due and unchanged on the 7th of 7 later dates (UTC): one start adds at most one, and a date counts
  once. A new name, time or size in the folder, or a new time or size of its transcript, starts the
  count over. On a seat that is used once a week, the removal comes about seven weeks after the first look.
- Limit: a clock that is far ahead on all eight dates with a look. The folder of a session that was used
  recently can go.
- Limit: a clock that is wrong at some of the eight looks, ahead or behind, and right at one or more.
  The folder still needs its 14 or 90 quiet days by the right clock, but the wait after them can shrink to
  nothing: a date counted by a wrong clock stays counted once the right clock is past it.
- Limit: a clock that was behind when a session was last used, and is right afterwards. The files look older
  by that much, so up to that much of the 14 or 90 quiet days is skipped. When it skips them all, only the
  wait for 7 later dates is left.
- Limit: a session that is resumed only after eight dates on which it was found due has lost its folder.
  The same holds for a session that is left open and idle for so long, because only a start renews the
  folder. Its next start writes a new record. Dates count also when only automatic starts ran, on a
  computer that stays on.
- Each start of a main session that names a usable transcript path writes the record again. That makes the
  folder young, also when the session is resumed after a long pause. If the record is not written,
  because the write fails or a cleanup holds the folder for longer than the hook's wait, the folder
  stays as old as it was.
- A folder is due after 14 quiet days when every leaf has a `transcript-path` record of a transcript that
  is there and unchanged as long. It is due after 90 quiet days when a leaf has a transcript that is gone,
  no record or a corrupt one, and every other leaf's transcript is unchanged for 14 days. A folder with
  no leaf counts as one with no record.
- It stays with no time limit for a bad or unknown name, a link in place of a folder, something that is
  not a file, another owner, a read error, an unreadable record, a transcript that cannot be checked or
  a time newer than the clock. The starting session's own folder always stays.
- A run starts at a random place among the session folders. No number of runs is sure to reach a given
  folder.
- Cleanup takes the exclusive lock on a session folder before it can know that the folder is young, so
  a live session gets `busy` if at that moment it writes a state, or reads one with `starts_from` for
  the first time, which saves a copy.
- One run stops before the next folder once it has looked at 5000 entries. A folder it did not reach
  gets no count in that run, and its count is left standing. So with more folders than one run reaches, a
  right start in between does not always help against wrong dates. A folder with more entries than the
  list and the helper cap allow is kept.
- The note holds at most 5000 entries; a due folder above that stays until there is room. When the note
  is missing or corrupt, every folder has its first look again. When it cannot be locked or read, that
  start removes nothing.
- The memory server cannot tell a helper, or a sub-agent echo, from its parent, so state it writes
  is kept apart per session only.
- This is a known limit for the echo work, not settled for it: before any echo design relies on
  server-written state being per mind, it is reopened.
- A helper gets no "already in my context" filter, because its compaction is not signalled, so its
  `on_compact: clear` states never clear.

## A missing state

*A state may live in a session folder only if a missing one is safe for an old session with a long
transcript: at most something is repeated, never a wrong decision, and never a warning that stays
silent.* Each mind state under `state/` says what is lost when the folder goes, and what its reader does
when it is missing.

## The list

Shape: `json` is one value, replaced whole; `rows` is lines added at the end. For a state that is
not under `state/`, the file may use another format; its description says so.
"""


def render_readme(states):
    """The text of docs/ENGRAM_STATE.md, made from the list alone."""
    out = [_README_HEAD]
    for scope, title in (("mind", "Mind state"), ("seat", "Seat state")):
        out.append("\n### %s\n" % title)
        for e in states:
            if e["scope"] != scope:
                continue
            out.append("\n#### `%s`\n\n%s\n\n" % (e["name"], e["about"]))
            out.append("- Where: `%s`\n" % e["where"])
            out.append("- Written by: %s\n" % (", ".join("`%s`" % w for w in e["writers"]) or "no writer found"))
            out.append("- Shape: `%s`; grows: %s; can hold words from the work: %s\n"
                       % (e["shape"], e["grows"], "yes" if e["sensitive"] else "no"))
            if e["where"] == "state/":
                out.append("- Limit: %d bytes; on compaction: %s; when corrupt: %s\n"
                           % (_max_bytes(e), e.get("on_compact", "keep"), _on_corrupt(e)))
            for field, label in (("lost", "Lost when the folder goes"), ("when_missing", "When missing"),
                                 ("without_record", "Without a transcript record")):
                if field in e:
                    out.append("- %s: %s\n" % (label, e[field]))
    return "".join(out)


if __name__ == "__main__":
    if sys.argv[1:] != ["--readme"]:
        sys.exit("usage: engram_state.py --readme")
    sys.stdout.write(render_readme(STATES))
