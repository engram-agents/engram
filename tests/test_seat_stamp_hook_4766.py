"""The hook that writes the seat's stamp (#4766), run as its own process the way a session runs it."""

import json
import os
import resource
import stat
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import engram_seat_stamp as stamp
import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "engram"

HOOK = SRC / "hooks" / "claude" / "engram-seat-stamp-hook.py"
SEAT_ENV = {"CLAUDE_CODE_SESSION_ATTENDED": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}
HELPER_ENV = {"CLAUDE_CODE_SESSION_ATTENDED": "0", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
REFRESH = ("Stop", "PostToolUse", "PostToolUseFailure")
SECRET = "sk-do-not-keep-me"


class Seat:
    def __init__(self, base):
        self.home = base / "home"
        self.home.mkdir(mode=0o700)
        self.config = self.home / "config.json"
        self.tmp = base / "tmp"
        self.tmp.mkdir()
        self.folder = self.home / "state" / "seat"
        self.file = self.folder / "seat-stamp.json"

    def run(self, payload, *args, env=SEAT_ENV):
        """Run the hook; it must exit 0 and may print only its own line. -> that line's text or None."""
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        done = subprocess.run([sys.executable, str(HOOK), *args], input=data, capture_output=True, timeout=60,
                              env={"PATH": os.environ["PATH"], "HOME": str(self.home), "ENGRAM_HOME": str(self.home),
                                   "TMPDIR": str(self.tmp), "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1", **env})
        assert done.returncode == 0, done.stderr
        assert SECRET.encode() not in done.stdout + done.stderr
        if not done.stdout:
            return None
        said = json.loads(done.stdout)
        assert list(said) == ["systemMessage"]
        return said["systemMessage"]

    def fire(self, event, session="one", *args, env=SEAT_ENV, **more):
        return self.run({"session_id": session, "transcript_path": "/x/" + SECRET, "cwd": "/x", "hook_event_name": event,
                         "tool_name": "Bash", "tool_input": {"command": SECRET}, "tool_response": {"stdout": SECRET},
                         **more}, *args, env={"CLAUDE_CODE_SESSION_ID": session if isinstance(session, str) else "", **env})

    def read(self):
        found, why = stamp.load(self.home)
        assert why is None, why
        return found

    def age(self, seconds, **more):
        """Put a stamp there that is `seconds` old."""
        new = {**self.read(), "written_at": time.time() - seconds, **more}
        self.file.write_text(json.dumps(new))
        return new

    def marker(self, **fields):
        (self.home / "loop-mode.json").write_text(json.dumps({"owner_session": "one", "cadence_seconds": 300, **fields}))

    def wake(self, entry):
        self.config.write_text(json.dumps({"cadence": {"morning_wake": entry}}))

    def nothing_there(self):
        return sorted(p.name for p in self.home.iterdir()) == []


@pytest.fixture
def seat(tmp_path):
    return Seat(tmp_path)


@pytest.mark.parametrize("event", REFRESH)
def test_each_refreshing_event_writes_a_stamp_the_reader_believes(seat, event):
    before = time.time()
    assert seat.fire(event, error=SECRET) is None
    d = seat.read()
    assert before <= d["written_at"] <= time.time()
    assert (d["by"], d["session"]) == (stamp.REFRESHES[event], "one")
    assert set(d) == {"v", "state", "written_at", "cadence_s", "return_by", "by", "session"}
    assert stamp.status(seat.home, time.time()) == (False, "no_loop")


def test_the_stamp_and_its_folders_are_for_the_owner_only(seat):
    seat.fire("Stop")
    assert [stat.S_IMODE(p.stat().st_mode) for p in (seat.file, seat.folder, seat.folder.parent)] == [0o600, 0o700, 0o700]


@pytest.mark.parametrize("event", REFRESH)
def test_an_event_refreshes_an_old_stamp_and_takes_it_over(seat, event):
    seat.fire("Stop")
    seat.age(99999)
    assert stamp.status(seat.home, time.time())[0]
    seat.fire(event, session="two")
    assert not stamp.status(seat.home, time.time())[0] and seat.read()["session"] == "two"


@pytest.mark.parametrize("event", ["SessionStart", "UserPromptSubmit", "Notification", "PreToolUse", "SubagentStop",
                                   "SessionEnd", "stop", "", None, ["Stop"], {"Stop": 1}])
def test_another_event_makes_nothing_and_changes_nothing(seat, event):
    assert seat.fire(event) is None and seat.nothing_there()
    seat.fire("Stop")
    old = seat.age(5000)
    assert seat.fire(event) is None and seat.read() == old


@pytest.mark.parametrize("env", [HELPER_ENV, {}, {"CLAUDE_CODE_SESSION_ATTENDED": "1"}, {"CLAUDE_CODE_ENTRYPOINT": "cli"},
                                 {**SEAT_ENV, "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, {**SEAT_ENV, "CLAUDE_CODE_SESSION_ATTENDED": "0"}])
@pytest.mark.parametrize("event", [*REFRESH, "StopFailure"])
def test_a_run_that_is_not_the_seats_session_writes_nothing(seat, env, event):
    assert seat.fire(event, env=env, error="authentication_failed") is None and seat.nothing_there()
    seat.fire("Stop")
    old = seat.age(5000)
    assert seat.fire(event, env=env, error="authentication_failed") is None and seat.read() == old


def test_a_helper_run_says_nothing_about_an_input_it_does_not_use(seat):
    assert seat.run(b"not json", env=HELPER_ENV) is None


@pytest.mark.parametrize("session", [None, "", 7, "x" * 129, ["one"]])
def test_no_usable_session_id_writes_nothing(seat, session):
    assert seat.fire("Stop", session=session) is None and seat.nothing_there()


# -- a failed turn


def test_a_failed_turn_adds_its_reason_and_moves_no_time(seat):
    seat.fire("Stop")
    old = seat.age(5000)
    before = time.time()
    assert seat.fire("StopFailure", error="rate_limit", error_details=SECRET) is None
    new = seat.read()
    assert {**new, "reason": None} == {**old, "reason": None}
    assert new["reason"]["word"] == "rate_limit" and before <= new["reason"]["at"] <= time.time()
    assert stamp.status(seat.home, time.time())[1].endswith("the last turn failed: rate_limit")


@pytest.mark.parametrize("error", [SECRET, None, {"a": SECRET}, "RATE_LIMIT"])
def test_an_error_that_is_not_in_the_list_is_kept_as_unknown(seat, error):
    seat.fire("Stop")
    seat.fire("StopFailure", error=error)
    assert seat.read()["reason"]["word"] == "unknown" and SECRET not in seat.file.read_text()


def test_a_refresh_after_a_failed_turn_clears_the_reason(seat):
    seat.fire("Stop")
    seat.fire("StopFailure", error="rate_limit")
    seat.fire("PostToolUse")
    assert "reason" not in seat.read()


def test_a_failed_turn_makes_no_stamp_and_no_folder(seat):
    assert seat.fire("StopFailure", error="rate_limit") is None and seat.nothing_there()


def test_a_failed_turn_of_another_session_changes_nothing(seat):
    seat.fire("Stop")
    old = seat.read()
    assert seat.fire("StopFailure", session="two", error="rate_limit") is None and seat.read() == old


@pytest.mark.parametrize("open_up", ["file", "folder", "upper"])
def test_a_failed_turn_does_not_repair_a_stamp_others_could_write(seat, open_up):
    """The store narrows such a file and believes it. A stamp the reader calls stale must stay stale."""
    seat.fire("Stop")
    place = {"file": seat.file, "folder": seat.folder, "upper": seat.folder.parent}[open_up]
    mode = 0o666 if open_up == "file" else 0o777
    place.chmod(mode)
    text = seat.file.read_text()
    assert stamp.status(seat.home, time.time())[0]
    assert seat.fire("StopFailure", error="rate_limit") is None
    assert stamp.status(seat.home, time.time())[0]
    assert seat.file.read_text() == text and stat.S_IMODE(place.stat().st_mode) == mode


@pytest.mark.parametrize("change", [{"written_at": time.time() + 60}, {"cadence_s": 21600}, {"session": "two"}, {"by": "tool"}])
def test_a_reason_is_not_added_to_a_stamp_that_changed_after_the_look(seat, monkeypatch, change):
    """The strict look and the store's read are two reads: what the second one finds must be what the first one saw."""
    seat.fire("Stop")
    seen = seat.read()
    planted = seat.age(0, **{"written_at": seen["written_at"], **change})
    monkeypatch.setattr(stamp, "load", lambda home: (seen, None))
    payload = {"hook_event_name": "StopFailure", "session_id": "one", "error": "rate_limit"}
    assert stamp.record(str(seat.home), payload, SEAT_ENV, time.time()) is False
    assert json.loads(seat.file.read_text()) == planted


# -- what the seat declared


def test_the_loop_marker_of_this_session_gives_state_and_cadence(seat):
    seat.marker()
    seat.fire("Stop")
    d = seat.read()
    assert (d["state"], d["cadence_s"], d["return_by"]) == ("awake", 300, None)


def test_a_declared_wait_is_a_return_time(seat):
    until = int(time.time()) + 3600
    seat.marker(waiting_on={"description": SECRET, "return_by": datetime.fromtimestamp(until, timezone.utc).isoformat()})
    seat.fire("Stop")
    d = seat.read()
    assert (d["state"], d["return_by"]) == ("waiting", until) and SECRET not in seat.file.read_text()


def test_a_marker_of_another_session_is_no_loop(seat):
    seat.marker(owner_session="another")
    seat.fire("Stop")
    assert (seat.read()["state"], seat.read()["cadence_s"]) == ("no_loop", stamp.DEFAULT_CADENCE)


def test_a_marker_without_an_owner_counts(seat):
    seat.marker(owner_session=None)
    seat.fire("Stop")
    assert (seat.read()["state"], seat.read()["cadence_s"]) == ("awake", 300)


@pytest.mark.parametrize("make", [lambda p: p.write_text("{"), lambda p: p.write_text("[]"), lambda p: p.mkdir(),
                                  lambda p: os.mkfifo(p), lambda p: p.symlink_to("/etc/hostname")])
def test_a_marker_that_cannot_be_read_is_awake_at_the_default_cadence(seat, make):
    make(seat.home / "loop-mode.json")
    seat.wake("no schedule")  # not read beside a marker, so nothing is said about it
    assert seat.fire("Stop") is None
    d = seat.read()
    assert (d["state"], d["cadence_s"], d["return_by"]) == ("awake", stamp.DEFAULT_CADENCE, None)


# -- the declared next wake of a seat with no loop: `cadence.morning_wake` in config.json


OUTSIDE = {"woken_by": "outside"}
UNREADABLE = ("ENGRAM seat stamp: `cadence.morning_wake` in config.json cannot be read, so this seat has no declared next "
              "wake. While it is quiet for longer than 30 minutes with no loop, it reads as stale.")


def in_two_hours():
    """A schedule for about two hours from now, and the end of the quiet it gives: that minute and 60 more."""
    wake = datetime.fromtimestamp(int(time.time() + 7200) // 60 * 60, timezone.utc)
    return f"{wake.minute} {wake.hour} * * *", wake.timestamp() + 3600


def test_a_seat_with_a_scheduled_wake_is_quiet_until_60_minutes_after_it(seat):
    cron, until = in_two_hours()
    seat.wake({"cron": cron, "prompt_file": "wake.md"})
    assert seat.fire("Stop") is None
    assert (seat.read()["state"], seat.read()["return_by"]) == ("no_loop", until)


@pytest.mark.parametrize("config", [None, {}, {"cadence": {}}, {"cadence": None}, {"cadence": {"morning_wake": None}}, {"cadence": {"x": 1}}])
def test_a_seat_that_declares_nothing_has_no_quiet_and_nothing_is_said(seat, config):
    if config is not None:
        seat.config.write_text(json.dumps(config))
    assert seat.fire("Stop") is None
    assert (seat.read()["state"], seat.read()["return_by"]) == ("no_loop", None)


def test_a_seat_woken_from_outside_is_quiet_for_36_hours(seat):
    seat.wake(OUTSIDE)
    assert seat.fire("Stop") is None
    d = seat.read()
    assert (d["state"], d["return_by"]) == ("outside", d["written_at"] + 36 * 3600)
    assert stamp.status(seat.home, time.time())[1].startswith("woken from outside, time not declared")


@pytest.mark.parametrize("entry", [{"cron": "2 8 * * *", **OUTSIDE}, {"woken_by": "x"}, {"cron": SECRET}, {}, SECRET, 7, False])
@pytest.mark.parametrize("event", REFRESH)
def test_an_entry_that_cannot_be_read_is_no_entry_and_the_person_is_told_once(seat, event, entry):
    seat.wake(entry)
    assert seat.fire(event) == UNREADABLE
    assert (seat.read()["state"], seat.read()["return_by"]) == ("no_loop", None)
    assert seat.fire(event) is None and seat.fire(event, "two") == UNREADABLE


@pytest.mark.parametrize("make", [lambda p: p.write_text("{" + SECRET), lambda p: p.write_text("[]"), lambda p: p.write_text("7"),
                                  lambda p: p.write_text('{"cadence": "x"}'), lambda p: p.write_text('{"cadence": []}'),
                                  lambda p: p.write_bytes(b"\xff\xfe"), lambda p: p.write_text("[" * 100000), lambda p: p.mkdir(),
                                  lambda p: os.mkfifo(p), lambda p: p.symlink_to(p)])
def test_a_config_that_cannot_be_read_is_no_entry_and_the_person_is_told(seat, make):
    make(seat.config)
    assert seat.fire("Stop") == UNREADABLE
    assert (seat.read()["state"], seat.read()["return_by"]) == ("no_loop", None)


@pytest.mark.parametrize("entry", [OUTSIDE, {"cron": "* * * * *"}, "unreadable"])
def test_a_loop_marker_goes_before_the_declared_wake(seat, entry):
    seat.wake(entry)
    seat.marker()
    assert seat.fire("Stop") is None
    assert (seat.read()["state"], seat.read()["return_by"]) == ("awake", None)


@pytest.mark.parametrize("entry", [OUTSIDE, {"cron": "* * * * *"}, "unreadable"])
def test_the_declared_wake_is_not_read_beside_another_sessions_marker(seat, entry):
    """It may be a loop seat whose new session has not claimed the marker yet. A quiet until tomorrow would hide it."""
    seat.wake(entry)
    seat.marker(owner_session="another")
    assert seat.fire("Stop") is None
    assert (seat.read()["state"], seat.read()["return_by"]) == ("no_loop", None)


def test_a_failure_during_a_declared_quiet_is_named(seat):
    seat.wake(OUTSIDE)
    seat.fire("Stop")
    seat.fire("StopFailure", error="authentication_failed")
    assert stamp.status(seat.home, time.time()) == (False, stamp.NOT_WATCHED + "; the last turn failed: authentication_failed")


def test_a_failed_turn_and_a_helper_say_nothing_about_the_entry(seat):
    seat.wake("unreadable")
    assert seat.fire("Stop", env=HELPER_ENV) is None and seat.fire("StopFailure", error="server_error") is None
    assert not seat.folder.exists()


def test_a_stamp_that_was_not_written_is_said_and_not_the_entry(seat):
    seat.wake("unreadable")
    (seat.home / "state").write_text("in the way")
    assert seat.fire("Stop").startswith("ENGRAM seat stamp: not written")


def test_the_entry_is_said_also_in_a_session_that_was_told_of_a_failed_write(seat):
    seat.wake("unreadable")
    (seat.home / "state").write_text("in the way")
    assert seat.fire("Stop").startswith("ENGRAM seat stamp: not written")
    (seat.home / "state").unlink()
    assert seat.fire("Stop") == UNREADABLE


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux access ACLs")
def test_a_stamp_that_an_acl_opens_to_another_user_is_not_believed(seat):
    seat.fire("Stop")
    everyone = 0xffffffff
    entries = [(0x01, 6, everyone), (0x02, 4, 65534), (0x04, 0, everyone), (0x10, 4, everyone), (0x20, 0, everyone)]
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(seat.file, "system.posix_acl_access", acl)
    except OSError as exc:
        pytest.skip(f"no ACL on this file system: {exc}")
    assert stamp.status(seat.home, time.time()) == (True, "the file is not owner-only")


# -- an input or a disk that does not work


@pytest.mark.parametrize("data", [b"", b"not json", b"[]", b"7", b"null", b"\xff\xfe", b"[" * 100000])
def test_a_bad_input_is_one_visible_line_and_no_stamp(seat, data):
    said = seat.run(data, env={**SEAT_ENV, "CLAUDE_CODE_SESSION_ID": "one"})
    assert said.startswith("ENGRAM seat stamp: not written (the input could not be read)")
    assert seat.run(data, env={**SEAT_ENV, "CLAUDE_CODE_SESSION_ID": "one"}) is None and seat.nothing_there()


def test_an_input_over_the_limit_is_not_used_and_is_said(seat):
    big = {"session_id": "one", "hook_event_name": "Stop", "tool_response": "x" * (16 * 1024 * 1024)}
    assert "the input is too large" in seat.run(big) and seat.nothing_there()


def test_a_large_input_below_the_limit_is_used(seat):
    assert seat.fire("PostToolUse", more="x" * (8 * 1024 * 1024)) is None
    assert seat.file.stat().st_size < 400


def test_an_endless_input_ends(seat):
    """With a memory limit, so that a hook that reads on cannot take the machine with it."""
    def limit():
        resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
    with open("/dev/zero", "rb") as endless:
        done = subprocess.run([sys.executable, str(HOOK)], stdin=endless, capture_output=True, timeout=60, preexec_fn=limit,
                              env={"PATH": os.environ["PATH"], "HOME": str(seat.home), "ENGRAM_HOME": str(seat.home),
                                   "TMPDIR": str(seat.tmp), **SEAT_ENV})
    assert done.returncode == 0 and b"the input is too large" in done.stdout


def block(seat):
    """A plain file where the folder of the state must go: no write can work."""
    (seat.home / "state").write_text("")


@pytest.mark.parametrize("event", REFRESH)
def test_a_failed_write_is_said_after_each_refreshing_event(seat, event):
    block(seat)
    assert "the write failed" in seat.fire(event)


def test_a_failed_write_is_said_once_for_each_session(seat):
    block(seat)
    said = seat.fire("Stop")
    assert said == ("ENGRAM seat stamp: not written (the write failed: unreadable). While this lasts, this seat reads "
                    "as stale.")
    assert seat.fire("PostToolUse") is None
    assert seat.fire("Stop", session="two") == said


def test_each_kind_of_failure_is_said(seat):
    block(seat)
    assert "the write failed" in seat.fire("Stop")
    named = {**SEAT_ENV, "CLAUDE_CODE_SESSION_ID": "one"}
    assert "the input could not be read" in seat.run(b"{", env=named)
    assert "the input is too large" in seat.run(b" " * (16 * 1024 * 1024 + 1), env=named)


BROKEN = {"cannot be read": b"{", "too large": b" " * (16 * 1024 * 1024 + 1)}


@pytest.mark.parametrize("kind", [*BROKEN, "not start"])
def test_a_failure_before_the_input_is_known_is_said_once_for_each_session(seat, kind):
    """The input may be what fails, so the session comes from the environment."""
    home = {"ENGRAM_RUNTIME_DIR": str(HOOK.parents[4])} if kind == "not start" else {}  # a folder without the modules
    def said(**env):
        return seat.run(BROKEN.get(kind, b"{}"), env={**SEAT_ENV, **home, **env})
    first = said(CLAUDE_CODE_SESSION_ID="one")
    assert "not written" in first
    assert said(CLAUDE_CODE_SESSION_ID="one") is None
    assert said(CLAUDE_CODE_SESSION_ID="two") == first
    assert said() == said() == first  # no session is named: never silent


def test_a_failure_is_said_for_each_data_directory(tmp_path):
    seats = []
    for name in "ab":
        (tmp_path / name).mkdir()
        seats.append(Seat(tmp_path / name))
        seats[-1].tmp = tmp_path / "a" / "tmp"
        block(seats[-1])
    assert seats[0].fire("Stop") and seats[0].fire("Stop") is None and seats[1].fire("Stop")


def test_a_closed_output_does_not_fail_the_turn(seat):
    block(seat)
    out, end = os.pipe()
    os.close(out)
    try:
        done = subprocess.run([sys.executable, str(HOOK)], input=b'{"hook_event_name": "Stop", "session_id": "one"}', stdout=end,
                              stderr=subprocess.PIPE, timeout=60,
                              env={"PATH": os.environ["PATH"], "ENGRAM_HOME": str(seat.home), "TMPDIR": str(seat.tmp), **SEAT_ENV})
    finally:
        os.close(end)
    assert done.returncode == 0 and b"Traceback" not in done.stderr


def test_a_reason_that_cannot_be_written_is_left_to_the_next_event_to_say(seat):
    """The write itself fails: no file may grow past 4 bytes, which `tempfile` needs to find its folder for the note.
    Claude Code throws away what a StopFailure hook prints, so that run must not count as having told the person."""
    seat.fire("Stop")
    def run(event):
        payload = {"hook_event_name": event, "session_id": "one", "error": "rate_limit"}
        done = subprocess.run([sys.executable, "-B", str(HOOK)], input=json.dumps(payload).encode(), capture_output=True,
                              timeout=60, env={"PATH": os.environ["PATH"], "ENGRAM_HOME": str(seat.home), "TMPDIR": str(seat.tmp),
                                               **SEAT_ENV, "CLAUDE_CODE_SESSION_ID": "one"},
                              preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (4, 4)))
        assert done.returncode == 0
        return done.stdout
    assert run("StopFailure") == b"" and "reason" not in seat.read()
    assert b"not written (the write failed" in run("Stop")
    assert run("Stop") == b""


@pytest.mark.parametrize("named", [{}, {"CLAUDE_CODE_SESSION_ID": ""}])
def test_a_failed_write_is_said_every_time_when_the_environment_names_no_session(seat, named):
    block(seat)
    payload = {"hook_event_name": "Stop", "session_id": "one"}
    said = seat.run(payload, env={**SEAT_ENV, **named})
    assert said and seat.run(payload, env={**SEAT_ENV, **named}) == said


@pytest.mark.parametrize("event", [*REFRESH, "StopFailure"])
@pytest.mark.parametrize("env, session", [(HELPER_ENV, "one"), (SEAT_ENV, None), (SEAT_ENV, "x" * 129)])
def test_a_run_that_may_not_write_does_not_look_at_the_disk(seat, monkeypatch, env, session, event):
    def looked(*args):
        raise AssertionError("looked at the disk")
    monkeypatch.setattr(stamp, "load", looked)
    monkeypatch.setattr(stamp, "_marker", looked)
    assert stamp.record(str(seat.home), {"hook_event_name": event, "session_id": session}, env, time.time()) is False


def test_a_failure_that_cannot_be_noted_is_said_every_time(seat):
    block(seat)
    seat.tmp.rmdir()
    env = {**SEAT_ENV, "CLAUDE_CODE_SESSION_ID": "one", "TMPDIR": "/proc/none", "TEMP": "/proc/none", "TMP": "/proc/none"}
    code = ("import runpy, sys, tempfile; tempfile.tempdir = '/proc/none'; sys.argv = [sys.argv[1]]; "
            "runpy.run_path(sys.argv[0], run_name='__main__')")
    for _ in range(2):
        done = subprocess.run([sys.executable, "-c", code, str(HOOK)], capture_output=True, timeout=60,
                              input=b'{"hook_event_name": "Stop", "session_id": "one"}',
                              env={"PATH": os.environ["PATH"], "HOME": str(seat.home), "ENGRAM_HOME": str(seat.home), **env})
        assert done.returncode == 0 and b"not written" in done.stdout


def test_the_note_of_a_failure_does_not_follow_a_link(seat):
    block(seat)
    seat.fire("Stop")
    note, = seat.tmp.iterdir()
    target = seat.home / "target"
    note.unlink()
    note.symlink_to(target)
    seat.fire("Stop")
    assert not target.exists()


def test_a_busy_store_is_no_failure(seat):
    import fcntl
    seat.fire("Stop")
    old = seat.age(100)
    lock, = [p for p in seat.folder.iterdir() if p != seat.file]
    with open(lock, "r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert seat.fire("PostToolUse") is None
        assert seat.read() == old
    seat.fire("PostToolUse")
    assert seat.read() != old


@pytest.mark.parametrize("text", ["{", "x" * 5000, "[]"])
def test_a_refresh_replaces_a_stamp_that_is_not_usable(seat, text):
    seat.fire("Stop")
    seat.file.write_text(text)
    assert seat.fire("Stop") is None and not stamp.status(seat.home, time.time())[0]


def test_a_home_that_is_not_there_is_said_and_not_made(seat):
    gone = str(seat.home / "gone")
    assert "the write failed" in seat.fire("Stop", env={**SEAT_ENV, "ENGRAM_HOME": gone})
    assert not os.path.exists(gone)


def test_a_relative_home_is_left_to_the_shared_refusal_on_stderr(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path), **SEAT_ENV, "ENGRAM_HOME": "here"}
    done = subprocess.run([sys.executable, str(HOOK)], input=b'{"hook_event_name": "Stop", "session_id": "one"}',
                          capture_output=True, env=env, cwd=tmp_path, timeout=60)
    assert (done.returncode, done.stdout) == (0, b"") and done.stderr.count(b"\n") == 1
    assert list(tmp_path.iterdir()) == []


def test_many_hooks_at_once_leave_one_good_stamp_and_say_nothing(seat):
    seat.fire("Stop")
    env = {"PATH": os.environ["PATH"], "HOME": str(seat.home), "ENGRAM_HOME": str(seat.home), "TMPDIR": str(seat.tmp), **SEAT_ENV}
    runs = [subprocess.Popen([sys.executable, str(HOOK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) for _ in range(12)]
    for run in runs:
        run.stdin.write(b'{"hook_event_name": "PostToolUse", "session_id": "one"}')
        run.stdin.close()
    assert [(run.stdout.read(), run.wait(60)) for run in runs] == [(b"", 0)] * 12
    assert seat.read()["by"] == "tool"


# -- the command for a fallback, and what ships


def ask(*args):
    done = subprocess.run([sys.executable, "-I", str(SRC / "engram_seat_stamp.py"), *args], capture_output=True, text=True,
                          timeout=60)
    return done.returncode, done.stdout


def test_the_command_says_fresh_or_stale_with_its_exit_code(seat):
    assert ask(str(seat.home)) == (1, "STALE: no stamp\n")
    seat.fire("Stop")
    assert ask(str(seat.home)) == (0, "fresh: no_loop\n")
    seat.age(7200)
    assert ask(str(seat.home)) == (1, "STALE: no finished turn or tool call from the seat session for 120 minutes; "
                                      "no loop was declared\n")
    assert ask()[0] == ask("--help")[0] == ask("a", "b")[0] == 2
