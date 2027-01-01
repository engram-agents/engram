#!/usr/bin/env python3
"""Preview an embedding-repair cohort from an operator-named frozen snapshot.

This first #4651 Part B slice deliberately has no live-store route and no
apply verb.  It inventories one release-seat snapshot with SQLite immutable
mode, then reports only identifiers, digests, and counts.  It never loads an
encoder or writes any graph, vector, debt, configuration, or source-store
state.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sqlite3
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote


# Tools are run both from a source tree and from a flattened deployed plugin.
# Append rather than insert: a repo-root ``tools/`` directory must not shadow
# this package for the rest of the process.
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))
from tools import _owner_read as owner_read  # noqa: E402


def _load_inventory_module():
    """Load the shipped sibling without depending on the repo-root tools package."""
    path = Path(__file__).with_name("_embedding_repair_inventory.py")
    spec = importlib.util.spec_from_file_location("_embedding_repair_inventory", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load frozen inventory helper at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_inventory_module = _load_inventory_module()
Inventory = _inventory_module.Inventory
build_inventory = _inventory_module.build_inventory


class PreviewRefused(RuntimeError):
    """The named input cannot safely be treated as a frozen repair snapshot."""


@dataclass(frozen=True)
class Preview:
    """A public-safe description of one frozen snapshot's repair cohort."""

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
    snapshot: dict[str, Any]
    recipe_identity: dict[str, str]
    description: str = "Counts describe the named snapshot, not the live store now."


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise PreviewRefused(f"cannot hash the named snapshot ({type(exc).__name__})") from exc
    return digest.hexdigest()


def _sidecar_state(db: Path) -> dict[str, tuple[int, str]]:
    """Return sidecar size/digests so any source-side change is a refusal."""
    state: dict[str, tuple[int, str]] = {}
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(db) + suffix)
        try:
            st = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PreviewRefused(f"cannot inspect snapshot sidecar {suffix} ({type(exc).__name__})") from exc
        if not stat.S_ISREG(st.st_mode):
            raise PreviewRefused(f"snapshot sidecar {suffix} is not a regular file")
        state[suffix] = (st.st_size, _sha256(sidecar))
    return state


def _resolved_snapshot(snapshot_path: Path, home: Path) -> Path:
    """Reject the live database and every alias before SQLite gets a filename."""
    try:
        owner_read.check_store_path(snapshot_path)
        snapshot = snapshot_path.resolve(strict=True)
        live = (home / "knowledge.db").resolve(strict=True)
        same_inode = os.path.samefile(snapshot, live)
    except PreviewRefused:
        raise
    except Exception as exc:
        raise PreviewRefused(
            f"cannot tell whether the named snapshot is this home's live store ({type(exc).__name__}); refusing"
        ) from exc
    if snapshot == live or same_inode:
        raise PreviewRefused("the named snapshot is this home's live store, or a link to it; use a frozen copy")
    return snapshot


def _require_vector_bearing_schema(conn: sqlite3.Connection) -> None:
    """Reject stripped SQL dumps before population counts can be mistaken for zero."""
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise PreviewRefused("snapshot integrity_check did not return exactly 'ok'")
        nodes = conn.execute("PRAGMA table_info(nodes)").fetchall()
        columns = {row[1] for row in nodes}
        vector_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_nodes'"
        ).fetchone()
        nodes_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nodes'"
        ).fetchone()
    except PreviewRefused:
        raise
    except sqlite3.DatabaseError as exc:
        raise PreviewRefused(f"snapshot schema or integrity check failed ({type(exc).__name__})") from exc
    required = {"id", "type", "claim", "source_title", "predicted_event", "recall_summary", "recall_keywords", "metadata", "embedding", "is_current"}
    if not required.issubset(columns) or vector_table is None or nodes_table is None:
        raise PreviewRefused("snapshot lacks the required vector-bearing schema; do not use a stripped dump")


def _canonical_recipe():
    # Importing this module provides the Part A publisher's canonical recipe;
    # neither this import nor current_recipe activates an embedding model.
    import engram_embedding_publish

    return engram_embedding_publish.current_recipe


def preview_snapshot(snapshot_path: Path | str, engram_home: Path | str) -> Preview:
    """Build a deterministic inventory from one immutable, non-live snapshot.

    No success object is returned until the source file and its sidecars have
    been checked again after every SQLite read.
    """
    snapshot = _resolved_snapshot(Path(snapshot_path), Path(engram_home))
    before_hash = _sha256(snapshot)
    before_size = snapshot.stat().st_size
    before_sidecars = _sidecar_state(snapshot)
    for suffix in ("-wal", "-journal"):
        if before_sidecars.get(suffix, (0, ""))[0] > 0:
            raise PreviewRefused(f"snapshot has a non-empty {suffix}; it is not an immutable complete copy")

    conn: sqlite3.Connection | None = None
    failure: PreviewRefused | None = None
    inventory: Inventory | None = None
    try:
        conn = sqlite3.connect(f'file:{quote(str(snapshot))}?mode=ro&immutable=1', uri=True)
        try:
            _require_vector_bearing_schema(conn)
            recipe = _canonical_recipe()
            inventory = build_inventory(conn, recipe)
        finally:
            conn.close()
            conn = None
    except PreviewRefused as exc:
        failure = exc
    except (sqlite3.DatabaseError, OSError, ValueError) as exc:
        failure = PreviewRefused(f"cannot read the frozen snapshot ({type(exc).__name__})")
    finally:
        if conn is not None:
            conn.close()

    after_hash = _sha256(snapshot)
    after_size = snapshot.stat().st_size
    after_sidecars = _sidecar_state(snapshot)
    if (before_hash, before_size, before_sidecars) != (after_hash, after_size, after_sidecars):
        raise PreviewRefused("the named snapshot or its SQLite sidecars changed while it was read")
    if failure is not None:
        raise failure
    assert inventory is not None

    return Preview(
        eligible=inventory.eligible,
        excluded=inventory.excluded,
        current_scanned=inventory.current_scanned,
        historical=inventory.historical,
        empty_recipe=inventory.empty_recipe,
        extraction_error=inventory.extraction_error,
        null_embedding=inventory.null_embedding,
        curated_summary=inventory.curated_summary,
        curated_keywords=inventory.curated_keywords,
        curated_summary_or_keywords=inventory.curated_summary_or_keywords,
        known_debt=inventory.known_debt,
        snapshot={"path": str(snapshot), "bytes": after_size, "sha256": after_hash},
        recipe_identity={
            "callable": f"{recipe.__module__}.{recipe.__name__}",
            "source_sha256": _sha256(Path(recipe.__code__.co_filename)),
        },
    )


def _private_manifest_path(path: Path, snapshot: Path, home: Path) -> Path:
    """Validate a new private artifact cannot overwrite or sit beside either store."""
    if not path.is_absolute():
        raise PreviewRefused("manifest path must be absolute")
    try:
        parent = path.parent.resolve(strict=True)
        mode = stat.S_IMODE(parent.stat().st_mode)
    except OSError as exc:
        raise PreviewRefused(f"cannot use manifest directory ({type(exc).__name__})") from exc
    if not parent.is_dir() or mode & 0o077:
        raise PreviewRefused("manifest directory must already exist and be private to its owner")

    destination = parent / path.name
    live = home / "knowledge.db"
    try:
        store_dirs = (snapshot.parent, live.parent, live.resolve(strict=True).parent)
        for store_dir in store_dirs:
            for ancestor in (parent, *parent.parents):
                if os.path.samefile(ancestor, store_dir):
                    raise PreviewRefused("manifest directory must be distinct from both snapshot and live-store directories")
        protected = (snapshot, Path(str(snapshot) + "-wal"), Path(str(snapshot) + "-shm"), Path(str(snapshot) + "-journal"),
                     live, Path(str(live) + "-wal"), Path(str(live) + "-shm"), Path(str(live) + "-journal"))
        for source in protected:
            source_resolved = source.resolve(strict=False)
            if destination.resolve(strict=False) == source_resolved:
                raise PreviewRefused("manifest path may not name a snapshot/live store or sidecar")
            if destination.exists() and source.exists() and os.path.samefile(destination, source):
                raise PreviewRefused("manifest path may not name a snapshot/live store or sidecar")
    except PreviewRefused:
        raise
    except (OSError, RuntimeError) as exc:
        raise PreviewRefused(f"cannot validate manifest destination ({type(exc).__name__})") from exc
    return destination


def write_private_manifest(preview: Preview, manifest_path: Path | str, engram_home: Path | str) -> Path:
    """Write a versioned, private ID/digest manifest; it contains no claim text or vectors."""
    destination = _private_manifest_path(
        Path(manifest_path), Path(preview.snapshot["path"]), Path(engram_home)
    )
    record = {
        "version": 1,
        "description": preview.description,
        "target": {"kind": "none", "reason": "preview-only slice has no apply target"},
        "route": {"kind": "snapshot-only", "live_input": False},
        "epoch": {"kind": "unresolved", "reason": "preview never activates an encoder"},
        "runtime": {"encoder_activated": False, "input": "operator-named immutable snapshot"},
        "recipe": preview.recipe_identity,
        "snapshot": preview.snapshot,
        "counts": {
            key: getattr(preview, key)
            for key in (
                "current_scanned", "historical", "empty_recipe", "extraction_error", "null_embedding",
                "curated_summary", "curated_keywords", "curated_summary_or_keywords", "known_debt",
            )
        },
        "eligible": [{"id": node_id, "recipe_sha256": digest} for node_id, digest in preview.eligible],
        "excluded": [{"id": node_id, "reason": reason} for node_id, reason in preview.excluded],
    }
    try:
        with destination.open("x", encoding="utf-8") as handle:
            os.chmod(destination, 0o600)
            json.dump(record, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
    except FileExistsError as exc:
        raise PreviewRefused("refusing to replace an existing manifest") from exc
    except OSError as exc:
        raise PreviewRefused(f"cannot write private manifest ({type(exc).__name__})") from exc
    return destination


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path, help="operator-named frozen SQLite snapshot")
    parser.add_argument("--dry-run", action="store_true", default=True, help="preview only (the default and only mode)")
    parser.add_argument("--manifest", type=Path, help="absolute path for a new private manifest")
    parser.add_argument("--apply", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.apply:
        parser.error("--apply is not available: this command is preview-only")
    return args


def _public_result(preview: Preview) -> dict[str, Any]:
    return {
        "description": preview.description,
        "snapshot": preview.snapshot,
        "eligible": len(preview.eligible),
        "exclusions": {
            "historical": preview.historical,
            "empty_recipe": preview.empty_recipe,
            "extraction_error": preview.extraction_error,
        },
        "state_counts": {
            key: getattr(preview, key)
            for key in ("current_scanned", "null_embedding", "curated_summary", "curated_keywords", "curated_summary_or_keywords", "known_debt")
        },
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        home = owner_read.engram_home()
        preview = preview_snapshot(args.snapshot, home)
        manifest = None if args.manifest is None else write_private_manifest(preview, args.manifest, home)
    except (PreviewRefused, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    result = _public_result(preview)
    if manifest is not None:
        result["manifest"] = str(manifest)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
