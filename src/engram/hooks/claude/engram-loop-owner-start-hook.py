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

try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _harness import detect_harness, get_harness_budgets
    from _hooklib import another_sessions_loop, emit_context, engram_home_or_exit

    ENGRAM_HOME = str(engram_home_or_exit())  # a relative ENGRAM_HOME: one stderr line, exit 0
except Exception:  # noqa: BLE001 - a hook library that cannot load: say nothing
    sys.exit(0)


def main() -> None:
    payload = json.load(sys.stdin)
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return
    marker = os.path.join(ENGRAM_HOME, "loop-mode.json")
    if not os.path.exists(marker):  # presence first: a dangling link is "no marker"
        return
    found = another_sessions_loop(ENGRAM_HOME, marker, session_id)
    if found is None:
        return
    module, owner, written = found
    budget = get_harness_budgets(detect_harness())["budget"]
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "SessionStart",
        "additionalContext": emit_context("", [module.other_session_line(owner, written)],
                                          budget=budget, target=budget),
    }}))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - any error: say nothing, never break a session start
        pass
