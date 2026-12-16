"""Contract tests for #5193 (part of #2652): the surface hook's owner fire budget counts OWNER time.

The surface hook shares ONE engramd_client.OwnerReadConnection per fire. Its 3.0 s budget was
charged on wall time since the connection was made, so the semantic daemon's time (query_daemon,
10 s socket timeout) was charged to the owner: with a 5.5 s daemon the liveness read was refused
`budget_exhausted` without being sent, though the owner never used a millisecond. Lead ruling
(#5193): that is a budgeting bug.

Written BEFORE the implementation (docs/internal/CONTRACT-FIRST-TESTS.md).

THE CONTRACT
  * `OwnerReadConnection.__init__` gains two KEYWORD-ONLY optional arguments, `owner_time_only`
    (default False) and `hook_deadline` (default None: an absolute instant on the clock of
    `engramd_client._monotonic`). The defaults keep today's behaviour exactly, so the
    session-start hook, the lesson-tripwire hook and the reconcile tool (which pass neither) do
    not change. Only the surface hook passes them.
  * With owner_time_only=True the connection sums the time spent INSIDE its own owner round
    trips (also when the read raises) and refuses `budget_exhausted`, before sending, once that
    sum has reached total_budget. The same accounting holds in all three methods that budget:
    `execute`, `generalization_chain`, `confidence_by_type`. A refused read counts nothing
    (`.calls` unchanged). The df no-round-trip path counts no time and no `.calls`.
  * Each read's timeout is min(per_call or total, owner time left, time until hook_deadline).
    When hook_deadline is set and is at or before now, the read is refused with the NEW kind
    `hook_deadline` (nothing sent), checked BEFORE the owner-time check so the named result is
    the deadline when both hold.
  * The surface hook treats `hook_deadline` like `budget_exhausted` where it branches on the kind
    (the liveness mapping), and its loud failure line reports BOTH clocks: owner time used and
    wall time since the hook started; for `hook_deadline` it also names the hook deadline.

CELLS  (c5 is a process requirement, reported in the PR body, not a cell)
  c1  owner time only: a 5 s daemon, 10 ms owner reads -> every owner read is sent, none refused.
  c2  the old bound still refuses a slow owner: 3.0 s of owner time -> the next read is refused
      `budget_exhausted`, nothing sent.
  c3  the hook deadline wins with its own named result: a 9 s daemon, then one owner read ->
      `hook_deadline`, nothing sent; the deadline is before 10 s.
  c4  the failure line names the clocks (both numbers; the hook deadline for c3's case).

RED ON THE OLD CODE (the tool and the hook as of the base commit):
  c1 (site and main() cells), c3 (site, deadline-edge and main() cells), c4 (all), and every
  class-level cell that passes `owner_time_only` / `hook_deadline` (TypeError: unexpected keyword
  argument) or reads a field the old class lacks.
GREEN ON THE OLD CODE AND THE NEW: c2, the default-constructed-connection pins, the AST pin that
  the other three consumers pass no new argument.

Every cell docstring names the mutation that must turn it red.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

import engramd_client as ec
from engram_idf import IDF_BATCH_SQL as IDF_SQL

from test_surface_owner_read_3821 import (  # noqa: F401 -- fixtures and helpers reused
    SQL_COUNT,
    SQL_EMBED,
    daemon_result,
    load_hook,
    make_surface_store,
    run_main,
    set_config,
)
from test_tripwire_owner_read_3665 import home, owner_of, reset_state  # noqa: F401 -- fixtures

pytestmark = pytest.mark.usefixtures("isolate_hook_loads")

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC = REPO_ROOT / "src" / "engram"
T0 = 1000.0


# =========================================================================================
# a fake clock, a fake `read`, and a fake `time` module for the hook
# =========================================================================================

class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeTime:
    """The hook's `time` module with a fake `monotonic`; every other attribute is the real one."""

    def __init__(self, clock: Clock):
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock()

    def __getattr__(self, name):
        import time as real_time
        return getattr(real_time, name)


_ANSWERS = {
    "read": lambda: ec.Ok([]),
    "df": lambda: ec.Ok([]),
    "chain": lambda: ec.Ok({"chain": []}),
    "confidence_by_type": lambda: ec.Ok({"current_turn": 0, "by_mode": {}}),
    "ping": lambda: ec.Ok({}),
}


class ReadStub:
    """Replaces `engramd_client.read`: records (method, timeout) of every request actually SENT,
    advances the fake clock by `cost` seconds per request (the owner's time), then answers Ok or
    raises `raises` after the time has passed. With `passthrough`, the real read answers."""

    def __init__(self, clock: Clock, cost: float = 0.01, raises: BaseException | None = None, passthrough=None):
        self.clock, self.cost, self.raises, self.passthrough = clock, cost, raises, passthrough
        self.sent: list = []  # (method, timeout, sql-or-None, fake-clock time)

    def __call__(self, method, params, *, timeout=None, socket_path=None):
        self.sent.append((method, timeout, (params or {}).get("sql"), self.clock()))
        self.clock.advance(self.cost)
        if self.raises is not None:
            raise self.raises
        if self.passthrough is not None:
            return self.passthrough(method, params, timeout=timeout, socket_path=socket_path)
        return _ANSWERS[method]()

    @property
    def methods(self):
        return [s[0] for s in self.sent]


def _wire(monkeypatch, clock: Clock, **stub_kw) -> ReadStub:
    stub = ReadStub(clock, **stub_kw)
    monkeypatch.setattr(ec, "_monotonic", clock)
    monkeypatch.setattr(ec, "read", stub)
    return stub


def _call(conn, which: str):
    if which == "execute":
        return conn.execute(SQL_COUNT)
    if which == "generalization_chain":
        return conn.generalization_chain("ob_0001")
    return conn.confidence_by_type(["x"])


METHODS = ["execute", "generalization_chain", "confidence_by_type"]


# =========================================================================================
# class-level cells: OwnerReadConnection
# =========================================================================================

@pytest.mark.parametrize("which", METHODS)
def test_default_connection_still_charges_wall_time_and_never_names_the_deadline(which, monkeypatch):
    """PIN (green on old and new): a connection built the way the other consumers build it (total
    and per-call only) is refused `budget_exhausted` after 5 s of NON-owner wall time, nothing
    sent, and never says `hook_deadline` however late the clock is. Mutation: default
    owner_time_only=True -> the 5 s no longer counts, the read is sent -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock)
    conn = ec.OwnerReadConnection(3.0, 1.0)
    clock.advance(5.0)
    with pytest.raises(ec.OwnerReadError) as e:
        _call(conn, which)
    assert e.value.kind == "budget_exhausted"
    assert stub.sent == [] and conn.calls == 0
    clock.advance(1000.0)
    with pytest.raises(ec.OwnerReadError) as e2:
        _call(conn, which)
    assert e2.value.kind == "budget_exhausted"


@pytest.mark.parametrize("which", METHODS)
def test_owner_time_only_ignores_non_owner_wall_time(which, monkeypatch):
    """c1 at the class: 5 s of wall time with no owner call in it, then a read: sent, answered.
    Mutation M1 (accounting uses the wall clock again) / M6 (confidence_by_type keeps wall time)
    -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock, cost=0.01)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True)
    clock.advance(5.0)
    _call(conn, which)
    assert len(stub.sent) == 1 and conn.calls == 1


@pytest.mark.parametrize("which", METHODS)
def test_owner_time_only_refuses_once_owner_time_reaches_the_total(which, monkeypatch):
    """c2 at the class: three reads of 1.0 s each use the whole 3.0 s; the fourth is refused
    `budget_exhausted` BEFORE sending, and `.calls` stays 3. Mutation: refuse at `> total`
    instead of `>= total` -> the fourth is sent -> red; mutation M6/M5-style (one method keeps
    wall time) -> red for that parametrization only."""
    clock = Clock()
    stub = _wire(monkeypatch, clock, cost=1.0)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True)
    for _ in range(3):
        _call(conn, which)
    assert conn.calls == 3 and len(stub.sent) == 3
    with pytest.raises(ec.OwnerReadError) as e:
        _call(conn, which)
    assert e.value.kind == "budget_exhausted"
    assert conn.calls == 3 and len(stub.sent) == 3


@pytest.mark.parametrize("which", METHODS)
def test_a_refused_read_counts_nothing(which, monkeypatch):
    """A refusal (either kind) leaves `.calls` and the owner-time sum where they were.
    Mutation: increment `.calls` or add time before the gate -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock, cost=0.5)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True, hook_deadline=T0 + 1.0)
    _call(conn, which)
    before = (conn.calls, conn.owner_time)
    clock.advance(2.0)  # past the deadline
    with pytest.raises(ec.OwnerReadError) as e:
        _call(conn, which)
    assert e.value.kind == "hook_deadline"
    assert (conn.calls, conn.owner_time) == before and len(stub.sent) == 1


@pytest.mark.parametrize("which", METHODS)
def test_a_read_that_raises_still_adds_its_elapsed_time(which, monkeypatch):
    """The stub advances the clock 1.2 s and then raises: that time is owner time, the error maps
    to client_failure, and the next-but-two read is refused on the sum (1.2 x 3 > 3.0).
    Mutation M2 (sum not accumulated when read() raises) -> red."""
    clock = Clock()
    _wire(monkeypatch, clock, cost=1.2, raises=OSError("boom"))
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True)
    for _ in range(3):
        with pytest.raises(ec.OwnerReadError) as e:
            _call(conn, which)
        assert e.value.kind == "client_failure"
    assert abs(conn.owner_time - 3.6) < 1e-9
    with pytest.raises(ec.OwnerReadError) as e:
        _call(conn, which)
    assert e.value.kind == "budget_exhausted"


@pytest.mark.parametrize("which", METHODS)
def test_the_hook_deadline_is_a_named_refusal_and_wins_over_the_owner_budget(which, monkeypatch):
    """Both bounds hold at once (owner time spent, deadline passed): the named result is
    `hook_deadline`, nothing sent. Mutation M3 (deadline checked AFTER the owner-time check) ->
    `budget_exhausted` -> red; M4 (kind written as budget_exhausted) -> red; M5 (deadline ignored
    in generalization_chain only) -> red for that parametrization."""
    clock = Clock()
    stub = _wire(monkeypatch, clock, cost=1.0)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True, hook_deadline=T0 + 4.0)
    for _ in range(3):
        _call(conn, which)
    clock.advance(1.0)  # now == deadline: "at or below zero" refuses
    with pytest.raises(ec.OwnerReadError) as e:
        _call(conn, which)
    assert e.value.kind == "hook_deadline" and e.value.result is None
    assert len(stub.sent) == 3 and conn.calls == 3


@pytest.mark.parametrize("which", METHODS)
def test_hook_deadline_alone_refuses_even_with_owner_time_unused(which, monkeypatch):
    """The deadline stands on its own: no owner time spent, deadline passed -> `hook_deadline`.
    Mutation: gate the deadline check on owner exhaustion -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True, hook_deadline=T0 + 8.5)
    clock.advance(9.0)
    with pytest.raises(ec.OwnerReadError) as e:
        _call(conn, which)
    assert e.value.kind == "hook_deadline" and stub.sent == []


def test_the_deadline_works_without_owner_time_only(monkeypatch):
    """The two arguments are independent: a deadline on a wall-clock connection still names
    itself (checked first). Mutation: honour the deadline only when owner_time_only -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock)
    conn = ec.OwnerReadConnection(30.0, 1.0, hook_deadline=T0 + 1.0)
    clock.advance(2.0)
    with pytest.raises(ec.OwnerReadError) as e:
        conn.execute(SQL_COUNT)
    assert e.value.kind == "hook_deadline" and stub.sent == []


def test_each_reads_timeout_is_the_smallest_of_per_call_owner_left_and_deadline_left(monkeypatch):
    """timeout = min(per_call or total, owner time left, time until the deadline). Three reads:
    per-call wins, then owner-left, then deadline-left. Mutation: drop the deadline term, or the
    owner-left term, from the min -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock, cost=0.0)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True, hook_deadline=T0 + 8.5)
    conn.execute(SQL_COUNT)                       # per-call 1.0 < owner left 3.0 < deadline left 8.5
    assert stub.sent[-1][1] == 1.0
    conn._owner_time = 2.75                       # owner left 0.25
    conn.execute(SQL_COUNT)
    assert stub.sent[-1][1] == pytest.approx(0.25)
    conn._owner_time = 0.0
    clock.advance(8.3)                            # deadline left 0.2 (owner left 3.0, per-call 1.0)
    conn.execute(SQL_COUNT)
    assert stub.sent[-1][1] == pytest.approx(0.2)


def test_no_round_trip_df_path_counts_no_time_and_no_calls(monkeypatch):
    """An IDF batch with no usable term sends nothing: no `.calls`, no owner time, an empty
    cursor, exactly as before. Mutation: count the empty path as a call -> red."""
    clock = Clock()
    stub = _wire(monkeypatch, clock, cost=1.0)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True)
    cur = conn.execute(IDF_SQL, (json.dumps([]),))
    assert cur.fetchall() == [] and conn.calls == 0 and conn.owner_time == 0.0 and stub.sent == []


def test_a_closed_connection_still_raises_closed_before_any_budget_or_deadline_check(monkeypatch):
    """closed -> RuntimeError('closed') keeps priority over both refusals. Mutation: run the
    deadline check before the closed check -> OwnerReadError -> red."""
    clock = Clock()
    _wire(monkeypatch, clock)
    conn = ec.OwnerReadConnection(3.0, 1.0, owner_time_only=True, hook_deadline=T0 - 1.0)
    conn.close()
    for which in METHODS:
        with pytest.raises(RuntimeError, match="closed"):
            _call(conn, which)


def test_the_error_docstring_lists_the_new_kind():
    """Mutation: leave `hook_deadline` out of the OwnerReadError docstring -> red."""
    assert "hook_deadline" in ec.OwnerReadError.__doc__
    assert str(ec.OwnerReadError("hook_deadline")) == "owner read failed: hook_deadline"


def test_the_other_consumers_pass_no_new_argument():
    """PIN (green on old and new): the session-start hook, the tripwire hook and the shared tools
    shim (the reconcile tool's route) build the connection WITHOUT the new keywords, so their
    behaviour cannot have changed; only the surface hook passes them. Mutation: pass
    owner_time_only / hook_deadline from any of the three -> red; drop them from the surface
    hook -> red."""
    files = {
        "session-start": _SRC / "hooks" / "claude" / "engram-session-start-hook.py",
        "tripwire": _SRC / "hooks" / "claude" / "engram-lesson-tripwire-hook.py",
        "tools-shim": _SRC / "tools" / "_owner_read.py",
        "surface": _SRC / "hooks" / "claude" / "engram-surface-hook.py",
    }
    kws = {}
    for name, path in files.items():
        found = []
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "OwnerReadConnection":
                found.append({k.arg for k in node.keywords})
        assert len(found) == 1, (name, found)
        kws[name] = found[0]
    for name in ("session-start", "tripwire", "tools-shim"):
        assert not ({"owner_time_only", "hook_deadline"} & kws[name]), (name, kws[name])


# =========================================================================================
# hook-level cells: the real surface hook module, a fake clock and a fake owner
# =========================================================================================

def _hook(home, monkeypatch, cost=0.01):
    """The surface hook with the fake clock in its `time`, its start at T0, the client's clock and
    `read` faked, and an owner-on run state (as owner_run_on in the 3821 cells)."""
    clock = Clock()
    mod = load_hook(home, monkeypatch)
    mod.time = FakeTime(clock)
    mod._HOOK_STARTED = clock()
    stub = _wire(monkeypatch, clock, cost=cost)
    mod._OWNER_RUN = {"on": True, "writes_on": False, "conn": None, "failure": None,
                      "write_failure": None, "degraded": []}
    return mod, clock, stub


def _owner_time_text(mod):
    return mod._owner_failure_text(mod._OWNER_RUN)


def test_c1_a_slow_daemon_does_not_cost_the_owner_its_liveness_read(home, monkeypatch):
    """c1 (site): the connection is made at the IDF gate, the daemon takes 5 s of wall time, then
    the liveness read: it is SENT and answers healthy; no failure is recorded. RED on the old
    code (refused budget_exhausted). Mutation M1 (wall clock again) -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    mod._owner_conn()
    clock.advance(5.0)  # the semantic daemon
    ok, reason = mod._check_db_liveness(str(home / "knowledge.db"))
    assert (ok, reason) == (True, "ok")
    assert mod._OWNER_RUN["failure"] is None
    assert any(s[2] == SQL_EMBED for s in stub.sent), stub.sent


def test_c2_the_old_bound_still_refuses_a_slow_owner(home, monkeypatch):
    """c2 (site): owner reads that together use 3.0 s; the NEXT read is refused `budget_exhausted`
    with nothing sent, and the liveness read maps it as before (owner side, no ping). GREEN on the
    old code and the new. Mutation: drop the owner-time bound (never refuse) -> red."""
    mod, clock, stub = _hook(home, monkeypatch, cost=1.0)
    conn = mod._owner_conn()
    for _ in range(3):
        conn.execute(SQL_COUNT)
    sent = len(stub.sent)
    with pytest.raises(ec.OwnerReadError) as e:
        conn.execute(SQL_COUNT)
    assert e.value.kind == "budget_exhausted" and len(stub.sent) == sent
    ok, reason = mod._check_db_liveness(str(home / "knowledge.db"))
    assert not ok and reason == "engramd owner did not answer the liveness read: budget_exhausted"
    assert mod._OWNER_RUN["failure"]["kind"] == "budget_exhausted"
    assert "ping" not in stub.methods and len(stub.sent) == sent


def test_c3_a_9s_daemon_then_one_owner_read_is_refused_by_the_hook_deadline(home, monkeypatch):
    """c3 (site): 9 s of daemon, then an owner read: refused with kind `hook_deadline`, NOT
    `budget_exhausted`, nothing sent; and the liveness mapping treats it like budget_exhausted
    (owner side, the owner-down stage, NO ping). RED on the old code. Mutations: M3, M4 -> red on
    the kind; M7 (hook treats hook_deadline as unknown at the liveness mapping) -> a ping is sent
    and the reason text changes -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    conn = mod._owner_conn()
    clock.advance(9.0)
    with pytest.raises(ec.OwnerReadError) as e:
        conn.execute(SQL_COUNT)
    assert e.value.kind == "hook_deadline" and stub.sent == [] and conn.calls == 0
    ok, reason = mod._check_db_liveness(str(home / "knowledge.db"))
    assert not ok and reason == "engramd owner did not answer the liveness read: hook_deadline"
    assert mod._OWNER_RUN["liveness_stage"] == mod._LIVENESS_OWNER_DOWN
    assert mod._OWNER_RUN["failure"]["kind"] == "hook_deadline" and stub.sent == []


def test_c3_the_fires_deadline_is_before_10s(home, monkeypatch):
    """c3 (edge): a read 8.4 s into the fire is sent, one 8.5 s in (the registered 10 s timeout
    minus the 1.5 s write reserve) is refused `hook_deadline`. RED on the old code (the wall-clock
    budget refuses both as budget_exhausted). Mutation: build the deadline from HOOK_TIMEOUT_S
    without the reserve, or from the connection's start instead of the hook's -> red."""
    for elapsed, expect in ((8.4, None), (8.5, "hook_deadline")):
        mod, clock, stub = _hook(home, monkeypatch)
        conn = mod._owner_conn()
        clock.advance(elapsed)
        if expect is None:
            conn.execute(SQL_COUNT)
            assert len(stub.sent) == 1
        else:
            with pytest.raises(ec.OwnerReadError) as e:
                conn.execute(SQL_COUNT)
            assert e.value.kind == expect and stub.sent == []


def test_c3_the_deadline_counts_from_the_hook_start_not_the_connection(home, monkeypatch):
    """The connection is made 4 s into the fire; at 8.6 s of hook time (4.6 s of connection time)
    the read is still refused. Mutation: start the deadline at the connection -> sent -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    clock.advance(4.0)
    conn = mod._owner_conn()
    clock.advance(4.6)
    with pytest.raises(ec.OwnerReadError) as e:
        conn.execute(SQL_COUNT)
    assert e.value.kind == "hook_deadline"


def test_c4_the_line_names_the_hook_deadline_and_both_clocks(home, monkeypatch):
    """c4 (site): after c3's case the loud line names the hook deadline (reached at 8500 ms of the 10000 ms hook timeout) and both
    numbers, owner time used (10 ms: one earlier read) and wall since hook start (9010 ms). RED on
    the old code. Mutations: M8 (drop the owner-time number) -> red; drop the wall number -> red;
    drop the deadline figure -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    conn = mod._owner_conn()
    conn.execute(SQL_COUNT)           # 10 ms of owner time (the IDF gate's read)
    clock.advance(9.0)                # the daemon
    mod._check_db_liveness(str(home / "knowledge.db"))
    line = _owner_time_text(mod)
    assert "(hook_deadline" in line
    assert "hook deadline reached at 8500 ms of the 10000 ms hook timeout" in line, line
    assert "owner time used 10 ms" in line and "wall 9010 ms since hook start" in line, line
    assert "{" not in line and "}" not in line


def test_c4_an_ordinary_slow_owner_failure_shows_both_clocks_too(home, monkeypatch):
    """c4 (site): 2 s of daemon, then owner reads using 3.0 s, then the liveness read is refused
    `budget_exhausted`: the line shows owner time used 3000 ms and wall 5000 ms since hook start,
    so owner time and wall time are told apart; the hook-deadline wording is NOT used. RED on the
    old code. Mutation: print the same number for both clocks -> red; M8 -> red."""
    mod, clock, stub = _hook(home, monkeypatch, cost=1.0)
    conn = mod._owner_conn()
    clock.advance(2.0)
    for _ in range(3):
        conn.execute(SQL_COUNT)
    mod._check_db_liveness(str(home / "knowledge.db"))
    line = _owner_time_text(mod)
    assert "(budget_exhausted" in line, line
    assert "owner time used 3000 ms, wall 5000 ms since hook start" in line, line
    assert "hook deadline" not in line


def test_wall_counts_from_process_start_not_from_the_connection(home, monkeypatch):
    """c4 (site, colleague round 1): the wall clock in the line runs from the HOOK's start, not from
    the connection. 2 s pass before the connection exists (imports, a busy machine), 10 ms of owner
    time, 7 s of daemon: wall is 9010 ms, not 7010 ms. Mutation: `wall_ms` from the connection's
    `t0` instead of `_HOOK_STARTED` -> red (every other cell builds the connection at the start
    instant, so the two clocks never differed)."""
    mod, clock, stub = _hook(home, monkeypatch)
    clock.advance(2.0)               # 2 s pass before the connection exists
    conn = mod._owner_conn()
    conn.execute(SQL_COUNT)          # 10 ms of owner time
    clock.advance(7.0)               # the daemon
    mod._check_db_liveness(str(home / "knowledge.db"))
    line = _owner_time_text(mod)
    assert "owner time used 10 ms, wall 9010 ms since hook start" in line, line


def test_a_failure_before_any_connection_says_owner_time_zero_and_still_gives_the_wall(home, monkeypatch):
    """c4 (site, colleague round 1): no connection yet when the first failure is recorded (the client
    cannot be imported): the line says `owner time used 0 ms` (true: the owner was never asked) and
    the wall time since hook start. Mutation: None for the owner time when there is no connection
    -> the clause disappears -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    clock.advance(2.0)
    assert mod._OWNER_RUN["conn"] is None
    assert mod._record_owner_failure("focused_ids", mod._ClientImportFailure("ImportError"))
    line = _owner_time_text(mod)
    assert "(client_import" in line, line
    assert "owner time used 0 ms, wall 2000 ms since hook start" in line, line


def test_c4_the_hook_deadline_line_carries_no_fire_budget_clause(home, monkeypatch):
    """c4 (site, colleague round 1): for `hook_deadline` the older `; failed E ms into the 3000 ms fire
    budget` text is NOT printed (E would be a wall figure beside an owner-time budget): 2 s slow
    start, 7 s daemon, 10 ms of owner time gives the deadline wording and both clocks and no three-number
    line; the stderr helper prints nothing for it either. The budget kind keeps its clause (the
    4271 cells). Mutation: print `elapsed_ms` for this kind again -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    clock.advance(2.0)
    conn = mod._owner_conn()
    conn.execute(SQL_COUNT)
    clock.advance(7.0)
    mod._check_db_liveness(str(home / "knowledge.db"))
    line = _owner_time_text(mod)
    assert "(hook_deadline" in line, line
    assert "fire budget" not in line and "failed 7010 ms" not in line, line
    assert "hook deadline reached at 8500 ms of the 10000 ms hook timeout" in line, line
    assert "owner time used 10 ms, wall 9010 ms since hook start" in line, line
    assert mod._owner_bound_elapsed_text(mod._OWNER_RUN["failure"]) == ""


def test_c4_the_shared_formatter_output_is_untouched_and_still_in_the_line(home, monkeypatch):
    """The shared `_hooklib.owner_bound_elapsed_text` is NOT changed (three hooks use it; other
    tests pin it); the surface line still carries its `; failed E ms into the B ms fire budget`
    text, and the new clause comes after it, before the block list and the remedy. Mutation:
    change the shared formatter's output, or put the clause after the remedy (lost to the cut)
    -> red."""
    mod, clock, stub = _hook(home, monkeypatch, cost=1.0)
    conn = mod._owner_conn()
    for _ in range(3):
        conn.execute(SQL_COUNT)
    mod._check_db_liveness(str(home / "knowledge.db"))
    line = _owner_time_text(mod)
    shared = "; failed 3000 ms into the 3000 ms fire budget"
    assert shared in line
    assert line.index(shared) < line.index("owner time used") < line.index("This prompt's")
    assert "To read the store directly meanwhile" in line


# ---- the figure beside the fire budget is OWNER time (the budget counts owner time) ----------

class _OwnerTime:
    """A connection stand-in: `_record_owner_failure` reads only `owner_time`, in seconds."""

    def __init__(self, seconds):
        self.owner_time = seconds


def _fail_with(home, monkeypatch, kind, owner_s, wall_s):
    """The surface hook records its first failure of `kind` when the connection has used `owner_s`
    of owner time and `wall_s` of wall time have passed since the hook started (and since the
    connection was made, so the wall-clock `elapsed_ms` is `wall_s` too: a hook that printed it
    would show the wall figure). Returns the module."""
    mod, clock, stub = _hook(home, monkeypatch)
    mod._OWNER_RUN["t0"] = clock()
    mod._OWNER_RUN["conn"] = _OwnerTime(owner_s)
    clock.advance(wall_s)
    results = {"unavailable": ec.Unavailable(socket_path="/x/sock", bound=0.37, agent_steps=["a"],
                                             human_steps=["h"], reason="timeout"),
               "rejected": ec.Rejected(reason="unknown_operation", detail="d", remedy="r")}
    assert mod._record_owner_failure("calibration", ec.OwnerReadError(kind, results.get(kind)))
    return mod


def _figure_beside_the_budget(text):
    m = re.search(r"failed (\d+) ms into the 3000 ms fire budget", text)
    assert m, text
    return int(m.group(1))


@pytest.mark.parametrize("kind", ["unavailable", "budget_exhausted", "rejected", "unusable_answer"])
def test_n1_a_slow_daemon_and_a_fast_owner_print_the_owner_time_beside_the_budget(kind, home, monkeypatch):
    """N1 (the issue's own case): the owner used 12 ms, 9010 ms of wall time passed. The figure
    beside the 3000 ms budget is 12, never a number over the budget it counts against; both clocks
    stay in their own clause. RED on the base code (`failed 9010 ms`). Mutations: pass `elapsed_ms`
    or `wall_ms` to the formatter -> red."""
    mod = _fail_with(home, monkeypatch, kind, owner_s=0.012, wall_s=9.010)
    line = _owner_time_text(mod)
    assert "failed 12 ms into the 3000 ms fire budget" in line, line
    assert "owner time used 12 ms, wall 9010 ms since hook start" in line, line
    assert _figure_beside_the_budget(line) <= 3000, line


def test_n2_an_unknown_owner_time_prints_no_fire_budget_text_and_no_none(home, monkeypatch):
    """N2: `owner_ms` is None (the connection's owner time cannot be read) while the wall time is
    known: no `fire budget` clause, no `None`. Mutation: fall back to the wall figure -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    mod._OWNER_RUN["t0"] = clock()
    mod._OWNER_RUN["conn"] = object()          # no owner_time attribute -> owner_ms None
    clock.advance(9.0)
    assert mod._record_owner_failure("calibration", ec.OwnerReadError("budget_exhausted", None))
    f = mod._OWNER_RUN["failure"]
    assert f["owner_ms"] is None
    line = _owner_time_text(mod)
    assert "fire budget" not in line and "None" not in line, line
    mod._OWNER_RUN["failure"]["wall_ms"] = 9000   # the wall time is set, the owner time is still unknown
    line = _owner_time_text(mod)
    assert "fire budget" not in line and "None" not in line, line


def test_n3_no_connection_prints_zero_owner_ms_beside_the_budget(home, monkeypatch):
    """N3: a failure before any connection (the client cannot be imported): owner time is 0, which
    is true. Mutation: treat 0 as unknown (falsy check) -> the clause disappears -> red."""
    mod, clock, stub = _hook(home, monkeypatch)
    clock.advance(2.0)
    assert mod._OWNER_RUN["conn"] is None
    assert mod._record_owner_failure("focused_ids", mod._ClientImportFailure("ImportError"))
    assert mod._OWNER_RUN["failure"]["owner_ms"] == 0
    mod._OWNER_RUN["failure"]["elapsed_ms"] = 2000   # a wall figure that must not be the one printed
    line = _owner_time_text(mod)
    assert "failed 0 ms into the 3000 ms fire budget" in line, line


# N4: a `hook_deadline` failure prints no fire-budget clause -- already pinned by
# test_c4_the_hook_deadline_line_carries_no_fire_budget_clause above (it also pins the helper's
# empty return); not duplicated here.


@pytest.mark.parametrize("kind", ["unavailable", "budget_exhausted"])
def test_n5_the_stderr_line_carries_the_owner_figure_under_its_cut(kind, home, monkeypatch, capsys):
    """N5: the stderr line prints the same owner figure as the loud line and stays within 300
    characters, also with a long site. Mutation: the stderr line uses the wall figure -> red."""
    mod = _fail_with(home, monkeypatch, kind, owner_s=0.012, wall_s=9.010)
    mod._write_owner_stderr_lines()
    err = capsys.readouterr().err
    assert f"engram-surface-hook: owner read failed: {kind} at calibration" in err, err
    assert "failed 12 ms into the 3000 ms fire budget" in err, err
    assert "9010 ms into" not in err
    assert all(len(ln) <= 300 for ln in err.splitlines()), err
    mod._OWNER_RUN["failure"]["site"] = "s" * 400
    mod._write_owner_stderr_lines()
    err = capsys.readouterr().err
    assert err.strip() and all(len(ln) <= 300 for ln in err.splitlines()), err


# ---- main(): the whole fire, the real owner (the in-process fake), the fake clock -------------

def _main_fire(home, monkeypatch, daemon_s: float):
    """One full main() fire with the owner flag ON: the daemon stub advances the fake clock by
    `daemon_s`; every owner request advances it 10 ms and is then answered by the real client
    against the in-process fake owner. -> (Run, ReadStub)."""
    make_surface_store(home)
    set_config(home, flag=True)
    reset_state(home)
    clock = Clock()
    mod = load_hook(home, monkeypatch)
    mod.time = FakeTime(clock)
    mod._HOOK_STARTED = clock()
    real_read = ec.read
    stub = ReadStub(clock, cost=0.01, passthrough=real_read)
    monkeypatch.setattr(ec, "_monotonic", clock)
    orig_daemon = mod.query_daemon

    def slow_daemon(*a, **k):
        clock.advance(daemon_s)
        return orig_daemon(*a, **k)
    mod.query_daemon = slow_daemon
    with owner_of("fake", home):
        monkeypatch.setattr(ec, "read", stub)
        run = run_main(mod)
    return run, stub, clock


def _ctx_and_err(run):
    return run.ctx + "\n" + run.stderr


def test_c1_main_a_5s_daemon_leaves_every_owner_read_sent_and_unrefused(home, monkeypatch):
    """c1 (whole fire): a 5 s daemon, 10 ms owner reads. The liveness read (the restore-state read
    it derives from) is sent AFTER the daemon, nothing is refused, and no owner failure line
    reaches stdout or stderr. RED on the old code (the liveness read is refused budget_exhausted
    and the loud line appears). Mutation M1 -> red."""
    run, stub, clock = _main_fire(home, monkeypatch, daemon_s=5.0)
    assert run.exc == "SystemExit(0)", run.exc
    text = _ctx_and_err(run)
    assert "ENGRAM UNAVAILABLE" not in text and "owner read failed" not in text, text
    liveness = [s for s in stub.sent if s[2] == SQL_EMBED]
    assert liveness and liveness[0][3] >= T0 + 5.0, stub.sent


def test_c3_main_a_9s_daemon_refuses_every_later_owner_read_by_name_and_c4_the_line_says_so(home, monkeypatch):
    """c3 + c4 (whole fire): a 9 s daemon. No owner request is sent after it; the loud line names
    `hook_deadline`, the hook deadline and both clocks, and survives the line's length cut
    together with the remedy. RED on the old code. Mutations M3/M4/M7/M8 -> red."""
    run, stub, clock = _main_fire(home, monkeypatch, daemon_s=9.0)
    assert run.exc == "SystemExit(0)", run.exc
    assert all(s[3] < T0 + 9.0 for s in stub.sent), stub.sent
    ctx = run.ctx
    m = re.search(r"owner read failed at \w+ \(hook_deadline[^)]*\)", ctx)
    assert m, ctx
    assert "hook deadline reached at 8500 ms of the 10000 ms hook timeout" in m.group(0), m.group(0)
    assert re.search(r"owner time used \d+ ms, wall 9\d{3} ms since hook start", m.group(0)), m.group(0)
    assert "To read the store directly meanwhile" in ctx
