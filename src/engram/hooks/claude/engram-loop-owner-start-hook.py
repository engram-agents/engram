#!/usr/bin/env python3
"""engram-loop-owner-start-hook.py: SessionStart, one line when the loop marker is another session's [#5368].

A session that is certainly not the owner of the loop marker is not treated as in a loop.  It is told
so here: whose the marker is, when it was last written, and how to take it over.  The line never holds
the topic, the instructions, the state or a claim's reason.  After a compaction or a resume the id is
the same, so the owner is told nothing.

Its own command and not a call in engram-session-start-hook.py, which runs close to its time limit.
It prints nothing unless it has the line, and it always exits 0.
"""

import json
import os
import sys


def main() -> None:
    payload = json.load(sys.stdin)
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _hooklib import another_sessions_loop, engram_home_or_exit

    home = str(engram_home_or_exit())
    found = another_sessions_loop(home, os.path.join(home, "loop-mode.json"), session_id)
    if found is None:
        return
    module, owner, written = found
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": module.other_session_line(owner, written),
    }}))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - any error: say nothing, never break a session start
        pass
