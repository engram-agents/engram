#!/usr/bin/env python3
"""Write, claim, remove and show the loop marker, one session owning it [#4025, #5368].

The marker is ``$ENGRAM_HOME/loop-mode.json``.  This helper is the one writer every recipe calls.
It writes through ``engram_config_io.atomic_write_text`` (the shared mode- and group-preserving
writer, #4013) with ``follow_symlinks=False``: the data directory may be group-writable, so a
planted link must not redirect the write.  For the same reason it reads through the one strict
open of ``engram_regular_io`` (#5431): a planted link must not be read and copied.  It needs no
``jq``.

    loop_marker_set.py KEY JSON-VALUE       3300 stores a number, "3300" stores a string
    loop_marker_set.py --string KEY TEXT    stores TEXT literally (no JSON quoting needed)
    loop_marker_set.py start                writes the marker from one JSON object on stdin
    loop_marker_set.py claim --reason TEXT  makes this session the owner and records why
    loop_marker_set.py remove               deletes the marker
    loop_marker_set.py show                 says whose the marker is, then prints it
    --marker PATH                           override the default $ENGRAM_HOME/loop-mode.json

Option rule: only `--`-prefixed tokens are options; a key beginning with a single `-` is accepted as a key,
and `--` ends option parsing (what follows is KEY and the value, even if it starts with `--`).

The first positional word selects a verb (start, claim, remove, show) when it comes before any `--`
and ``--string`` is not given.  A key with a verb's name is still set with ``-- KEY VALUE`` or with
``--string KEY TEXT``.

Owner.  The marker's ``owner_session`` is compared with the environment variable
``CLAUDE_CODE_SESSION_ID`` (see ``ownership``).  When both are known and differ, set, start and
remove refuse and the file stays as it is; ``claim`` takes the marker over.  In every other case the
tool works as for the owner.  Only ``start`` and ``claim`` write ``owner_session`` and ``claimed``.

What is at the marker path (#5431).  Only a marker that is absent, or one regular file holding a
JSON object, is worked on.  A symbolic link (never followed), a file with more than one hard link,
a FIFO, a directory or anything else that is not one regular file: every verb refuses, and nothing
is read or changed.  A regular file that cannot be read: every verb refuses, for its owner cannot
be told.  A marker that another process replaces while it is opened is looked at again, a few times,
and then refused.  "Last written" is the time of the file whose content was read.
A file that is not UTF-8 JSON, or JSON that is not an object: set, claim, start and
remove refuse; ``show`` says that the owner cannot be told and prints the bytes.  A link in a
parent directory is followed as usual.

Lock.  Each verb that writes or removes reads the marker, checks and writes while holding an
exclusive flock on the directory ``loop-mode.lockdir`` beside the marker (for ``--marker PATH``: the
name without ``.json``, plus ``.lockdir``), mode 0700, never deleted.  It waits 2 seconds at most.
Our own lock directory with another mode is set back to 0700; one that we cannot open is refused.

Only ``start`` creates a marker.  A refusal is exit 1 and ONE stderr line starting
``loop_marker_set:``; the marker is untouched.  Success is exit 0 and one stdout line (``show`` also
prints the file).  Setting a key keeps every other key's value and position.

Standard library only; runs under ``python3 -I``.  Core modules sit at the package root, and the
parent of this file's directory is the package root in BOTH layouts (src/engram/ and the deployed
plugin root), so it is found by that, never by a fixed ``parents[N]``.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import sys
import time
import unicodedata

USAGE = (
    "usage: loop_marker_set.py [--marker PATH] KEY JSON-VALUE | --string KEY TEXT"
    " | start | claim --reason TEXT | remove | show"
)
VERBS = ("start", "claim", "remove", "show")
OWNER_KEY = "owner_session"
CLAIM_KEY = "claimed"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
LOCK_WAIT_SECONDS = 2.0
REPLACED_TRIES = 5
REASON_MAX = 200
ID_PRINT_MAX = 80


class Refusal(Exception):
    """A named, expected refusal: printed as one line, exit 1."""


def ownership(marker, session_id) -> str:
    """Whose is ``marker`` for the session ``session_id``: ``"mine"`` (both ids are non-empty
    strings, equal after strip), ``"other"`` (both are, and differ) or ``"unsure"`` (anything else).
    A caller treats "unsure" as it treats its own marker."""
    owner = marker.get(OWNER_KEY) if isinstance(marker, dict) else None
    if not isinstance(owner, str) or not isinstance(session_id, str):
        return "unsure"
    owner, session_id = owner.strip(), session_id.strip()
    if not owner or not session_id:
        return "unsure"
    return "mine" if owner == session_id else "other"


def _caller_id():
    return os.environ.get(SESSION_ENV, "").strip() or None


def _package_root() -> str:
    pkg_root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if pkg_root not in sys.path:
        sys.path.insert(0, pkg_root)
    return pkg_root


def default_marker_path() -> str:
    """``loop-mode.json`` under the ENGRAM home, resolved exactly as loop_prompt does: through the
    one shared resolver, ``tools/_owner_read.engram_home()`` (a relative ENGRAM_HOME is refused)."""
    _package_root()
    from tools import _owner_read

    return str(_owner_read.engram_home() / "loop-mode.json")


def _parse_args(argv):
    """-> (marker_override_or_None, verb_or_None, reason_or_None, as_string, rest).  Hand-parsed so
    every refusal is one line (argparse prints a multi-line usage block)."""
    marker = None
    reason = None
    as_string = False
    rest = []
    first_after_dashes = False
    it = iter(argv)
    for tok in it:
        if tok == "--":
            first_after_dashes = not rest
            rest.extend(it)
            break
        if tok == "--string":
            as_string = True
        elif tok == "--marker":
            marker = next(it, None)
            if marker is None:
                raise Refusal("--marker needs a path; " + USAGE)
        elif tok == "--reason":
            reason = next(it, None)
            if reason is None:
                raise Refusal("--reason needs a text; " + USAGE)
        elif tok.startswith("--"):
            raise Refusal(f"unknown option {tok}; " + USAGE)
        else:
            rest.append(tok)
    verb = None
    if rest and rest[0] in VERBS and not as_string and not first_after_dashes:
        verb = rest[0]
        if len(rest) != 1:
            raise Refusal(f"{verb} takes no further argument; to set a key named {verb}, put -- first; " + USAGE)
    elif len(rest) != 2:
        raise Refusal(f"expected KEY and a value, got {len(rest)} argument(s); " + USAGE)
    if reason is not None and verb != "claim":
        raise Refusal("--reason belongs to claim only; " + USAGE)
    return marker, verb, reason, as_string, rest


def _clean(text, limit=None) -> str:
    """``text`` fit to print on one line: control, format and separator characters replaced."""
    out = "".join("?" if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in str(text))
    return out if limit is None else out[:limit]


def _one_line(exc) -> str:
    return " ".join(str(exc).split())


class _Marker:
    """What is at the marker path, read once.  ``kind``: absent | ok | badjson | notobj |
    unreadable | special (not one regular file: a link, a hard-linked file, a FIFO, a directory) |
    moving (replaced by another process at every look)."""

    def __init__(self, path: str):
        self.path = path
        for _ in range(REPLACED_TRIES):
            if self._look():
                return
        self.kind = "moving"

    def _look(self) -> bool:
        """Read the path once.  False: the file was replaced between the open and the check, so what
        was opened has no name left (0 hard links); the marker that is there now is still to be read."""
        path = self.path
        self.data = None
        self.raw = None
        self.mtime = None
        self.detail = ""
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            self.kind = "absent"
            return True
        except OSError as exc:
            raise Refusal(f"cannot look at the marker: {path} ({_one_line(exc)})")
        self.mtime = st.st_mtime  # of what is at the path, never of a link's target

        _package_root()
        from engram_regular_io import NotRegularFile, read_regular_bytes_strict

        try:
            # looked at first, so that a special file we may not open is still named as what it is;
            # the strict open checks again, for a path that changed in between
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise NotRegularFile(path, st.st_mode, st.st_nlink)
            self.raw, st = read_regular_bytes_strict(path)
            self.mtime = st.st_mtime  # of the file these bytes came from, not of the one looked at
        except NotRegularFile as exc:
            if exc.nlink == 0:
                return False
            self.kind = "special"
            self.detail = _one_line(exc)
            return True
        except FileNotFoundError:
            self.kind = "absent"
            return True
        except OSError as exc:
            self.kind = "unreadable"
            self.detail = _one_line(exc)
            return True
        try:
            self.data = json.loads(self.raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
            self.kind = "badjson"
            self.detail = _one_line(exc)
            return True
        self.kind = "ok" if isinstance(self.data, dict) else "notobj"
        return True

    def refusal(self, removing: bool = False) -> Refusal:
        """The refusal for a marker that cannot be used as a JSON object.  ``removing``: the
        caller wants the marker gone, so the way out ends at the removal by hand."""
        if self.kind == "absent":
            return Refusal(f"marker file not found: {self.path} (only `start` creates one)")
        if self.kind == "moving":
            return Refusal(f"the marker keeps being replaced by another process: {self.path}; "
                           "nothing was changed; try again")
        if self.kind == "special":
            return Refusal(
                f"marker path is not a readable regular file: {self.detail}; nothing was read or changed"
            )
        if self.kind == "badjson":
            what = f"marker file is not valid JSON: {self.path} ({self.detail})"
        elif self.kind == "notobj":
            what = f"marker file is not a JSON object: {self.path}"
        else:
            what = f"marker path is not a readable regular file: {self.path} ({self.detail})"
        way_out = f"remove the file by hand (rm {shlex.quote(self.path)})"
        if not removing:
            way_out += " and run start again"
        return Refusal(f"{what}; cannot tell whose marker it is; if this loop is yours, {way_out}")

    def owner_words(self) -> str:
        owner = _owner_of(self.data)
        return "no owner" if owner is None else "owner " + _clean(owner, ID_PRINT_MAX)

    def written(self) -> str:
        return _utc(self.mtime)


def _owner_of(data):
    owner = data.get(OWNER_KEY)
    return owner if isinstance(owner, str) and owner.strip() else None


def _utc(seconds) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))
    except (OverflowError, OSError, ValueError, TypeError):
        return "unknown"


def _refuse_if_other(marker: _Marker, caller) -> None:
    if ownership(marker.data, caller) == "other":
        raise Refusal(
            f"the marker belongs to another session ({_clean(_owner_of(marker.data), ID_PRINT_MAX)}), "
            f"last written {marker.written()}; to take it over, run claim --reason TEXT"
        )


def lock_path_for(marker_path: str) -> str:
    base = marker_path[: -len(".json")] if marker_path.endswith(".json") else marker_path
    return base + ".lockdir"


class _Lock:
    """The exclusive flock on the marker's lock directory.  A directory that only its owner can
    open: no other account can hold the lock.  A link, a file or a foreign owner at the name is
    refused, never repaired.  Our own directory with a mode other than 0700 (a recursive ACL grant
    on the home widens it) is set to 0700, and refused if that does not hold.  Never deleted."""

    def __init__(self, marker_path: str):
        self.path = lock_path_for(marker_path)
        self.fd = None

    def _open(self) -> int:
        try:
            os.mkdir(self.path, 0o700)
        except FileExistsError:
            pass
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.geteuid():
                raise OSError(f"is owned by uid {st.st_uid}, not the current uid {os.geteuid()}")
            mode = stat.S_IMODE(st.st_mode)
            if mode != 0o700:
                # mkdir's mode is umask-filtered and ignored for an existing directory
                try:
                    os.fchmod(fd, 0o700)
                except OSError as exc:
                    raise OSError(f"has mode {mode:#o} and cannot be set to 0o700 ({_one_line(exc)})")
                if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                    raise OSError(f"has mode {mode:#o} and stays other than 0o700 after fchmod")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _names_the_path(self, fd: int) -> bool:
        try:
            current = os.stat(self.path, follow_symlinks=False)
        except FileNotFoundError:
            return False
        held = os.fstat(fd)
        return (held.st_dev, held.st_ino) == (current.st_dev, current.st_ino)

    def __enter__(self):
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        try:
            import fcntl

            while True:
                fd = self._open()
                try:
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                raise Refusal(
                                    f"another process holds the marker lock: {self.path} "
                                    f"(waited {LOCK_WAIT_SECONDS:g} s); try again"
                                )
                            time.sleep(0.05)
                    if self._names_the_path(fd):
                        self.fd = fd
                        return self
                finally:
                    if self.fd is None:
                        os.close(fd)
                if time.monotonic() >= deadline:
                    raise Refusal(f"the marker lock directory keeps being replaced: {self.path}")
        except (OSError, ImportError, AttributeError) as exc:
            raise Refusal(f"cannot lock the marker: {self.path} ({_one_line(exc)})")

    def __exit__(self, *exc_info):
        os.close(self.fd)
        return False


def _has_directory(marker_path: str) -> bool:
    return os.path.isdir(os.path.dirname(marker_path) or ".")


def _write(marker_path: str, data: dict, what: str) -> None:
    try:
        text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except (ValueError, RecursionError) as exc:
        raise Refusal(f"{what} cannot be stored as JSON ({exc})")
    _package_root()
    from engram_config_io import atomic_write_text

    try:
        atomic_write_text(marker_path, text, encoding="utf-8", follow_symlinks=False)
    except (OSError, UnicodeError) as exc:
        raise Refusal(f"could not write {marker_path} ({_one_line(exc)})")


def set_key(marker_path: str, key: str, value) -> None:
    """Patch ``key`` in the marker at ``marker_path`` and write it back; raises Refusal."""
    if key in (OWNER_KEY, CLAIM_KEY):
        raise Refusal(f"{key} is not set by hand; only start and claim change it")
    if not _has_directory(marker_path):
        raise _Marker(marker_path).refusal()
    with _Lock(marker_path):
        marker = _Marker(marker_path)
        if marker.kind != "ok":
            raise marker.refusal()
        _refuse_if_other(marker, _caller_id())
        marker.data[key] = value
        _write(marker_path, marker.data, f"value for {key!r}")


def start(marker_path: str, text: str) -> str:
    """Write the marker from ``text`` (one JSON object).  -> the success line's words."""
    if not text.strip():
        raise Refusal("start needs one JSON object on stdin, got nothing")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise Refusal(f"start input is not valid JSON ({_one_line(exc)})")
    if not isinstance(data, dict):
        raise Refusal("start input is not a JSON object")
    dropped = [key for key in (OWNER_KEY, CLAIM_KEY) if key in data]
    for key in dropped:
        del data[key]
    caller = _caller_id()
    if caller is not None:
        data[OWNER_KEY] = caller
    if not _has_directory(marker_path):
        raise Refusal(f"could not write {marker_path} (its directory does not exist)")
    with _Lock(marker_path):
        marker = _Marker(marker_path)
        if marker.kind not in ("absent", "ok"):
            raise marker.refusal()
        _refuse_if_other(marker, caller)
        replaced = _owner_of(marker.data) if caller is None and marker.kind == "ok" else None
        _write(marker_path, data, "the start input")
    said = "no owner: this session's id is unknown" if caller is None else "owner " + _clean(caller, ID_PRINT_MAX)
    if dropped:
        said += "; ignored from the input: " + ", ".join(dropped)
    if replaced is not None:  # no id to compare with: nothing was refused, so say whose it was
        said += f"; replaced the marker of {_clean(replaced, ID_PRINT_MAX)}, last written {marker.written()}"
    return f"marker written ({said})"


def claim(marker_path: str, reason) -> str:
    caller = _caller_id()
    if caller is None:
        raise Refusal(f"claim needs a session id, and {SESSION_ENV} is empty")
    if reason is None or not reason.strip():
        raise Refusal("claim needs --reason TEXT")
    if len(reason) > REASON_MAX:
        raise Refusal(f"the reason is longer than {REASON_MAX} characters")
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in reason):
        raise Refusal("the reason must be one line with no control characters")
    if not _has_directory(marker_path):
        raise _Marker(marker_path).refusal()
    with _Lock(marker_path):
        marker = _Marker(marker_path)
        if marker.kind != "ok":
            raise marker.refusal()
        if ownership(marker.data, caller) == "mine":
            return "the marker is already yours; unchanged"
        old = _owner_of(marker.data)
        marker.data[OWNER_KEY] = caller
        marker.data[CLAIM_KEY] = {"from": old, "to": caller, "at": _utc(time.time()), "reason": reason}
        _write(marker_path, marker.data, "the claimed marker")
    said = "no owner" if old is None else _clean(old, ID_PRINT_MAX)
    return f"claimed from {said}; marker last written {marker.written()}"


def remove(marker_path: str) -> str:
    nothing = "no marker; nothing to remove"
    if not _has_directory(marker_path):
        return nothing
    with _Lock(marker_path):
        marker = _Marker(marker_path)
        if marker.kind == "absent":
            return nothing
        if marker.kind != "ok":
            raise marker.refusal(removing=True)
        _refuse_if_other(marker, _caller_id())
        said = f"{marker.owner_words()}, last written {marker.written()}"
        record = marker.data.get(CLAIM_KEY)
        if isinstance(record, dict):
            old = record.get("from")
            said += ", claimed from " + ("no owner" if old is None else _clean(old, ID_PRINT_MAX))
        try:
            os.unlink(marker_path)
        except OSError as exc:
            raise Refusal(f"could not remove {marker_path} ({_one_line(exc)})")
    return f"marker removed ({said})"


def show(marker_path: str):
    """-> (the line saying whose the marker is, the file's bytes).  Reads only; takes no lock."""
    marker = _Marker(marker_path)
    if marker.kind == "absent":
        raise Refusal(f"no marker: {marker_path}")
    if marker.raw is None:
        raise marker.refusal()
    caller = _caller_id()
    written = f"last written {marker.written()}"
    if marker.kind != "ok":
        return f"whose this marker is cannot be told (not a JSON object), {written}", marker.raw
    whose = ownership(marker.data, caller)
    owner = _owner_of(marker.data)
    if whose == "mine":
        line = f"this marker is yours ({marker.owner_words()}), {written}"
    elif whose == "other":
        line = (f"this marker belongs to another session ({_clean(owner, ID_PRINT_MAX)}), {written}; "
                "to take it over: claim --reason TEXT")
    elif owner is None:
        line = f"this marker has no owner, {written}"
    else:
        line = (f"cannot tell whose this marker is: this session's id is unknown "
                f"({marker.owner_words()}), {written}")
    return line, marker.raw


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    content = None
    try:
        override, verb, reason, as_string, rest = _parse_args(argv)
        if verb is None:
            key, raw = rest
            if not key:
                raise Refusal("KEY is empty; " + USAGE)
            if as_string:
                value = raw
            else:
                try:
                    value = json.loads(raw)
                except ValueError as exc:
                    raise Refusal(
                        f"JSON-VALUE does not parse ({_one_line(exc)}); "
                        "use --string KEY TEXT for free text"
                    )
        if override is not None:
            marker_path = os.path.expanduser(override)
        else:
            try:
                marker_path = default_marker_path()
            except ValueError as exc:
                raise Refusal(str(exc))
        if verb is None:
            set_key(marker_path, key, value)
            said = f"{key} set"
        elif verb == "start":
            try:
                text = sys.stdin.buffer.read().decode("utf-8")
            except (OSError, UnicodeError, AttributeError) as exc:
                raise Refusal(f"cannot read the start input ({_one_line(exc)})")
            said = start(marker_path, text)
        elif verb == "claim":
            said = claim(marker_path, reason)
        elif verb == "remove":
            said = remove(marker_path)
        else:
            said, content = show(marker_path)
    except Refusal as exc:
        sys.stderr.write(f"loop_marker_set: {exc}\n")
        return 1
    sys.stdout.write(f"loop_marker_set: {said}\n")
    if content is not None:
        sys.stdout.flush()
        sys.stdout.buffer.write(content)
    return 0


if __name__ == "__main__":
    sys.exit(main())
