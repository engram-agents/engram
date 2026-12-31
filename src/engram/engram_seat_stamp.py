"""The local stamp of a seat: when its own session last showed model output (#4766).

A process that runs, and a wake that fires, do not show that a seat can act: with an expired login every turn fails
and both go on. The stamp holds what does show it, a finished turn or a tool result, and the reader judges it by the
clock alone. Everything the reader cannot read or does not understand is STALE, with the reason.

`next_stamp` and `judge` are pure. `load` and `status` read the stamp from the disk. They do not use the reader of
`engram_state`, which repairs a file that others may write to and then believes what it holds: here such a file is
stale. `record` writes through `engram_state`; `hooks/claude/engram-seat-stamp-hook.py` calls it. That hook is
registered in the Claude Code build only. `python3 engram_seat_stamp.py DATA_DIR` prints one line, "fresh: ..." or
"STALE: ...", and exits with 0 or 1; it needs no other ENGRAM module.

Limits, by design: any process of the seat's account can write the stamp; a SECOND interactive session on the same
account counts as the seat; the two environment values that tell a helper run from the seat were measured on Claude
Code 2.1.358 (Linux) and are not in the hook pages we read. When they are missing nothing is written, so the stamp
goes stale: a false alarm, never a false "alive".
"""

import json
import os
import stat
import sys
import time
from datetime import datetime, timedelta, timezone

STATE_NAME = "seat-stamp"
FOLDERS = ("state", "seat")  # below the data directory; engram_state writes the file there
MAX_BYTES = 4096

VERSION = 1
# What the seat declared. no_loop: it declared no loop; outside: no loop, and something outside the session wakes it.
STATES = ("awake", "waiting", "asleep", "no_loop", "outside")
DEFAULT_CADENCE = 900  # when nothing usable is declared
MAX_CADENCE = 6 * 3600  # a larger cadence would switch the alarm off
MAX_QUIET = 36 * 3600  # the longest quiet a seat can declare; with 2 * MAX_CADENCE the alarm is off for 48 h at most
WAKE_MARGIN = 3600  # the client starts a recurring job up to 30 minutes late, and the first turn needs time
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
    if d["state"] == "no_loop" and quiet_until is None:
        return None
    if not _num(quiet_until):
        return "quiet without a return time"
    if not 0 <= quiet_until - d["written_at"] <= MAX_QUIET:
        return "return time out of range"
    return None


def interactive(env):
    """Whether the hook runs in an interactive session, not in a helper run (exact values only)."""
    return env.get("CLAUDE_CODE_SESSION_ATTENDED") == "1" and env.get("CLAUDE_CODE_ENTRYPOINT") == "cli"


def seat_session(payload, env):
    """The session id when the hook runs in the seat's own interactive session, else None."""
    if not interactive(env):
        return None
    session = payload.get("session_id")
    return session if _good_session(session) else None


def _quiet_until(value, now):
    """A return time that is ahead, cut to the longest quiet allowed; else None."""
    return min(value, now + MAX_QUIET) if _num(value) and value > now else None


def declared(marker, now, quiet_until=None, no_loop="no_loop"):
    """What the seat has declared, as the arguments of `next_stamp`.

    `marker` is the loop marker's content; None when there is none or it is another session's; an empty dict when it
    cannot be read. `quiet_until` and `no_loop` are what `declared_wake` says of a seat with no loop. The stamp repeats what was
    declared and does not guess why a seat is quiet.
    """
    if marker is None:
        return {"state": no_loop, "cadence_s": DEFAULT_CADENCE, "return_by": _quiet_until(quiet_until, now)}
    cadence = marker.get("cadence_seconds")
    cadence = min(cadence, MAX_CADENCE) if _num(cadence) and cadence > 0 else DEFAULT_CADENCE
    until = _quiet_until(_wait_until(marker.get("waiting_on")), now)
    return {"state": "waiting" if until else "awake", "cadence_s": cadence, "return_by": until}


CRON_FIELDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))  # minute, hour, day, month, day of the week
MAX_CRON = 200


def _cron_field(text, low, high):
    """The values of one field of a schedule: `*`, a number or a range, in a list; `*` and a range can have a step."""
    values = set()
    for part in text.split(","):
        what, slash, step = part.partition("/")
        first, dash, last = what.partition("-")
        numbers = [n for n, there in ((first, what != "*"), (last, dash), (step, slash)) if there]
        if not all(n.isascii() and n.isdigit() for n in numbers):
            raise ValueError
        start = low if what == "*" else int(first)
        end = int(last) if dash else high if what == "*" else start
        if slash and what != "*" and not dash or not low <= start <= end <= high:
            raise ValueError
        values.update(range(start, end + 1, int(step) if slash else 1))
    return values


def next_wake(cron, now):
    """The next moment of a five-field schedule in the seat's own clock; `now + MAX_QUIET` when it is later than
    that; None when the schedule cannot be read. Two restricted day fields mean either of them. Read as the scheduler of
    client 2.1.358 reads it, by the next runs it prints: a step restricts a day field, and `7/20` is refused."""
    if not isinstance(cron, str) or len(cron) > MAX_CRON:
        return None
    fields = cron.split()
    if len(fields) != len(CRON_FIELDS):
        return None
    try:
        minutes, hours, days, months, weekdays = (_cron_field(f, *ends) for f, ends in zip(fields, CRON_FIELDS))
    except ValueError:
        return None
    either = fields[2] != "*" and fields[4] != "*"
    today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    for day in (today + timedelta(days=n) for n in range(3)):  # MAX_QUIET ends on the third day at the latest
        in_month, in_week = day.day in days, bool({day.isoweekday(), day.isoweekday() % 7} & weekdays)
        if day.month not in months or not (in_month or in_week if either else in_month and in_week):
            continue
        moments = (day.replace(hour=h, minute=m).timestamp() for h in hours for m in minutes)
        ahead = min((t for t in moments if t > now), default=None)
        if ahead is not None:
            return min(ahead, now + MAX_QUIET)
    return now + MAX_QUIET


def declared_wake(entry, now):
    """What `cadence.morning_wake` in config.json declares: a schedule, `{"woken_by": "outside"}`, or None for nothing.

    -> (state, quiet until or None, whether it cannot be read). Both forms at once cannot be read. A wake from outside
    has no known time, so the seat is quiet for the longest quiet allowed. `prompt_file` belongs to the
    schedule (another reader uses it); a key of neither form is not judged.
    """
    if entry is None:
        return "no_loop", None, False
    entry = entry if isinstance(entry, dict) else {}
    if entry.get("woken_by") == "outside" and not {"cron", "prompt_file"} & set(entry):
        return "outside", now + MAX_QUIET, False
    wake = next_wake(entry.get("cron"), now) if "woken_by" not in entry else None
    return ("no_loop", None, True) if wake is None else ("no_loop", min(wake + WAKE_MARGIN, now + MAX_QUIET), False)


def _wait_until(waiting):
    """The return time of a `waiting_on`, by the rules of the loop hook: it needs a description, and a time without
    a zone is UTC. A wait that the loop ignores must not quiet the alarm."""
    if not isinstance(waiting, dict):
        return None
    what = waiting.get("description")
    return iso_seconds(waiting.get("return_by"), timezone.utc) if isinstance(what, str) and what.strip() else None


def iso_seconds(text, zone=None):
    """An ISO 8601 time as seconds, else None. One without an offset or a Z is taken in `zone`, or not at all."""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None and zone is not None:
            moment = moment.replace(tzinfo=zone)
        return moment.timestamp() if moment.tzinfo else None
    except (AttributeError, ValueError, OverflowError):
        return None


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


NOT_WATCHED = ("woken from outside, time not declared: this stamp does not watch the seat overnight, and a missed wake "
               "shows at the waker, or at the morning roll when the waker is a person")


def judge(d, now):
    """-> (stale, why). By the clock alone: a failed last turn is named, also while the stamp is fresh, and decides
    nothing. A seat whose turns fail is fresh until its declared return time has passed."""
    bad = problem(d)
    if bad:
        return True, f"malformed: {bad}"
    if d["written_at"] - now > SKEW:
        return True, "written in the future"
    word = _reason_word(d)
    failed = f"; the last turn failed: {word}" if word else ""
    start = d["written_at"] if d["return_by"] is None else d["return_by"]
    if now - start <= 2 * d["cadence_s"]:
        return False, (NOT_WATCHED if d["state"] == "outside" else d["state"]) + failed
    why = f"no finished turn or tool call from the seat session for {int((now - d['written_at']) // 60)} minutes"
    if d["state"] == "no_loop":
        why += "; no loop was declared"
    elif d["state"] == "outside":
        why += "; it is woken from outside and declared no time; the longest quiet has passed"
    elif d["state"] != "awake":
        why += f"; it had said {d['state']}"
    if d["return_by"] is not None and d["state"] != "outside":
        why += "; the declared return time has passed"
    return True, why + failed


def _owner_only(st):
    return st.st_uid == os.geteuid() and not stat.S_IMODE(st.st_mode) & 0o077


def _open_folder(home):
    """The folder of the stamp, opened level by level with no link followed below the data directory."""
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    for name in FOLDERS:
        try:
            below = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        finally:
            os.close(fd)
        fd = below
        if not _owner_only(os.fstat(fd)):
            os.close(fd)
            raise PermissionError(None, "the folder is not owner-only")
    return fd


def load(home):
    """-> (stamp, None) or (None, why). Repairs nothing, follows no link, never waits on a pipe."""
    try:
        folder = _open_folder(home)
        try:
            fd = os.open(STATE_NAME + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        finally:
            os.close(folder)
        try:
            f = os.fdopen(fd, "rb")
        except OSError:  # a folder
            os.close(fd)
            raise
        with f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                return None, "not one regular file"
            if not _owner_only(st):
                return None, "the file is not owner-only"
            raw = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return None, "no stamp"
    except OSError as exc:
        return None, f"unreadable: {exc.strerror or type(exc).__name__}"
    if len(raw) > MAX_BYTES:
        return None, "too large"
    try:
        stamp = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "malformed: not JSON"
    bad = problem(stamp)
    return (None, f"malformed: {bad}") if bad else (stamp, None)


def status(home, now):
    """-> (stale, why) for the stamp below the data directory `home`. Never raises on what it finds there."""
    stamp, why = load(home)
    return (True, why) if stamp is None else judge(stamp, now)


def _marker(home, session):
    """The loop marker for `declared`, and whether there is one: its content; None when there is none or it is another
    session's; {} when it cannot be read."""
    import engram_loop_marker
    look = engram_loop_marker.Look(os.path.join(home, "loop-mode.json"))
    if look.kind == "absent":
        return None, False
    if look.kind != "ok":
        return {}, True
    return None if engram_loop_marker.ownership(look.data, session) == "other" else look.data, True


def morning_wake(home):
    """`cadence.morning_wake` from config.json; None when there is none, False when the way to it cannot be read."""
    import engram_config_io
    try:
        found = engram_config_io.read_config_json(os.path.join(home, "config.json"), attempts=1)
        for key in ("cadence", "morning_wake"):
            if found is None:
                return None
            if not isinstance(found, dict):
                return False
            found = found.get(key)
        return found
    except (OSError, ValueError, RecursionError):
        return False


class _WriteNothing(Exception):
    """Leaves the stored stamp as it is."""


def record(home, payload, env, now, unreadable_wake=None):
    """Write what this event shows. -> True when written, False when there is nothing to write.

    `unreadable_wake()` is called after a write for a seat with no loop marker whose declared next wake cannot be read.

    Raises `engram_state.StateNotWritten` when the write failed (`busy`: another hook of the seat is writing). An
    event that writes nothing makes no file or folder.
    """
    session = seat_session(payload, env)
    event = payload.get("hook_event_name")
    if session is None or not isinstance(event, str):
        return False
    if event in REFRESHES:
        (marker, there), until, no_loop, bad = _marker(home, session), None, "no_loop", False
        if not there:  # beside another session's marker this may be a loop seat that has not claimed it: no quiet then
            no_loop, until, bad = declared_wake(morning_wake(home), now)
        new = next_stamp(None, payload, env, now, **declared(marker, now, until, no_loop))
        if new is None:
            return False
        import engram_state
        engram_state.StateStore(home).write(STATE_NAME, engram_state.SEAT, new)
        if bad and unreadable_wake is not None:
            unreadable_wake()
        return True
    # A failure adds its reason to a stamp the reader believes. The store would repair a file that others may write
    # to and keep what it holds, so the strict reader looks first, and the store must then find the same stamp.
    old, _ = load(home)
    if next_stamp(old, payload, env, now, DEFAULT_CADENCE) is None:
        return False
    import engram_state

    def add_reason(stored):
        if stored != old:
            raise _WriteNothing
        return next_stamp(old, payload, env, now, DEFAULT_CADENCE)

    try:
        engram_state.StateStore(home).update(STATE_NAME, engram_state.SEAT, add_reason)
    except _WriteNothing:
        return False
    return True


def main(argv):
    if len(argv) != 1 or argv[0].startswith("-"):
        sys.stderr.write("usage: engram_seat_stamp.py DATA_DIR\n")
        return 2
    stale, why = status(argv[0], time.time())
    sys.stdout.write(("STALE: " if stale else "fresh: ") + why + "\n")
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
