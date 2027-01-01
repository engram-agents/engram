#!/usr/bin/env python3
"""Report the old question `resolves` edges that carry no coverage (#1824). READ ONLY.

Before #1824 a question was resolved by any live resolver at or above the threshold: the edge said nothing
about whether the resolver settled the WHOLE question or only a part. The edges wired then carry no
`coverage` in their metadata. The rule reads a missing coverage as "full" (that is what those edges meant to
the code that wrote them), so a question that was in truth only partly answered still reads as `resolved`.

This report lists the old edges that LOOK like a part-answer, so a person can decide, one question at a time,
whether to say `partial` by calling `engram_resolve` again with `coverage="partial"`. It changes nothing, and
it does not decide anything: it opens a COPY of the store read-only and prints what it found.

How it picks a candidate: an edge is examined when it is a live `resolves` edge on a question, carries no
coverage, and its resolver is live and at or above the resolution threshold (the edges the rule would count as
a full answer). Of those, a candidate is one whose resolver's claim contains a word that often marks a part
answer: partial, partly, residual, "remains open", "still open", "not yet". A word search is a weak instrument:
it can miss a part-answer that uses other words, and it can flag a whole answer that mentions one. The report
therefore says how many edges it looked at, so a short list is read against that number.

Usage:
    python3 tools/question_coverage_report.py --db PATH_TO_A_COPY [--threshold X] [--json]

`--db` is required and must name a COPY of the store (a backup or a `sqlite3 .backup` copy), never this home's
live knowledge.db: the tool refuses that path, and refuses an alias of it, before opening anything. It opens the
copy with `mode=ro&immutable=1`. Default threshold: `resolution_confidence_threshold` from the config.json beside
the copy, else 0.7. Exit codes: 0 the report ran, 1 the copy was not found, 2 the path is this home's live store.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import engram_core as core  # noqa: E402
from tools import _owner_read as owner_read  # noqa: E402

DEFAULT_THRESHOLD = 0.7
_PART_WORDS = re.compile(r"\b(partial|partly|residual|remains open|still open|not yet)\b", re.IGNORECASE)
CAVEAT = ("A word search can miss a part-answer that uses other words, and can flag a whole answer that "
          "mentions one of them. Read the edges examined, not only the candidates; this report never decides "
          "and never changes the store.")

# Every `resolves` edge on a question. Whether the resolver is live is asked of engram_core, not restated here.
_EDGES_SQL = (
    "SELECT e.id, e.source_id, e.target_id, e.metadata, e.created_at, r.confidence, r.claim "
    "FROM edges e "
    "JOIN nodes q ON q.id = e.target_id "
    "JOIN nodes r ON r.id = e.source_id "
    "WHERE e.relation = 'resolves' AND q.type = 'question' "
    "ORDER BY e.id"
)


def _is_live_store(path: Path) -> bool:
    """True when `path` is this home's live knowledge.db or an alias of it (same file, resolved or by inode)."""
    live = owner_read.default_db_path()
    try:
        if path.resolve() == live.resolve():
            return True
        return live.exists() and path.exists() and os.path.samefile(path, live)
    except OSError:
        return True  # cannot tell: refuse rather than open what may be the live store


def _threshold_from_config(home: Path) -> float:
    try:
        cfg = json.loads((home / "config.json").read_text())
        value = cfg.get("resolution_confidence_threshold", DEFAULT_THRESHOLD)
        return float(value)
    except (OSError, ValueError, TypeError, AttributeError):
        return DEFAULT_THRESHOLD


def _has_coverage(raw) -> bool:
    if not raw:
        return False
    try:
        meta = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return False
    return isinstance(meta, dict) and "coverage" in meta


def scan(db_path, threshold: "float | None" = None) -> dict:
    """Read the store and return the report as a dict. Opens the store read-only."""
    path = Path(db_path).absolute()
    if threshold is None:
        threshold = _threshold_from_config(path.parent)
    conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        rows = [row for row in conn.execute(_EDGES_SQL).fetchall() if core._is_live_node(conn, row[1])]
    finally:
        conn.close()
    without = 0
    examined = 0
    candidates = []
    for edge_id, resolver_id, question_id, meta, created_at, confidence, claim in rows:
        if _has_coverage(meta):
            continue
        without += 1
        conf = 0.0 if confidence is None else float(confidence)
        if conf < threshold:
            continue
        examined += 1
        match = _PART_WORDS.search(claim or "")
        if match:
            candidates.append({
                "question_id": question_id,
                "resolver_id": resolver_id,
                "edge_id": edge_id,
                "resolver_confidence": conf,
                "edge_created_at": created_at,
                "matched_word": match.group(0),
                "resolver_claim": claim,
            })
    return {
        "threshold": threshold,
        "edges_without_coverage": without,
        "edges_examined": examined,
        "candidates": candidates,
        "caveat": CAVEAT,
    }


def _render(result: dict) -> str:
    lines = [
        f"This report looked at {result['edges_examined']} old question edge(s) with no coverage whose resolver is live and "
        f"at or above {result['threshold']} ({result['edges_without_coverage']} edge(s) with no coverage in all).",
        f"{len(result['candidates'])} look like a part-answer:",
    ]
    for c in result["candidates"]:
        lines.append(f"  {c['question_id']} <- {c['resolver_id']} (matched '{c['matched_word']}', "
                     f"confidence {c['resolver_confidence']}): {c['resolver_claim']}")
    if result["candidates"]:
        lines.append("To mark one partial: engram_resolve(target_id=<question>, resolving_node_id=<resolver>, "
                     "coverage='partial').")
    lines.append(f"Note: {result['caveat']} The word search can miss one.")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only report of old question resolves edges with no coverage.")
    parser.add_argument("--db", required=True, help="Path to a COPY of knowledge.db (never the live store)")
    parser.add_argument("--threshold", type=float, default=None,
                        help="Resolution threshold (default: from config.json, else 0.7)")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args(argv)
    db = Path(args.db)
    if not db.is_file():
        print(f"ERROR: store copy not found: {db.name}", file=sys.stderr)
        return 1
    try:
        is_live = _is_live_store(db)
    except ValueError as exc:  # a RELATIVE ENGRAM_HOME is refused by the one resolution
        print(f"ERROR: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    if is_live:
        print("ERROR: --db names this home's live store; give a copy of it (a backup), not the store itself.",
              file=sys.stderr)
        return 2
    result = scan(db, args.threshold)
    print(json.dumps(result, indent=2) if args.json else _render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
