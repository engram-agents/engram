"""Contract cells for #4651 Part B's snapshot-only preview.

The first preview slice accepts an operator-named, already-frozen SQLite
snapshot.  It must never open a live store, or create SQLite sidecars beside
the snapshot.  All stores below are disposable fixtures.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "src" / "engram" / "tools" / "engram-repair-embeddings.py"


def load_tool():
    spec = importlib.util.spec_from_file_location("repair_embeddings_preview", TOOL_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SCHEMA = """
CREATE TABLE nodes (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    claim TEXT,
    source_title TEXT,
    predicted_event TEXT,
    recall_summary TEXT,
    recall_keywords TEXT,
    metadata TEXT,
    embedding TEXT,
    is_current INTEGER NOT NULL
);
CREATE TABLE vec_nodes (node_id TEXT PRIMARY KEY, embedding BLOB);
"""


def make_snapshot(path: Path, rows: list[tuple[str, str, int]], *, wal_header: bool = False) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        for node_id, claim, is_current in rows:
            conn.execute(
                "INSERT INTO nodes (id, type, claim, metadata, embedding, is_current) VALUES (?, 'observation', ?, '{}', NULL, ?)",
                (node_id, claim, is_current),
            )
        conn.commit()
        if wal_header:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    finally:
        conn.close()
    return path


def home_with_live_store(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    make_snapshot(home / "knowledge.db", [("live", "not the snapshot", 1)])
    return home


def sidecars(path: Path) -> set[str]:
    return {entry.name for entry in path.parent.iterdir() if entry.name.startswith(path.name + "-")}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_preview_inventory_is_snapshot_scoped_and_excludes_historical(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(
        tmp_path / "release-copy.db",
        [("z", "last", 1), ("historical", "do not include", 0), ("a", "first", 1)],
    )
    before_hash = sha256(snapshot)
    before_sidecars = sidecars(snapshot)
    live_before = sha256(home / "knowledge.db")

    result = tool.preview_snapshot(snapshot, home)

    assert result.eligible == (
        ("a", sha256_text("first")),
        ("z", sha256_text("last")),
    )
    assert result.current_scanned == 2
    assert result.historical == 1
    assert result.snapshot == {"path": str(snapshot.resolve()), "bytes": snapshot.stat().st_size, "sha256": sha256(snapshot)}
    assert result.description == "Counts describe the named snapshot, not the live store now."
    assert sha256(snapshot) == before_hash
    assert sidecars(snapshot) == before_sidecars
    assert sha256(home / "knowledge.db") == live_before


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("kind", ["path", "symlink", "hardlink"])
def test_preview_refuses_the_live_store_and_all_aliases(tmp_path, kind):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    live = home / "knowledge.db"
    if kind == "path":
        input_path = live
    elif kind == "symlink":
        input_path = tmp_path / "live-link.db"
        input_path.symlink_to(live)
    else:
        input_path = tmp_path / "live-hardlink.db"
        os.link(live, input_path)

    with pytest.raises(tool.PreviewRefused, match="live store"):
        tool.preview_snapshot(input_path, home)


def test_preview_rejects_nonempty_wal_without_opening_or_creating_sidecars(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("a", "first", 1)])
    wal = Path(str(snapshot) + "-wal")
    wal.write_bytes(b"wal bytes")
    before = sidecars(snapshot)
    before_hash = sha256(snapshot)

    with pytest.raises(tool.PreviewRefused, match="non-empty -wal"):
        tool.preview_snapshot(snapshot, home)

    assert sidecars(snapshot) == before
    assert sha256(snapshot) == before_hash


def test_preview_wal_header_copy_creates_no_sidecars(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("a", "first", 1)], wal_header=True)
    before = sidecars(snapshot)
    before_hash = sha256(snapshot)

    tool.preview_snapshot(snapshot, home)

    assert sidecars(snapshot) == before
    assert sha256(snapshot) == before_hash


def test_preview_refuses_a_vectorless_dump_instead_of_calling_it_empty(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = tmp_path / "stripped.db"
    conn = sqlite3.connect(snapshot)
    try:
        conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, claim TEXT, is_current INTEGER NOT NULL)")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(tool.PreviewRefused, match="vector-bearing schema"):
        tool.preview_snapshot(snapshot, home)


def test_preview_refuses_a_corrupt_snapshot_instead_of_calling_it_empty(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = tmp_path / "corrupt.db"
    snapshot.write_bytes(b"not sqlite")

    with pytest.raises(tool.PreviewRefused, match="schema or integrity|cannot read"):
        tool.preview_snapshot(snapshot, home)


def test_apply_is_not_a_preview_argument(tmp_path):
    tool = load_tool()
    with pytest.raises(SystemExit):
        tool.parse_args(["--apply", "--snapshot", str(tmp_path / "x.db")])


def test_private_manifest_is_versioned_and_excludes_claim_text_and_vectors(tmp_path):
    tool = load_tool()
    home = home_with_live_store(tmp_path)
    snapshot = make_snapshot(tmp_path / "release-copy.db", [("node", "private claim text", 1)])
    private = tmp_path / "private"
    private.mkdir(mode=0o700)

    manifest = tool.write_private_manifest(tool.preview_snapshot(snapshot, home), private / "preview.json")

    raw = manifest.read_text(encoding="utf-8")
    record = __import__("json").loads(raw)
    assert manifest.stat().st_mode & 0o777 == 0o600
    assert record["version"] == 1
    assert set(("target", "route", "epoch", "runtime", "recipe", "snapshot", "eligible")) <= set(record)
    assert record["eligible"] == [{"id": "node", "recipe_sha256": sha256_text("private claim text")}]
    assert "private claim text" not in raw
    assert '"claim"' not in raw
    assert '"vector"' not in raw
