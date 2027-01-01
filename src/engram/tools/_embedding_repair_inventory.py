"""Read-only frozen inventory for #4651 embedding repair.

The caller owns the already-frozen SQLite connection and supplies Part A's
``current_recipe`` callable.  This module intentionally does not discover a
store, initialize an encoder, create artifacts, or modify the connection.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Callable


Recipe = Callable[[sqlite3.Connection, str], tuple[str, str]]


@dataclass(frozen=True)
class Inventory:
    """A deterministic current-node census with no claim text or vectors."""

    eligible: tuple[tuple[str, str], ...]
    excluded: tuple[tuple[str, str], ...]
    current_scanned: int
    historical: int
    empty_recipe: int
    extraction_error: int
    null_embedding: int
    curated_summary: int
    curated_keywords: int
    curated_summary_or_keywords: int
    known_debt: int


def _has_nonblank_keywords(raw: object) -> bool:
    """Return true only for a valid JSON list containing a nonblank string."""
    if not isinstance(raw, str):
        return False
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, list) and any(
        isinstance(value, str) and bool(value.strip()) for value in parsed
    )


def _has_known_debt(raw: object) -> bool:
    """Mirror the health count's valid-JSON object marker condition."""
    if not isinstance(raw, str):
        return False
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and isinstance(parsed.get("embedding_refresh_pending"), dict)


def _recipe_digest(recipe: Recipe, conn: sqlite3.Connection, node_id: str) -> str | None:
    """Validate one recipe result without retaining its text in the inventory."""
    try:
        result = recipe(conn, node_id)
    except sqlite3.DatabaseError:
        # A schema/corruption failure is not a per-node extraction result.
        raise
    except Exception:
        return None
    if not isinstance(result, tuple) or len(result) != 2:
        return None
    text, returned_digest = result
    if not isinstance(text, str) or not isinstance(returned_digest, str):
        return None
    expected_digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if returned_digest != expected_digest:
        return None
    if not text.strip():
        return ""
    return expected_digest


def build_inventory(conn: sqlite3.Connection, current_recipe: Recipe) -> Inventory:
    """Inventory every current row in binary ID order from an existing frozen DB.

    Schema/scan failures deliberately propagate.  Ordinary recipe exceptions
    and malformed recipe returns are counted per row so later valid rows remain
    visible; SQLite database errors from the recipe stay fatal.
    """
    if not callable(current_recipe):
        raise TypeError("current_recipe must be callable")

    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    historical_rows = cursor.execute(
        """SELECT id FROM nodes
           WHERE is_current != 1 OR is_current IS NULL
           ORDER BY id COLLATE BINARY"""
    ).fetchall()
    historical = len(historical_rows)
    rows = cursor.execute(
        """SELECT id,
                  embedding IS NULL AS embedding_is_null,
                  recall_summary,
                  recall_keywords,
                  metadata
           FROM nodes
           WHERE is_current = 1
           ORDER BY id COLLATE BINARY"""
    ).fetchall()

    eligible: list[tuple[str, str]] = []
    excluded: list[tuple[str, str]] = [(row["id"], "historical") for row in historical_rows]
    empty_recipe = 0
    extraction_error = 0
    null_embedding = 0
    curated_summary = 0
    curated_keywords = 0
    known_debt = 0
    curated_union = 0

    for row in rows:
        has_summary = isinstance(row["recall_summary"], str) and bool(row["recall_summary"].strip())
        has_keywords = _has_nonblank_keywords(row["recall_keywords"])
        if row["embedding_is_null"]:
            null_embedding += 1
        if has_summary:
            curated_summary += 1
        if has_keywords:
            curated_keywords += 1
        if has_summary or has_keywords:
            curated_union += 1
        if _has_known_debt(row["metadata"]):
            known_debt += 1

        recipe_digest = _recipe_digest(current_recipe, conn, row["id"])
        if recipe_digest is None:
            extraction_error += 1
            excluded.append((row["id"], "extraction_error"))
        elif recipe_digest == "":
            empty_recipe += 1
            excluded.append((row["id"], "empty_recipe"))
        else:
            eligible.append((row["id"], recipe_digest))

    return Inventory(
        eligible=tuple(eligible),
        excluded=tuple(sorted(excluded)),
        current_scanned=len(rows),
        historical=historical,
        empty_recipe=empty_recipe,
        extraction_error=extraction_error,
        null_embedding=null_embedding,
        curated_summary=curated_summary,
        curated_keywords=curated_keywords,
        curated_summary_or_keywords=curated_union,
        known_debt=known_debt,
    )
