"""Cells for the checkpoint order change (part of #2652, unit S-4.5 (o)).

The order under test: snapshot (capture only), turn counter, session-log line,
commit phase, health snapshot, diagnosis, diagnostic row, then ``git gc`` once.
The commit phase is ``enqueue_job`` on the async path, and stage, commit, push on
the sync path.

Cells: T5 (the process dies, or the snapshot fails), T7 (the turn number is an
argument and every record carries it), T10 (the snapshot step has a time bound,
and ``git gc`` is outside it), T11 (a snapshot step that finishes late). The
last block holds the cells for the commit phase, the stuck-step report, the
step's own connection, and captures that fail.
Tests with ``pin`` in the name hold on the code before the change as well.

Seams. Nothing here names a new product function; the patches sit on the
in-process work below ``engram_core._commit_snapshot``, which the old and the
new order both reach:

- async path: ``engram_snapshot_worker.write_durable_snapshot`` (the database
  copy). ``start_worker`` is a no-op, so the queued job and its snapshot file
  stay on disk to be read.
- sync path: ``engram_backup.dump_stripped``; ``start_worker`` raises, which is
  the product's own route to the sync path.
- commit phase: ``engram_snapshot_worker.enqueue_job`` (async) and
  ``engram_core._git`` (sync).
- the time bound: ``engram_lifecycle.SNAPSHOT_STEP_TIMEOUT_S``. This name is
  CHOSEN HERE; the product has to provide it (seconds, at least 60).
"""

import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "engram"
BOUND_NAME = "SNAPSHOT_STEP_TIMEOUT_S"
OLD_TURN = 7
NEW_TURN = 8
MARGIN_S = 4.0  # what a checkpoint of an empty store may take on top of the bound


# ---------------------------------------------------------------------------
# Fixtures and readers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _put_the_health_package_back():
    """The fixture below re-imports ``health``; restore the earlier module
    objects afterwards (same reason as the health wiring tests)."""
    saved = {k: v for k, v in sys.modules.items() if k == "health" or k.startswith("health.")}
    yield
    for key in [k for k in sys.modules if k == "health" or k.startswith("health.")]:
        del sys.modules[key]
    sys.modules.update(saved)


class Env:
    def __init__(self, server, home, monkeypatch):
        self.server = server
        self.core = server.core
        self.home = home
        self.monkeypatch = monkeypatch
        import engram_snapshot_worker
        self.worker = engram_snapshot_worker

    def use_async_path(self):
        self.monkeypatch.setattr(self.worker, "start_worker", lambda *a, **k: None)

    def use_sync_path(self):
        def unavailable(*a, **k):
            raise RuntimeError("test: no snapshot worker")
        self.monkeypatch.setattr(self.worker, "start_worker", unavailable)

    def set_bound(self, seconds):
        self.monkeypatch.setattr(sys.modules["engram_lifecycle"], BOUND_NAME, seconds, raising=False)

    def advance(self, message="cell advance"):
        return json.loads(self.server.engram_advance_turn(payload_json=json.dumps({"message": message})))

    def nap(self, message="cell nap"):
        return json.loads(self.server.engram_checkpoint(payload_json=json.dumps({"message": message})))

    def counter(self):
        return _counter(self.home)

    def jobs(self):
        queue = self.home / "db-backup" / ".pending" / "queue.jsonl"
        if not queue.exists():
            return []
        entries = [json.loads(line) for line in queue.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [e for e in entries if e.get("type") == "job"]

    def headers(self):
        return _headers(self.home)

    def health_files(self):
        directory = self.home / "health-snapshots"
        if not directory.is_dir():
            return []
        return sorted(p for p in directory.iterdir() if re.match(r"^\d+-(post_dream|nap)-.*\.json$", p.name))

    def diagnostic_rows(self):
        conn = self.core._get_db()
        try:
            return [(r["turn"], r["checkpoint_mode"]) for r in conn.execute(
                "SELECT turn, checkpoint_mode FROM diagnostic_history ORDER BY id").fetchall()]
        finally:
            conn.close()


def _counter(home):
    return json.loads((home / "config.json").read_text(encoding="utf-8"))["memory"]["current_turn"]


def _headers(home):
    log = home / "session_log.md"
    if not log.exists():
        return []
    return re.findall(r"^## (Turn \d+|Nap \(turn \d+\)) ", log.read_text(encoding="utf-8"), re.M)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_") or key == "health" or key.startswith("health."):
            del sys.modules[key]
    import server
    server._configure_paths(str(home))
    server._ensure_data_dir()
    server.core._set_current_turn(OLD_TURN)
    return Env(server, home, monkeypatch)


class Gate:
    """A step that does not return until released."""

    def __init__(self):
        self.release = threading.Event()
        self.calls = []

    def wrap(self, real):
        def held(*args, **kwargs):
            self.calls.append(args)
            self.release.wait(60)
            return real(*args, **kwargs)
        return held


@pytest.fixture
def gate(env):
    before = set(threading.enumerate())
    g = Gate()
    yield g
    g.release.set()
    deadline = time.monotonic() + 10
    for thread in set(threading.enumerate()) - before:
        thread.join(max(0.0, min(3.0, deadline - time.monotonic())))


def _hold_snapshot(env, gate, path):
    if path == "async":
        env.use_async_path()
        env.monkeypatch.setattr(env.worker, "write_durable_snapshot", gate.wrap(env.worker.write_durable_snapshot))
    else:
        env.use_sync_path()
        import engram_backup
        env.monkeypatch.setattr(engram_backup, "dump_stripped", gate.wrap(engram_backup.dump_stripped))


def _within(limit, call):
    """Run ``call`` in a thread; fail the test if it has not returned after ``limit`` seconds."""
    box = {}

    def run():
        try:
            box["value"] = call()
        except BaseException as exc:  # handed to the test thread below
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(limit)
    if thread.is_alive():
        pytest.fail(f"the checkpoint did not answer within {limit:.1f} s: no time bound on the snapshot step "
                    f"(or the bound is not read from engram_lifecycle.{BOUND_NAME})")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _vc_text(reply):
    return json.dumps(reply.get("version_control"))


def _age_the_running_step(env, seconds):
    """Make the unfinished step look ``seconds`` older, so that it is past the bound (stuck)."""
    step = env.core._snapshot_step
    assert step is not None and not step.finished, "the premise: an earlier step is still running"
    step.started -= seconds


# ---------------------------------------------------------------------------
# T5: the process dies during the snapshot; a snapshot that fails
# ---------------------------------------------------------------------------

_CHILD = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
import server
server._configure_paths(sys.argv[2])
import engram_snapshot_worker as worker
worker.start_worker = lambda *a, **k: None
if sys.argv[3] == "die":
    worker.write_durable_snapshot = lambda *a, **k: os._exit(77)
print(server.engram_advance_turn(payload_json=json.dumps({"message": "child " + sys.argv[3]})))
"""


def _child(env, how):
    return subprocess.run([sys.executable, "-c", _CHILD, str(SRC), str(env.home), how],
                          capture_output=True, text=True, timeout=90, env=dict(os.environ))


def test_T5_death_during_snapshot_leaves_counter_and_log_then_retry_advances_once(env):
    died = _child(env, "die")
    assert died.returncode == 77, f"the child did not die in the snapshot step: {died.returncode} {died.stderr[-800:]}"
    assert env.counter() == OLD_TURN, "the counter moved although the process died in the snapshot"
    assert f"Turn {NEW_TURN}" not in env.headers(), "the session log names a turn that did not happen"
    assert (NEW_TURN, "session") not in env.diagnostic_rows()

    again = _child(env, "live")
    assert again.returncode == 0, again.stderr[-800:]
    assert env.counter() == NEW_TURN, "calling again after the death must give N+1"
    assert env.headers().count(f"Turn {NEW_TURN}") == 1


def test_T5_pin_snapshot_that_returns_an_error_still_advances(env):
    env.use_sync_path()
    calls = []

    def failed(*args, **kwargs):
        calls.append(1)
        raise OSError("PIN-SNAPSHOT-ERROR")

    # Its failure makes the sync path RETURN git_committed False with the reason.
    env.monkeypatch.setattr(env.core, "_generate_snapshot", failed)
    reply = env.advance()
    assert calls, "the failing step was never called: the pin would be vacuous"
    assert env.counter() == NEW_TURN, "a failed snapshot must not stop the advance"
    assert "PIN-SNAPSHOT-ERROR" in _vc_text(reply)


def _raising_copy(env, calls):
    env.use_async_path()

    def boom(*args, **kwargs):
        calls.append(1)
        raise OSError("PIN-SNAPSHOT-RAISE")

    env.monkeypatch.setattr(env.worker, "write_durable_snapshot", boom)


def test_T5_pin_snapshot_that_raises_still_advances_the_counter(env):
    calls = []
    _raising_copy(env, calls)
    try:
        env.advance()
    except OSError:
        pass  # before the change the exception escapes; the next cell covers the reply
    assert calls
    assert env.counter() == NEW_TURN


def test_T5_snapshot_that_raises_is_reported_in_the_reply(env):
    calls = []
    _raising_copy(env, calls)
    reply = env.advance()
    assert env.counter() == NEW_TURN
    assert reply.get("current_turn") == NEW_TURN
    assert "PIN-SNAPSHOT-RAISE" in _vc_text(reply)
    env.advance()
    assert len(calls) == 2, "a snapshot that raised must not leave the step marked as still running"
    assert env.counter() == NEW_TURN + 1


# ---------------------------------------------------------------------------
# T7: the turn is an argument, and every record carries it
# ---------------------------------------------------------------------------


def test_T7_snapshot_step_is_given_the_target_turn_while_the_counter_is_still_old(env):
    env.use_async_path()
    real = env.worker.write_durable_snapshot
    seen = []

    def spy(conn, turn, seq):
        seen.append({"argument": turn, "counter": env.counter(), "headers": env.headers()})
        return real(conn, turn, seq)

    env.monkeypatch.setattr(env.worker, "write_durable_snapshot", spy)
    env.advance()
    assert len(seen) == 1
    assert seen[0]["counter"] == OLD_TURN, "the counter must still be N while the snapshot is taken"
    assert seen[0]["argument"] == NEW_TURN, "the snapshot step must be given N+1 as an argument"
    assert f"Turn {NEW_TURN}" not in seen[0]["headers"], "the log line comes after the counter"


def test_T7_pin_five_places_say_the_new_turn(env):
    env.use_async_path()
    reply = env.advance()
    assert env.counter() == NEW_TURN and reply["current_turn"] == NEW_TURN and reply["previous_turn"] == OLD_TURN

    jobs = env.jobs()
    assert [j["turn"] for j in jobs] == [NEW_TURN], "queued job"
    name = jobs[0]["snapshot"]
    assert name == f"snapshot-{NEW_TURN}-{jobs[0]['seq']}.db", "snapshot name"
    assert (env.home / "db-backup" / ".pending" / name).is_file()
    assert env.headers() == [f"Turn {NEW_TURN}"], "session log header"
    assert env.diagnostic_rows() == [(NEW_TURN, "session")], "diagnostic row"
    health = env.health_files()
    assert len(health) == 1 and health[0].name.startswith(f"{NEW_TURN}-post_dream-"), "health snapshot name"
    assert json.loads(health[0].read_text(encoding="utf-8"))["turn"] == NEW_TURN, "health snapshot content"


def test_T7_pin_a_nap_passes_the_current_turn(env):
    env.use_async_path()
    env.nap()
    assert env.counter() == OLD_TURN
    assert [j["turn"] for j in env.jobs()] == [OLD_TURN]
    assert env.headers() == [f"Nap (turn {OLD_TURN})"]
    assert env.diagnostic_rows() == [(OLD_TURN, "nap")]


def test_T7_pin_new_node_count_uses_the_old_turn(env):
    env.use_async_path()
    conn = env.core._get_db()
    try:
        conn.execute("INSERT INTO nodes (id, type, claim, created_at, recall_turn) VALUES (?, ?, ?, ?, ?)",
                     ("cell-node-of-turn-n", "observation", "made in turn N", env.core._now(), OLD_TURN))
        conn.commit()
    finally:
        conn.close()
    assert env.advance()["new_nodes_this_session"] == 1


# ---------------------------------------------------------------------------
# T10: the time bound, and git gc outside the step
# ---------------------------------------------------------------------------


def test_T10_bound_is_a_module_constant_of_at_least_60_seconds(env):
    bound = getattr(sys.modules["engram_lifecycle"], BOUND_NAME, None)
    assert bound is not None, f"engram_lifecycle.{BOUND_NAME} does not exist"
    assert bound >= 60


@pytest.mark.parametrize("path", ["async", "sync"])
def test_T10_snapshot_step_that_never_returns_advance_answers_within_the_bound(env, gate, path):
    _hold_snapshot(env, gate, path)
    env.set_bound(0.5)
    reply = _within(0.5 + MARGIN_S, env.advance)
    assert len(gate.calls) == 1, "the held step was never entered"
    assert env.counter() == NEW_TURN, "the counter moves by exactly one"
    assert reply["current_turn"] == NEW_TURN and reply["turn_advanced"] is True
    assert "timed out" in _vc_text(reply)
    assert env.headers() == [f"Turn {NEW_TURN}"]


def test_T10_snapshot_step_that_never_returns_nap_answers_within_the_bound(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(0.5)
    reply = _within(0.5 + MARGIN_S, env.nap)
    assert len(gate.calls) == 1
    assert env.counter() == OLD_TURN
    assert "timed out" in _vc_text(reply)


def _recording_gc(env, seconds):
    seen = []

    def slow_gc(*args, **kwargs):
        seen.append({"counter": env.counter(), "rows": env.diagnostic_rows()})
        time.sleep(seconds)
        return {"ran": True, "marker": "gc-of-this-test"}

    env.monkeypatch.setattr(env.core, "_maybe_run_daily_git_gc", slow_gc)
    return seen


@pytest.mark.parametrize("path,tool,turn,mode", [
    ("async", "advance", NEW_TURN, "session"),
    ("sync", "advance", NEW_TURN, "session"),
    ("async", "nap", OLD_TURN, "nap"),
])
def test_T10_gc_slower_than_the_bound_runs_once_after_the_counter_and_the_row(env, path, tool, turn, mode):
    env.use_async_path() if path == "async" else env.use_sync_path()
    env.set_bound(2.0)
    seen = _recording_gc(env, 2.5)
    reply = _within(2.0 + 2.5 + MARGIN_S, getattr(env, tool))
    assert len(seen) == 1, f"git gc ran {len(seen)} times"
    assert seen[0]["counter"] == turn, "git gc ran before the counter moved, so it can delay the advance"
    assert (turn, mode) in seen[0]["rows"], "git gc must come after the diagnostic row"
    assert "timed out" not in _vc_text(reply), "a slow git gc was counted against the snapshot step"
    assert reply["version_control"]["git_gc"]["marker"] == "gc-of-this-test"


@pytest.mark.parametrize("mode", ["emergency", "recovery"])
def test_T10_emergency_and_recovery_dumps_run_no_gc(env, mode):
    env.use_sync_path()
    seen = _recording_gc(env, 0)
    # The walguard callers will pass the current turn; its parameter name is not fixed here.
    turn_kwargs = {name: OLD_TURN for name in inspect.signature(env.core._commit_snapshot).parameters
                   if "turn" in name}
    conn = env.core._get_db()
    try:
        result = env.core._commit_snapshot(conn, "dump", mode, skip_checkpoint=True, **turn_kwargs)
    finally:
        conn.close()
    assert result.get("git_committed") is True, f"an emergency or recovery dump commits inline: {result}"
    assert _git_out(env, "log", "-1", "--format=%s") == f"[{mode}] dump"
    assert seen == [], "an emergency or recovery dump must not run git gc"


# ---------------------------------------------------------------------------
# T11: a snapshot step that finishes after the timeout
# ---------------------------------------------------------------------------


def test_T11_late_snapshot_keeps_its_turn_and_no_second_one_starts(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(0.5)
    first = _within(0.5 + MARGIN_S, env.advance)
    assert "timed out" in _vc_text(first)
    assert env.counter() == NEW_TURN

    # A long bound now, and a step older than it: only an immediate answer can meet the limit.
    env.set_bound(30.0)
    _age_the_running_step(env, 100)
    second = _within(MARGIN_S, env.advance)
    assert "previous snapshot still running" in _vc_text(second)
    assert len(gate.calls) == 1, "a second snapshot was started behind the stuck one"
    assert env.counter() == NEW_TURN + 1

    gate.release.set()
    deadline = time.monotonic() + 10
    while not env.jobs() and time.monotonic() < deadline:
        time.sleep(0.05)
    jobs = env.jobs()
    assert [j["turn"] for j in jobs] == [NEW_TURN], "the late record names the turn it was started with"
    assert jobs[0]["snapshot"].startswith(f"snapshot-{NEW_TURN}-")
    assert (env.home / "db-backup" / ".pending" / jobs[0]["snapshot"]).is_file()
    assert env.counter() == NEW_TURN + 1, "the late finish moved the counter"

    # The late thread has ended (or ends now): snapshots start again.
    deadline = time.monotonic() + 10
    reply = env.nap()
    while "still running" in _vc_text(reply) and time.monotonic() < deadline:
        time.sleep(0.1)
        reply = env.nap()
    assert "still running" not in _vc_text(reply), "the step stays marked as running after it finished"
    assert [j["turn"] for j in env.jobs()] == [NEW_TURN, NEW_TURN + 1]


def test_T10_timed_out_and_still_running_snapshots_are_recorded_as_no_backup(env, gate):
    """A timed-out step counts as failed, so the record a compaction reads must
    not say the backup is good: not after the timeout, and not on the next
    checkpoint while the step is still running."""
    _hold_snapshot(env, gate, "async")
    env.set_bound(0.5)
    record = env.home / "compact" / "last-checkpoint.json"

    first = _within(0.5 + MARGIN_S, env.nap)
    assert "timed out" in _vc_text(first)
    assert json.loads(record.read_text(encoding="utf-8"))["backup_ok"] is False, "after the timeout"

    record.unlink()  # the next assertion must read the second checkpoint's own record
    env.set_bound(30.0)
    _age_the_running_step(env, 100)
    second = _within(MARGIN_S, env.nap)
    assert "previous snapshot still running" in _vc_text(second)
    assert len(gate.calls) == 1
    assert json.loads(record.read_text(encoding="utf-8"))["backup_ok"] is False, "while still running"


# ---------------------------------------------------------------------------
# The commit phase comes after the counter and the log line
# ---------------------------------------------------------------------------


def _git_out(env, *args):
    result = env.core._git(*args)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def _state(env):
    return {"counter": env.counter(), "headers": env.headers()}


def _spy_commit_phase(env, path, hold=None):
    """Record the state on disk each time a commit phase begins; ``hold`` blocks it there."""
    seen = []
    if path == "async":
        real = env.worker.enqueue_job

        def spy(*args, **kwargs):
            seen.append(dict(_state(env), health=len(env.health_files())))
            if hold is not None:
                hold.release.wait(60)
            return real(*args, **kwargs)

        env.monkeypatch.setattr(env.worker, "enqueue_job", spy)
    else:
        real_git = env.core._git

        def spy_git(*args, **kwargs):
            # one ``git add`` of the file set per commit phase
            if args[:1] == ("add",) and "config.json" in args:
                seen.append(dict(_state(env), health=len(env.health_files())))
                if hold is not None:
                    hold.release.wait(60)
            return real_git(*args, **kwargs)

        env.monkeypatch.setattr(env.core, "_git", spy_git)
    return seen


def _wait_for(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


def test_commit_pin_async_queues_after_the_counter_and_the_log_line(env):
    env.use_async_path()
    seen = _spy_commit_phase(env, "async")
    reply = env.advance()
    assert len(seen) == 1
    assert seen[0]["counter"] == NEW_TURN, "queued before the counter moved"
    assert f"Turn {NEW_TURN}" in seen[0]["headers"], "queued before the log line"
    assert seen[0]["health"] == 0, "the commit phase comes before the health snapshot"
    version_control = reply["version_control"]
    assert version_control["enqueued_turn"] == NEW_TURN
    assert version_control["enqueued_seq"] == env.jobs()[0]["seq"]
    assert "snapshot_lag" in version_control


def test_commit_pin_sync_commit_holds_the_new_turn_and_follows_the_header(env):
    """``session_log.md`` is in ENGRAM_GITIGNORE_PATTERNS, so no commit carries it:
    the header is checked on disk, at the moment the commit phase begins."""
    env.use_sync_path()
    seen = _spy_commit_phase(env, "sync")
    env.advance()
    assert len(seen) == 1 and seen[0]["health"] == 0
    assert f"Turn {NEW_TURN}" in seen[0]["headers"], "committed before the log line"
    assert _git_out(env, "log", "-1", "--format=%s") == "[session] cell advance"
    committed = json.loads(_git_out(env, "show", "HEAD:config.json"))
    assert committed["memory"]["current_turn"] == NEW_TURN, "config.json in the commit"


@pytest.mark.parametrize("path", ["async", "sync"])
def test_commit_late_step_runs_one_commit_phase_and_holds_the_guard_until_it_ends(env, gate, path):
    _hold_snapshot(env, gate, path)
    commit_gate = Gate()
    seen = _spy_commit_phase(env, path, hold=commit_gate)
    env.set_bound(0.5)
    try:
        first = _within(0.5 + MARGIN_S, env.advance)
        assert "timed out" in _vc_text(first)
        assert seen == [], "a commit phase ran while the capture was not finished"

        gate.release.set()
        assert _wait_for(lambda: len(seen) >= 1), "the late step never ran its commit phase"

        # The capture is over and the commit phase is not: the guard is still held.
        env.set_bound(30.0)
        _age_the_running_step(env, 100)
        second = _within(MARGIN_S, env.nap)
        assert "previous snapshot still running" in _vc_text(second)
        assert len(gate.calls) == 1, "a second snapshot started before the commit phase ended"
    finally:
        commit_gate.release.set()

    if path == "async":
        assert _wait_for(lambda: env.jobs())
        assert [j["turn"] for j in env.jobs()] == [NEW_TURN]
    else:
        assert _wait_for(lambda: "cell advance" in _git_out(env, "log", "--all", "--format=%s"))
        assert _git_out(env, "log", "--all", "--format=%s").count("[session] cell advance") == 1
        committed = json.loads(_git_out(env, "show", "HEAD:config.json"))
        assert committed["memory"]["current_turn"] == NEW_TURN
    time.sleep(0.3)  # room for a wrong second commit phase to show
    assert len(seen) == 1, f"{len(seen)} commit phases for one capture"
    assert seen[0]["counter"] == NEW_TURN and f"Turn {NEW_TURN}" in seen[0]["headers"], "before the log line"


@pytest.mark.parametrize("path", ["async", "sync"])
def test_commit_pin_missing_config_is_refused_before_any_capture(env, path):
    env.use_async_path() if path == "async" else env.use_sync_path()
    env.core._get_db().close()  # an existing store: without one this is a fresh install
    assert (env.home / "knowledge.db").exists()
    (env.home / "config.json").unlink()
    # The suite's guard bypass would let a later connection seed a default config.
    env.monkeypatch.delenv("ENGRAM_NO_DB_GUARDS", raising=False)
    reply = env.advance()
    assert "error" in reply
    assert list(env.home.glob("db-backup/**/*.db")) == [], "a snapshot file was written"
    assert env.jobs() == []
    assert not (env.home / "knowledge.sql").exists()
    assert env.headers() == []
    assert not (env.home / "config.json").exists()


# ---------------------------------------------------------------------------
# A stuck step is reported by every later checkpoint
# ---------------------------------------------------------------------------


def test_stuck_step_is_named_by_turn_age_and_remedy_on_every_checkpoint(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(0.5)
    _within(0.5 + MARGIN_S, env.advance)  # the stuck step belongs to turn 8
    env.set_bound(30.0)  # so a reply that quotes the bound as the age is wrong
    _age_the_running_step(env, 100)  # past the bound: no wait, and the restart advice applies
    backup_ok = sys.modules["engram_lifecycle"]._backup_ok
    for tool in (env.advance, env.nap):  # the counter is at 9 from here on
        text = _vc_text(_within(MARGIN_S, tool))
        assert "previous snapshot still running" in text
        assert re.search(rf"turn\D{{0,3}}{NEW_TURN}\b", text, re.I), f"the stuck step's turn: {text}"
        ages = [float(n) for n in re.findall(r"running for\D{0,6}(\d+(?:\.\d+)?)\s*(?:s\b|sec)", text)]
        assert any(100 <= age < 125 for age in ages), f"how long it has been running: {text}"
        assert "restart" in text.lower(), f"what clears it: {text}"
        assert backup_ok(json.loads(text)) is False
    record = json.loads((env.home / "compact" / "last-checkpoint.json").read_text(encoding="utf-8"))
    assert record["backup_ok"] is False


# ---------------------------------------------------------------------------
# The snapshot step uses its own connection, on its own thread
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["async", "sync"])
def test_step_runs_on_its_own_thread_with_a_connection_made_there(env, path):
    env.use_async_path() if path == "async" else env.use_sync_path()
    caller = threading.current_thread()
    made = {}  # id(connection) -> (connection, creating thread); the reference keeps ids unique
    real_get_db = env.core._get_db

    def get_db(*args, **kwargs):
        conn = real_get_db(*args, **kwargs)
        made[id(conn)] = (conn, threading.current_thread())
        return conn

    env.monkeypatch.setattr(env.core, "_get_db", get_db)
    seen = []

    def check(conn):
        current = threading.current_thread()
        creator = made.get(id(conn), (None, None))[1]
        try:
            conn.execute("SELECT 1")
            usable = True
        except Exception:
            usable = False
        seen.append({"own_thread": current is not caller, "creator_ok": creator in (None, current),
                     "usable": usable})

    if path == "async":
        real = env.worker.write_durable_snapshot

        def spy(conn, turn, seq):
            check(conn)
            return real(conn, turn, seq)

        env.monkeypatch.setattr(env.worker, "write_durable_snapshot", spy)
    else:
        real = env.core._generate_snapshot

        def spy(conn, *args, **kwargs):
            check(conn)
            return real(conn, *args, **kwargs)

        env.monkeypatch.setattr(env.core, "_generate_snapshot", spy)
    env.advance()
    assert seen, "the step was never reached"
    assert seen[0]["usable"], "the step was given a connection made on another thread"
    assert seen[0]["creator_ok"], "the step was given a connection made on another thread"
    assert seen[0]["own_thread"], "the snapshot step must run on its own thread"


# ---------------------------------------------------------------------------
# A capture that fails is not recorded as a good backup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["sql-dump", "dump-split", "graph-snapshot", "database-copy-raises"])
def test_failed_capture_is_recorded_as_no_backup(env, failure):
    env.use_async_path() if failure == "database-copy-raises" else env.use_sync_path()
    calls = []

    def boom(*args, **kwargs):
        calls.append(1)
        raise OSError("capture failed")

    import engram_backup
    target, name = {
        "sql-dump": (engram_backup, "dump_stripped"),
        "dump-split": (env.worker, "split_knowledge_dump"),
        "graph-snapshot": (env.core, "_generate_snapshot"),
        "database-copy-raises": (env.worker, "write_durable_snapshot"),
    }[failure]
    env.monkeypatch.setattr(target, name, boom)
    env.nap()
    assert calls
    record = json.loads((env.home / "compact" / "last-checkpoint.json").read_text(encoding="utf-8"))
    assert record["backup_ok"] is False


def _record(env):
    return json.loads((env.home / "compact" / "last-checkpoint.json").read_text(encoding="utf-8"))


def _copy_returns_an_error(env, seam):
    """Make the per-turn capture RETURN ``{"error": ...}``, its real failure shape.
    For the owner's copy: flag on, and an owner that answers with a real copy."""
    env.use_async_path()
    calls = []

    def failed(*args, **kwargs):
        calls.append(1)
        return {"error": "capture failed"}

    env.monkeypatch.setattr(env.worker, seam, failed)
    if seam == "adopt_owner_snapshot":
        def owner(dest):
            source = sqlite3.connect(str(env.core.DB_PATH))
            copy = sqlite3.connect(str(dest))
            try:
                source.backup(copy)
            finally:
                copy.close()
                source.close()
            return "owner", None

        env.monkeypatch.setattr(env.core, "_commit_snapshot_flag_on", lambda: True)
        env.monkeypatch.setattr(env.core, "_ask_owner_for_snapshot", owner)
    return calls


def _key_naming_the_first_path(version_control, text):
    others = {"reason", "sql_dump_error", "db_backup", "binary_backup"}
    return [k for k, v in version_control.items() if k not in others and isinstance(v, str) and text in v]


@pytest.mark.parametrize("seam", ["write_durable_snapshot", "adopt_owner_snapshot"])
@pytest.mark.parametrize("daily_copy", ["written", "already-there"])
def test_verdict_returned_error_with_a_good_fallback_is_a_backup_and_names_the_error(env, seam, daily_copy):
    if daily_copy == "already-there":
        env.use_async_path()
        env.nap("first of the day")
        assert _record(env)["backup_ok"] is True
    calls = _copy_returns_an_error(env, seam)
    version_control = env.nap()["version_control"]
    assert calls, "the seam was not reached"
    assert "sql_dump" in version_control and "sql_dump_error" not in version_control, version_control
    assert ("skipped" in version_control["db_backup"]) is (daily_copy == "already-there")
    assert _key_naming_the_first_path(version_control, "capture failed"), f"first error not named: {version_control}"
    assert _record(env)["backup_ok"] is True


@pytest.mark.parametrize("seam", ["write_durable_snapshot", "adopt_owner_snapshot"])
def test_verdict_returned_error_with_a_failed_dump_is_no_backup_and_names_both(env, seam):
    calls = _copy_returns_an_error(env, seam)
    import engram_backup

    def boom(*args, **kwargs):
        raise OSError("dump failed too")

    env.monkeypatch.setattr(engram_backup, "dump_stripped", boom)
    reply = env.nap()
    assert calls
    assert "capture failed" in _vc_text(reply) and "dump failed too" in _vc_text(reply)
    assert _record(env)["backup_ok"] is False


def test_verdict_git_unavailable_captures_nothing_and_is_no_backup(env):
    env.monkeypatch.setattr(env.core, "_git_available", False)
    env.monkeypatch.setattr(env.core, "_init_git", lambda: None)
    reply = env.nap()
    assert "git unavailable" in _vc_text(reply)
    assert list(env.home.glob("db-backup/**/*.db")) == [], "the premise: nothing was captured"
    assert _record(env)["backup_ok"] is False


@pytest.mark.parametrize("version_control,healthy", [
    (None, False),
    ({}, False),
    ({"git_committed": False, "reason": "anything"}, False),
    ({"db_backup": {"path": "daily.db"}}, False),
    ({"sql_dump": {}}, False),
    ({"sql_dump": {}, "db_backup": {"error": "disk full"}}, False),
    ({"binary_backup": {"error": "x"}, "db_backup": {"path": "daily.db"}}, False),
    ({"sql_dump": {}, "db_backup": {"path": "daily.db"}}, True),
    ({"sql_dump": {}, "db_backup": {"skipped": "same-day copy exists"}}, True),
    ({"binary_backup": {"path": "turn.db"}, "db_backup": {"skipped": "same-day copy exists"}}, True),
])
def test_verdict_needs_evidence_of_a_capture_and_of_the_daily_copy(env, version_control, healthy):
    assert sys.modules["engram_lifecycle"]._backup_ok(version_control) is healthy


@pytest.mark.parametrize("path", ["async", "sync"])
def test_commit_phase_still_runs_once_when_the_counter_write_fails(env, path):
    env.use_async_path() if path == "async" else env.use_sync_path()
    seen = _spy_commit_phase(env, path)
    writes = []

    def unwritable(turn):
        writes.append(turn)
        raise OSError("counter write failed")

    env.monkeypatch.setattr(env.core, "_set_current_turn", unwritable)
    try:
        env.advance()
    except OSError:
        pass  # how the failure is answered is not pinned here
    assert writes == [NEW_TURN]
    assert len(seen) == 1, f"what was captured must be committed once; commit phases: {len(seen)}"
    assert env.counter() == OLD_TURN
    assert f"Turn {NEW_TURN}" not in env.headers(), "the log names a turn that did not happen"


def test_two_checkpoints_that_enter_together_start_one_snapshot(env, gate):
    """The tools run on a thread pool, so two calls can both look for an earlier
    step before either has recorded its own. The first to build a step is held
    there until a second one does the same, or for two seconds if none can."""
    _hold_snapshot(env, gate, "async")
    env.set_bound(3)
    # Not part of the cell: two threads creating a fresh store or repository collide.
    env.core._get_db().close()
    env.core._init_git()
    lifecycle = sys.modules["engram_lifecycle"]
    built = []
    second_arrived = threading.Event()

    class MeetsInTheGap(lifecycle._SnapshotStep):
        def __init__(self, *args, **kwargs):
            built.append(1)
            if len(built) == 1:
                second_arrived.wait(2)
            else:
                second_arrived.set()
            super().__init__(*args, **kwargs)

    env.monkeypatch.setattr(lifecycle, "_SnapshotStep", MeetsInTheGap)
    replies, errors = [], []

    def call_nap(i):
        try:
            reply = env.nap(f"together {i}")
            replies.append(_vc_text(reply))
        except Exception as exc:  # shown by the assertion below
            errors.append(f"{type(exc).__name__}: {exc}")

    calls = [threading.Thread(target=call_nap, args=(i,), daemon=True) for i in range(2)]
    for call in calls:
        call.start()
    for call in calls:
        call.join(30)
    assert len(built) == 1 and len(gate.calls) == 1, f"steps built: {len(built)}, captures: {len(gate.calls)}"
    assert len(replies) == 2, f"a checkpoint did not answer: {errors}"
    # One call timed out on its own step; the other waited for that step to reach the bound, then was refused.
    assert sorted("previous snapshot still running" in text for text in replies) == [False, True], replies
    assert all("timed out" in text or "still running" in text for text in replies), replies
    gate.release.set()
    assert _wait_for(env.jobs), "the one step never queued its job"
    time.sleep(0.2)
    assert len(env.jobs()) == 1


# ---------------------------------------------------------------------------
# A failed commit phase is said; no WAL RESTART on a store marked degraded
# ---------------------------------------------------------------------------


def test_failed_commit_phase_is_in_the_reply_and_in_the_record_the_skill_reads(env):
    env.use_async_path()

    def full(*args, **kwargs):
        raise OSError("queue write failed")

    env.monkeypatch.setattr(env.worker, "enqueue_job", full)
    reply = env.nap()
    assert "queue write failed" in reply["version_control"]["commit_error"]
    record = _record(env)
    assert "queue write failed" in record.get("commit_error", ""), f"the record drops it: {record}"
    assert record["backup_ok"] is True, "the capture is on disk: the verdict does not change"


def test_record_of_a_good_commit_phase_has_no_commit_error(env):
    env.use_async_path()
    env.nap()
    assert "commit_error" not in _record(env)


def test_nap_skill_prints_commit_error_even_when_the_backup_is_ok():
    skill = (SRC / "skills" / "claude" / "engram-nap" / "SKILL.md").read_text(encoding="utf-8")
    verdict = next(p for p in skill.split("\n\n") if "read the backup verdict" in p)
    assert "`commit_error`" in verdict
    assert "Whatever `backup_ok` says" in verdict


@pytest.mark.parametrize("marked", [False, True], ids=["healthy-control", "marked-during-capture"])
@pytest.mark.parametrize("path", ["async", "sync"])
def test_no_wal_restart_once_the_store_is_marked_degraded(env, path, marked):
    import engram_backup
    import engram_walguard

    if path == "async":
        env.use_async_path()
        module, seam = env.worker, "write_durable_snapshot"
    else:
        env.use_sync_path()
        module, seam = engram_backup, "dump_stripped"
    real_capture, captures = getattr(module, seam), []

    def capture(*args, **kwargs):
        result = real_capture(*args, **kwargs)
        captures.append(1)
        if marked:
            engram_walguard.write_degraded_marker(env.home, {"reason": "appeared during the capture"})
        return result

    env.monkeypatch.setattr(module, seam, capture)
    real_get_db, statements = env.core._get_db, []

    def traced(*args, **kwargs):
        conn = real_get_db(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    env.monkeypatch.setattr(env.core, "_get_db", traced)
    env.nap()
    assert captures, "the capture never ran"
    restarts = [s for s in statements if "wal_checkpoint(RESTART)" in s]
    assert len(restarts) == (0 if marked else 1), restarts


# ---------------------------------------------------------------------------
# Two advances that overlap: one advance, one header
# ---------------------------------------------------------------------------


class _Overlap:
    """Call A is held somewhere inside its advance; call B is made meanwhile. A
    is let go only once B has read the turn, so B has seen the old state."""

    def __init__(self, env):
        self.env = env
        self.b_read = threading.Event()
        self.replies, self.errors = {}, {}
        real = env.core._get_memory_config  # every read of the turn goes through it

        def read(*args, **kwargs):
            config = real(*args, **kwargs)
            if threading.current_thread().name == "call-B":
                self.b_read.set()
            return config

        env.monkeypatch.setattr(env.core, "_get_memory_config", read)

    def thread(self, name):
        def call():
            try:
                self.replies[name] = self.env.advance(f"overlap message {name}")
            except Exception as exc:  # shown by the cell
                self.errors[name] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(target=call, name=f"call-{name}", daemon=True)
        thread.start()
        return thread

    def run(self, a_is_inside, let_a_go):
        a = self.thread("A")
        assert a_is_inside.wait(10), "call A never reached the point it is held at"
        b = self.thread("B")
        assert self.b_read.wait(10), "call B never read the turn"
        let_a_go.set()
        a.join(30)
        b.join(30)
        assert not a.is_alive() and not b.is_alive(), "a call did not answer"


def _assert_b_did_nothing(env, overlap, gc_runs):
    assert not overlap.errors, overlap.errors
    a, b = overlap.replies["A"], overlap.replies["B"]
    assert a["current_turn"] == NEW_TURN and a.get("turn_advanced") is not False
    assert b.get("turn_advanced") is False, b
    assert b["status"] == "already_at_target" and b["current_turn"] == NEW_TURN
    assert "another advance" in b["reason"] and "took no snapshot" in b["reason"], b["reason"]
    assert not {"error", "version_control", "diagnostic_snapshot"} & set(b), sorted(b)
    assert env.counter() == NEW_TURN
    assert env.headers() == [f"Turn {NEW_TURN}"]
    assert "overlap message B" not in (env.home / "session_log.md").read_text(encoding="utf-8")
    assert len(env.health_files()) == 1
    assert env.diagnostic_rows() == [(NEW_TURN, "session")]
    assert len(gc_runs) == 1


def _count_gc(env):
    runs = []

    def gc(*args, **kwargs):
        runs.append(1)
        return {"ran": False}

    env.monkeypatch.setattr(env.core, "_maybe_run_daily_git_gc", gc)
    return runs


@pytest.mark.parametrize("path", ["async", "sync"])
def test_overlap_second_advance_during_the_snapshot_does_nothing(env, gate, path):
    _hold_snapshot(env, gate, path)
    env.set_bound(30)
    env.core._get_db().close()
    env.core._init_git()
    gc_runs = _count_gc(env)
    inside = threading.Event()
    env.monkeypatch.setattr(gate, "calls", _Signalling(inside))
    overlap = _Overlap(env)
    overlap.run(inside, gate.release)
    assert len(gate.calls) == 1, "the second call took a snapshot"
    _assert_b_did_nothing(env, overlap, gc_runs)
    if path == "async":
        assert [j["turn"] for j in env.jobs()] == [NEW_TURN]


def test_overlap_second_advance_after_the_counter_is_written_does_nothing(env):
    """The other call is past the counter but not finished: the second one reads
    the NEW turn, and must still not advance again."""
    env.use_async_path()
    env.core._get_db().close()
    env.core._init_git()
    gc_runs = _count_gc(env)
    written, go_on = threading.Event(), threading.Event()
    real = env.core._set_current_turn

    def held_after_writing(turn):
        real(turn)
        written.set()
        go_on.wait(30)

    env.monkeypatch.setattr(env.core, "_set_current_turn", held_after_writing)
    overlap = _Overlap(env)
    overlap.run(written, go_on)
    _assert_b_did_nothing(env, overlap, gc_runs)


def test_overlap_second_advance_advances_when_the_first_one_failed(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(30)
    env.core._get_db().close()
    env.core._init_git()
    real = env.core._set_current_turn

    def fails_for_a(turn):
        if threading.current_thread().name == "call-A":
            raise OSError("counter write failed for A")
        real(turn)

    env.monkeypatch.setattr(env.core, "_set_current_turn", fails_for_a)
    inside = threading.Event()
    env.monkeypatch.setattr(gate, "calls", _Signalling(inside))
    overlap = _Overlap(env)
    overlap.run(inside, gate.release)
    assert "counter write failed for A" in overlap.errors.get("A", ""), (overlap.errors, overlap.replies)
    b = overlap.replies["B"]
    assert b["current_turn"] == NEW_TURN and b.get("turn_advanced") is not False, b
    assert env.counter() == NEW_TURN
    assert env.headers() == [f"Turn {NEW_TURN}"]


def test_overlap_a_turn_moved_from_outside_while_waiting_is_not_advanced_again(env):
    """The turn can also be moved by something that does not take the lock
    (another process): a waiting call must still see that it moved."""
    env.use_async_path()
    overlap = _Overlap(env)
    env.core._advance_lock.acquire()
    try:
        b = overlap.thread("B")
        assert overlap.b_read.wait(10), "call B never read the turn"
        env.core._set_current_turn(NEW_TURN)
    finally:
        env.core._advance_lock.release()
    b.join(30)
    assert not overlap.errors, overlap.errors
    assert overlap.replies["B"].get("turn_advanced") is False, overlap.replies["B"]
    assert env.counter() == NEW_TURN and env.headers() == []


def test_pin_advance_after_a_call_that_left_a_stuck_step_still_advances(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(1)
    env.advance()
    reply = env.advance()
    assert reply.get("turn_advanced") is not False, reply
    assert env.counter() == NEW_TURN + 1
    assert "previous snapshot still running" in _vc_text(reply)


def test_pin_a_nap_does_not_wait_for_an_advance(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(30)
    env.core._get_db().close()
    env.core._init_git()
    advance = threading.Thread(target=env.advance, daemon=True)
    advance.start()
    assert _wait_for(lambda: gate.calls), "the advance never reached its snapshot"
    _age_the_running_step(env, 100)  # a young step is waited for; this cell is about the advance lock
    reply = _within(10, env.nap)
    assert "previous snapshot still running" in _vc_text(reply)
    gate.release.set()
    advance.join(30)


class _Signalling(list):
    """The gate's call list, saying when the first call arrives."""

    def __init__(self, event):
        super().__init__()
        self.event = event

    def append(self, item):
        super().append(item)
        self.event.set()


# ---------------------------------------------------------------------------
# Another PROCESS advances during the snapshot: the counter never goes back
# ---------------------------------------------------------------------------


def _moved_reply_is_right(reply, turn):
    assert reply.get("turn_advanced") is False, reply
    assert reply["status"] == "already_at_target"
    assert reply["current_turn"] == turn
    assert "another advance" in reply["reason"]


@pytest.mark.parametrize("path", ["async", "sync"])
def test_overlap_processes_two_advances_during_the_snapshot_are_not_undone(env, gate, path):
    _hold_snapshot(env, gate, path)
    seen = _spy_commit_phase(env, path)
    env.set_bound(120.0)
    box = {}
    first = threading.Thread(target=lambda: box.update(reply=env.advance("call A")), daemon=True)
    first.start()
    assert _wait_for(lambda: gate.calls), "call A never reached its snapshot"
    for _ in range(2):
        child = _child(env, "live")
        assert child.returncode == 0, child.stderr[-800:]
    assert env.counter() == OLD_TURN + 2, "the premise: the other process advanced twice"
    gate.release.set()
    first.join(30)
    assert not first.is_alive() and "reply" in box, "call A did not answer"

    assert env.counter() == OLD_TURN + 2, "call A moved the counter backwards"
    assert env.headers() == [f"Turn {NEW_TURN}", f"Turn {NEW_TURN + 1}"], "one header per turn"
    assert len(seen) == 1, f"commit phases for call A: {len(seen)}"
    reply = box["reply"]
    _moved_reply_is_right(reply, OLD_TURN + 2)
    assert "A snapshot was taken" in reply["reason"]
    assert "took no snapshot" not in reply["reason"]
    assert [r for r in env.diagnostic_rows() if r[0] == NEW_TURN] == [(NEW_TURN, "session")], "no row for call A"


def _after_the_step_starts(env, action):
    """Run ``action`` after the checkpoint has started (or been refused) its snapshot step."""
    lifecycle = sys.modules["engram_lifecycle"]
    real = lifecycle._start_snapshot_step

    def start(*args, **kwargs):
        out = real(*args, **kwargs)
        action()
        return out

    env.monkeypatch.setattr(lifecycle, "_start_snapshot_step", start)


@pytest.mark.parametrize("path", ["async", "sync"])
def test_overlap_processes_failed_capture_is_not_claimed_as_a_snapshot(env, path):
    import engram_backup

    def boom(*args, **kwargs):
        raise OSError("capture failed")

    if path == "async":
        env.use_async_path()
        env.monkeypatch.setattr(env.worker, "write_durable_snapshot", boom)
    else:
        env.use_sync_path()
        env.monkeypatch.setattr(engram_backup, "dump_stripped", boom)
    _after_the_step_starts(env, lambda: env.core._set_current_turn(OLD_TURN + 2))
    reply = env.advance()
    assert env.counter() == OLD_TURN + 2
    assert env.headers() == []
    _moved_reply_is_right(reply, OLD_TURN + 2)
    assert "snapshot was taken" not in reply["reason"]
    assert "capture failed" in reply["reason"]


def test_overlap_processes_with_no_capture_started_claims_none(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(0.5)
    _within(0.5 + MARGIN_S, env.advance)  # leaves a stuck step; the counter is at 8
    _after_the_step_starts(env, lambda: env.core._set_current_turn(OLD_TURN + 5))
    reply = _within(MARGIN_S, env.advance)
    assert env.counter() == OLD_TURN + 5
    assert env.headers() == [f"Turn {NEW_TURN}"]
    _moved_reply_is_right(reply, OLD_TURN + 5)
    assert "snapshot was taken" not in reply["reason"]
    assert "previous snapshot still running" in reply["reason"]


def test_overlap_processes_late_capture_still_runs_one_commit_phase(env, gate):
    _hold_snapshot(env, gate, "async")
    seen = _spy_commit_phase(env, "async")
    env.set_bound(0.5)
    _after_the_step_starts(env, lambda: env.core._set_current_turn(OLD_TURN + 2))
    reply = _within(0.5 + MARGIN_S, env.advance)
    assert env.counter() == OLD_TURN + 2
    assert env.headers() == []
    _moved_reply_is_right(reply, OLD_TURN + 2)
    assert "snapshot was taken" not in reply["reason"]
    assert "timed out" in reply["reason"]
    assert seen == []
    gate.release.set()
    assert _wait_for(env.jobs), "the late step never queued its job"
    time.sleep(0.3)
    assert len(seen) == 1


def test_overlap_processes_turn_that_cannot_be_read_again_is_not_written(env):
    env.use_async_path()
    seen = _spy_commit_phase(env, "async")

    def unreadable():
        def fail():
            raise OSError("turn read failed")
        env.monkeypatch.setattr(env.core, "_get_current_turn", fail)

    _after_the_step_starts(env, unreadable)
    try:
        env.advance()
    except OSError:
        pass  # how the failure is answered is not pinned here
    assert env.counter() == OLD_TURN, "a counter computed before the snapshot was written unchecked"
    assert env.headers() == []
    assert len(seen) == 1, f"what was captured must be committed once; commit phases: {len(seen)}"


# ---------------------------------------------------------------------------
# A young earlier step is waited for; only one older than the bound is stuck
# ---------------------------------------------------------------------------


def _in_thread(call):
    box = {}

    def run():
        try:
            box["reply"] = call()
        except BaseException as exc:  # shown by the assertion that reads the box
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


def _answer(thread, box, limit):
    thread.join(limit)
    assert not thread.is_alive(), f"no answer within {limit:.1f} s more"
    assert "reply" in box, box
    return box["reply"]


def test_wait_healthy_nap_is_waited_for_and_the_advance_takes_its_own_snapshot(env):
    env.use_async_path()
    real = env.worker.write_durable_snapshot
    entered = []

    def slow_first(*args, **kwargs):
        entered.append(1)
        if len(entered) == 1:
            time.sleep(2.0)
        return real(*args, **kwargs)

    env.monkeypatch.setattr(env.worker, "write_durable_snapshot", slow_first)
    seen = _spy_commit_phase(env, "async")
    nap, nap_box = _in_thread(env.nap)
    assert _wait_for(lambda: entered)
    time.sleep(0.5)
    reply = env.advance()
    _answer(nap, nap_box, 10)

    version_control = reply["version_control"]
    assert version_control.get("enqueued_turn") == NEW_TURN, f"no capture of its own: {version_control}"
    assert sys.modules["engram_lifecycle"]._backup_ok(version_control) is True
    assert len(entered) == 2 and len(seen) == 2, f"captures {len(entered)}, commit phases {len(seen)}"
    assert [j["turn"] for j in env.jobs()] == [OLD_TURN, NEW_TURN], "the nap's commit comes first"
    assert env.counter() == NEW_TURN


def test_wait_lasts_until_the_commit_phase_ends_not_only_the_capture(env, gate):
    env.use_async_path()
    seen = _spy_commit_phase(env, "async", hold=gate)
    nap, nap_box = _in_thread(env.nap)
    assert _wait_for(lambda: len(seen) == 1), "the nap never reached its commit phase"
    env.core._snapshot_step.thread.join(5)
    assert not env.core._snapshot_step.thread.is_alive(), "the premise: the capture thread has ended"

    advance, advance_box = _in_thread(env.advance)
    time.sleep(0.5)
    used = time.process_time()
    time.sleep(1.0)
    used = time.process_time() - used
    assert advance.is_alive(), f"the advance did not wait for the commit phase: {advance_box}"
    assert env.counter() == OLD_TURN
    assert used < 0.5, f"the wait spins ({used:.2f} s of CPU in 1 s): it waits on the thread, not on the step"

    gate.release.set()
    reply = _answer(advance, advance_box, 10)
    _answer(nap, nap_box, 10)
    assert reply["version_control"]["enqueued_turn"] == NEW_TURN
    assert [j["turn"] for j in env.jobs()] == [OLD_TURN, NEW_TURN]


def test_wait_step_older_than_the_bound_is_not_waited_for(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(0.5)
    _within(0.5 + MARGIN_S, env.nap)
    env.set_bound(30.0)
    _age_the_running_step(env, 100)
    reply = _within(MARGIN_S, env.advance)
    assert env.counter() == NEW_TURN and reply["turn_advanced"] is True
    text = _vc_text(reply)
    assert "previous snapshot still running" in text and "restart" in text
    assert len(gate.calls) == 1


def test_wait_young_step_that_never_ends_returns_within_the_bound(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(2.0)
    nap, nap_box = _in_thread(env.nap)
    assert _wait_for(lambda: gate.calls)
    time.sleep(0.5)
    began = time.monotonic()
    reply = _within(2.0 + MARGIN_S, env.advance)
    assert time.monotonic() - began >= 1.0, "a young step must be waited for, up to the bound"
    _answer(nap, nap_box, 10)
    assert env.counter() == NEW_TURN
    text = _vc_text(reply)
    assert "previous snapshot still running" in text and "restart" in text, "it has passed the bound"
    assert len(gate.calls) == 1


def test_wait_and_own_step_share_one_deadline(env):
    env.use_async_path()
    real = env.worker.write_durable_snapshot
    release_first, release_second = threading.Event(), threading.Event()
    entered = []

    def held(*args, **kwargs):
        entered.append(1)
        (release_first if len(entered) == 1 else release_second).wait(30)
        return real(*args, **kwargs)

    env.monkeypatch.setattr(env.worker, "write_durable_snapshot", held)
    env.set_bound(4.0)
    try:
        nap, nap_box = _in_thread(env.nap)
        assert _wait_for(lambda: entered)
        threading.Timer(2.5, release_first.set).start()
        began = time.monotonic()
        reply = _within(4.0 + MARGIN_S, env.advance)
        took = time.monotonic() - began
        _answer(nap, nap_box, 10)
        assert len(entered) == 2, "the advance started no step of its own after the wait"
        assert "timed out" in _vc_text(reply)
        assert took < 5.5, f"the wait and the own step did not share one bound: {took:.1f} s"
    finally:
        release_first.set()
        release_second.set()
    assert _wait_for(lambda: len(env.jobs()) == 2), "the timed-out step must still commit when it ends"


def test_wait_that_runs_out_on_a_later_young_step_gives_no_restart_advice(env, gate):
    _hold_snapshot(env, gate, "async")
    env.set_bound(3.0)
    nap, nap_box = _in_thread(env.nap)
    assert _wait_for(lambda: gate.calls)
    advance, advance_box = _in_thread(env.advance)
    time.sleep(1.5)
    env.core._snapshot_step.started = time.monotonic()  # as if a third call had just started a step
    reply = _answer(advance, advance_box, 3.0 + MARGIN_S)
    _answer(nap, nap_box, 10)
    text = _vc_text(reply)
    assert "previous snapshot still running" in text
    assert "restart" not in text, f"the step has not passed the bound: {text}"
