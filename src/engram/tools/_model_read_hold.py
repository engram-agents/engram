"""The one reader of ``<ENGRAM home>/model-read-hold.json`` (engram#5362).

``tools/model_switch_read.py`` writes that marker when the read after a model change does not pass.  Three
consumers respect it through this module: ``tools/engram-loop-gate.py``, the model-gate prompt hook and the
loop-arm stop hook.  Only the human removes the file.

Anything that exists at the path is a hold, whatever it is or holds: the content only decides what can be
shown.  Each shown field passes a strict check or reads ``unknown``, so no text from the file reaches a
session's context unchecked.  Standard library only; the hooks load this file by path.
"""
import json
import os
import re
import stat

MARKER_NAME = "model-read-hold.json"
DECISIONS = ("void", "hold", "not_checked")
UNKNOWN = "unknown"
MAX_BYTES = 65536
_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|[+-][0-9]{2}:[0-9]{2})")
# An absolute path of at most 400 characters, ASCII, with no white space. It can
# still spell words with hyphens or dots; the block prints it inside backticks, as a path.
_DIR_RE = re.compile(r"/[A-Za-z0-9._+@~/-]{0,399}")


def read_hold(home):
    """None when nothing is at the marker path, else ``{"decision", "dir", "time"}``.  Never raises.  The path
    is never followed if it is a symlink, a FIFO never blocks, and no other file is opened."""
    path = os.path.join(os.fspath(home), MARKER_NAME)
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:  # cannot look: that is not the same as nothing there
        pass
    hold = {"decision": UNKNOWN, "dir": UNKNOWN, "time": UNKNOWN}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as fh:  # fdopen refuses a directory and closes fd
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return hold
            raw = fh.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return hold
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return hold
        for key, passes in (("decision", DECISIONS.__contains__), ("dir", _DIR_RE.fullmatch),
                            ("time", _TIME_RE.fullmatch)):
            value = data.get(key)
            if isinstance(value, str) and passes(value):
                hold[key] = value
    except Exception:  # noqa: BLE001 - unreadable in any way is still a hold
        pass
    return hold
