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
