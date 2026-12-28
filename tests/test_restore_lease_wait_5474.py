"""The embedding-repair lease: a hook only counts, other processes look again (#5474).

A hook process took the repair lease and exited, so the lease stayed and every process that opened the store while
it was fresh skipped the repair for its whole life. The contract:

  1. A hook process (setup_wait="hook", direct setup) only counts. It never loads the model, starts no thread and
     takes no lease. It keeps a row that already says `embedder-unavailable`, `per-node-failures` or
     `write-embed-failed`.
  2. Any other process that meets a fresh lease waits in one background thread and looks again, at most three times.

Every store is a temporary home. The "model" is a fake: a stub package for the child process, mocks in this process.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# conftest.py adds src/engram to sys.path.
import engram_core  # noqa: E402
from conftest import fresh_module  # noqa: E402

SRC = str(Path(engram_core.__file__).resolve().parent)
WAIT_THREAD = "engram-embedding-restore-wait"
THREAD_PREFIX = "engram-embedding-restore"
NODES = 3


# Threads that were alive before the running test: another test file in the same process may have left a waiter behind.
_older_threads: set = set()


def _restore_threads(name: str = THREAD_PREFIX):
    return [t for t in threading.enumerate()
            if t.name.startswith(name) and t.is_alive() and t not in _older_threads]


def _join_restore_threads(timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    for t in _restore_threads():
        t.join(max(0.0, deadline - time.monotonic()))
    return not _restore_threads()


class Store:
    """One temporary home, a fresh engram_core on it, and the fake model's call records."""

    def __init__(self, monkeypatch):
        self.home = Path(tempfile.mkdtemp(prefix="engram_test_5474_"))
        self.monkeypatch = monkeypatch
        monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        self.core = self.new_core()
        self.core._get_db().close()                        # the schema, with nothing missing
        self.core._db_setup_done_paths.clear()             # the next _get_db() is a "new process"
        monkeypatch.delenv("ENGRAM_NO_EMBEDDINGS")
        self.db = self.home / "knowledge.db"
        self.available_calls = []
        self.embed_calls = []

    def new_core(self):
        core = fresh_module(engram_core)
        core._configure_paths(str(self.home))
        core._ensure_data_dir()
        return core

    def fake_model(self, core=None, *, available=True):
        core = core or self.core

        def is_available():
            self.available_calls.append(1)
            return available

        def embed(text, model_name):
            self.embed_calls.append(text)
            return [0.1] * 384

        self.monkeypatch.setattr(core._embedder, "is_available", is_available)
        self.monkeypatch.setattr(core._embedder, "embed", embed)

    def short_times(self, *, stale=1.0, poll=0.05, core=None):
        core = core or self.core
        self.monkeypatch.setattr(core, "_REGENERATION_LEASE_STALENESS_SECONDS", stale)
        self.monkeypatch.setattr(core, "_RESTORE_LEASE_WAIT_POLL_SECONDS", poll, raising=False)

    def sql(self, statement, args=()):
        conn = sqlite3.connect(str(self.db), timeout=10.0)
        try:
            rows = conn.execute(statement, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def add_missing(self, n=NODES):
        for i in range(n):
            self.sql(
                "INSERT INTO nodes (id, type, created_at, claim, status, is_current) "
                "VALUES (?, 'observation', '2026-01-01T00:00:00Z', ?, 'active', 1)",
                (f"ob_{9100 + i}", f"claim text {i}"),
            )

    def missing(self) -> int:
        return self.sql("SELECT COUNT(*) FROM nodes WHERE is_current=1 AND embedding IS NULL")[0][0]

    def set_row(self, cause, *, restored=False, count=NODES, updated_at=None):
        conn = sqlite3.connect(str(self.db), timeout=10.0)
        try:
            self.core._ensure_embedding_restore_state_table(conn)
            conn.execute(
                "INSERT OR REPLACE INTO embedding_restore_state "
                "(singleton_key, not_fully_restored, null_count, cause, updated_at) VALUES (1, ?, ?, ?, ?)",
                (0 if restored else 1, count, cause, updated_at or self.core._now()),
            )
            conn.commit()
        finally:
            conn.close()

    def row(self):
        rows = self.sql(
            "SELECT not_fully_restored, null_count, cause, updated_at FROM embedding_restore_state "
            "WHERE singleton_key = 1"
        )
        return rows[0] if rows else None

    def make_lease_old(self):
        """The holder is gone and time has passed. Set by hand after _get_db(), so that no test depends on how fast
        the machine reaches the first look."""
        self.sql("UPDATE embedding_restore_state SET updated_at = ? WHERE cause = 'regeneration-running'",
                 ("2026-01-01T00:00:00+00:00",))

    def release(self):
        """Let any waiting thread end before the home is removed."""
        if _restore_threads():
            self.sql("DELETE FROM nodes WHERE embedding IS NULL AND type='observation'")
            self.sql("UPDATE embedding_restore_state SET cause=NULL, not_fully_restored=0")
            _join_restore_threads()


@pytest.fixture
def store(monkeypatch):
    _older_threads.clear()
    _older_threads.update(threading.enumerate())
    s = Store(monkeypatch)
    try:
        yield s
    finally:
        try:
            s.release()
        finally:
            shutil.rmtree(s.home, ignore_errors=True)


# ---------------------------------------------------------------------------
# Part 1: a hook only counts
# ---------------------------------------------------------------------------

_HOOK_CHILD = """
import sys, time
sys.path.insert(0, {src!r})
from engram_client import EngramClient
EngramClient(db_dir={home!r}, setup_wait="hook")
time.sleep(0.5)   # a real hook goes on working: a thread it started would have taken the lease by now
print("MODEL_IMPORTED", "sentence_transformers" in sys.modules)
"""


def _run_hook_child(store: Store, *, no_embeddings: bool) -> str:
    # A stub model package: importable, and slow to load, as the real one is.
    stub = store.home / "stub_model"
    (stub / "sentence_transformers").mkdir(parents=True)
    (stub / "sentence_transformers" / "__init__.py").write_text(textwrap.dedent("""
        import time
        class SentenceTransformer:
            def __init__(self, *a, **k):
                time.sleep(30)
    """))
    # An unpinned model name, so the load goes straight to the stub's constructor.
    config = store.home / "config.json"
    data = json.loads(config.read_text()) if config.exists() else {}
    data["embedding"] = {"model": "stub-model"}
    config.write_text(json.dumps(data))
    env = dict(os.environ)
    env.update(ENGRAM_HOME=str(store.home), ENGRAM_NO_DB_GUARDS="1", PYTHONPATH=str(stub),
               HF_HUB_OFFLINE="1", HOME=str(store.home))
    env.pop("ENGRAM_NO_EMBEDDINGS", None)
    if no_embeddings:
        env["ENGRAM_NO_EMBEDDINGS"] = "1"
    done = subprocess.run(
        [sys.executable, "-c", _HOOK_CHILD.format(src=SRC, home=str(store.home))],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("no_embeddings", [False, True], ids=["session-start-hook", "recall-hook"])
def test_hook_process_only_counts_and_a_long_process_repairs(store, no_embeddings):
    store.add_missing()
    out = _run_hook_child(store, no_embeddings=no_embeddings)

    row = store.row()
    assert row[2] == "regeneration-pending", row          # no lease, and not a false "embedder-unavailable"
    assert (row[0], row[1]) == (1, NODES), row
    assert "MODEL_IMPORTED False" in out, out

    store.fake_model()
    store.core._get_db().close()
    assert _join_restore_threads()
    assert store.missing() == 0
    assert store.row()[0] == 0


def _hook_get_db(store: Store):
    """A hook-class `_get_db` in this process; returns the restore threads it started."""
    started = []
    store.monkeypatch.setattr(store.core, "_run_embedding_restore_regeneration", started.append)
    before = set(_restore_threads())
    store.core._get_db(setup_wait=store.core.SETUP_WAIT_HOOK).close()
    started.extend(t for t in _restore_threads() if t not in before)
    return started


@pytest.mark.parametrize("cause", [
    "embedder-unavailable",
    "per-node-failures",
    "per-node-failures (write-embed-failed recovered at 2026-01-01T00:00:00+00:00)",
    "write-embed-failed: load error: out of memory",      # a running server clears this row by its first words
])
def test_hook_leaves_a_more_exact_row_alone(store, cause):
    store.add_missing()
    store.set_row(cause, count=7, updated_at="2026-01-01T00:00:00+00:00")
    before = store.row()
    store.fake_model()
    assert _hook_get_db(store) == []
    assert store.row() == before
    assert store.available_calls == []


def test_hook_writes_pending_over_a_stale_lease_and_takes_none(store):
    store.add_missing()
    store.set_row("regeneration-running", updated_at="2026-01-01T00:00:00+00:00")
    store.fake_model()
    assert _hook_get_db(store) == []
    assert store.row()[:3] == (1, NODES, "regeneration-pending")
    assert store.available_calls == []


def test_hook_with_a_fresh_lease_writes_nothing(store):
    store.add_missing()
    store.set_row("regeneration-running", count=7)
    before = store.row()
    store.fake_model()
    assert _hook_get_db(store) == []
    assert store.row() == before


@pytest.mark.parametrize("cause", ["per-node-failures", "embedder-unavailable"])
def test_hook_with_nothing_missing_clears_the_flag(store, cause):
    store.set_row(cause)
    store.fake_model()
    assert _hook_get_db(store) == []
    assert store.row()[:3] == (0, 0, None)


# ---------------------------------------------------------------------------
# Part 2: a process that meets a fresh lease looks again
# ---------------------------------------------------------------------------

def test_dead_holder_the_long_process_repairs_after_the_wait(store):
    store.add_missing()
    store.set_row("regeneration-running")                  # nobody will ever finish this
    store.short_times(stale=60)
    store.fake_model()
    store.core._get_db().close()
    assert len(_restore_threads(WAIT_THREAD)) == 1 and store.missing() == NODES
    store.make_lease_old()
    assert _join_restore_threads()
    assert store.missing() == 0
    assert store.row()[0] == 0
    conn = store.core._get_db()                            # the search index got them too, not only the nodes table
    try:
        assert conn.execute("SELECT COUNT(*) FROM vec_nodes").fetchone()[0] == NODES
    finally:
        conn.close()


def test_live_holder_finishes_the_waiting_process_embeds_nothing(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    store.core._get_db().close()
    assert len(_restore_threads(WAIT_THREAD)) == 1
    time.sleep(0.2)
    assert len(_restore_threads(WAIT_THREAD)) == 1         # still waiting for the holder

    # The holder finishes: every node embedded, the flag cleared.
    store.sql("UPDATE nodes SET embedding = ? WHERE embedding IS NULL", (b"\x00" * 1536,))
    store.sql("UPDATE embedding_restore_state SET cause=NULL, not_fully_restored=0, null_count=0")
    assert _join_restore_threads()
    assert store.embed_calls == []
    assert store.available_calls == []
    assert store.row()[:3] == (0, 0, None)


def test_a_stale_running_flag_with_nothing_missing_is_cleared(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    store.core._get_db().close()
    store.sql("UPDATE nodes SET embedding = ? WHERE embedding IS NULL", (b"\x00" * 1536,))  # done, then killed
    store.make_lease_old()
    assert _join_restore_threads()
    assert store.row()[:3] == (0, 0, None)
    assert store.available_calls == []


def test_the_wait_loads_no_model_and_keeps_no_connection_or_lock(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    loads = []
    store.monkeypatch.setattr(store.core._embedder, "_load_model", loads.append)

    open_now = set()
    real_connect, real_sleep = sqlite3.connect, time.sleep

    class Tracked(sqlite3.Connection):
        def close(self):
            open_now.discard(id(self))
            super().close()

    def connect(*a, **k):
        if threading.current_thread().name != WAIT_THREAD:
            return real_connect(*a, **k)
        conn = real_connect(*a, factory=Tracked, **k)
        open_now.add(id(conn))
        return conn

    seen_at_sleep = []

    def sleep(seconds):
        if threading.current_thread().name == WAIT_THREAD:
            seen_at_sleep.append(len(open_now))
        real_sleep(seconds)

    store.monkeypatch.setattr(sqlite3, "connect", connect)
    store.monkeypatch.setattr(time, "sleep", sleep)
    store.core._get_db().close()
    deadline = time.monotonic() + 20
    while len(seen_at_sleep) < 2 and time.monotonic() < deadline:
        real_sleep(0.02)

    assert len(seen_at_sleep) >= 2, "the thread did not look more than once"
    assert set(seen_at_sleep) == {0}, seen_at_sleep
    assert store.available_calls == [] and loads == [] and store.embed_calls == []
    assert store.core._db_setup_lock.acquire(blocking=False)
    store.core._db_setup_lock.release()
    fd = store.core._acquire_db_setup_lock(store.core.SETUP_WAIT_HOOK)
    store.core._release_db_setup_lock(fd)
    other = real_connect(str(store.db), timeout=0)
    try:
        other.execute("BEGIN EXCLUSIVE")                   # no open write transaction
        other.rollback()
    finally:
        other.close()


def test_lease_taken_by_others_three_times_the_thread_ends_and_the_flag_stays(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    real_acquire = store.core._try_acquire_regeneration_lease
    attempts = []

    def someone_else_first(conn, *, null_count):
        real_acquire(conn, null_count=null_count)          # the other process's lease, fresh
        attempts.append(1)
        return False

    store.monkeypatch.setattr(store.core, "_try_acquire_regeneration_lease", someone_else_first)
    store.core._get_db().close()
    for lost in range(3):
        deadline = time.monotonic() + 20
        while len(attempts) < lost and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(attempts) == lost and len(_restore_threads(WAIT_THREAD)) == 1
        store.make_lease_old()                             # that holder is gone too
    assert _join_restore_threads()
    assert len(attempts) == 3
    assert store.row()[0] == 1 and store.row()[2] == "regeneration-running"
    assert store.missing() == NODES and store.embed_calls == []


def test_the_owner_answer_route_waits_too(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    store.monkeypatch.setattr(store.core, "_setup_via_owner_flag_on", lambda: True)
    store.monkeypatch.setattr(store.core, "_decide_setup_beside_owner",
                              lambda setup_wait: ("answered", {"null_embeddings": NODES}))
    store.core._get_db().close()
    assert len(_restore_threads(WAIT_THREAD)) == 1 and store.missing() == NODES
    store.make_lease_old()
    assert _join_restore_threads()
    assert store.missing() == 0
    assert store.row()[0] == 0


def test_a_lost_lease_attempt_in_the_regeneration_thread_waits_then_repairs(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    store.core._run_embedding_restore_regeneration(str(store.db.resolve()))
    assert store.missing() == NODES                        # it did not work under another's lease
    store.make_lease_old()
    assert _join_restore_threads()
    assert store.missing() == 0
    assert store.row()[0] == 0


def test_one_wait_thread_per_process_and_path(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    for _ in range(5):
        store.core._get_db().close()
        store.core._db_setup_done_paths.clear()            # make the check run again
    # The client re-imports engram_core on each construction: a second copy of the module is the same process.
    second = store.new_core()
    store.fake_model(second)
    store.short_times(stale=60, core=second)
    second._get_db().close()
    second._run_embedding_restore_regeneration(str(store.db.resolve()))
    assert len(_restore_threads(WAIT_THREAD)) == 1


def test_a_wait_thread_that_ended_does_not_block_the_next_one(store):
    store.short_times(stale=60)
    store.fake_model()
    for number in (1, 2):
        store.add_missing()
        store.set_row("regeneration-running")
        store.core._get_db().close()
        assert len(_restore_threads(WAIT_THREAD)) == 1, number
        store.make_lease_old()
        assert _join_restore_threads()
        assert store.missing() == 0
        store.sql("DELETE FROM nodes WHERE type='observation'")
        store.core._db_setup_done_paths.clear()            # make the check run again


def test_one_wait_thread_for_each_store(store, monkeypatch):
    other = Store(monkeypatch)
    try:
        for s in (store, other):
            s.add_missing()
            s.set_row("regeneration-running")
            s.short_times(stale=60)
            s.fake_model()
            s.core._get_db().close()
        assert len(_restore_threads(WAIT_THREAD)) == 2
        for s in (store, other):
            s.make_lease_old()
        assert _join_restore_threads()
        assert (store.missing(), other.missing()) == (0, 0)
    finally:
        other.release()
        shutil.rmtree(other.home, ignore_errors=True)


def _broken_count(store, times):
    """The first `times` counts after now fail, as on a locked database."""
    real, calls = store.core._count_missing_embeddings, []

    def count(conn):
        calls.append(1)
        if len(calls) <= times:
            raise sqlite3.OperationalError("injected")
        return real(conn)

    store.monkeypatch.setattr(store.core, "_count_missing_embeddings", count)
    return calls


@pytest.mark.parametrize("errors, missing_after, lines", [(2, 0, 0), (3, NODES, 1)], ids=["then-works", "all-fail"])
def test_an_error_uses_one_try_and_is_printed_only_when_all_fail(store, capsys, errors, missing_after, lines):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    store.core._get_db().close()
    calls = _broken_count(store, errors)
    store.make_lease_old()
    assert _join_restore_threads()
    assert store.missing() == missing_after
    assert len(calls) >= 3
    assert len([ln for ln in capsys.readouterr().err.splitlines() if "injected" in ln]) == lines


@pytest.mark.parametrize("tries, lines", [(("error", "lost", "lost"), 0), (("lost", "lost", "error"), 1)],
                         ids=["error-first", "error-last"])
def test_an_error_is_printed_only_when_it_ends_the_last_try(store, capsys, tries, lines):
    left, pauses = list(tries), []

    def one_try(db_path):
        if left.pop(0) == "error":
            raise sqlite3.OperationalError("injected")
        return False                                       # another process took the lease first

    store.monkeypatch.setattr(store.core, "_wait_once_and_repair", one_try)
    store.monkeypatch.setattr(time, "sleep", pauses.append)
    store.core._wait_for_restore_lease(str(store.db))
    assert left == []
    assert pauses == [store.core._RESTORE_LEASE_WAIT_POLL_SECONDS]      # one pause, after the error
    assert len([ln for ln in capsys.readouterr().err.splitlines() if "injected" in ln]) == lines


def test_a_store_that_is_gone_is_not_made_again(store):
    store.add_missing()
    store.set_row("regeneration-running")
    store.short_times(stale=60)
    store.fake_model()
    store.core._get_db().close()
    assert len(_restore_threads(WAIT_THREAD)) == 1
    for name in ("knowledge.db", "knowledge.db-wal", "knowledge.db-shm"):
        (store.home / name).unlink(missing_ok=True)
    assert _join_restore_threads()
    assert not store.db.exists()
