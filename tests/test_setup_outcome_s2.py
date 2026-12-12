"""S-2 (#2652): the pieces of the owner-side setup that are plain functions of engram_core / engramd_owner:
the recorded setup outcome, the rung descriptions, the connection backup and the capped refusal reason.
The owner start-up cells themselves are in test_owner_setup_via_owner_s2.py."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT / "src" / "engram"), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402
import engramd_owner as eo  # noqa: E402


@pytest.fixture
def home(monkeypatch):
    d = tempfile.mkdtemp(prefix="s2o-")
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    monkeypatch.delenv("ENGRAM_SKIP_PRE_MIGRATION_BACKUP", raising=False)
    try:
        yield Path(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _store_at(home: Path, version: int):
    core = fresh_module(engram_core)
    core._configure_paths(str(home))
    core._ensure_data_dir()
    core._get_db().close()
    conn = sqlite3.connect(str(home / "knowledge.db"))
    conn.execute("INSERT INTO nodes (id, type, claim, created_at, is_current, status) "
                 "VALUES ('ob_9001', 'observation', 'x', '2026-12-01T00:00:00Z', 1, 'active')")
    conn.execute(f"PRAGMA user_version = {int(version)}")
    conn.commit()
    conn.close()
    return core


def _run(core, home: Path):
    conn = sqlite3.connect(str(home / "knowledge.db"))
    conn.row_factory = sqlite3.Row
    outcome: dict = {}
    try:
        core._run_db_one_time_setup(conn, outcome)
    finally:
        conn.close()
    return outcome


def test_every_rung_has_a_description():
    assert set(range(1, engram_core.LATEST_SCHEMA_VERSION + 1)) <= set(engram_core._RUNG_WHAT)


def test_outcome_is_recorded_for_a_caller_that_is_not_the_owner(home, monkeypatch):
    core = _store_at(home, engram_core.LATEST_SCHEMA_VERSION - 1)
    monkeypatch.setattr(core, "_backfill_pre_machine_retract_markers",
                        lambda *a, **k: (_ for _ in ()).throw(sqlite3.DatabaseError("boom")))
    outcome = _run(core, home)
    assert outcome["backup"] == "ok" and outcome["failed_rung"] == core.RETRACT_BACKFILL_RUNG
    assert "boom" in outcome["error"]


def test_a_clean_run_records_no_failed_rung(home):
    core = _store_at(home, engram_core.LATEST_SCHEMA_VERSION - 1)
    assert _run(core, home) == {"backup": "ok", "failed_rung": None, "error": ""}


def test_connection_backup_is_0600_rotates_to_max_keep_and_never_raises(home):
    core = _store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    conn = sqlite3.connect(str(home / "knowledge.db"))
    bdir = home / "db-backup"
    try:
        for i in range(5):
            r = core._write_binary_backup_from_conn(
                conn, bdir, 3, f"pre-migration-v1-2026010{i}T000000Z.db", "pre-migration-*.db")
            assert "error" not in r, r
            assert (os.stat(r["path"]).st_mode & 0o077) == 0
            os.utime(r["path"], (1_700_000_000 + i, 1_700_000_000 + i))
        assert len(list(bdir.glob("pre-migration-*.db"))) == 3
        bad = core._write_binary_backup_from_conn(conn, home / "knowledge.db" / "nope", 3, "x.db", "*.db")
        assert "error" in bad
    finally:
        conn.close()


def test_the_capped_reason_has_no_path_no_control_characters_and_is_short(home):
    text = f"boom {home}/knowledge.db and /var/other/file.db\x00\x07" + "y" * 1000
    out = eo._capped_reason(text, home)
    assert str(home) not in out and "/var/other" not in out and "knowledge.db" not in out
    assert out.isprintable() and len(out) <= eo.SETUP_REASON_EXCERPT_CHARS


def _guard_path_variant(monkeypatch):
    """Make the path variant of the FTS rebuild (the one that opens a SECOND connection) raise."""
    import engram_backup
    real = engram_backup.rebuild_fts_index
    seen = []

    def guard(db_path, *, conn=None):
        if conn is None:
            seen.append(db_path)
            raise AssertionError("rebuild_fts_index(path) opened a second connection to the store")
        return real(db_path, conn=conn)
    monkeypatch.setattr(engram_backup, "rebuild_fts_index", guard)
    return seen


def _run_on_owner_conn(core, home: Path):
    conn = sqlite3.connect(str(home / "knowledge.db"))
    conn.row_factory = sqlite3.Row
    outcome: dict = {}
    try:
        core._run_db_one_time_setup(conn, outcome, via_owner_conn=True)
        return outcome, [r[1] for r in conn.execute("PRAGMA table_info(nodes_fts)")], conn.execute(
            "PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def _stale_fts(home: Path):
    conn = sqlite3.connect(str(home / "knowledge.db"))
    conn.execute("DROP TABLE nodes_fts")
    conn.execute("CREATE VIRTUAL TABLE nodes_fts USING fts5(claim, quoted_text, interpretation, "
                 "content='nodes', content_rowid='rowid')")
    conn.commit()
    conn.close()


def test_the_startup_fts_self_heal_on_the_owner_connection_opens_no_second_connection(home, monkeypatch):
    import engram_backup
    core = _store_at(home, engram_core.LATEST_SCHEMA_VERSION)
    _stale_fts(home)
    seen = _guard_path_variant(monkeypatch)
    _outcome, cols, _v = _run_on_owner_conn(core, home)
    assert seen == [] and cols == list(engram_backup.NODES_FTS_COLUMNS)


def test_rung_4_fts_rebuild_on_the_owner_connection_opens_no_second_connection(home, monkeypatch):
    core = _store_at(home, 3)
    seen = _guard_path_variant(monkeypatch)
    outcome, _cols, version = _run_on_owner_conn(core, home)
    assert seen == [], seen
    assert outcome["failed_rung"] is None and version == engram_core.LATEST_SCHEMA_VERSION, outcome
