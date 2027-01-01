"""The Codex wake bridge and a thread in system error (issue #5609).

Codex marks a thread `systemError` when a turn ends with an error (a usage
limit, for example), and only the start of the next turn clears that mark. The
bridge used to wait for `idle`, so each side waited for the other.

`FakeCodex` below keeps threads and turns the way the app-server does: a turn
that fails puts its thread in `systemError`, a started turn makes it `active`,
a turn that ends well makes it `idle`. The tests drive it by the clock, and the
bridge's state goes through JSON between cycles, as it does on disk.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "src" / "engram" / "tools" / "codex-umwelt-wake.py"

spec = importlib.util.spec_from_file_location("codex_umwelt_wake_5609", MODULE_PATH)
assert spec and spec.loader
wake = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = wake
spec.loader.exec_module(wake)

T0 = 1_800_000_000
USAGE_LIMIT = {"message": "text that must not be shown", "codexErrorInfo": "usageLimitExceeded"}


class FakeCodex:
    def __init__(self):
        self.threads = {}
        self.started = []  # (thread_id, params) of each accepted turn/start
        self.reject_start = None
        self.turn_reads = 0
        self._serial = 0

    # -- what a person or the model does ---------------------------------
    def add_thread(self, thread_id, status="idle"):
        self.threads[thread_id] = {"status": status, "turns": []}

    def _open_turn(self, thread_id, client_id):
        self._serial += 1
        turn = {
            "id": f"turn-{self._serial}",
            "status": "inProgress",
            "error": None,
            "completedAt": None,
            "items": [{"type": "userMessage", "clientId": client_id, "content": []}],
        }
        self.threads[thread_id]["turns"].append(turn)
        self.threads[thread_id]["status"] = "active"
        return turn

    def end_turn(self, thread_id, status, error=None):
        turn = self.threads[thread_id]["turns"][-1]
        turn.update(status=status, error=error, completedAt=1)
        self.threads[thread_id]["status"] = "systemError" if error else "idle"

    def fail(self, thread_id):
        self.end_turn(thread_id, "failed", USAGE_LIMIT)

    def person_types(self, thread_id, *, fails=False):
        self._open_turn(thread_id, None)
        if fails:
            self.fail(thread_id)
        else:
            self.end_turn(thread_id, "completed")

    # -- the RPC surface the bridge uses ---------------------------------
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def initialize(self):
        return None

    def recv_notification(self, _timeout):
        raise TimeoutError("no notifications queued")

    def call(self, method, params):
        thread = self.threads.get(params["threadId"])
        if thread is None:
            raise wake.RpcError("unknown thread")
        if method == "thread/read":
            turns = []
            if params["includeTurns"]:
                self.turn_reads += 1
                turns = copy.deepcopy(thread["turns"])
            return {"thread": {"status": {"type": thread["status"]}, "turns": turns}}
        if method == "turn/start":
            if self.reject_start:
                raise wake.RpcError(self.reject_start)
            assert thread["status"] != "active", "the bridge started a turn beside a running one"
            turn = self._open_turn(params["threadId"], params["clientUserMessageId"])
            self.started.append((params["threadId"], params))
            return {"turn": {"id": turn["id"], "status": "inProgress"}}
        if method == "turn/steer":
            turn = thread["turns"][-1]
            assert turn["id"] == params["expectedTurnId"]
            turn["items"].append(
                {"type": "userMessage", "clientId": params["clientUserMessageId"], "content": []}
            )
            return {"turn": {"id": turn["id"]}}
        raise AssertionError(f"unexpected method {method!r}")


class Seat:
    """One bridge: its saved state, its clock and its log."""

    def __init__(self, tmp_path, monkeypatch, codex):
        self.codex = codex
        self.now = T0
        self.state = wake.default_state()
        self.sessions = tmp_path / "sessions"
        self.sessions.mkdir()
        self.log_path = tmp_path / "watcher.log"
        self.logger = wake.Logger(self.log_path, stdout=False)
        monkeypatch.setattr(wake, "_now", lambda: self.now)

    def session(self, thread_id, started_at):
        (self.sessions / f"{thread_id}.json").write_text(json.dumps({
            "session_id": thread_id,
            "transcript_path": f"/home/agent-alice/.codex/sessions/{thread_id}.jsonl",
            "role": "interactive",
            "started_at": started_at,
        }))

    def cycle(self, **hooks):
        self.state = wake.normalize_state(json.loads(json.dumps(self.state)))
        return wake.attempt_delivery(
            self.state,
            app_server="ws://127.0.0.1:4500",
            sessions_dir=self.sessions,
            thread_override=None,
            logger=self.logger,
            transport_resolver=lambda _app: wake.TransportTarget(kind="websocket", value="ws://127.0.0.1:4500"),
            rpc_opener=lambda _transport: self.codex,
            **hooks,
        )

    def queued(self):
        return [event["id"] for event in self.state["queue"]]

    def log(self):
        return self.log_path.read_text() if self.log_path.exists() else ""


def _event(ref, kind="message"):
    return {
        "id": f"umwelt-crossing:place_square:{ref}",
        "kind": kind,
        "source": "umwelt",
        "place_id": "place_square",
        "sender": "sol",
        "crossing_ref": ref,
        "prompt_token": wake.stable_hash(ref, 12),
    }


def _notice(thread_id):
    return {
        "id": "codex-collab-completed:1",
        "kind": "child-completed",
        "source": "codex",
        "target_thread_id": thread_id,
        "terminal_agent_count": 1,
        "status_summary": "completed=1",
    }


@pytest.fixture
def seat(tmp_path, monkeypatch):
    codex = FakeCodex()
    codex.add_thread("thread-1")
    seat = Seat(tmp_path, monkeypatch, codex)
    seat.session("thread-1", "2026-12-30T10:00:00+00:00")
    return seat


# (a) delivered without a person typing ----------------------------------


def test_message_reaches_a_thread_in_system_error_once_turns_work_again(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]

    assert seat.cycle().status == "waiting_after_error"
    seat.now += wake.ERROR_RETRY_FIRST_S - 1
    assert seat.cycle().status == "waiting_after_error"
    assert seat.codex.started == []

    seat.now += 1
    assert seat.cycle().status == "delivered"
    assert [thread for thread, _ in seat.codex.started] == ["thread-1"]
    seat.codex.end_turn("thread-1", "completed")

    assert seat.cycle().status == "idle"
    assert seat.queued() == []
    assert seat.state["error_wait"] is None
    assert len(seat.codex.started) == 1


def test_an_older_idle_thread_does_not_get_the_message(seat):
    seat.codex.add_thread("thread-0")
    seat.session("thread-0", "2026-12-29T10:00:00+00:00")
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]

    result = seat.cycle()
    assert (result.status, result.thread_id) == ("waiting_after_error", "thread-1")
    seat.now += wake.ERROR_RETRY_FIRST_S
    seat.cycle()
    assert [thread for thread, _ in seat.codex.started] == ["thread-1"]


def test_a_newer_session_is_used_at_once_after_an_error_in_the_old_one(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    assert seat.cycle().status == "waiting_after_error"

    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")
    assert seat.cycle().status == "delivered"
    assert [thread for thread, _ in seat.codex.started] == ["thread-2"]
    assert seat.state["error_wait"] is None


def test_a_saved_in_flight_batch_on_a_thread_in_system_error_is_sent_after_the_delay(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.state["inflight_batch"] = wake.build_inflight_batch(seat.state["queue"], "thread-1")

    assert seat.cycle().status == "waiting_after_error"
    assert seat.codex.started == []
    seat.now += wake.ERROR_RETRY_FIRST_S
    assert seat.cycle().status == "delivered"
    assert len(seat.codex.started) == 1


# (b) growing delay --------------------------------------------------------


def test_repeated_failures_are_spaced_by_a_growing_delay_with_a_limit(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    starts = []
    for _ in range(1200):  # 10 s steps
        if seat.cycle().status == "delivered":
            starts.append(seat.now - T0)
            seat.codex.fail("thread-1")
            seat.cycle()
        seat.now += 10

    assert starts[0] == 60
    gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
    assert gaps[:7] == [120, 240, 480, 960, 1800, 1800, 1800]
    assert seat.queued() == [_event("9")["id"]]


def test_a_refused_start_is_spaced_too(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.codex.reject_start = "server overloaded"
    seat.now += 60
    assert seat.cycle().status == "wake_failed"
    seat.now += 119
    assert seat.cycle().status == "waiting_after_error"
    seat.now += 1
    seat.codex.reject_start = None
    assert seat.cycle().status == "delivered"


def test_after_a_refused_start_a_newer_session_gets_the_messages(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.codex.reject_start = "server overloaded"
    seat.now += 60
    assert seat.cycle().status == "wake_failed"
    seat.codex.reject_start = None
    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")
    result = seat.cycle()
    assert (result.status, result.thread_id) == ("delivered", "thread-2")


def test_a_refusal_by_a_healthy_thread_ties_the_messages_to_nothing(seat):
    # No thread is in error here, so there is no wait; the refusal alone decides.
    seat.state["queue"] = [_event("9")]
    seat.codex.reject_start = "server overloaded"
    assert seat.cycle().status == "wake_failed"
    assert seat.state.get("error_wait") is None
    assert seat.queued() == [_event("9")["id"]]
    seat.codex.reject_start = None
    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")
    result = seat.cycle()
    assert (result.status, result.thread_id) == ("delivered", "thread-2")


def test_a_start_without_an_answer_stays_with_its_thread(seat, monkeypatch):
    # The turn may be running, so the batch is not offered to another thread.
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    real = seat.codex.call

    def call(method, params):
        if method == "turn/start":
            raise TimeoutError("no answer")
        return real(method, params)

    monkeypatch.setattr(seat.codex, "call", call)
    seat.now += 60
    assert seat.cycle().status == "wake_failed"
    assert seat.state["inflight_batch"]["thread_id"] == "thread-1"


def test_a_stopped_wake_turn_does_not_end_the_count(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.now += 60
    assert seat.cycle().status == "delivered"
    seat.codex.end_turn("thread-1", "interrupted")
    assert seat.cycle().status == "idle"
    assert seat.state["error_wait"]["failures"] == 1


def test_a_stopped_wake_turn_found_after_a_restart_does_not_end_the_count(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.now += 60
    saved = {}
    seat.cycle(after_inflight_persist=lambda state, _batch: saved.update(copy.deepcopy(state)))
    seat.state = saved
    seat.codex.end_turn("thread-1", "interrupted")
    assert seat.cycle().status == "delivered"
    assert seat.state["error_wait"]["failures"] == 1


def test_a_failed_wake_turn_waits_although_the_server_says_idle(seat):
    # An app-server restart forgets the mark but keeps the failed turn.
    seat.state["queue"] = [_event("9")]
    assert seat.cycle().status == "delivered"
    seat.codex.fail("thread-1")
    seat.codex.threads["thread-1"]["status"] = "idle"

    assert seat.cycle().status == "waiting_after_error"
    assert seat.cycle().status == "waiting_after_error"
    assert len(seat.codex.started) == 1
    seat.now += 60
    assert seat.cycle().status == "delivered"


def test_a_good_turn_by_a_person_ends_the_wait_and_the_count(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    for delay in (60, 120, 240):
        seat.cycle()
        seat.now += delay
        assert seat.cycle().status == "delivered"
        seat.codex.fail("thread-1")
    assert seat.cycle().status == "waiting_after_error"

    seat.codex.person_types("thread-1")
    assert seat.cycle().status == "delivered"
    seat.codex.fail("thread-1")
    seat.cycle()
    assert seat.state["error_wait"]["failures"] == 1


def test_an_old_failure_count_does_not_carry_over_a_good_turn_nobody_saw(seat):
    # Between two messages the bridge does not look at the thread.
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.state["error_wait"]["failures"] = 5
    seat.state["queue"] = []
    seat.codex.person_types("thread-1")
    seat.codex.person_types("thread-1", fails=True)

    seat.now += 86_400
    seat.state["queue"] = [_event("10")]
    assert seat.cycle().status == "waiting_after_error"
    assert seat.state["error_wait"]["failures"] == 1


def test_waiting_does_not_read_the_whole_thread_each_cycle(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    before = seat.codex.turn_reads
    for _ in range(5):
        seat.now += 2
        seat.cycle()
    assert seat.codex.turn_reads == before


def test_a_clock_set_back_does_not_stretch_the_wait(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.now -= 86_400
    assert seat.cycle().status == "waiting_after_error"
    seat.now += wake.ERROR_RETRY_MAX_S
    assert seat.cycle().status == "delivered"


@pytest.mark.parametrize("saved", [
    "text", [], {}, {"thread_id": "thread-1", "failures": "2", "next_try_at": T0},
    {"thread_id": "thread-1", "failures": 2, "next_try_at": None},
    {"thread_id": "thread-1", "failures": 0, "next_try_at": T0},
    {"thread_id": "thread-1", "failures": True, "next_try_at": T0},
    {"thread_id": "", "failures": 2, "next_try_at": T0},
    {"thread_id": "thread-1", "failures": 2, "next_try_at": float("nan")},
    {"thread_id": "thread-1", "failures": 2, "next_try_at": float("inf")},
    {"thread_id": "thread-1", "failures": 2, "next_try_at": 10**400},
    {"thread_id": "thread-1", "failures": 2, "next_try_at": -1},
])
def test_an_unusable_saved_wait_is_dropped(saved):
    assert wake.normalize_state({"error_wait": saved})["error_wait"] is None


def test_a_state_file_from_before_this_field_loads():
    assert wake.normalize_state({"state_version": 6, "queue": []})["error_wait"] is None


# (c) nothing is lost ------------------------------------------------------


def test_messages_of_a_failed_turn_go_back_in_front_and_are_sent_again(seat):
    seat.state["queue"] = [_event("9"), _event("10")]
    assert seat.cycle().status == "delivered"
    assert seat.queued() == []
    seat.codex.fail("thread-1")
    seat.state["queue"] = [_event("11")]

    assert seat.cycle().status == "waiting_after_error"
    assert seat.queued() == [_event(ref)["id"] for ref in ("9", "10", "11")]
    assert not set(seat.queued()) & set(seat.state["delivered_event_ids"])

    seat.now += 60
    assert seat.cycle().status == "delivered"
    first, second = (params for _, params in seat.codex.started)
    assert "count=3 events" in second["input"][0]["text"]
    assert first["clientUserMessageId"] != second["clientUserMessageId"]
    seat.codex.end_turn("thread-1", "completed")
    assert seat.cycle().status == "idle"
    assert seat.queued() == []
    assert {_event(ref)["id"] for ref in ("9", "10", "11")} <= set(seat.state["delivered_event_ids"])


def test_each_try_has_its_own_client_id(seat):
    # With one id for all tries, the search for a try could find an older failed turn.
    seat.state["queue"] = [_event("9")]
    for delay in (60, 120, 240):
        assert seat.cycle().status == "delivered"
        seat.codex.fail("thread-1")
        seat.cycle()
        seat.now += delay
    ids = [params["clientUserMessageId"] for _, params in seat.codex.started]
    assert len(set(ids)) == 3


def test_a_message_steered_into_a_turn_that_then_fails_is_kept(seat):
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.state["queue"] = [_event("10")]
    assert seat.cycle().status == "delivered"
    assert seat.queued() == []
    seat.codex.fail("thread-1")
    seat.cycle()
    assert seat.queued() == [_event("9")["id"], _event("10")["id"]]


def test_a_steer_confirmed_only_after_a_restart_is_kept_too(seat):
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.state["queue"] = [_event("10")]
    saved = {}

    def crash(state, _batch):
        saved.update(copy.deepcopy(state))

    seat.cycle(after_steer_inflight_persist=crash)
    seat.state = saved  # the steer was accepted, the answer was not saved
    seat.codex.fail("thread-1")
    seat.cycle()
    assert seat.queued() == [_event("9")["id"], _event("10")["id"]]


def test_a_turn_that_failed_while_the_bridge_was_down_is_not_counted_as_delivered(seat):
    seat.state["queue"] = [_event("9")]
    saved = {}

    def crash(state, _batch):
        saved.update(copy.deepcopy(state))

    seat.cycle(after_inflight_persist=crash)
    seat.state = saved  # the start was accepted, the answer was not saved
    seat.codex.fail("thread-1")

    assert seat.cycle().status == "waiting_after_error"
    assert seat.queued() == [_event("9")["id"]]
    assert seat.state["inflight_batch"] is None
    seat.now += 60
    assert seat.cycle().status == "delivered"
    assert len(seat.codex.started) == 2


def test_after_such_a_failure_a_newer_session_gets_the_messages_in_the_next_cycle(seat):
    seat.state["queue"] = [_event("9")]
    saved = {}
    seat.cycle(after_inflight_persist=lambda state, _batch: saved.update(copy.deepcopy(state)))
    seat.state = saved
    seat.codex.fail("thread-1")
    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")

    # The saved batch keeps its own thread for the cycle that finds the failure.
    result = seat.cycle()
    assert (result.status, result.thread_id) == ("waiting_after_error", "thread-1")
    result = seat.cycle()
    assert (result.status, result.thread_id) == ("delivered", "thread-2")
    assert [thread for thread, _ in seat.codex.started] == ["thread-1", "thread-2"]


def test_a_running_turn_found_after_a_restart_keeps_its_messages_if_it_fails(seat):
    seat.state["queue"] = [_event("9")]
    saved = {}

    def crash(state, _batch):
        saved.update(copy.deepcopy(state))

    seat.cycle(after_inflight_persist=crash)
    seat.state = saved
    assert seat.cycle().status == "delivered"  # found again, still running
    seat.codex.fail("thread-1")
    seat.cycle()
    assert seat.queued() == [_event("9")["id"]]


def test_a_wake_turn_missing_from_a_thread_in_system_error_counts_as_failed(seat):
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.codex.fail("thread-1")
    seat.codex.threads["thread-1"]["turns"].clear()
    assert seat.cycle().status == "waiting_for_idle"
    seat.now += 59
    assert seat.cycle().status == "waiting_for_idle"
    assert seat.queued() == []
    seat.now += 1
    assert seat.cycle().status == "waiting_after_error"
    assert seat.queued() == [_event("9")["id"]]


def test_a_wake_turn_that_shows_up_late_is_not_sent_twice(seat):
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    thread = seat.codex.threads["thread-1"]
    thread["status"], turns, thread["turns"] = "systemError", thread["turns"], []
    assert seat.cycle().status == "waiting_for_idle"
    thread["status"], thread["turns"] = "active", turns
    seat.now += 60
    assert seat.cycle().status == "waiting_for_idle"
    assert "missing_since" not in seat.state["active_wake"]
    seat.codex.end_turn("thread-1", "completed")
    assert seat.cycle().status == "idle"
    assert len(seat.codex.started) == 1


@pytest.mark.parametrize("old_thread", ["not loaded", "loaded"])
def test_a_returned_child_notice_does_not_hold_the_queue_to_its_thread(seat, old_thread):
    seat.state["queue"] = [_notice("thread-1")]
    assert seat.cycle().status == "delivered"
    seat.codex.fail("thread-1")
    seat.cycle()
    assert seat.queued() == ["codex-collab-completed:1"]

    seat.state["queue"].append(_event("9"))
    if old_thread == "not loaded":
        seat.codex.threads["thread-1"]["status"] = "notLoaded"
    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")
    result = seat.cycle()
    assert (result.status, result.thread_id) == ("delivered", "thread-2")
    assert [event["id"] for event in seat.state["active_wake"]["accepted_events"]] == [_event("9")["id"]]
    assert seat.queued() == []
    assert "dropped 1 child-completion notices of a failed turn: now on thread thread-2" in seat.log()


def test_a_returned_child_notice_alone_starts_nothing_in_another_thread(seat):
    seat.state["queue"] = [_notice("thread-1")]
    seat.cycle()
    seat.codex.fail("thread-1")
    seat.cycle()
    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")
    assert seat.cycle().status == "idle"
    assert seat.queued() == []
    assert len(seat.codex.started) == 1


def test_a_returned_child_notice_is_sent_again_in_its_own_thread(seat):
    seat.state["queue"] = [_notice("thread-1")]
    seat.cycle()
    seat.codex.fail("thread-1")
    assert seat.cycle().status == "waiting_after_error"
    seat.now += 60
    assert seat.cycle().status == "delivered"
    assert [thread for thread, _ in seat.codex.started] == ["thread-1", "thread-1"]


def test_a_new_child_notice_still_goes_to_its_own_thread(seat):
    seat.codex.add_thread("thread-2")
    seat.session("thread-2", "2026-12-31T10:00:00+00:00")
    seat.state["queue"] = [_notice("thread-1")]
    assert seat.cycle().thread_id == "thread-1"


def test_a_damaged_number_of_tries_counts_as_none(seat):
    seat.state["queue"] = [{**_event("9"), "failed_tries": "x"}]
    assert seat.cycle().status == "delivered"
    seat.codex.fail("thread-1")
    seat.cycle()
    assert seat.state["queue"][0]["failed_tries"] == 1


def test_a_turn_a_person_stopped_is_not_sent_again(seat):
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.codex.end_turn("thread-1", "interrupted")
    assert seat.cycle().status == "idle"
    assert seat.queued() == []
    assert seat.state["error_wait"] is None


def test_a_turn_stopped_by_an_error_is_sent_again(seat):
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.codex.end_turn("thread-1", "interrupted", USAGE_LIMIT)
    assert seat.cycle().status == "waiting_after_error"
    assert seat.queued() == [_event("9")["id"]]


# (d) the state has a name -------------------------------------------------


def test_status_and_log_name_the_state(seat, tmp_path, monkeypatch):
    real = wake.attempt_delivery
    monkeypatch.setattr(wake, "attempt_delivery", lambda state, **kwargs: real(
        state,
        transport_resolver=lambda _app: wake.TransportTarget(kind="websocket", value="ws://127.0.0.1:4500"),
        rpc_opener=lambda _transport: seat.codex,
        **kwargs,
    ))
    seat.codex.person_types("thread-1", fails=True)
    paths = wake.build_paths(tmp_path / "codex-wake")
    paths.state_dir.mkdir(parents=True)
    wake.write_state(paths, {**wake.default_state(), "queue": [_event("9")]})

    for _ in range(3):
        wake.run_cycle(
            paths=paths,
            umwelt_config=tmp_path / "missing.json",
            app_server="ws://127.0.0.1:4500",
            sessions_dir=seat.sessions,
            thread_override=None,
            logger=seat.logger,
            started_at="2026-12-31T00:00:00+00:00",
        )

    status = json.loads(paths.status_path.read_text())
    assert status["mode"] == "waiting_after_error"
    assert status["thread_id"] == "thread-1"
    assert status["queue_depth"] == 1
    assert "thread is in system error (usageLimitExceeded)" in status["detail"]
    assert "next try at 2027-01-15T08:01:00+00:00" in status["detail"]
    assert "must not be shown" not in status["detail"]

    log = seat.log()
    assert log.count("system error") == 1, "the change of state is logged once, not each cycle"
    assert "usageLimitExceeded" in log and "next try at 2027-01-15T08:01:00+00:00" in log
    assert "must not be shown" not in log


def test_the_log_names_a_next_try_inside_the_limit(seat):
    # The cycle shortens a longer wait, so only the line written at the failure can show a missing limit.
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.state["error_wait"]["failures"] = 8
    seat.now += 60
    assert seat.cycle().status == "delivered"
    seat.codex.fail("thread-1")
    seat.cycle()
    assert f"failure 9, next try at {wake.utc_text(seat.now + 1800)}" in seat.log()


def test_the_end_of_the_wait_is_logged(seat):
    seat.codex.person_types("thread-1", fails=True)
    seat.state["queue"] = [_event("9")]
    seat.cycle()
    seat.now += 60
    seat.cycle()
    seat.codex.end_turn("thread-1", "completed")
    seat.cycle()
    assert "error wait of thread thread-1 ended" in seat.log()
