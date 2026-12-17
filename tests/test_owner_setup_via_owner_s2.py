"""Contract cells for #2652 S-2 (#5092, #5097, #5095): one-time setup moves into the owner,
behind `engramd.setup_via_owner` (default OFF). Written BEFORE the implementation.

Contract: S-2 design note v1 on #2652 (comment 7491818974), decisions D1 to D9, cells 1 to 15.
This file is PR1's cells: 1, 13 (flag off), 15 (missing store). The rest follow in the same file as
they go red-then-green: 2, 3, 4 (failed rung, failed backup, backup order), 9 (concurrent start),
10 (FTS equal to today), 14 (lock order). Cells 5 to 8 and 12 (the `_get_db` side) are PR2.

Every cell here must be RED on dev 0530724c except 13 and the "does not create a store" half of 15,
which pin what must NOT change.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner

REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ENGRAM = str(REPO_ROOT / "src" / "engram")
if _SRC_ENGRAM not in sys.path:
    sys.path.insert(0, _SRC_ENGRAM)
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402
import engramd_owner as eo  # noqa: E402

# These cells test the gate for real: opt out of the conftest default that stamps a behind store.
pytestmark = pytest.mark.owner_schema_gate_real

FLAG_KEY = "setup_via_owner"


def _write_config(home: Path, *, flag):
    cfg = {} if flag is None else {"engramd": {FLAG_KEY: flag}}
    (home / "config.json").write_text(json.dumps(cfg))


@pytest.fixture
def home(monkeypatch):
    # short path: the owner's AF_UNIX socket lives under it
    d = tempfile.mkdtemp(prefix="s2-")
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.delenv("ENGRAM_SKIP_PRE_MIGRATION_BACKUP", raising=False)
    try:
        yield Path(d)
    finally:
        os.chmod(d, 0o700)
        shutil.rmtree(d, ignore_errors=True)


def _real_store_at(home: Path, version: int) -> Path:
    """A REAL engram store (every table the ladder makes), then `user_version` set back to `version`.
    Built through the real ladder in a fresh engram_core, so the rungs above `version` have real
    tables to run against."""
    core = fresh_module(engram_core)
    core._configure_paths(str(home))
    core._ensure_data_dir()
    core._get_db().close()
    db = home / "knowledge.db"
    conn = sqlite3.connect(str(db))
    try:
        # one node: an EMPTY graph takes no pre-migration backup (nothing worth protecting), and cells 3 and 4
        # are about the backup
        conn.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                     "VALUES ('ob_9001', 'observation', 'a node worth protecting', "
                     "'2026-12-01T00:00:00Z', 1, 'active')")
        conn.execute(f"PRAGMA user_version = {int(version)}")
        conn.commit()
    finally:
        conn.close()
    return db


def _user_version(db: Path) -> int:
    conn = sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _listing(home: Path):
    """Every path under home, minus the store-maintenance lock directory and its holder file."""
    return sorted(str(p.relative_to(home)) for p in home.rglob("*") if "maint.lockdir" not in str(p))


def _start_and_stop(home: Path):
    owner = eo.EngramdOwner(home, request_deadline=0.6)
    owner.start(install_signal_handlers=False)
    try:
        return _user_version(home / "knowledge.db")
    finally:
        owner.stop()


# --- cell 1: an un-migrated store, flag ON: the owner migrates, then binds ---------------------------------

@requires_linux_owner
def test_1_flag_on_the_owner_migrates_a_behind_store_then_binds(home):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    assert _start_and_stop(home) == latest


# --- cell 13: flag OFF changes nothing: a behind store is still refused (exit 5) ---------------------------

@requires_linux_owner
@pytest.mark.parametrize("flag", [None, False, "true", 1])  # absent, false, and a written value that is never consent
def test_13_flag_off_a_behind_store_is_refused_as_today(home, flag):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest - 1)
    _write_config(home, flag=flag)
    with pytest.raises(eo.OwnerStoreBehindSchema):
        _start_and_stop(home)
    assert _user_version(db) == latest - 1  # nothing migrated it


# --- cell 15: a missing store: the owner never creates knowledge.db (flag ON or OFF) -----------------------

@requires_linux_owner
@pytest.mark.parametrize("flag", [True, None])
def test_15_a_missing_store_is_exit_5_and_creates_nothing(home, flag):
    _write_config(home, flag=flag)
    before = _listing(home)
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        _start_and_stop(home)
    assert "no knowledge.db" in str(ei.value)
    assert not (home / "knowledge.db").exists()
    assert _listing(home) == before  # no run/, nothing


@requires_linux_owner
@pytest.mark.parametrize("flag", [True, None])
def test_15_a_path_that_is_not_a_sqlite_file_is_exit_5_and_creates_nothing(home, flag):
    # design seat (55449): the pre-gate keeps everything today's gate refuses except the version
    # comparison: a missing store, and a path that is not a SQLite file. No home mkdir, no run/,
    # no setup on it.
    _write_config(home, flag=flag)
    junk = home / "knowledge.db"
    junk.write_bytes(b"this is not a sqlite database" * 50)
    before = _listing(home)
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        _start_and_stop(home)
    assert "not a valid, intact SQLite database" in str(ei.value)
    assert junk.read_bytes() == b"this is not a sqlite database" * 50  # untouched
    # No run/, no sidecar, nothing new, except the maintenance lock directory: today's owner takes it
    # BEFORE the gate whenever a store file exists, and holds it for its whole life (Ariadne 55449 (b)).
    assert _listing(home) == before


# --- cell 15c: a FOREIGN database with a table named `nodes` is refused too, and byte-identical afterwards ----
# (security read, Zephyr 6309047114: graph and tree apps have a `nodes` table; the marker must be ENGRAM-specific)

def _foreign_db(db: Path, ddl: list) -> bytes:
    conn = sqlite3.connect(str(db))
    try:
        for stmt in ddl:
            conn.execute(stmt)
        conn.commit()
    finally:
        conn.close()
    return db.read_bytes()


@requires_linux_owner
@pytest.mark.parametrize("name,ddl", [
    ("nodes_without_engram_columns", ["CREATE TABLE nodes (a INTEGER, b TEXT)", "CREATE TABLE other (x INTEGER)"]),
    ("nodes_and_edges_with_foreign_columns", ["CREATE TABLE nodes (a INTEGER, b TEXT)",
                                              "CREATE TABLE edges (a INTEGER, b INTEGER)"]),
    ("engram_nodes_but_no_edges_table", ["CREATE TABLE nodes (id TEXT PRIMARY KEY, type TEXT NOT NULL, claim TEXT, "
                                         "created_at TEXT NOT NULL, source_url TEXT, source_title TEXT)"]),
])
def test_15c_a_foreign_database_is_refused_and_not_touched(home, name, ddl):
    _write_config(home, flag=True)
    db = home / "knowledge.db"
    before_bytes = _foreign_db(db, ddl)
    before = _listing(home)
    with pytest.raises(eo.OwnerStoreBehindSchema) as ei:
        _start_and_stop(home)
    assert "not an ENGRAM store" in str(ei.value), str(ei.value)
    assert db.read_bytes() == before_bytes            # the file is byte-identical: no schema was written into it
    assert _listing(home) == before


@requires_linux_owner
def test_15d_a_foreign_wal_mode_database_is_refused_and_the_directory_gains_no_sidecar(home):
    # Luria 6309120665: a plain `mode=ro` open of a WAL-mode database creates -shm/-wal beside it; the
    # pre-gate's `immutable=1` probe must leave the directory untouched.
    _write_config(home, flag=True)
    db = home / "knowledge.db"
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.execute("CREATE TABLE nodes (a INTEGER, b TEXT)")
        conn.commit()
    finally:
        conn.close()
    before_bytes, before = db.read_bytes(), _listing(home)
    assert not any(n.endswith(("-wal", "-shm")) for n in before), before   # a clean close left no sidecar
    with pytest.raises(eo.OwnerStoreBehindSchema):
        _start_and_stop(home)
    assert _listing(home) == before
    assert db.read_bytes() == before_bytes


# --- helpers for the failure cells ---------------------------------------------------------------------

def _core():
    """The engram_core the owner will import at call time (fresh_module replaced it in sys.modules)."""
    return sys.modules["engram_core"]


def _backups(home: Path):
    return sorted((home / "db-backup").glob("pre-migration-*.db")) if (home / "db-backup").is_dir() else []


def _refuses_with_exit_7(home: Path):
    """Start the owner expecting the S-2 refusal. Returns (exception, owner)."""
    assert hasattr(eo, "OwnerSetupFailed") and eo.EXIT_SETUP_FAILED == 7, "exit code 7 / OwnerSetupFailed missing"
    owner = eo.EngramdOwner(home, request_deadline=0.6)
    with pytest.raises(eo.OwnerSetupFailed) as ei:
        owner.start(install_signal_handlers=False)
    assert eo._refusal_exit_code(ei.value) == 7
    return ei.value, owner


# --- cell 2: a failed rung refuses to start, names the rung, never binds -------------------------------

@requires_linux_owner
@pytest.mark.parametrize("rung_name,fault_at", [
    ("_rebuild_cascade_markers_for_resolved_kind", 10),   # a middle-of-the-ladder rung
    ("_backfill_pre_machine_retract_markers", 11),        # the last rung
])
def test_2_flag_on_a_failed_rung_is_exit_7_naming_the_rung_and_the_socket_is_never_bound(home, monkeypatch, rung_name, fault_at):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, fault_at - 1)
    _write_config(home, flag=True)

    def boom(*a, **k):
        raise sqlite3.DatabaseError(f"injected fault at rung {fault_at}")

    later_ran = []
    core = _core()
    monkeypatch.setattr(core, rung_name, boom)
    if fault_at < engram_core.RETRACT_BACKFILL_RUNG:
        real_later = core._backfill_pre_machine_retract_markers
        monkeypatch.setattr(core, "_backfill_pre_machine_retract_markers",
                            lambda *a, **k: (later_ran.append(1), real_later(*a, **k))[1])
    exc, owner = _refuses_with_exit_7(home)
    msg = str(exc)
    assert str(fault_at) in msg and f"injected fault at rung {fault_at}" in msg, msg
    assert not os.path.exists(owner.socket_path)            # never bound
    assert _user_version(db) == fault_at - 1                # the failed rung did not bump
    assert later_ran == []                                  # no later rung ran
    assert len(_backups(home)) == 1                         # the failed run's backup is KEPT (retry / post-mortem)
    # the exit-7 cleanup (fairy round 1): nothing stays open or held after the refusal ...
    assert owner._owner_conn is None and owner._client_read_conn is None
    # ... so the supervisor's retry, with the fault gone, takes the maintenance lock and finishes the ladder
    monkeypatch.undo()
    retry = eo.EngramdOwner(home, request_deadline=0.6)
    retry.start(install_signal_handlers=False)
    try:
        assert _user_version(db) == latest
    finally:
        retry.stop()


def test_2d_the_whole_exit_7_message_is_bounded_whatever_its_parts_add_up_to():
    msg = str(eo.OwnerSetupFailed("x" * 2000))
    assert len(msg) == eo.SETUP_FAILED_MESSAGE_CHARS == 500 and msg.endswith("...")
    assert str(eo.OwnerSetupFailed("short")) == "short"


# --- cell 3: a failed pre-migration backup refuses, names the backup, no rung runs ---------------------

@requires_linux_owner
def test_3_flag_on_a_failed_backup_is_exit_7_naming_the_backup_and_no_rung_runs(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    (home / "db-backup").write_text("a file where the backup directory must be")  # a real fault: the directory cannot be made
    rung_ran = []
    core = _core()
    real = core._backfill_pre_machine_retract_markers
    monkeypatch.setattr(core, "_backfill_pre_machine_retract_markers",
                        lambda *a, **k: (rung_ran.append(1), real(*a, **k))[1])
    exc, owner = _refuses_with_exit_7(home)
    assert "pre-migration backup failed" in str(exc), str(exc)
    assert rung_ran == [] and _user_version(db) == latest - 1
    assert not os.path.exists(owner.socket_path)


# --- cell 4: the backup is taken before the first rung, from the owner's own connection ---------------

@requires_linux_owner
def test_4_flag_on_the_backup_is_complete_before_the_first_rung_and_opens_no_second_connection(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, engram_core.RETRACT_BACKFILL_RUNG - 2)
    _write_config(home, flag=True)
    core = _core()
    seen = {}

    def no_second_connection(*a, **k):
        raise AssertionError("the owner used _write_binary_backup, which opens a second connection to the store")
    monkeypatch.setattr(core, "_write_binary_backup", no_second_connection)

    real = core._rebuild_cascade_markers_for_resolved_kind  # rung 10: the first rung of this run

    def first_rung(*a, **k):
        seen["backups_at_first_rung"] = [b.name for b in _backups(home)]
        return real(*a, **k)
    monkeypatch.setattr(core, "_rebuild_cascade_markers_for_resolved_kind", first_rung)

    assert _start_and_stop(home) == latest
    assert len(seen["backups_at_first_rung"]) == 1, seen          # a backup existed BEFORE the first rung ran
    (backup,) = _backups(home)
    conn = sqlite3.connect(backup.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == engram_core.RETRACT_BACKFILL_RUNG - 2  # the PRE-migration version
    finally:
        conn.close()


# --- cell 10: the FTS self-heal through the owner equals today's -------------------------------------

def _stale_fts_store(home: Path) -> Path:
    """A real store at LATEST whose nodes_fts has the OLD three-column shape (the #2077 stale case)."""
    db = _real_store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    conn = sqlite3.connect(str(db))
    try:
        for i in range(3):
            conn.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                         "VALUES (?, 'observation', ?, '2026-12-01T00:00:00Z', 1, 'active')",
                         (f"ob_{9100 + i}", f"zebra claim number {i}"))
        conn.execute("DROP TABLE nodes_fts")
        conn.execute("CREATE VIRTUAL TABLE nodes_fts USING fts5(claim, quoted_text, interpretation, "
                     "content='nodes', content_rowid='rowid')")
        conn.commit()
    finally:
        conn.close()
    return db


def _fts_state(db: Path):
    conn = sqlite3.connect(str(db))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(nodes_fts)")]
        hits = sorted(r[0] for r in conn.execute(
            "SELECT nodes.id FROM nodes_fts JOIN nodes ON nodes.rowid = nodes_fts.rowid "
            "WHERE nodes_fts MATCH 'zebra'"))
        return cols, hits
    finally:
        conn.close()


@requires_linux_owner
def test_10_flag_on_the_owner_heals_a_stale_nodes_fts_as_today_does(home):
    import engram_backup
    today = Path(tempfile.mkdtemp(prefix="s2t-"))
    try:
        _stale_fts_store(today)
        core = _core()
        core._configure_paths(str(today))
        core._db_setup_done_paths.clear()
        core._get_db().close()                              # today's path: setup in the server's own process
        want = _fts_state(today / "knowledge.db")
        assert want[0] == list(engram_backup.NODES_FTS_COLUMNS) and want[1] == ["ob_9100", "ob_9101", "ob_9102"], want
    finally:
        shutil.rmtree(today, ignore_errors=True)
    db = _stale_fts_store(home)
    _write_config(home, flag=True)
    assert _fts_state(db)[0] == ["claim", "quoted_text", "interpretation"]  # the fixture is stale
    _start_and_stop(home)
    assert _fts_state(db) == want


# --- cell 9: owner and server start together on an un-migrated store ----------------------------------

@requires_linux_owner
def test_9_concurrent_start_each_rung_once_one_backup_both_end_at_latest(home, monkeypatch):
    import threading
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, engram_core.RETRACT_BACKFILL_RUNG - 2)
    _write_config(home, flag=True)
    core = _core()
    core._configure_paths(str(home))
    core._db_setup_done_paths.clear()
    calls = {"rung10": 0, "rung11": 0}
    r10, r11 = core._rebuild_cascade_markers_for_resolved_kind, core._backfill_pre_machine_retract_markers
    monkeypatch.setattr(core, "_rebuild_cascade_markers_for_resolved_kind",
                        lambda *a, **k: (calls.__setitem__("rung10", calls["rung10"] + 1), r10(*a, **k))[1])
    monkeypatch.setattr(core, "_backfill_pre_machine_retract_markers",
                        lambda *a, **k: (calls.__setitem__("rung11", calls["rung11"] + 1), r11(*a, **k))[1])
    errors = []
    owner = eo.EngramdOwner(home, request_deadline=0.6)

    def start_owner():
        try:
            owner.start(install_signal_handlers=False)
        except BaseException as exc:  # recorded and asserted below, never swallowed
            errors.append(exc)

    t = threading.Thread(target=start_owner)
    t.start()
    try:
        core._get_db().close()                              # the server's own start, racing the owner
    finally:
        t.join(timeout=60)
        if not errors:
            owner.stop()
    assert errors == [], errors                             # the owner started (migrated or found nothing to do)
    assert calls == {"rung10": 1, "rung11": 1}, calls       # each rung exactly once
    assert len(_backups(home)) == 1, _backups(home)         # exactly one pre-migration backup
    assert _user_version(db) == latest


# --- cell 14: lock order: maintenance before setup, and setup never takes the maintenance lock -------

@requires_linux_owner
def test_14_lock_order_maintenance_then_setup_and_setup_never_takes_maintenance(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    core = _core()
    events = []

    def spy(name, real):
        def wrapped(*a, **k):
            events.append(name + ":in")
            try:
                return real(*a, **k)
            finally:
                events.append(name + ":out")
        return wrapped
    monkeypatch.setattr(core, "acquire_store_maint_lock", spy("maint", core.acquire_store_maint_lock))
    real_acquire, real_release = core._acquire_db_setup_lock, core._release_db_setup_lock
    monkeypatch.setattr(core, "_acquire_db_setup_lock",
                        lambda *a, **k: (events.append("setup_lock"), real_acquire(*a, **k))[1])
    monkeypatch.setattr(core, "_release_db_setup_lock",
                        lambda *a, **k: (events.append("setup_unlock"), real_release(*a, **k))[1])
    real_setup = core._run_db_one_time_setup
    monkeypatch.setattr(core, "_run_db_one_time_setup",
                        lambda *a, **k: (events.append("setup_runs"), real_setup(*a, **k))[1])
    assert _start_and_stop(home) == latest
    assert "setup_runs" in events, events                   # the owner ran setup at all (red on dev)
    first_setup = events.index("setup_lock")
    assert any(e == "maint:out" for e in events[:first_setup]), events          # maintenance first
    held = events[first_setup:events.index("setup_unlock")]
    assert not any(e.startswith("maint") for e in held), events                 # setup never takes it


# --- amendments from the security read (Zephyr 55457) ---------------------------------------------------

# cell 2c: the refusal message is capped and carries no path and no store content
@requires_linux_owner
def test_2c_the_refusal_message_is_capped_and_carries_no_path(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, engram_core.RETRACT_BACKFILL_RUNG - 1)
    _write_config(home, flag=True)
    secret = str(home / "knowledge.db")

    def boom(*a, **k):   # the path FIRST, filler after: the whole-message cap must not be what hides the path
        raise sqlite3.DatabaseError(secret + " boom " + ("x" * 5000))
    monkeypatch.setattr(_core(), "_backfill_pre_machine_retract_markers", boom)
    exc, _ = _refuses_with_exit_7(home)
    msg = str(exc)
    assert len(msg) <= 500, len(msg)
    assert str(home) not in msg, msg                    # no path ...
    assert "<home>" in msg, msg                         # ... because it was SCRUBBED, not cut off
    assert "x" * 201 not in msg, msg                    # the excerpt is bounded at 200 characters


# cell 2c-b: the same payload on the BACKUP-failure branch
@requires_linux_owner
def test_2c_b_the_backup_failure_message_is_scrubbed_and_capped_too(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    secret = str(home / "db-backup" / "pre-migration.db")

    def boom(*a, **k):   # the helper REPORTS a failure as {"error": ...}; it does not raise
        return {"error": secret + " boom " + ("x" * 5000)}
    monkeypatch.setattr(_core(), "_write_binary_backup_from_conn", boom)
    exc, _ = _refuses_with_exit_7(home)
    msg = str(exc)
    assert "pre-migration backup failed" in msg, msg
    assert len(msg) <= 500 and str(home) not in msg and "<home>" in msg and "x" * 201 not in msg, msg


# cell 2c-c: the same payload when the WHOLE setup raises (the third message branch)
@requires_linux_owner
def test_2c_c_a_setup_that_raises_outright_is_scrubbed_and_capped_too(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    secret = str(home / "knowledge.db")

    def boom(*a, **k):
        raise OSError(secret + " boom " + ("x" * 5000))
    monkeypatch.setattr(_core(), "_run_db_one_time_setup", boom)
    exc, _ = _refuses_with_exit_7(home)
    msg = str(exc)
    assert "the one-time setup raised OSError" in msg, msg
    assert len(msg) <= 500 and str(home) not in msg and "<home>" in msg and "x" * 201 not in msg, msg


# cell 13b: flag OFF is byte-for-byte today's: the owner runs no setup, takes no setup lock, makes no backup
@requires_linux_owner
@pytest.mark.parametrize("flag", [None, False])
def test_13b_flag_off_the_owner_runs_no_setup_takes_no_setup_lock_and_makes_no_backup(home, monkeypatch, flag):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest)
    _write_config(home, flag=flag)
    core = _core()
    called = []
    monkeypatch.setattr(core, "_run_db_one_time_setup", lambda *a, **k: called.append("setup"))
    monkeypatch.setattr(core, "_acquire_db_setup_lock", lambda *a, **k: called.append("lock"))
    before = _listing(home)
    assert _start_and_stop(home) == latest
    assert called == []
    assert not (home / "db-backup").exists()
    created = set(_listing(home)) - set(before)
    assert not any(n.startswith("db-backup") or n.endswith(".setup.lockdir") for n in created), created


# cell 17: the backup is a CONSISTENT copy (a committed WAL transaction is in it), never a file copy
@requires_linux_owner
def test_17_the_backup_contains_a_commit_that_is_still_only_in_the_wal(home):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    reader = sqlite3.connect(str(db))                       # an open read transaction keeps the WAL from checkpointing
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM nodes").fetchone()
        writer = sqlite3.connect(str(db))
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                           "VALUES ('ob_9201', 'observation', 'only in the wal', '2026-12-02T00:00:00Z', 1, 'active')")
            writer.commit()
        finally:
            writer.close()
        assert (home / "knowledge.db-wal").exists() and (home / "knowledge.db-wal").stat().st_size > 0
        assert _start_and_stop(home) == latest
    finally:
        reader.close()
    (backup,) = _backups(home)
    conn = sqlite3.connect(backup.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM nodes WHERE id='ob_9201'").fetchone()[0] == 1
    finally:
        conn.close()
    assert (backup.stat().st_mode & 0o077) == 0              # the backup is the owner's alone (0600)


# cell 18: the pre-gate identifies an ENGRAM store: a foreign SQLite database is exit 5 and is left untouched
@requires_linux_owner
@pytest.mark.parametrize("flag", [True, None])
def test_18_a_foreign_sqlite_database_is_exit_5_and_no_engram_schema_is_written_into_it(home, flag):
    _write_config(home, flag=flag)
    db = home / "knowledge.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE someone_elses (a INTEGER)")
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    before, listing = db.read_bytes(), _listing(home)
    with pytest.raises(eo.OwnerStoreBehindSchema):
        _start_and_stop(home)
    assert db.read_bytes() == before                         # (1) the main file is unchanged
    assert _listing(home) == listing                         # (2) and no new sibling beside it: no -wal, -shm, -journal, no run/, no backup dir
    assert not (home / "db-backup").exists()
    conn = sqlite3.connect(str(db))
    try:
        assert [r[0] for r in conn.execute("SELECT name FROM sqlite_master")] == ["someone_elses"]
    finally:
        conn.close()


# cell 19: a stuck setup lock is exit 7 within a NAMED budget, and the message says why
@requires_linux_owner
def test_19_a_stuck_setup_lock_is_exit_7_within_the_owner_budget_naming_the_lock(home, monkeypatch):
    import time
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    core = _core()
    assert 0 < core.SETUP_LOCK_OWNER_WAIT_S <= 60                               # the shipped value (security amendment)
    assert core.SETUP_LOCK_OWNER_WAIT_S < core.SETUP_LOCK_SERVER_WAIT_S
    monkeypatch.setattr(core, "SETUP_LOCK_OWNER_WAIT_S", 0.3, raising=False)   # the owner's own named budget
    fd = core._acquire_db_setup_lock(core.SETUP_WAIT_SERVER)                    # someone else holds it
    try:
        t0 = time.monotonic()
        exc, owner = _refuses_with_exit_7(home)
        assert time.monotonic() - t0 < 15
    finally:
        core._release_db_setup_lock(fd)
    assert "setup lock" in str(exc), str(exc)
    assert not os.path.exists(owner.socket_path) and _user_version(db) == latest - 1


# cell 20: the exit-7 refusal reaches the log through main() as ONE line carrying the code and the capped reason
@requires_linux_owner
def test_20_main_logs_exit_7_with_the_code_and_the_capped_reason_in_one_line(home, monkeypatch, capsys):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, engram_core.RETRACT_BACKFILL_RUNG - 1)
    _write_config(home, flag=True)
    monkeypatch.setenv("ENGRAM_HOME", str(home))
    monkeypatch.setattr(_core(), "_backfill_pre_machine_retract_markers",
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.DatabaseError("injected fault at rung 11")))
    monkeypatch.setattr(eo.EngramdOwner, "wait_forever",
                        lambda self: (_ for _ in ()).throw(AssertionError("the owner started serving")))
    capsys.readouterr()  # drop the fixture build's own output
    assert eo.main() == 7
    # main()'s ONE line is the one that names the exit code; core's own per-rung "FAILED" print is a
    # different line from a different layer, and is not main()'s to cap
    lines = [ln for ln in capsys.readouterr().err.splitlines() if "exit 7" in ln]
    assert len(lines) == 1, lines
    assert "injected fault at rung 11" in lines[0] and len(lines[0]) <= 600 and str(home) not in lines[0]


# cell 11a (PR1 half of the replaced cell 11, design ruling 7636623152): the OWNER runs the embedding count only
@requires_linux_owner
def test_11a_the_owner_counts_null_embeddings_but_never_loads_the_model_or_touches_the_restore_flag(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest - 1)
    conn = sqlite3.connect(str(db))
    try:  # one node with embeddable text and NO embedding: a real gap
        conn.execute("UPDATE nodes SET embedding = NULL")
        conn.commit()
    finally:
        conn.close()
    _write_config(home, flag=True)
    core = _core()

    def forbidden(*a, **k):
        raise AssertionError("the owner touched the embedding model or the restore flag")
    monkeypatch.setattr(core._embedder, "is_available", forbidden)
    monkeypatch.setattr(core, "_set_embedding_restore_flag", forbidden)
    monkeypatch.setattr(core, "_clear_embedding_restore_flag", forbidden)
    owner = eo.EngramdOwner(home, request_deadline=0.6)
    owner.start(install_signal_handlers=False)
    try:
        assert owner._setup_outcome["null_embeddings"] == 1, owner._setup_outcome
    finally:
        owner.stop()


# cell 11b (fairy round 1, blocker): a FAILING count in the owner must not reach the restore flag either
# (the shared except handler used to write the `detection-failed` flag from the owner's connection)
@requires_linux_owner
def test_11b_a_failing_count_in_the_owner_writes_no_restore_flag_and_is_reported(home, monkeypatch):
    latest = engram_core.LATEST_SCHEMA_VERSION
    _real_store_at(home, latest - 1)
    _write_config(home, flag=True)
    core = _core()

    def forbidden(*a, **k):
        raise AssertionError("the owner touched the embedding model or the restore flag")

    class CountBroke(Exception):
        pass

    def broken_count(conn):
        raise CountBroke("database is locked")
    flag_calls = []   # a recorder, not a raiser: the handler's own `except Exception: pass` would swallow a raise

    def record(*a, **k):
        flag_calls.append((a, k))
    monkeypatch.setattr(core._embedder, "is_available", forbidden)
    monkeypatch.setattr(core, "_set_embedding_restore_flag", record)
    monkeypatch.setattr(core, "_clear_embedding_restore_flag", record)
    monkeypatch.setattr(core, "_count_missing_embeddings", broken_count)
    owner = eo.EngramdOwner(home, request_deadline=0.6)
    owner.start(install_signal_handlers=False)       # the count failing is not a setup failure
    try:
        out = owner._setup_outcome
        assert "null_embeddings" not in out, out
        assert out["null_embeddings_error"] == "CountBroke", out   # the class name only, never the text
        assert "locked" not in repr(out), out
        assert flag_calls == [], flag_calls                         # no restore-flag write or clear, whatever the cause
    finally:
        owner.stop()


# cell 4b: a setup that has an OPEN write transaction when the backup is taken must still finish (measured hang)
@requires_linux_owner
def test_4b_the_backup_does_not_hang_when_setup_has_an_open_write_transaction(home):
    import threading
    latest = engram_core.LATEST_SCHEMA_VERSION
    db = _real_store_at(home, latest - 1)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE nodes SET embedding = NULL")   # the fixture that left a transaction open in setup
        conn.commit()
    finally:
        conn.close()
    _write_config(home, flag=True)
    done = []
    owner = eo.EngramdOwner(home, request_deadline=0.6)

    def run():
        try:
            owner.start(install_signal_handlers=False)
            done.append("started")
        except BaseException as exc:
            done.append(exc)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=60)
    try:
        assert done == ["started"], done  # a hang leaves `done` empty
        assert len(_backups(home)) == 1
    finally:
        if done == ["started"]:
            owner.stop()
