"""Contract tests for #4651 Part B's frozen, read-only inventory helper.

The fixtures are tiny disposable SQLite stores.  The helper receives an open
connection and A's recipe callable; it neither discovers ENGRAM_HOME nor opens
or mutates a live store.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "src" / "engram" / "tools" / "_embedding_repair_inventory.py"
_SPEC = importlib.util.spec_from_file_location("embedding_repair_inventory", HELPER_PATH)
assert _SPEC and _SPEC.loader
_HELPER = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _HELPER
_SPEC.loader.exec_module(_HELPER)

build_inventory = _HELPER.build_inventory


_SCHEMA = """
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
    is_current INTEGER
)
"""


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_db(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "frozen.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute(_SCHEMA)
        for row in rows:
            values = {
                "id": row["id"],
                "type": row.get("type", "observation"),
                "claim": row.get("claim"),
                "source_title": row.get("source_title"),
                "predicted_event": row.get("predicted_event"),
                "recall_summary": row.get("recall_summary"),
                "recall_keywords": row.get("recall_keywords"),
                "metadata": row.get("metadata", "{}"),
                "embedding": row.get("embedding"),
                "is_current": row.get("is_current", 1),
            }
            conn.execute(
                """INSERT INTO nodes
                (id, type, claim, source_title, predicted_event, recall_summary,
                 recall_keywords, metadata, embedding, is_current)
                VALUES (:id, :type, :claim, :source_title, :predicted_event,
                        :recall_summary, :recall_keywords, :metadata, :embedding,
                        :is_current)""",
                values,
            )
        conn.commit()
    finally:
        conn.close()
    return path


def open_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def simple_recipe(conn: sqlite3.Connection, node_id: str) -> tuple[str, str]:
    row = conn.execute("SELECT claim FROM nodes WHERE id = ?", (node_id,)).fetchone()
    assert row is not None
    text = row[0] or ""
    return text, digest(text)


def real_recipe(monkeypatch, tmp_path: Path):
    """Load A's recipe only after pointing all home/model env knobs at a temp path."""
    isolated_home = tmp_path / "not-the-live-engram-home"
    monkeypatch.setenv("ENGRAM_HOME", str(isolated_home))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    module = importlib.import_module("engram_embedding_publish")
    return module.current_recipe


def test_inventory_orders_current_binary_excludes_historical_and_keeps_vector_rows(tmp_path):
    path = make_db(
        tmp_path,
        [
            {"id": "n_z", "claim": "last", "embedding": "[1]"},
            {"id": "old", "claim": "must not call", "is_current": 0},
            {"id": "n_a", "claim": "first", "embedding": None},
        ],
    )
    called: list[str] = []

    def recipe(conn, node_id):
        called.append(node_id)
        if node_id == "old":
            raise AssertionError("historical row must not be extracted")
        return simple_recipe(conn, node_id)

    conn = open_read_only(path)
    try:
        result = build_inventory(conn, recipe)
    finally:
        conn.close()

    assert result.eligible == (("n_a", digest("first")), ("n_z", digest("last")))
    assert called == ["n_a", "n_z"]
    assert (result.current_scanned, result.historical, result.empty_recipe, result.extraction_error) == (2, 1, 0, 0)
    assert result.null_embedding == 1


def test_inventory_uses_as_real_recipe_for_all_canonical_text_cases(tmp_path, monkeypatch):
    path = make_db(
        tmp_path,
        [
            {"id": "kw", "claim": "", "recall_keywords": json.dumps(["one", "two"])},
            {"id": "evidence", "type": "evidence", "claim": "ignored", "source_title": "Title"},
            {"id": "summary", "claim": "", "recall_summary": "Curated summary"},
            {"id": "prediction", "type": "prediction", "claim": "fallback", "predicted_event": "Event"},
            {"id": "feeling", "type": "feeling_report", "claim": "I reported feeling: calm"},
        ],
    )
    conn = open_read_only(path)
    try:
        result = build_inventory(conn, real_recipe(monkeypatch, tmp_path))
    finally:
        conn.close()

    expected = {
        "evidence": "Title",
        "feeling": "calm",
        "kw": "one two",
        "prediction": "Event",
        "summary": "Curated summary",
    }
    assert result.eligible == tuple((node_id, digest(text)) for node_id, text in sorted(expected.items()))
    assert result.current_scanned == len(expected)


def test_inventory_counts_overlapping_current_state_without_repairing_malformed_values(tmp_path):
    path = make_db(
        tmp_path,
        [
            {"id": "none", "claim": "a", "embedding": None},
            {
                "id": "both",
                "claim": "b",
                "embedding": "[1]",
                "recall_summary": " summary ",
                "recall_keywords": json.dumps(["keyword"]),
                "metadata": json.dumps({"embedding_refresh_pending": {"reason": "embed"}}),
            },
            {"id": "summary", "claim": "c", "recall_summary": "only summary"},
            {"id": "keywords", "claim": "d", "recall_keywords": json.dumps(["only keyword", " "])},
            {"id": "bad-keywords", "claim": "e", "recall_keywords": "not json", "metadata": "not json"},
            {"id": "blank-keywords", "claim": "f", "recall_keywords": json.dumps([" ", 7, None])},
            {"id": "wrong-debt", "claim": "g", "metadata": json.dumps({"embedding_refresh_pending": []})},
            {"id": "historical", "claim": "h", "embedding": None, "is_current": 0},
        ],
    )
    conn = open_read_only(path)
    try:
        result = build_inventory(conn, simple_recipe)
    finally:
        conn.close()

    assert result.current_scanned == 7
    assert result.historical == 1
    assert (result.null_embedding, result.curated_summary, result.curated_keywords) == (6, 2, 2)
    assert result.curated_summary_or_keywords == 3
    assert result.known_debt == 1


def test_inventory_keeps_later_valid_rows_after_blank_recipe_and_controlled_recipe_failures(tmp_path):
    path = make_db(
        tmp_path,
        [
            {"id": "bad-digest", "claim": "bad digest"},
            {"id": "blank", "claim": "ignored"},
            {"id": "explode", "claim": "ignored"},
            {"id": "valid", "claim": "valid text"},
        ],
    )

    def recipe(conn, node_id):
        if node_id == "bad-digest":
            return "bad digest", "0" * 64
        if node_id == "blank":
            return "  \t", digest("  \t")
        if node_id == "explode":
            raise ValueError("private extraction details must not escape")
        return simple_recipe(conn, node_id)

    conn = open_read_only(path)
    try:
        result = build_inventory(conn, recipe)
    finally:
        conn.close()

    assert result.eligible == (("valid", digest("valid text")),)
    assert (result.current_scanned, result.empty_recipe, result.extraction_error) == (4, 1, 2)
    assert not hasattr(result, "text")
    assert "private extraction details" not in repr(result)


def test_inventory_retains_sorted_reason_only_exclusions_including_null_historical_rows(tmp_path):
    path = make_db(
        tmp_path,
        [
            {"id": "old-null", "claim": "never extract", "is_current": None},
            {"id": "valid", "claim": "usable"},
            {"id": "blank", "claim": "ignored"},
            {"id": "old-zero", "claim": "never extract", "is_current": 0},
            {"id": "broken", "claim": "ignored"},
        ],
    )

    def recipe(conn, node_id):
        if node_id == "blank":
            return "", digest("")
        if node_id == "broken":
            raise ValueError("raw extraction details must not be retained")
        return simple_recipe(conn, node_id)

    conn = open_read_only(path)
    try:
        result = build_inventory(conn, recipe)
    finally:
        conn.close()

    assert result.excluded == (
        ("blank", "empty_recipe"),
        ("broken", "extraction_error"),
        ("old-null", "historical"),
        ("old-zero", "historical"),
    )
    assert len(result.excluded) == result.historical + result.empty_recipe + result.extraction_error
    assert "raw extraction details" not in repr(result.excluded)


def test_inventory_uses_read_only_connection_without_changing_connection_settings(tmp_path):
    path = make_db(tmp_path, [{"id": "one", "claim": "one"}])
    conn = open_read_only(path)
    original_row_factory = conn.row_factory
    try:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 0
        result = build_inventory(conn, simple_recipe)
        assert result.eligible == (("one", digest("one")),)
        assert conn.row_factory is original_row_factory
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 0
    finally:
        conn.close()


def test_inventory_propagates_missing_schema_as_fatal_error(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    conn = open_read_only(path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            build_inventory(conn, simple_recipe)
    finally:
        conn.close()


def test_inventory_propagates_database_error_from_recipe_as_fatal(tmp_path):
    path = make_db(tmp_path, [{"id": "one", "claim": "one"}])

    def schema_broken_recipe(conn, node_id):
        conn.execute("SELECT absent_column FROM nodes WHERE id = ?", (node_id,)).fetchone()
        raise AssertionError("the SQLite error must propagate before this point")

    conn = open_read_only(path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            build_inventory(conn, schema_broken_recipe)
    finally:
        conn.close()
