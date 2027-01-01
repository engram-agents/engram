"""The structure walk the engramd owner runs after a derive's commit has a deadline (#5551).

The contract: a walk that ends in time answers as before; a walk that runs out of time answers the committed write
with one sentence saying the warnings were NOT computed, never an empty or partial list; a replay does the same;
the deadline bounds both one long statement and a Python loop of many short ones; a cut leaves no handler behind.
Every cut is made with an injected clock or limit, never by sleeping.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import ledger_rows, tool_writes
from _s43_harness import DERIVE, DV_ID, derivations, dv_full, dv_send, env, reply_of

__all__ = ["env"]  # the module fixture, from the harness

CUT = "Structure warnings were NOT computed (the walk ran past its deadline); the derivation was created."
FAILED = "Structure warnings could not be computed (OperationalError); the derivation was created."

#: Enough virtual-machine steps in ONE statement for a progress handler to fire many times.
LONG_SQL = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 200000) "
            "SELECT count(*) FROM c")


class Ticks:
    """A clock that returns 0.0, 1.0, 2.0, ... : the deadline is then a number of checks."""

    def __init__(self):
        self.now = -1.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


@pytest.fixture
def helper(env):
    """`(tw, conn, call)`: the store-read step for the template's derivation, on a lent read connection as the owner
    opens it."""
    env.arm()
    tw = tool_writes()
    real = sqlite3.connect(str(env.home / "knowledge.db"))
    real.row_factory = sqlite3.Row
    conn = tw.core.LentConnection.for_read(real)
    form = {DV_ID: env.ids["derivation"], "reasoning_type": "deductive_modus_ponens", "structure_warnings": []}
    params = {"supporting_ids": f"{env.ids['o3']},{env.ids['o4']}"}

    def call(walk_deadline):
        return tw.store_values(conn, "engram_derive", form, params, walk_deadline=walk_deadline)

    try:
        yield tw, conn, call
    finally:
        real.close()


def _no_handler_left(conn) -> None:
    """A handler left installed with a passed deadline would interrupt this."""
    assert conn.execute(LONG_SQL).fetchone()[0] == 200000


# --- the helper: both kinds of time, and what is not a deadline ----------------------------------------------


def test_a_walk_in_time_is_todays_answer(env, helper, monkeypatch):
    tw, conn, call = helper
    today = tw.core._validate_reasoning_structure(
        conn, "deductive_modus_ponens", [env.ids["o3"], env.ids["o4"]])
    assert len(today) > 1, today
    monkeypatch.setattr(tw, "_walk_clock", Ticks(), raising=False)
    assert call(1e9)["structure_warnings"] == today
    _no_handler_left(conn)


def test_many_short_statements_are_cut_in_the_real_walk(env, helper, monkeypatch):
    """Wrong build: only a progress handler, which short statements never reach."""
    tw, conn, call = helper
    clock = Ticks()
    monkeypatch.setattr(tw, "_walk_clock", clock, raising=False)
    assert call(3.0)["structure_warnings"] == [CUT]
    assert clock.now == 3.0, "the walk went on after its deadline"
    _no_handler_left(conn)


def test_one_long_statement_is_cut(env, helper, monkeypatch):
    """Wrong build: the clock read only between statements."""
    tw, conn, call = helper
    finished = []

    def walk(lent, *_args):
        lent.execute(LONG_SQL).fetchone()
        finished.append(True)
        return ["a finished walk"]

    monkeypatch.setattr(tw.core, "_validate_reasoning_structure", walk)
    monkeypatch.setattr(tw, "_walk_clock", Ticks(), raising=False)
    assert call(1.0)["structure_warnings"] == [CUT]  # tick 0 lets the statement start
    assert finished == []
    _no_handler_left(conn)


@pytest.mark.parametrize("swallowed", [sqlite3.OperationalError, Exception])
def test_a_walk_that_swallows_the_cut_is_not_passed_off_as_complete(env, helper, monkeypatch, swallowed):
    tw, conn, call = helper

    def walk(lent, *_args):
        try:
            lent.execute(LONG_SQL).fetchone()
        except swallowed:
            pass
        return ["a partial list"]

    monkeypatch.setattr(tw.core, "_validate_reasoning_structure", walk)
    monkeypatch.setattr(tw, "_walk_clock", Ticks(), raising=False)
    assert call(1.0)["structure_warnings"] == [CUT]


def test_a_cut_stops_a_walk_that_catches_exception(env, helper, monkeypatch):
    """Wrong build: the cut raised as an `Exception`, which the walk takes for a failed read and goes on."""
    tw, conn, call = helper
    went_on = []

    def walk(lent, *_args):
        for _ in range(5):
            try:
                lent.execute("SELECT 1")
            except Exception:
                pass
            went_on.append(True)
        return ["a partial list"]

    monkeypatch.setattr(tw.core, "_validate_reasoning_structure", walk)
    monkeypatch.setattr(tw, "_walk_clock", Ticks(), raising=False)
    assert call(1.0)["structure_warnings"] == [CUT]
    assert len(went_on) == 1, went_on


@pytest.mark.parametrize("message", ["interrupted", "no such table: nodes"])
def test_another_operational_error_keeps_todays_sentence(env, helper, monkeypatch, message):
    """Wrong build: a cut decided from the error's class or text, not from our own deadline."""
    tw, conn, call = helper

    def walk(*_args):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(tw.core, "_validate_reasoning_structure", walk)
    assert call(float("inf"))["structure_warnings"] == [FAILED]
    _no_handler_left(conn)


def test_another_error_after_the_deadline_passed_unnoticed_keeps_todays_sentence(env, helper, monkeypatch):
    """Wrong build: a cut decided from the time alone once something raised."""
    tw, conn, call = helper

    def walk(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(tw.core, "_validate_reasoning_structure", walk)
    assert call(float("-inf"))["structure_warnings"] == [FAILED]


# --- through the owner ----------------------------------------------------------------------------------------


@pytest.fixture
def opened(env, monkeypatch):
    """Every fresh read connection the owner opens."""
    conns = []
    real = env.eo.EngramdOwner._ledger_fresh_connection

    def spy(self):
        conn = real(self)
        conns.append(conn)
        return conn

    monkeypatch.setattr(env.eo.EngramdOwner, "_ledger_fresh_connection", spy)
    return conns


def _assert_closed(conns) -> None:
    assert conns
    for conn in conns:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def _assert_committed_and_cut(env, answer) -> dict:
    reply = reply_of(answer)
    assert reply["status"] == "created" and reply["structure_warnings"] == [CUT], reply
    assert [row[0] for row in derivations(env)] == [reply[DV_ID]]
    assert [r["verdict"] for r in ledger_rows(env.home, DERIVE)] == ["durable"]
    assert answer["result"]["verdict"] == "durable"
    return reply


def test_the_walk_limit_leaves_room_inside_both_waits(env):
    """The client waits 8 s, but the owner drops a reply composed after its own request deadline. The worst walk
    measured was 935 ms."""
    limit = env.eo.TOOL_STRUCTURE_WALK_SECONDS
    assert limit >= 2 * 0.935
    assert (env.eo.OWNER_WRITE_LOCK_WAIT + limit + env.eo.TOOL_POST_COMMIT_REPLY_RESERVE
            < env.eo.DEFAULT_REQUEST_DEADLINE < env.srv.TOOL_READ_OWNER_TIMEOUT_S)


@requires_linux_owner
def test_a_walk_cut_off_still_answers_the_committed_write(env, monkeypatch, opened):
    env.arm()
    monkeypatch.setattr(env.eo, "TOOL_STRUCTURE_WALK_SECONDS", 0.0, raising=False)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "walk-cut")
    reply = _assert_committed_and_cut(env, answer)
    assert reply["context_nodes"], "the other store-read fields were lost with the walk"
    _assert_closed(opened)


@requires_linux_owner
def test_a_cut_walk_on_replay(env, monkeypatch):
    """Wrong builds: the replay walking with no deadline; the cut sentence stored and replayed for good."""
    env.arm()
    with env.owner() as o:
        with monkeypatch.context() as m:  # `monkeypatch.undo()` would undo the autouse fixtures' patches too
            m.setattr(env.eo, "TOOL_STRUCTURE_WALK_SECONDS", 0.0, raising=False)
            fresh = _assert_committed_and_cut(env, dv_send(env, o, dv_full(env.ids), "walk-replay"))
            again = dv_send(env, o, dv_full(env.ids), "walk-replay")
        later = reply_of(dv_send(env, o, dv_full(env.ids), "walk-replay"))
    assert again["result"]["duplicate"] is True and reply_of(again) == fresh, again
    assert later["structure_warnings"] and CUT not in later["structure_warnings"], later
    assert CUT not in repr(ledger_rows(env.home, DERIVE))


@requires_linux_owner
def test_the_request_deadline_bounds_the_walk_too(env, monkeypatch):
    """A slow write leaves less than the walk limit. Wrong build: the limit alone, so the walk runs past the request
    deadline and the owner drops the reply of a committed write."""
    env.arm()
    monkeypatch.setattr(env.eo, "TOOL_POST_COMMIT_REPLY_RESERVE", 1e9)
    with env.owner() as o:
        answer = dv_send(env, o, dv_full(env.ids), "walk-late")
    _assert_committed_and_cut(env, answer)


@requires_linux_owner
def test_a_walk_in_time_through_the_owner_has_its_warnings(env):
    env.arm()
    with env.owner() as o:
        reply = reply_of(dv_send(env, o, dv_full(env.ids), "walk-whole"))
    conn = env.core._get_db()
    try:
        premises = [env.ids["o1"], env.ids["o0"]]  # `dv_full`'s, in its order
        today = env.core._validate_reasoning_structure(conn, reply["reasoning_type"], premises)
    finally:
        conn.close()
    assert today and reply["structure_warnings"] == today, reply
