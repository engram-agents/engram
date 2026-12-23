"""Read and write ENGRAM's internal state: one home for the seat, one for each mind (engram 5368).

The states are declared in `engram_state_list.py`. This module serves the entries whose `where` is
`state/`; asking for a listed state that still lives at its old path raises `NotMoved`. Nothing in
ENGRAM calls it yet.

Layout under the data directory (folders 0700, files 0600)::

    state/seat/<name>.json|.jsonl
    state/minds/<session id>/main/<name>.json|.jsonl
    state/minds/<session id>/helper-<agent id>/<name>.json|.jsonl

Every folder is opened one level at a time, relative to its parent's descriptor, and no link is
followed below the data directory. Writers hold a lock file per state. Readers take no lock, except
the first read of a state with `starts_from`, which saves the copy it makes.
No cleanup exists yet; it must exist before any state moves here.

For mind state, five paths also take a shared lock on the session folder itself and keep it until
the whole operation has ended: `write`, `update`, `append`, the first read of a state with
`starts_from`, and `on_compact`. A plain read and seat state do not take it. The order is always:
the session folder, its shared lock, a check that the name in `minds/` still is that folder, the
main or helper folder below it, and then the lock file of the state.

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
import json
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
        print("[engram state] " + text, file=sys.stderr)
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


def _check_file(fd):
    """The open descriptor must be one regular file of ours; narrow its mode to 0600."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        code = errno.EISDIR if stat.S_ISDIR(st.st_mode) else errno.EINVAL
        raise _Status("unreadable", code)
    if st.st_uid != os.geteuid():
        raise _Status("unreadable", errno.EPERM)
    if st.st_nlink > 1:  # 0 is a file that was replaced while we held it
        raise _Status("unreadable", errno.EMLINK)
    if stat.S_IMODE(st.st_mode) != 0o600:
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


def _read_file(folder_fd, entry):
    """The bytes of the state's file, or None when there is none. Raises _Status."""
    try:
        fd = os.open(_file_name(entry), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=folder_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Status("unreadable", exc.errno) from None
    try:
        _check_file(fd)
        data = _read_at_most(fd, _max_bytes(entry) + 1)
    except OSError as exc:
        raise _Status("unreadable", exc.errno) from None
    finally:
        os.close(fd)
    if len(data) > _max_bytes(entry):
        raise _Status("too_large")
    return data


def _load(folder_fd, entry):
    """(status, value, skipped rows). Raises _Status for unreadable, corrupt and too_large."""
    data = _read_file(folder_fd, entry)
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


def on_compact(mind):
    return _default_store().on_compact(mind)


# ---------------------------------------------------------------- the README

_README_HEAD = """# ENGRAM internal state

This file is generated from `src/engram/engram_state_list.py` by `engram_state.py --readme`.
Do not edit it by hand.

No hook, server or tool uses the state module yet, and no state has moved (engram 5368).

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

- No cleanup exists yet; it must exist before any state moves here.
- The memory server cannot tell a helper, or a sub-agent echo, from its parent, so state it writes
  is kept apart per session only.
- This is a known limit for the echo work, not settled for it: before any echo design relies on
  server-written state being per mind, it is reopened.
- A helper gets no "already in my context" filter, because its compaction is not signalled, so its
  `on_compact: clear` states never clear.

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
    return "".join(out)


if __name__ == "__main__":
    if sys.argv[1:] != ["--readme"]:
        sys.exit("usage: engram_state.py --readme")
    sys.stdout.write(render_readme(STATES))
