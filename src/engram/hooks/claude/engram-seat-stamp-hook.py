#!/usr/bin/env python3
"""engram-seat-stamp-hook.py: refresh the seat's local stamp (#4766).

For Stop, PostToolUse, PostToolUseFailure (they refresh the stamp) and StopFailure (it adds a reason and refreshes
nothing). Any other event, and any run that is not an interactive session, writes nothing. The rules are in
`engram_seat_stamp.py`.

Of the input it uses the event, the session id and, for StopFailure, the error word. The rest, which can hold
anything, is not stored, logged or shown. An input over MAX_INPUT is not used at all.

It always exits 0. When it cannot write, it shows the person one line per kind of failure and session; the stamp then
ages, and its reader says so too. That session is the one the environment names, because the input may be what fails;
when it names none, every failure is shown. `busy` is no failure: another hook of the seat is writing at that moment.
An input without a usable session id or event name is refused without a line; only the reader shows it, as stale.
Claude Code throws away what a StopFailure hook prints, so there a failed write is not shown and not noted as shown:
the next event says it, if its write fails too. (A failure before the input is parsed is noted all the same.)
A data directory given as a relative path gets one line on stderr from `_hooklib`, not this one.

For a seat with no loop marker the declared next wake is `cadence.morning_wake` in config.json. When that cannot be
read, the stamp is written as if there were none, and the person is told once per session.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MAX_INPUT = 16 * 1024 * 1024


def _first_time(home, session, kind):
    """True the first time this session meets this kind of failure. The note is an empty file in the temporary
    folder, because the data directory may be what fails. When it cannot be made, every failure is shown."""
    import hashlib
    import tempfile
    if not session:
        return True
    try:
        name = hashlib.sha256(f"{os.getuid()}\0{home}\0{session}\0{kind}".encode("utf-8", "replace")).hexdigest()[:32]
        path = os.path.join(tempfile.gettempdir(), "engram-seat-stamp-told-" + name)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    except FileExistsError:
        return False
    except Exception:  # noqa: BLE001 - never silent because the note failed
        return True
    return True


def _tell(home, session, kind, line=None):
    if _first_time(home, session, kind):
        line = line or f"ENGRAM seat stamp: not written ({kind}). While this lasts, this seat reads as stale."
        # Not through sys.stdout: with a closed pipe its buffer would fail again at exit, with exit code 120.
        os.write(1, (json.dumps({"systemMessage": line}) + "\n").encode())


UNREADABLE_WAKE = ("ENGRAM seat stamp: `cadence.morning_wake` in config.json cannot be read, so this seat has no declared next "
                   "wake. While it is quiet for longer than 30 minutes with no loop, it reads as stale.")


def main():
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    home = None  # until the shared layer has resolved it
    heard = True  # whether a line of this run can reach the person
    kind = "the hook could not start"
    try:
        from _hooklib import engram_home, resolve_runtime_dir
        home = str(engram_home())
        runtime_dir = resolve_runtime_dir(home, "engram_seat_stamp.py")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import engram_seat_stamp as stamp
        if not stamp.interactive(os.environ):
            return
        kind = "the input could not be read"
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            kind = "the input is too large"
            raise ValueError
        payload = json.loads(raw)
        del raw
        payload = {key: payload.get(key) for key in ("hook_event_name", "session_id", "error")}
        heard = payload["hook_event_name"] != "StopFailure"
        kind = "the write failed"
        stamp.record(home, payload, os.environ, time.time(),
                     lambda: _tell(home, session, "unreadable wake", UNREADABLE_WAKE))
    except Exception as exc:  # noqa: BLE001 - never fails the turn. _hooklib itself refuses a relative home: exit 0
        status = getattr(exc, "status", None)  # of engram_state.StateNotWritten: one of a closed list of words
        if status == "busy" or not heard:
            return
        _tell(home, session, f"{kind}: {status}" if isinstance(status, str) else kind)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - for example a closed stdout
        pass
