#!/usr/bin/env python3
"""Report which model wrote which node, from the Antigravity model record (#3074).

    engram-model-record-report.py [--home H] [--since ISO] [--json]

Reads ``<home>/model-record/agy.jsonl`` and the node table of ``<home>/knowledge.db`` (opened read-only) and
changes nothing.  Exit 0 when a report was made, 2 when it could not be made.

Two axes, never merged.  Model axis: matches, DIFFERS, UNKNOWN (a line names the node and cannot tell its
model) and NO RECORD (no line names the node).  NO RECORD does not say that nobody looked: a call whose
result could not be read gives a line without a node id, and those lines are counted beside it.  Gate axis:
counts by value.

The comparison uses the ``self_lineage`` held in each line, never today's setting.  Conversation ids and call
ids are never printed.  The record can be changed by the seat's own user, so it is no evidence against
forging.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import stat
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _directory in (str(_HERE.parent), str(_HERE)):
    if _directory not in sys.path:
        sys.path.insert(0, _directory)

import _owner_read  # noqa: E402
from engram_signature import shown_model_id  # noqa: E402

# The closed lists of the shared record fields, version 1.  A line with a value outside them is not read.
HARNESSES = ("claude-code", "codex", "antigravity")
MODEL_SOURCES = ("hook_payload", "calling_row", "none")
STATUSES = ("ok", "unknown")
REASONS = (
    "model_not_given", "model_invalid", "model_not_mapped", "row_not_found", "source_unreadable",
    "call_id_missing", "result_missing", "result_unparsed", "call_errored", "mapper_unavailable",
)
GATE_VERDICTS = ("verified", "unverified", "dormant", "no_gate", "not_seen")

LEFT_OUT_TYPES = ("evidence", "prediction")
CONFLICT = "conflicting records"
NO_SELF = "no self_lineage in the record"
SUFFIX = "same family name, other suffix"
HARNESS = "antigravity"  # the only one that writes this file
FIRST_UNREAD = (
    "The first readable line is a call whose node could not be read. If that call made a node, the node is older than "
    "the record and in no list here; --since with an earlier time would list it."
)
NOTES = (
    "Changes to existing nodes are not covered (for example engram_requote, engram_update_task).",
    "The clock can step back, so the starting edge is not exact to the second.",
    "Built from the vendor's documentation. No run in Antigravity has checked it.",
)
_ID_RE = re.compile(r"[a-z]{2}_[0-9]{1,12}")


class NoReport(Exception):
    """The report cannot be made."""


def _time(text):
    """An aware datetime from an ISO string (a naive one is UTC), else None."""
    if not isinstance(text, str):
        return None
    try:
        when = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _readable(row):
    return (
        isinstance(row, dict)
        and type(row.get("v")) is int and row["v"] == 1
        and "node_id" in row
        and (row["node_id"] is None
             or isinstance(row["node_id"], str) and _ID_RE.fullmatch(row["node_id"]) is not None)
        and row.get("harness") in HARNESSES
        and row.get("model_source") in MODEL_SOURCES
        and row.get("status") in STATUSES
        and (row.get("reason") is None or row["reason"] in REASONS)
        and row.get("gate_verdict") in GATE_VERDICTS
        and row.get("gate_reason") is None  # this harness has no gate, so no gate code
        and all(row.get(k) is None or isinstance(row[k], str) for k in ("model_id", "lineage", "self_lineage"))
        and _time(row.get("recorded_at")) is not None
    )


def read_record(path):
    """``(state, rows, unreadable)`` with state ``ok``, ``missing``, ``empty`` or ``unreadable``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "missing", [], 0
    except OSError:
        return "unreadable", [], 0
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unreadable", [], 0
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read()
    except OSError:
        return "unreadable", [], 0
    finally:
        os.close(fd)
    if not data:
        return "empty", [], 0
    rows, unreadable = [], 0
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            row = None
        if _readable(row):
            rows.append(row)
        else:
            unreadable += 1
    return "ok", rows, unreadable


def read_nodes(db_path):
    """``[(id, type, created_at)]`` from a read-only open of the store."""
    try:
        conn = _owner_read.open_reader(None, db_path, False)  # no spec: the owner is not asked
        try:
            return conn.execute("SELECT id, type, created_at FROM nodes").fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - every failure to read the store is the same answer
        raise NoReport(f"cannot read the store ({type(exc).__name__})") from None


def _lineage_today(model_id):
    """What today's table maps ``model_id`` to, "" when it does not or cannot be asked."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            import engram_core
        return engram_core.model_id_to_lineage(model_id)
    except (Exception, SystemExit):  # noqa: BLE001 - nothing is recomputed then
        return ""


def _id_order(node_id):
    prefix, _, number = node_id.partition("_")
    return (prefix, int(number) if number.isdigit() else 0, node_id)


def build_report(home, since=None):
    nodes = read_nodes(Path(home) / "knowledge.db")
    state, rows, unreadable = read_record(os.path.join(home, "model-record", "agy.jsonl"))

    def in_window(text):
        when = _time(text)
        return when is None or when >= since

    window = rows if since is None else [r for r in rows if in_window(r["recorded_at"])]
    unread = Counter(r["reason"] or "no reason" for r in window if r["node_id"] is None)
    by_node = {}
    for row in rows:
        if row["node_id"] is not None:
            by_node.setdefault(row["node_id"], []).append(row)
    first = _time(rows[0]["recorded_at"]) if rows else None

    report = {
        "record_file": state, "unreadable_rows": unreadable,
        "since": since.isoformat() if since else None,
        "unread_calls": dict(sorted(unread.items())), "compared": 0,
        "matches": [], "differs": [], "unknown": {}, "recomputed": [], "no_record": [],
        "gate": {}, "notes": list(NOTES),
    }
    if since is None and rows and rows[0]["node_id"] is None:
        report["notes"].append(FIRST_UNREAD)
    gate = Counter()
    for node_id, node_type, created_at in sorted(nodes, key=lambda n: _id_order(str(n[0]))):
        if node_type in LEFT_OUT_TYPES:
            continue
        lines = by_node.get(node_id, [])
        if since is None:
            created = _time(created_at)
            # A node is created before its line is written, so the time alone would leave out the first one.
            included = bool(lines) or (first is not None and (created is None or created >= first))
        else:
            included = any(in_window(r["recorded_at"]) for r in lines) or in_window(created_at)
        if not included:
            continue
        report["compared"] += 1
        if not lines:
            report["no_record"].append(node_id)
            continue
        verdicts = {r["gate_verdict"] for r in lines}
        gate[verdicts.pop() if len(verdicts) == 1 else CONFLICT] += 1
        contents = {json.dumps({k: v for k, v in r.items() if k != "recorded_at"}, sort_keys=True) for r in lines}
        if len(contents) > 1:
            report["unknown"].setdefault(CONFLICT, []).append(node_id)
            continue
        line = lines[0]
        model_id, lineage, own = line.get("model_id"), line.get("lineage"), line.get("self_lineage")
        # The first thing the line leaves open, or None: doubt does not read as a match.  Not checked: whether
        # ``lineage`` is what the name maps to (the table changes with time), whether ``tool`` creates nodes,
        # and the ids and times of the call.
        why = (line.get("reason") or (not model_id and "no model in the record")
               or (not lineage and "no lineage in the record") or (not own and NO_SELF)
               or (line["status"] != "ok" and "status is not ok")
               or (line["model_source"] != "hook_payload" and "model_source is not hook_payload")
               or (line["harness"] != HARNESS and f"harness is not {HARNESS}")
               or (line["gate_verdict"] != "no_gate" and "gate_verdict is not no_gate") or None)
        if why:
            report["unknown"].setdefault(why, []).append(node_id)
            if not lineage and model_id:
                today = _lineage_today(model_id)
                if today:
                    report["recomputed"].append(
                        {"id": node_id, "model": shown_model_id(model_id)[0], "lineage": today})
        elif lineage == own:
            report["matches"].append(node_id)
        elif lineage.partition("-")[0] == own.partition("-")[0]:
            # A word after the version stays in the family (claude-opus-5-6-medium: anthropic:opus-medium).
            # It may be an effort setting or another model, so it is no match and no warning.
            report["unknown"].setdefault(SUFFIX, []).append(node_id)
        else:
            report["differs"].append({"id": node_id, "model": shown_model_id(model_id)[0]})
    report["gate"] = dict(sorted(gate.items()))
    return report


def render(report):
    out = []
    if report["record_file"] != "ok":
        out.append(f"The record file is {report['record_file']}.")
    if report["unreadable_rows"]:
        out.append(f"Unreadable rows: {report['unreadable_rows']}")
    unread = sum(report["unread_calls"].values())
    out.append(f"Calls whose node could not be read: {unread}")
    out.extend(f"  {reason}: {count}" for reason, count in report["unread_calls"].items())
    out.append(f"Nodes compared: {report['compared']}. Evidence and prediction nodes are left out.")
    if report["since"]:
        out.append(f"Window: since {report['since']}")

    out.append("Model axis")
    out.append(f"  matches: {len(report['matches'])}")
    out.append(f"  DIFFERS (WARN): {len(report['differs'])}")
    out.extend(f"    {d['id']}  {d['model']}" for d in report["differs"])
    recomputed = {r["id"]: r["lineage"] for r in report["recomputed"]}
    out.append(f"  UNKNOWN: {sum(len(ids) for ids in report['unknown'].values())}")
    for reason, ids in sorted(report["unknown"].items()):
        shown = [f"{i} (recomputed: {recomputed[i]})" if i in recomputed else i for i in ids]
        out.append(f"    {reason}: {', '.join(shown)}")
    missing = report["no_record"]
    wording = ""
    if missing:
        wording = "no line names this node"
        if unread:
            wording += f"; {unread} calls were seen whose node could not be read; this may be one of them"
        wording = f" ({wording})"
    out.append(f"  NO RECORD: {len(missing)}{wording}")
    if missing:
        out.append(f"    {', '.join(missing)}")

    out.append("Gate axis")
    out.extend(f"  {value}: {count}" for value, count in report["gate"].items())
    out.extend(report["notes"])
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Which model wrote which node (Antigravity model record).")
    parser.add_argument("--home", help="the ENGRAM home (default: ENGRAM_HOME, else the usual one)")
    parser.add_argument("--since", help="only what was recorded or created since this ISO time")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        if args.home is None:
            home = str(_owner_read.engram_home())
        else:
            home = os.path.expanduser(args.home)
            if not os.path.isabs(home):
                raise NoReport("--home must be an absolute path")
        since = None
        if args.since is not None:
            since = _time(args.since)
            if since is None:
                raise NoReport("--since is not an ISO time")
        report = build_report(home, since)
    except (NoReport, ValueError) as exc:
        sys.stderr.write(f"model record report: {exc}\n")
        return 2
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
