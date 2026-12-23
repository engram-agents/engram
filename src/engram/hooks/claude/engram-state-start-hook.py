#!/usr/bin/env python3
"""engram-state-start-hook.py: SessionStart, the main mind's transcript record and then cleanup.

At every SessionStart (startup, resume, clear, compact) of a main session:

1. write the `transcript-path` state of this mind when the payload has a usable path and the record
   does not already hold it; the path is not opened, statted or resolved;
2. run the state module's cleanup once, with the starting session's id, also when step 1 failed.

A helper's fire (a payload with an `agent_id` key) does nothing.

It is its own command and not a call in engram-session-start-hook.py: that hook is killed after 5 s
and its own comment puts its worst case near 4 s, so a slow cleanup there could cost a session its
whole start context.

It never prints on stdout and always exits 0. An error is one stderr line with the exception's class
name only, never its text, which can hold a path.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _hooklib import engram_home_or_exit, resolve_runtime_dir  # noqa: E402

ENGRAM_HOME = str(engram_home_or_exit())

TRANSCRIPT_STATE = "transcript-path"


def _say(text):
    try:
        sys.stderr.write("engram-state-start: %s\n" % text)
    except Exception:
        pass


def _record(state, mind, path):
    if not (isinstance(path, str) and os.path.isabs(path) and "\0" not in path):
        _say("no usable transcript path; no record written")
        return
    wanted = {"path": path}
    held = state.read(TRANSCRIPT_STATE, mind)
    if held.status == "ok" and held.value == wanted:
        return
    state.write(TRANSCRIPT_STATE, mind, wanted)


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = None
    if isinstance(payload, dict) and "agent_id" in payload:
        return  # a helper's fire: its record is not made yet, and it starts no cleanup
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
        _record(engram_state, mind, payload.get("transcript_path"))
    except Exception as exc:
        _say("record step failed: %s" % type(exc).__name__)
    try:
        engram_state.cleanup(mind.session_id)
    except Exception as exc:
        _say("cleanup step failed: %s" % type(exc).__name__)


if __name__ == "__main__":
    main()
