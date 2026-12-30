"""The local stamp of a seat: when its own session last showed model output (#4766).

A process that runs, and a wake that fires, do not show that a seat can act: with an expired login every turn fails
and both go on. The stamp holds what does show it, a finished turn or a tool result, and the reader judges it by the
clock alone. Everything the reader cannot read or does not understand is STALE, with the reason.

`next_stamp` and `judge` are pure. Nothing in ENGRAM calls this module yet.

Limits, by design: any process of the seat's account can write the stamp; a SECOND interactive session on the same
account counts as the seat; the two environment values that tell a helper run from the seat were measured on Claude
Code 2.1.358 (Linux) and are not in the hook pages we read. When they are missing nothing is written, so the stamp
goes stale: a false alarm, never a false "alive".
"""

VERSION = 1
STATES = ("awake", "asleep", "waiting")
MAX_CADENCE = 6 * 3600  # a larger cadence would switch the alarm off
MAX_QUIET = 36 * 3600  # the longest quiet a seat can declare; with 2 * MAX_CADENCE the alarm is off for 48 h at most
SKEW = 120  # a stamp from the future by more than this is not believed
MAX_SESSION_ID = 128

REFRESHES = {"Stop": "stop", "PostToolUse": "tool", "PostToolUseFailure": "tool"}
FAILURE_WORDS = ("rate_limit", "authentication_failed", "server_error", "unknown")


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 1e12


def _good_session(v):
    return isinstance(v, str) and 0 < len(v) <= MAX_SESSION_ID


def problem(d):
    """What is wrong with a stamp, or None. The writer refuses what the reader would not believe."""
    if not isinstance(d, dict) or d.get("v") != VERSION:
        return "unknown format"
    if d.get("state") not in STATES:
        return "unknown state"
    if not _num(d.get("written_at")):
        return "no time"
    if not _num(d.get("cadence_s")) or not 0 < d["cadence_s"] <= MAX_CADENCE:
        return "bad cadence"
    if d.get("by") not in ("stop", "tool"):
        return "unknown kind of refresh"
    if not _good_session(d.get("session")):
        return "no session"
    quiet_until = d.get("return_by")
    if d["state"] == "awake":
        return "awake with a return time" if quiet_until is not None else None
    if not _num(quiet_until):
        return "quiet without a return time"
    if not 0 <= quiet_until - d["written_at"] <= MAX_QUIET:
        return "return time out of range"
    return None


def seat_session(payload, env):
    """The session id when the hook runs in the seat's own interactive session, else None (exact values only)."""
    if env.get("CLAUDE_CODE_SESSION_ATTENDED") != "1" or env.get("CLAUDE_CODE_ENTRYPOINT") != "cli":
        return None
    session = payload.get("session_id")
    return session if _good_session(session) else None


def next_stamp(old, payload, env, now, cadence_s, state="awake", return_by=None):
    """The stamp to write after this event, or None for "write nothing"."""
    session = seat_session(payload, env)
    event = payload.get("hook_event_name")
    if session is None or not isinstance(event, str):
        return None
    if event in REFRESHES:
        new = {"v": VERSION, "state": state, "written_at": now, "cadence_s": cadence_s, "return_by": return_by,
               "by": REFRESHES[event], "session": session}
        return None if problem(new) else new
    if event == "StopFailure" and problem(old) is None and old["session"] == session:
        word = payload.get("error")
        known = isinstance(word, str) and word in FAILURE_WORDS
        return {**old, "reason": {"word": word if known else "unknown", "at": now}}
    return None


def _reason_word(d):
    """The word of a failure newer than the last refresh, else None. A word not in the list reads as unknown."""
    reason = d.get("reason")
    if not isinstance(reason, dict) or not _num(reason.get("at")) or reason["at"] < d["written_at"]:
        return None
    word = reason.get("word")
    return word if isinstance(word, str) and word in FAILURE_WORDS else "unknown"


def judge(d, now):
    """-> (stale, why). By the clock alone: a failure reason only makes the notice useful."""
    bad = problem(d)
    if bad:
        return True, f"malformed: {bad}"
    if d["written_at"] - now > SKEW:
        return True, "written in the future"
    start = d["written_at"] if d["state"] == "awake" else d["return_by"]
    if now - start <= 2 * d["cadence_s"]:
        return False, d["state"]
    why = f"no finished turn or tool call from the seat session for {int((now - d['written_at']) // 60)} minutes"
    if d["state"] != "awake":
        why += f"; it had said {d['state']}, and the return time has passed"
    word = _reason_word(d)
    return True, why + (f"; the last turn failed: {word}" if word else "")
