#!/usr/bin/env python3
"""Read-only report of the lesson-tripwire hook's fire records (part of #2652).

Reads the emitter's raw JSONL log (`$ENGRAM_HOME/logs/sessions/*.l1.jsonl`) for a window and
prints counts only: fires started, ended by outcome, killed (a start with no end, older than the
hook's registered timeout), ends without a start (their own line), and the fault count =
(flag_on AND outcome in {failed, budget_exhausted, error}) + killed. It never connects to the owner and
never writes. The timeout is the MAXIMUM over every registration of the hook in `hooks.json`.

Guarantee and limits: a kill is visible only after the emitter has initialised (the start is written
after the flag read and emitter init), not from process entry. `nudge_count` means "lessons matched"
and can exceed what was rendered. Pairing reads from (since - timeout), so a fire straddling `since`
is paired. An absence prints its own named line and no counts (no log directory; no records in the window;
records but no start at all).

    python tools/tripwire_fire_report.py --since 2026-01-01T00:00:00Z [--home DIR] [--hooks-json FILE]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOOK_NAME = "engram-lesson-tripwire-hook"
OUTCOMES = ("nudges", "empty", "failed", "budget_exhausted", "error")
FAULT_OUTCOMES = ("failed", "budget_exhausted", "error")


def _parse_ts(text: str) -> datetime:
    """ISO-8601; a timestamp with no offset is UTC (never the local zone)."""
    dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(timezone.utc)


def _home(home) -> Path:
    """--home when given, else the layer's one ENGRAM_HOME resolver (a relative value raises ValueError)."""
    if home:
        return Path(home)
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.append(root)
    from tools import _owner_read as owner_read
    return owner_read.engram_home()


def _default_hooks_json(home: Path):
    cands = []
    if os.environ.get("CLAUDE_PLUGIN_ROOT"):
        cands.append(Path(os.environ["CLAUDE_PLUGIN_ROOT"]) / "hooks" / "hooks.json")
    cands.append(home / "marketplace" / "plugins" / "engram" / "hooks" / "hooks.json")
    cands.append(Path(__file__).resolve().parent.parent / "src" / "engram" / "hooks" / "hooks.json")
    return next((c for c in cands if c.is_file()), None)


def tripwire_timeouts(doc) -> list:
    """Every `timeout` of every registration whose command names the tripwire hook."""
    found: list = []

    def walk(node):
        if isinstance(node, dict):
            if HOOK_NAME in str(node.get("command", "")) and isinstance(node.get("timeout"), (int, float)):
                found.append(node["timeout"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(doc)
    return found


def _read_events(logs: Path, since: datetime, now: datetime):
    for p in sorted(logs.glob("*.l1.jsonl")):
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
                ts = _parse_ts(ev["ts"])
            except (ValueError, KeyError, TypeError):
                continue
            data = ev.get("data")
            if (isinstance(data, dict) and data.get("hook_name") == HOOK_NAME
                    and ev.get("event_type") in ("engram.hook.start", "engram.hook.fire")
                    and since <= ts <= now):
                yield ev["event_type"], ts, data


def build_report(home=None, since="1970-01-01T00:00:00Z", now=None, hooks_json=None) -> dict:
    home = _home(home)
    now = now or datetime.now(timezone.utc)
    since_dt = _parse_ts(since)
    logs = home / "logs" / "sessions"
    if not logs.is_dir():
        return {"state": "no_log_dir"}
    hj = Path(hooks_json) if hooks_json else _default_hooks_json(home)
    timeouts = []
    if hj is not None:
        try:
            timeouts = tripwire_timeouts(json.loads(hj.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            timeouts = []
    timeout = max(timeouts) if timeouts else None
    # Pairing reads from (since - timeout): a fire whose start is just before `since` and whose end is
    # inside the window is paired, not an end without a start. Counts below are over the window itself.
    lo = since_dt - timedelta(seconds=timeout or 0)
    events = list(_read_events(logs, lo, now))
    window = [e for e in events if e[1] >= since_dt]
    if not window:
        return {"state": "no_records"}
    all_starts = {d.get("fire_id"): ts for et, ts, d in events if et == "engram.hook.start"}
    if not all_starts:
        return {"state": "no_starts"}
    all_ends = {d.get("fire_id") for et, ts, d in events if et == "engram.hook.fire"}
    starts = {d.get("fire_id"): (ts, d) for et, ts, d in window if et == "engram.hook.start"}
    ends = {}
    for et, ts, d in window:
        if et == "engram.hook.fire":
            ends[d.get("fire_id")] = d
    ended = {o: 0 for o in OUTCOMES}
    faults = 0
    for fid, d in ends.items():
        if fid in all_starts:
            outcome = d.get("outcome")
            ended[outcome] = ended.get(outcome, 0) + 1
            if d.get("flag_on") is True and outcome in FAULT_OUTCOMES:
                faults += 1
    flags = [d.get("flag_on") for _ts, d in starts.values()]
    rep = {"state": "ok", "started": len(starts), "ended": ended,
           "via_owner": sum(1 for f in flags if f is True), "direct": sum(1 for f in flags if f is False),
           "flag_other": sum(1 for f in flags if f is not True and f is not False),
           "ends_without_start": sum(1 for f in ends if f not in all_starts)}
    if timeout is None:
        rep.update(timeout_s=None, registrations=0, killed=None, in_flight=None, fault=None)
        return rep
    orphans = [ts for fid, (ts, _d) in starts.items() if fid not in all_ends]
    killed = sum(1 for ts in orphans if (now - ts).total_seconds() > timeout)
    rep.update(timeout_s=timeout, registrations=len(timeouts), killed=killed,
               in_flight=len(orphans) - killed, fault=faults + killed)
    return rep


def format_report(rep: dict) -> str:
    state = rep["state"]
    if state == "no_log_dir":
        return "No log directory: nothing to count."
    if state == "no_records":
        return "No records in the window: nothing to count."
    if state == "no_starts":
        return ("Tripwire records in the window but no engram.hook.start at all: "
                "records before the emitter, not counted.")
    lines = []
    if rep["timeout_s"] is None:
        lines.append("timeout used: unknown (no tripwire registration found in hooks.json); "
                     "killed and fault counts not computed")
    else:
        lines.append(f"timeout used: {rep['timeout_s']} s (max over {rep['registrations']} registrations)")
    lines.append(f"fires started: {rep['started']}")
    lines.append(f"fires by path: via_owner={rep['via_owner']} direct={rep['direct']}")
    lines.append(f"fires with flag_on neither true nor false: {rep['flag_other']}")
    lines.append("ended: " + " ".join(f"{o}={rep['ended'].get(o, 0)}" for o in OUTCOMES))
    if rep["timeout_s"] is not None:
        lines.append(f"killed (start without end, older than the timeout): {rep['killed']}")
        lines.append(f"in flight (start without end, younger than the timeout): {rep['in_flight']}")
    lines.append(f"ends without a start: {rep['ends_without_start']}")
    if rep["fault"] is not None:
        lines.append(f"fault count (flag-on failed, budget_exhausted or error, + killed): {rep['fault']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", required=True, help="ISO-8601 window start (UTC if no offset)")
    ap.add_argument("--home", help="ENGRAM home (default: the layer's ENGRAM_HOME resolver)")
    ap.add_argument("--hooks-json", help="the deployed hooks.json (default: plugin root, then the source tree)")
    args = ap.parse_args(argv)
    try:
        rep = build_report(args.home, args.since, hooks_json=args.hooks_json)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(format_report(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
