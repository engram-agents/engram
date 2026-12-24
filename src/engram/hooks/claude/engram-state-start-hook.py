#!/usr/bin/env python3
"""engram-state-start-hook.py: SessionStart, the main mind's transcript record and then cleanup.

At every SessionStart of a main session:

0. say one of two fixed lines to the agent, or nothing. When the mind has no transcript record: at
   `resume` or `compact`, that it starts empty (for a mind without a usable path only when its recall
   memory is missing too); at `startup`, `clear` or `fork`, for a mind without a usable path, that no
   transcript was named. This comes before step 1, which would hide that the record was missing;
1. write the `transcript-path` state of this mind when the payload has a usable path, also when the
   record already holds it: a session that is resumed after a long pause has an old folder and an old
   transcript, and until its first word other sessions' starts could count that folder, and on a later
   date remove it. The write makes the folder young. While another session's cleanup holds the folder
   the write is `busy`; it is tried again for up to BUSY_WAIT_SECONDS, and makes a new folder if that
   cleanup removed the old one. The path is not opened, statted or resolved;
2. run the state module's cleanup once, with the starting session's id, also when step 1 failed. It
   removes a folder only when starts on several dates have found it due and unchanged.

A helper's fire (a payload with an `agent_id` key) does nothing.

It is its own command and not a call in engram-session-start-hook.py: that hook is killed after 5 s
and its own comment puts its worst case near 4 s, so a slow cleanup there could cost a session its
whole start context.

On stdout it prints one of those two lines or nothing, and it always exits 0. Each step of this hook
that fails gives one stderr line with the exception's class name only, never its text, which can hold a
path. The state module prints lines of its own.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import detect_harness  # noqa: E402
from _hooklib import engram_home_or_exit, resolve_runtime_dir  # noqa: E402

ENGRAM_HOME = str(engram_home_or_exit())

TRANSCRIPT_STATE = "transcript-path"
MEMORY_STATE = "in-turn-recall"
# The whole output lines: nothing from the payload, a state or a path enters them.
LINE_LOST = ('{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "This session had no '
             'saved state of its own, so it starts empty. A hint you already saw may come once more."}}')
LINE_NO_TRANSCRIPT = ('{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "No transcript '
                      'was named for this session: its hint memory is kept without a record."}}')
BUSY_WAIT_SECONDS = 1.0


def _say(text):
    try:
        sys.stderr.write("engram-state-start: %s\n" % text)
    except Exception:
        pass


def _record(state, mind, path):
    if not (isinstance(path, str) and os.path.isabs(path) and "\0" not in path):
        _say("no usable transcript path; no record written")
        return
    until = time.monotonic() + BUSY_WAIT_SECONDS
    while True:
        try:
            state.write(TRANSCRIPT_STATE, mind, {"path": path})  # at every start, see the module text
            return
        except state.StateNotWritten as exc:
            if exc.status != "busy" or time.monotonic() >= until:
                raise
        time.sleep(0.02)


def _tell(state, mind, source, path):
    """One of the two lines or nothing. A record or memory that is there but cannot be read, or is
    corrupt, is not a lost one."""
    lost = source in ("resume", "compact")
    if not (lost or (path is None and source in ("startup", "clear", "fork"))):
        return
    if state.read(TRANSCRIPT_STATE, mind).status != "missing":
        return
    if lost and path is None and state.read(MEMORY_STATE, mind).status != "missing":
        return
    sys.stdout.write((LINE_LOST if lost else LINE_NO_TRANSCRIPT) + "\n")
    sys.stdout.flush()


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = None
    if isinstance(payload, dict) and "agent_id" in payload:
        return  # a helper's fire: it is told nothing, writes no record here and starts no cleanup
    try:
        runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_state.py")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import engram_state
        mind = engram_state.Mind.from_hook(payload)
    except Exception as exc:
        _say("state module unusable: %s" % type(exc).__name__)
        return
    if mind is None:
        _say("no usable session in the payload; nothing done")
        return
    try:
        path = engram_state.transcript_path_of(payload, detect_harness())
        try:
            _tell(engram_state, mind, payload.get("source"), path)
        except Exception as exc:
            _say("line step failed: %s" % type(exc).__name__)
        _record(engram_state, mind, path)
    except Exception as exc:
        _say("record step failed: %s" % type(exc).__name__)
    try:
        engram_state.cleanup(mind.session_id)
    except Exception as exc:
        _say("cleanup step failed: %s" % type(exc).__name__)


if __name__ == "__main__":
    main()
