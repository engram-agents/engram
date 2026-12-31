"""The declared next wake of a seat (#4766, PR 2): `cadence.morning_wake` in config.json (#5146) -> a quiet time."""
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import engram_seat_stamp as s

HOUR = 3600


@pytest.fixture(autouse=True)
def zone(monkeypatch, request):
    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    use("America/New_York")
    yield use
    monkeypatch.undo()
    time.tzset()


def at(*when):
    return datetime(*when).timestamp()


# With its zone named: this line runs at import, before the fixture sets the zone, and CI runs in UTC.
NOW = datetime(2027, 1, 13, 22, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()  # a Wednesday


@pytest.mark.parametrize("cron, when", [
    ("2 8 * * *", (2027, 1, 14, 8, 2)),
    ("  2   8 * * *  ", (2027, 1, 14, 8, 2)),
    ("5 22 * * *", (2027, 1, 13, 22, 5)),
    ("0 22 * * *", (2027, 1, 14, 22, 0)),  # the minute itself has begun: the next one
    ("*/20 * * * *", (2027, 1, 13, 22, 20)),
    ("0-59/20 22 * * *", (2027, 1, 13, 22, 20)),
    ("0 8 15 * *", (2027, 1, 15, 8, 0)),  # 34 hours ahead, on the third day
    ("10-30/10 6-9 * * *", (2027, 1, 14, 6, 10)),
    ("45,15 7,6 * * *", (2027, 1, 14, 6, 15)),
    ("0 8 14 1 *", (2027, 1, 14, 8, 0)),
    ("0 8 * * 4", (2027, 1, 14, 8, 0)),
    ("0 8 15 * 4", (2027, 1, 14, 8, 0)),  # both days restricted: either is enough
    ("0 8 14 * 0", (2027, 1, 14, 8, 0)),
    ("0 8 */2 * 4", (2027, 1, 14, 8, 0)),  # a step restricts too: client 2.1.358 answers so
    ("0 8 14 * */6", (2027, 1, 14, 8, 0)),
    ("0 8 * 1 1-5", (2027, 1, 14, 8, 0)),
])
def test_the_next_moment_of_a_schedule(cron, when):
    assert s.next_wake(cron, NOW) == at(*when)


@pytest.mark.parametrize("day", ["0", "7", "0-0", "5-7"])
def test_sunday_has_two_numbers(day):
    assert s.next_wake("0 8 * * " + day, at(2027, 1, 16, 22, 0)) == at(2027, 1, 17, 8, 0)


@pytest.mark.parametrize("cron", ["0 20 15 * *", "0 8 * * 1", "0 8 1 * *", "0 8 * 6 *", "0 8 30 2 *"])
def test_a_wake_beyond_the_longest_quiet_is_the_longest_quiet(cron):
    assert s.next_wake(cron, NOW) == NOW + s.MAX_QUIET


@pytest.mark.parametrize("cron", [
    None, 5, True, [], "", " ", "8", "2 8 * *", "2 8 * * * *", "60 8 * * *", "2 24 * * *", "2 8 0 * *", "2 8 32 * *", "2 8 * 0 *",
    "2 8 * 13 *", "2 8 * * 8", "-1 8 * * *", "2 8-6 * * *", "*/0 8 * * *", "2 8 * * MON", "@daily", "2, 8 * * *", ",2 8 * * *",
    "2 8/ * * *", "2 /8 * * *", "1-2-3 8 * * *", "1/2/3 8 * * *", "7/20 8 * * *", "+2 8 * * *", "2.0 8 * * *", "\u0662 8 * * *", "1_0 8 * * *",
    "2 8 * * *" + " " * 300, "0," * 200 + "0 8 * * *"])
def test_a_schedule_that_cannot_be_read(cron):
    assert s.next_wake(cron, NOW) is None


def test_the_schedule_is_in_the_clock_of_the_seat(zone):
    zone("Asia/Tokyo")
    now = at(2027, 1, 14, 7, 0)
    assert s.next_wake("2 8 * * *", now) == now + 62 * 60


@pytest.mark.parametrize("before, hours", [((2027, 3, 13, 22, 0), 9), ((2027, 11, 6, 22, 0), 11)])
def test_the_night_in_which_the_clock_changes(before, hours):
    assert s.next_wake("0 8 * * *", at(*before)) == at(*before) + hours * HOUR


OUTSIDE = {"woken_by": "outside"}


@pytest.mark.parametrize("entry, quiet, bad", [
    (None, None, False),
    ({"cron": "2 8 * * *"}, (2027, 1, 14, 9, 2), False),
    ({"cron": "2 8 * * *", "prompt_file": "wake.md"}, (2027, 1, 14, 9, 2), False),
    ({"cron": "2 8 * *", "prompt_file": "wake.md"}, None, True),
    ({"cron": "2 8 * * *", "woken_by": "outside"}, None, True),
    ({"prompt_file": "wake.md", "woken_by": "outside"}, None, True),
    ({"woken_by": "inside"}, None, True),
    ({"woken_by": "inside", "note": "x"}, None, True),
    ({"woken_by": None}, None, True),
    ({"woken_by": ["outside"]}, None, True),
    ({"prompt_file": "wake.md"}, None, True),
    ({}, None, True), ([], None, True), ("2 8 * * *", None, True), (0, None, True), (False, None, True),
])
def test_what_an_entry_declares(entry, quiet, bad):
    """The wake can come late, so the quiet lasts 60 minutes longer. What cannot be read is no declaration, and is said."""
    assert s.declared_wake(entry, NOW) == ("no_loop", at(*quiet) if quiet else None, bad)


def test_a_seat_woken_from_outside_is_quiet_for_the_longest_quiet_and_says_that_no_time_is_known():
    assert s.declared_wake(OUTSIDE, NOW) == ("outside", NOW + 36 * HOUR, False)


@pytest.mark.parametrize("cron", ["30 9 15 * *", "0 8 1 * *"])
def test_wake_and_margin_together_stay_within_the_longest_quiet(cron):
    assert s.declared_wake({"cron": cron}, NOW) == ("no_loop", NOW + 36 * HOUR, False)


def written(entry):
    env = {"CLAUDE_CODE_SESSION_ATTENDED": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}
    state, until, _ = s.declared_wake(entry, NOW)
    return s.next_stamp(None, {"hook_event_name": "Stop", "session_id": "one"}, env, NOW, **s.declared(None, NOW, until, state))


def test_the_reader_says_what_it_does_not_watch_for_a_seat_woken_from_outside():
    made, end = written(OUTSIDE), NOW + 36 * HOUR + 30 * 60
    for now in (NOW, end):
        assert s.judge(made, now) == (False, "woken from outside, time not declared: this stamp does not watch the seat overnight, and a "
                                             "missed wake shows at the waker, or at the morning roll when the waker is a person")
    stale, why = s.judge(made, end + 1)
    assert stale and why.endswith("for 2190 minutes; it is woken from outside and declared no time; the longest quiet has passed")


def test_the_reader_after_a_scheduled_wake_that_did_not_come():
    made, end = written({"cron": "2 8 * * *"}), at(2027, 1, 14, 9, 32)
    assert s.judge(made, end) == (False, "no_loop")
    stale, why = s.judge(made, end + 1)
    assert stale and why.endswith("; no loop was declared; the declared return time has passed")


@pytest.mark.parametrize("until", [None, "x", NOW - 1, NOW + 37 * HOUR])
def test_an_outside_stamp_needs_a_usable_end(until):
    assert s.problem({**written(OUTSIDE), "return_by": until}) is not None


def test_a_key_of_neither_form_does_not_make_the_entry_unreadable():
    now = time.time()
    assert s.declared_wake({**OUTSIDE, "note": "x"}, now) == s.declared_wake(OUTSIDE, now)
    schedule = {"cron": "2 8 * * *"}
    for extra in ({"note": "x"}, {"prompt_file": "wake.md"}):
        found = s.declared_wake({**schedule, **extra}, now)
        assert found == s.declared_wake(schedule, now) and found[1] is not None and found[2] is False
