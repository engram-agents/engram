#!/usr/bin/env python3
"""tools/model_ids_seen.py: list the model ids this seat's transcripts carry and say which the gate cannot map (#5319).

The model-family gate maps a model id to a lineage with an exact-id table; an id the table does not know is
UNMAPPED.  This tool reads the seat's own Claude Code transcripts and Codex rollouts, in exactly the fields the
gate reads, and prints one row per distinct (id, field): the lineage, the row count, first and last date, and
whether the lineage is the seat's own.  Its output is meant to be pasted into an issue as the evidence for a new
table row.

    model_ids_seen.py [--claude-root DIR] [--codex-root DIR] [--since YYYY-MM-DD] [--json]

Fields read (the ones ``engram_signature`` reads for the model):
  * Claude: a row's ``message.model`` and an ``attachment`` row of type ``model``'s ``identity.modelId``.
    A blank or ``<synthetic>`` ``message.model`` is skipped, as the gate skips it.
  * Codex: a top-level ``turn_context`` row's ``payload.model``.
  * Advisory only (the gate does not read it): a ``token_usage_record`` row's ``payload.model``.

Roots: ``~/.claude/projects`` (``*/*.jsonl`` and ``*/*/subagents/*.jsonl``) and ``$CODEX_HOME/sessions`` (default
``~/.codex/sessions``, ``**/rollout-*.jsonl``).  Window: from today minus 30 days through today inclusive, which is 31 calendar dates,
by row timestamp (a row with none takes its file's mtime date; the header says how many); ``--since 1970-01-01`` reads all history.

Exit 0: every id read from a gate field inside the window maps.  Exit 3: at least one is UNMAPPED.  Exit 2: usage
error.  A malformed line is counted, never fatal.

Read-only: files are opened for reading and nothing is written anywhere.  Ids are matched exactly (the lineage
comes only from ``engram_core.model_id_to_lineage``; no prefix or family guess), the trailing ``[...]`` suffix is
stripped by the gate's own rule.  What is printed is bounded by one rule, and the guarantee is exactly this:
no path, directory name, session id or project dir name FROM THE SCANNED TREE is ever printed; an id read from
transcript content is printed only if, after the strip, it fully matches ``[A-Za-z0-9._:@-]{1,120}`` (the charset of
the model table's own keys, plus ``@``), which admits no whitespace, slash or control character.  Any other id is
still looked up (and still counts toward exit 3 if unmapped) but is printed as ``<withheld id sha256:XXXXXXXXXXXX>``
(the first 12 hex of the sha256 of the stripped id), so its owner can find it in their own transcript; it gets no
fixture line.  The rule does not detect host names: a string of that shape which is not a model id (for example a
dotted name such as ``host.internal.example.com``) would still print, as UNMAPPED, so read the output before pasting
it.  A raw id is shown beside its stripped form only if it is the id, at most one space, and a bracket suffix of at
most 40 characters from the same charset.  The lineage column is bounded the same way (the gate's charset, at most
120 characters each side of the colon, else a sha placeholder).
Python standard library plus ``engram_core``; no network.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# The tool's own tree root (src/engram, or the plugin root) holds engram_core; put it on sys.path so the tool
# runs as a script through the repo-root symlink as well as in place.
_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.insert(0, _PKG_ROOT)

import engram_core as core  # noqa: E402

GATE_FIELDS = ("message.model", "attachment.identity.modelId", "turn_context.payload.model")
ADVISORY_FIELD = "token_usage_record.payload.model"
ROLES = ("claude", "claude-subagents", "codex")
REMARK = "a row needs an issue number before this line is valid"
DEFAULT_DAYS = 30
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_DISPLAYABLE_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,120}$")
# A raw id shown beside its stripped form may differ only by the gate's trailing suffix; its bracket content must
# pass the same charset, or the raw is omitted.
# At most one plain ASCII space may sit before the bracket: any other whitespace (newline, tab, U+2028, NBSP) would
# reach the text output and could split a row, so such a raw is omitted.
# The bracket content is length-bounded as well (at most 40 characters), so a raw id is at most 120 + 1 + 42 long.
_RAW_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,120} ?\[[A-Za-z0-9._:@-]{0,40}\]$")
# The lineage of a ``claude-`` id is built from the id's own text, so it is bounded too: the gate's own charset, at
# most 120 characters on each side of the colon; any other lineage is printed as a sha placeholder.
_LINEAGE_SHOWN_RE = re.compile(r"^[a-z0-9_-]{1,120}:[a-z0-9._-]{1,120}$")
WITHHELD_NOTE = "not a model-id shape; read the exact id from your own transcript before asking for a row"


def strip_suffix(model_id: str) -> str:
    """The gate's own trailing-suffix strip, verbatim from ``engram_core.model_id_to_lineage``."""
    return re.sub(r"\[[^\]]*\]\s*$", "", model_id.strip()).strip()


def displayable(stripped_id: str) -> bool:
    """True only if the stripped id fits the model-id charset and length bound.

    That rules out path separators, spaces, control characters and anything longer than 120 characters.  It does not
    rule out a dotted non-model string such as a host name, which fits the charset and can still print; see the
    module docstring for that bound.
    """
    return bool(_DISPLAYABLE_RE.fullmatch(stripped_id))


def placeholder(stripped_id: str) -> str:
    h = hashlib.sha256(stripped_id.encode("utf-8", "replace")).hexdigest()[:12]
    return f"<withheld id sha256:{h}>"


def _lineage_shown(lineage: str) -> str:
    if _LINEAGE_SHOWN_RE.fullmatch(lineage):
        return lineage
    h = hashlib.sha256(lineage.encode("utf-8", "replace")).hexdigest()[:12]
    return f"<withheld lineage sha256:{h}>"


def _shown(stripped_id: str) -> str:
    return stripped_id if displayable(stripped_id) else placeholder(stripped_id)


def _row_date(ts):
    """The date of a row timestamp (ISO text or epoch number), or None.

    For ISO text it is the date as written in the timestamp (no time-zone conversion; real transcripts are written
    in UTC); an epoch number is read as UTC.
    """
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        try:
            sec = ts / 1000.0 if ts > 1e11 else float(ts)
            return datetime.fromtimestamp(sec, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(ts, str):
        m = _DATE_RE.match(ts.strip())
        if m:
            try:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None
    return None


def _claude_files(root):
    main = sorted(glob.glob(os.path.join(glob.escape(root), "*", "*.jsonl")))
    sub = sorted(glob.glob(os.path.join(glob.escape(root), "*", "*", "subagents", "*.jsonl")))
    return main, sub


def _codex_files(root):
    return sorted(glob.glob(os.path.join(glob.escape(root), "**", "rollout-*.jsonl"), recursive=True))


def _good_id(v) -> bool:
    return isinstance(v, str) and bool(v.strip()) and v.strip() != "<synthetic>"


def scan_file(path, role, sink):
    """Read one file; call ``sink(field, raw_id, date, from_mtime)`` per model reading.  Returns
    (opened, malformed_lines).  Never raises on content."""
    try:
        fh = open(path, encoding="utf-8", errors="replace")
        mtime = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc).date()
    except OSError:
        return False, 0
    bad = 0
    last_turn = None
    with fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if not isinstance(row, dict):
                bad += 1
                continue
            d = _row_date(row.get("timestamp"))
            from_mtime = d is None
            if from_mtime:
                d = mtime
            if role == "codex":
                kind = row.get("type")
                if kind not in ("turn_context", "token_usage_record"):
                    continue
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    bad += 1
                    continue
                mid = payload.get("model")
                if not _good_id(mid):
                    continue
                if kind == "turn_context":
                    last_turn = mid.strip()
                    sink(GATE_FIELDS[2], mid.strip(), d, from_mtime)
                else:
                    sink(ADVISORY_FIELD, mid.strip(), d, from_mtime)
                    if last_turn is not None and last_turn != mid.strip():
                        sink("disagreement", (last_turn, mid.strip()), d, from_mtime)
                continue
            att = row.get("attachment")
            if isinstance(att, dict) and att.get("type") == "model":
                ident = att.get("identity")
                mid = ident.get("modelId") if isinstance(ident, dict) else None
                if _good_id(mid):
                    sink(GATE_FIELDS[1], mid.strip(), d, from_mtime)
            msg = row.get("message")
            if isinstance(msg, dict) and _good_id(msg.get("model")):
                sink(GATE_FIELDS[0], msg["model"].strip(), d, from_mtime)
    return True, bad


def collect(claude_root, codex_root, since, today):
    """Scan everything; return the report dict (see ``main`` for the shape)."""
    files = {r: 0 for r in ROLES}
    absent = {}
    malformed = 0
    readings = []  # (field, raw, date, from_mtime) gate + advisory
    disagreements = set()

    def sink(field, raw, d, from_mtime):
        if field == "disagreement":
            if d >= since:
                disagreements.add(raw)
            return
        readings.append((field, raw, d, from_mtime))

    main_files, sub_files = _claude_files(claude_root)
    absent["claude"] = absent["claude-subagents"] = not os.path.isdir(claude_root)
    absent["codex"] = not os.path.isdir(codex_root)
    for role, paths in (("claude", main_files), ("claude-subagents", sub_files), ("codex", _codex_files(codex_root))):
        for p in paths:
            opened, bad = scan_file(p, "codex" if role == "codex" else "claude", sink)
            if opened:
                files[role] += 1
            malformed += bad

    groups = {}  # (stripped, field) -> dict
    earliest = {}  # (stripped, field) -> earliest date over ALL gate readings, before the window included
    older_ids, gate_ids_all = set(), set()
    adv_ids = {}
    mtime_rows = 0
    for field, raw, d, from_mtime in readings:
        sid = strip_suffix(raw)
        if field == ADVISORY_FIELD:
            if d >= since:
                adv_ids[sid] = True
            continue
        gate_ids_all.add(sid)
        earliest[(sid, field)] = min(earliest.get((sid, field), d), d)
        if d < since:
            older_ids.add(sid)
            continue
        if from_mtime:
            mtime_rows += 1
        g = groups.setdefault((sid, field), {"n": 0, "first": d, "last": d, "raws": []})
        g["n"] += 1
        g["first"] = min(g["first"], d)
        g["last"] = max(g["last"], d)
        if raw != sid and raw not in g["raws"]:
            g["raws"].append(raw)
    in_window_ids = {sid for sid, _f in groups}
    self_lin = core._self_lineage() or ""
    ids = []
    for (sid, field), g in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        lin = core.model_id_to_lineage(sid)
        if not lin or not self_lin:
            rel = "-"
        else:
            rel = "own" if lin == self_lin else "foreign"
        ok = displayable(sid)
        raws = [r for r in g["raws"] if _RAW_RE.fullmatch(r)] if ok else []
        ids.append({
            "id": _shown(sid), "withheld": not ok, "raw": raws, "field": field,
            "lineage": _lineage_shown(lin) if lin else "UNMAPPED", "rows": g["n"],
            "first": g["first"].isoformat(), "last": g["last"].isoformat(),
            "first_seen_overall": earliest[(sid, field)].isoformat(), "relation": rel})
    fixtures = [f"{r['id']}\t{r['field']}, read {r['first_seen_overall']}"
                for r in ids if r["lineage"] == "UNMAPPED" and not r["withheld"]]
    withheld_notes = [f"{r['id']}: {WITHHELD_NOTE}" for r in ids if r["lineage"] == "UNMAPPED" and r["withheld"]]
    return {
        "window": {"start": since.isoformat(), "end": today.isoformat(),
                   "dates_from": "row timestamps (file mtime for rows with none)",
                   "rows_dated_by_mtime": mtime_rows},
        "files_per_role": files,
        "absent_roots": [r for r in ROLES if absent[r]],
        "fields_read": list(GATE_FIELDS),
        "ids": ids,
        "fixture_lines": fixtures,
        "withheld_notes": withheld_notes,
        "older_than_window_distinct": len(older_ids - in_window_ids),
        "malformed_lines": malformed,
        "advisory_token_usage_only": sorted({_shown(i) for i in adv_ids if i not in gate_ids_all}),
        "advisory_disagreements": sorted([_shown(strip_suffix(a)), _shown(strip_suffix(b))] for a, b in disagreements),
        "advisory_field": ADVISORY_FIELD,
    }


def render_text(rep):
    w = rep["window"]
    out = [f"window: {w['start']} to {w['end']}; dates from {w['dates_from']}; "
           f"{w['rows_dated_by_mtime']} rows dated by mtime"]
    parts = []
    for r in ROLES:
        n = rep["files_per_role"][r]
        parts.append(f"{r}: {n} files (root absent)" if r in rep["absent_roots"] else f"{r}: {n} files")
    out.append("files scanned: " + "; ".join(parts))
    out.append("fields read: " + ", ".join(rep["fields_read"]))
    for r in rep["ids"]:
        shown = r["id"] + (f" (raw: {', '.join(r['raw'])})" if r["raw"] else "")
        out.append(f"{shown}  {r['field']}  {r['lineage']}  {r['rows']} rows  {r['first']}  {r['last']}  {r['relation']}")
    for line in rep["fixture_lines"]:
        out.append(line)
        out.append(REMARK)
    out.extend(rep["withheld_notes"])
    out.append(f"older than window: {rep['older_than_window_distinct']} distinct ids (use --since)")
    out.append(f"malformed lines skipped: {rep['malformed_lines']}")
    if rep["advisory_token_usage_only"] or rep["advisory_disagreements"]:
        out.append(f"advisory ({rep['advisory_field']}; the gate does not read this field):")
        for i in rep["advisory_token_usage_only"]:
            out.append(f"seen only in token_usage_record (the gate does not read this field): {i}")
        for a, b in rep["advisory_disagreements"]:
            out.append(f"turn_context model {a} and token_usage_record model {b} disagree")
    return "\n".join(out)


def _date_arg(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog="Guarantee: no path, directory name, session id or project dir name from the scanned tree is printed; "
               "an id read from transcript content is printed only if it matches [A-Za-z0-9._:@-]{1,120} after the "
               "suffix strip (no whitespace, slash or control character); any other id is looked up, counted, and "
               "printed as <withheld id sha256:XXXXXXXXXXXX> (first 12 hex of the sha256 of the stripped id). A string "
               "of that shape that is not a model id (for example a dotted name) would still print, as UNMAPPED, so "
               "read the output before pasting it.")
    ap.add_argument("--claude-root", default=os.path.expanduser("~/.claude/projects"),
                    help="Claude Code projects root (default ~/.claude/projects)")
    ap.add_argument("--codex-root", default=os.path.join(
        os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "sessions"),
        help="Codex sessions root (default $CODEX_HOME/sessions, else ~/.codex/sessions)")
    ap.add_argument("--since", type=_date_arg, default=None,
                    help="first day of the window, YYYY-MM-DD (default: today minus 30 days, so the window runs from "
                         "that day through today inclusive, 31 calendar dates; 1970-01-01 = all history)")
    ap.add_argument("--json", action="store_true", help="print the report as one JSON object")
    a = ap.parse_args(argv)
    today = datetime.now(timezone.utc).date()
    since = a.since or (today - timedelta(days=DEFAULT_DAYS))
    rep = collect(a.claude_root, a.codex_root, since, today)
    if a.json:
        print(json.dumps(rep, sort_keys=True))
    else:
        print(render_text(rep))
    return 3 if any(r["lineage"] == "UNMAPPED" for r in rep["ids"]) else 0


if __name__ == "__main__":
    sys.exit(main())
