"""The one read of the loop marker and the one comparison of its owner [part of #5368].

The marker is ``$ENGRAM_HOME/loop-mode.json``.  ``look`` reads what is at the path, ``ownership`` says
whose it is, ``whose`` does both for a reader and never raises.  A reader treats a session as not in a
loop only on the answer ``"other"``; ``"mine"`` and ``"unsure"`` mean: honour the marker.

The read opens one regular file with one hard link only: a symbolic link is never followed and a FIFO
never blocks.  It takes no lock, so a writer may replace the file between the open and the check; the
opened file then has no name left, and the path is looked at again, a few times at most.

Standard library only at import, no path edit, no side effect.  ``look`` imports ``engram_regular_io``,
which sits beside this file: the caller has that directory on ``sys.path``.
"""

from __future__ import annotations

import json
import os
import shlex
import stat
import time
import unicodedata

OWNER_KEY = "owner_session"
REPLACED_TRIES = 5
ID_PRINT_MAX = 80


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


def clean(text, limit=None) -> str:
    """``text`` fit to print on one line: control, format and separator characters replaced."""
    out = "".join("?" if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in str(text))
    return out if limit is None else out[:limit]


def owner_of(data):
    owner = data.get(OWNER_KEY)
    return owner if isinstance(owner, str) and owner.strip() else None


def utc(seconds) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))
    except (OverflowError, OSError, ValueError, TypeError):
        return "unknown"


def _one_line(exc) -> str:
    return " ".join(str(exc).split())


class Look:
    """What is at the marker path, read once.  ``kind``: absent | ok | badjson | notobj |
    unreadable | special (not one regular file: a link, a hard-linked file, a FIFO, a directory) |
    moving (replaced by another process at every look) | unlookable (the path cannot be looked at).
    ``data`` is the parsed JSON, ``raw`` the bytes, ``mtime`` the time of the file they came from,
    ``detail`` one line about a failure."""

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
            self.kind = "unlookable"
            self.detail = _one_line(exc)
            return True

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


def whose(path, session_id):
    """-> ``(answer, owner, written)`` for a reader; never raises.  ``answer`` is ``"none"`` (nothing
    at the path), ``"mine"``, ``"other"`` or ``"unsure"`` (which includes every marker that cannot be
    read).  ``owner`` is the owner id or None; ``written`` is the last-written time (UTC) or
    ``"unknown"``.  Both come from the one file that was read."""
    try:
        look = Look(os.fspath(path))
        if look.kind == "absent":
            return "none", None, "unknown"
        if look.kind != "ok":
            return "unsure", None, "unknown"
        return ownership(look.data, session_id), owner_of(look.data), utc(look.mtime)
    except Exception:  # noqa: BLE001 - a reader honours the marker on any failure
        return "unsure", None, "unknown"


def other_session_line(owner, written) -> str:
    """The one line a session that is not the owner is told.  Nothing else of the marker is in it."""
    tool = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "loop_marker_set.py")
    return (
        f"[ENGRAM loop: the loop marker belongs to another session ({clean(owner, ID_PRINT_MAX)}), "
        f"last written {written}. This session is not in that loop. Only if this session really continues "
        f"that loop: python3 {clean(shlex.quote(tool))} claim --reason TEXT]"
    )
