"""Contract tests for #4766: who may write the seat stamp, on which event, and what goes in.

Written before the implementation. `next_stamp` is pure: it gets the old stamp, the event's input, the hook's
environment and the clock, and returns the new stamp, or None for "write nothing".
"""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

import engram_seat_stamp as s

T = 1_800_000_000.0
SEAT = {"CLAUDE_CODE_SESSION_ATTENDED": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}
HELPER = {"CLAUDE_CODE_SESSION_ATTENDED": "0", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
REFRESH = {"Stop": "stop", "PostToolUse": "tool", "PostToolUseFailure": "tool"}
WRITERS = [*REFRESH, "StopFailure"]


def step(event, old=None, env=SEAT, now=T, session="main-1", **more):
    return s.next_stamp(old, {"hook_event_name": event, "session_id": session, **more}, env, now, cadence_s=300)


def stamp(now=T, session="main-1"):
    made = step("Stop", now=now, session=session)
    assert made is not None and s.judge(made, now) == (False, "awake")
    return made


# -- what refreshes ---------------------------------------------------------------
@pytest.mark.parametrize("event, by", REFRESH.items())
def test_model_output_refreshes_and_says_which_kind(event, by):
    new = step(event, stamp(T), now=T + 50)
    assert (new["written_at"], new["by"], new["session"]) == (T + 50, by, "main-1")


@pytest.mark.parametrize("event", ["SessionStart", "UserPromptSubmit", "Notification", "PreToolUse", "SubagentStop",
                                   "SessionEnd", "PreCompact", "stop", "", None, 7, ["Stop"]])
def test_no_other_event_writes(event):
    assert step(event, stamp(T), now=T + 50) is None
    assert step(event) is None


# -- rule 1: only the seat's own session --------------------------------------------
@pytest.mark.parametrize("event", WRITERS)
@pytest.mark.parametrize("age", [10, 90_000])
def test_a_helper_run_writes_nothing(event, age):
    assert step(event, stamp(T), env=HELPER, now=T + age, session="helper", error="authentication_failed") is None
    assert step(event, None, env=HELPER, session="helper", error="authentication_failed") is None


def test_a_helper_that_names_the_seats_own_session_writes_nothing():
    assert step("Stop", stamp(T), env=HELPER, now=T + 10) is None


@pytest.mark.parametrize("event", WRITERS)
@pytest.mark.parametrize("env", [
    {}, {"CLAUDE_CODE_SESSION_ATTENDED": "1"}, {"CLAUDE_CODE_ENTRYPOINT": "cli"},
    *[{**SEAT, "CLAUDE_CODE_SESSION_ATTENDED": v} for v in ("0", "true", "", "1 ", "01")],
    *[{**SEAT, "CLAUDE_CODE_ENTRYPOINT": v} for v in ("sdk-cli", "CLI", "cli ", "", "claude-desktop")]])
def test_a_missing_or_near_value_writes_nothing_so_the_alarm_sounds(event, env):
    old = stamp(T)
    assert step(event, old, env=env, now=T + 700, error="rate_limit") is None
    assert s.judge(old, T + 700)[0] is True


@pytest.mark.parametrize("event", WRITERS)
@pytest.mark.parametrize("session", [None, "", 7, ["main-1"], "x" * 129])
def test_no_usable_session_id_writes_nothing(event, session):
    assert step(event, stamp(T), session=session, now=T + 9, error="rate_limit") is None


def test_a_session_id_of_128_characters_is_usable():
    assert step("Stop", session="x" * 128)["session"] == "x" * 128


# -- rule 2: another main session may take over ----------------------------------------
@pytest.mark.parametrize("age", [10, 90_000])
@pytest.mark.parametrize("event", REFRESH)
def test_a_new_main_session_takes_over_a_fresh_or_a_stale_stamp(event, age):
    new = step(event, stamp(T), now=T + age, session="after-clear")
    assert new["session"] == "after-clear" and new["written_at"] == T + age


# -- a failed turn ------------------------------------------------------------------------
def test_a_failed_turn_adds_its_reason_and_moves_no_time():
    old = stamp(T)
    new = step("StopFailure", old, now=T + 500, error="rate_limit")
    assert new["written_at"] == T and new["by"] == "stop"
    assert new["reason"] == {"word": "rate_limit", "at": T + 500}
    assert s.judge(new, T + 600)[0] is False and s.judge(new, T + 601)[0] is True
    assert "rate_limit" in s.judge(new, T + 601)[1]
    assert s.judge(new, T + 600) == (False, "awake; the last turn failed: rate_limit")


def test_a_failed_turn_makes_no_stamp():
    assert step("StopFailure", None, error="rate_limit") is None


def test_a_failed_turn_of_another_main_session_leaves_the_stamp_alone():
    assert step("StopFailure", stamp(T), now=T + 5, session="other", error="rate_limit") is None


@pytest.mark.parametrize("error", ["Your key sk-secret is wrong", "RATE_LIMIT", "", None, 7, {"type": "rate_limit"}, "x" * 9999])
def test_an_unknown_error_is_the_word_unknown_never_its_text(error):
    new = step("StopFailure", stamp(T), now=T + 5, error=error)
    assert new["reason"]["word"] == "unknown"
    assert "sk-secret" not in json.dumps(new) + s.judge(new, T + 9999)[1]


@pytest.mark.parametrize("event", REFRESH)
def test_a_refresh_makes_the_old_reason_go_away(event):
    failed = step("StopFailure", stamp(T), now=T + 5, error="rate_limit")
    new = step(event, failed, now=T + 10)
    assert "rate_limit" not in json.dumps(new) + s.judge(new, T + 9999)[1]


def test_the_reader_does_not_show_a_reason_older_than_the_last_refresh():
    old = {**stamp(T), "reason": {"word": "rate_limit", "at": T - 1}}
    assert s.judge(old, T + 9999)[0] is True and "rate_limit" not in s.judge(old, T + 9999)[1]


# -- nothing else of the input is kept ---------------------------------------------------------
@pytest.mark.parametrize("event", WRITERS)
def test_no_other_input_reaches_the_stamp(event):
    secret = "SECRET-41"
    new = step(event, stamp(T), now=T + 5, tool_name=secret, tool_input={"command": secret}, tool_response=secret,
               transcript_path=secret, cwd=secret, last_assistant_message=secret, error=secret)
    assert new is not None and secret not in json.dumps(new)
    assert set(new) <= {"v", "state", "written_at", "cadence_s", "return_by", "by", "session", "reason"}


@pytest.mark.parametrize("old", [None, 7, "x", [], {}, {"v": 99}, {"written_at": "now"}])
def test_an_unusable_old_stamp_is_replaced_by_a_refresh_and_not_touched_by_a_failure(old):
    assert s.judge(step("Stop", old), T) == (False, "awake")
    assert step("StopFailure", old, error="rate_limit") is None


def test_the_notice_says_what_was_seen_and_never_dead():
    stale, why = s.judge(stamp(T), T + 1260)
    assert stale and "no finished turn or tool call from the seat session for 21 minutes" in why
    assert "dead" not in why


# -- the reader, and the writer that refuses what the reader would not believe ------------------------
@pytest.mark.parametrize("wrong", [
    {"v": 2}, {"v": None}, {"state": "alive"}, {"state": ["awake"]}, {"written_at": None}, {"written_at": "now"},
    {"written_at": True}, {"written_at": float("nan")}, {"written_at": 10**400}, {"cadence_s": 0}, {"cadence_s": -5},
    {"cadence_s": True}, {"cadence_s": None}, {"cadence_s": 6 * 3600 + 1}, {"cadence_s": float("inf")},
    {"by": None}, {"by": "wake"}, {"by": ["stop"]}, {"session": None}, {"session": ""}, {"session": "x" * 129},
    {"return_by": T + 9}, {"state": "asleep"}, {"state": "asleep", "return_by": True}, {"state": "asleep", "return_by": T - 1},
    {"state": "waiting", "return_by": T + 36 * 3600 + 1}, {"state": "asleep", "return_by": float("nan")}])
def test_one_wrong_field_makes_the_stamp_malformed(wrong):
    stale, why = s.judge({**stamp(T), **wrong}, T)
    assert stale is True and why.startswith("malformed: ")


@pytest.mark.parametrize("asked", [{"cadence_s": 0}, {"cadence_s": 6 * 3600 + 1}, {"state": "alive"}, {"state": "asleep"},
                                   {"return_by": T + 5}, {"state": "asleep", "return_by": T + 36 * 3600 + 1}])
def test_a_stamp_the_reader_would_not_believe_is_not_written(asked):
    payload = {"hook_event_name": "Stop", "session_id": "main-1"}
    assert s.next_stamp(stamp(T - 5), payload, SEAT, T, **{"cadence_s": 300, **asked}) is None


def test_the_alarm_can_be_off_for_48_hours_at_most():
    longest = {**stamp(T), "state": "asleep", "cadence_s": 6 * 3600, "return_by": T + 36 * 3600}
    assert s.judge(longest, T + 48 * 3600) == (False, "asleep")
    assert s.judge(longest, T + 48 * 3600 + 1)[0] is True


def test_a_stamp_from_the_future_is_believed_for_two_minutes_only():
    assert s.judge(stamp(T), T - 120) == (False, "awake")
    assert s.judge(stamp(T), T - 121) == (True, "written in the future")


@pytest.mark.parametrize("state", ["asleep", "waiting"])
def test_declared_quiet_is_judged_from_the_return_time_and_counted_from_the_last_refresh(state):
    quiet = {**stamp(T), "state": state, "return_by": T + 3600}
    assert s.judge(quiet, T + 4200) == (False, state)
    stale, why = s.judge(quiet, T + 4260)
    assert stale and "for 71 minutes" in why and f"it had said {state}" in why


@pytest.mark.parametrize("word", ["Your key sk-secret is wrong", None, 7, ["rate_limit"]])
def test_the_reader_never_repeats_a_word_that_is_not_in_the_list(word):
    why = s.judge({**stamp(T), "reason": {"word": word, "at": T + 1}}, T + 9999)[1]
    assert why.endswith("the last turn failed: unknown")


# -- what was declared --------------------------------------------------------------------------------
def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def told(marker, now=T, **more):
    d = s.declared(marker, now, **more)
    return d["state"], d["cadence_s"], d["return_by"]


def test_a_loop_marker_gives_the_cadence_and_the_wait():
    assert told({"cadence_seconds": 300}) == ("awake", 300, None)
    assert told({"cadence_seconds": 300, "waiting_on": None}) == ("awake", 300, None)
    assert told({"cadence_seconds": 300, "waiting_on": {"description": "a run", "return_by": iso(T + 3600)}}) == ("waiting", 300, T + 3600)


@pytest.mark.parametrize("by", [iso(T), iso(T - 60), "soon", "", None, 7, ["x"]])
def test_a_wait_that_is_over_or_unreadable_is_no_wait(by):
    assert told({"cadence_seconds": 300, "waiting_on": {"description": "a run", "return_by": by}}) == ("awake", 300, None)


@pytest.mark.parametrize("what", [{}, {"description": None}, {"description": " "}, {"description": 7}])
def test_a_wait_with_no_description_is_no_wait_as_for_the_loop(what):
    assert told({"cadence_seconds": 300, "waiting_on": {"return_by": iso(T + 60), **what}}) == ("awake", 300, None)


def test_a_wait_without_a_zone_is_utc_as_for_the_loop(monkeypatch, request):
    request.addfinalizer(lambda: (monkeypatch.undo(), time.tzset()))  # in this order, or the zone stays
    monkeypatch.setenv("TZ", "XYZ-5")  # not UTC, whatever the host has
    time.tzset()
    waiting = {"description": "a run", "return_by": iso(T + 3600).rstrip("Z")}
    assert told({"cadence_seconds": 300, "waiting_on": waiting}) == ("waiting", 300, T + 3600)
    assert s.iso_seconds(iso(T)) == T and s.iso_seconds(iso(T).rstrip("Z")) is None
    east = {**waiting, "return_by": datetime.fromtimestamp(T + 3600, timezone(timedelta(hours=2))).isoformat()}
    assert told({"cadence_seconds": 300, "waiting_on": east}) == ("waiting", 300, T + 3600)


def test_a_wait_beyond_the_longest_quiet_is_cut_to_it():
    longest = ("waiting", 300, T + 36 * 3600)
    assert told({"cadence_seconds": 300, "waiting_on": {"description": "a run", "return_by": iso(T + 40 * 3600)}}) == longest
    assert told({"cadence_seconds": 300, "waiting_on": {"description": "a run", "return_by": "9999-12-31T23:59:59-23:59"}}) == longest


@pytest.mark.parametrize("cadence, used", [(None, 900), ("300", 900), (True, 900), (0, 900), (-1, 900), (float("nan"), 900),
                                           (6 * 3600, 6 * 3600), (6 * 3600 + 1, 6 * 3600)])
def test_an_unusable_cadence_is_the_default_and_a_long_one_is_cut(cadence, used):
    assert told({"cadence_seconds": cadence}) == ("awake", used, None)


def test_a_marker_that_cannot_be_read_is_a_loop_at_the_default_cadence():
    assert told({}) == ("awake", 900, None)
    assert told({"waiting_on": "x"}, quiet_until=T + 60) == ("awake", 900, None)


def test_without_a_loop_the_given_return_time_is_kept_and_never_called_sleep():
    assert told(None, quiet_until=T + 3600) == ("no_loop", 900, T + 3600)
    assert told(None, quiet_until=T + 90 * 3600) == ("no_loop", 900, T + 36 * 3600)


@pytest.mark.parametrize("until", [None, T, T - 1, "x", True, float("nan")])
def test_without_a_loop_and_a_usable_return_time_the_stamp_just_ages(until):
    assert told(None, quiet_until=until) == ("no_loop", 900, None)
    made = s.next_stamp(None, {"hook_event_name": "Stop", "session_id": "main-1"}, SEAT, T, **s.declared(None, T, until))
    assert s.judge(made, T + 1800) == (False, "no_loop")
    stale, why = s.judge(made, T + 1801)
    assert stale and why.endswith("for 30 minutes; no loop was declared")


def test_the_notice_after_a_declared_return_time_without_a_loop():
    made = s.next_stamp(None, {"hook_event_name": "Stop", "session_id": "main-1"}, SEAT, T, **s.declared(None, T, T + 3600))
    assert s.judge(made, T + 5400)[0] is False
    stale, why = s.judge(made, T + 5401)
    assert stale and why.endswith("for 90 minutes; no loop was declared; the declared return time has passed")


@pytest.mark.parametrize("marker", [None, {}, {"cadence_seconds": 300}, {"cadence_seconds": 10**9, "waiting_on": {"description": "a run", "return_by": iso(T + 10**7)}}])
@pytest.mark.parametrize("until", [None, T + 5, T + 10**8])
def test_whatever_was_declared_a_refresh_is_always_written(marker, until):
    made = s.next_stamp(None, {"hook_event_name": "Stop", "session_id": "main-1"}, SEAT, T, **s.declared(marker, T, until))
    assert made is not None and s.judge(made, T)[0] is False
