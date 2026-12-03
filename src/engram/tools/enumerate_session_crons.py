#!/usr/bin/env python3
"""enumerate_session_crons.py -- List this session's cron jobs with their loop-meta kind.

engram#4992: engram-sleep Step 3.5(b) told the agent to "CronDelete the
loop's cron job". On 2026-12-02 a seat deleted EVERY cron in its session,
including an in-session recurring morning-wake cron, and stayed dark the next
morning. The keep/cancel decision must key on the ``kind`` field of the
``<loop-meta {...}>`` line inside the cron's prompt -- never on the prompt's
other text, and never on "it is the only cron".

The obstacle: ``CronList`` shows each prompt TRUNCATED right after
``<loop-wake>``, so the kind is not visible there. The full prompt exists only
in the session transcript, as the ``input`` of the ``CronCreate`` tool_use.
This tool recovers it, in the same pattern as ``enumerate_armed_monitors.py``:
read-only, transcript-only, parse by record + tool name, never grep raw text.

Usage::

    enumerate_session_crons.py TRANSCRIPT [--loop-kind KIND] [--now ISO]

Prints ONE JSON object::

    {"jobs": [{"id", "created_at", "recurring", "cron", "kind",
               "deleted", "expired", "action", "reason"}, ...],
     "morning_wake": {"live": [ids], "deleted": [ids], "expired": [ids]},
     "schedule_wakeup_used": bool}

``morning_wake`` counts RECURRING morning-wake jobs only (a fired one-shot
still reads as live in a transcript). An empty ``--loop-kind`` is the same as
none: no job is cancelled by row 2.

**Decision table -- the ONLY source of each job's ``action``** (the ``reason``
string says which row fired):

1. ``kind == "morning-wake"`` -> ``keep`` ("morning wake must survive sleep").
2. ``--loop-kind`` given and ``kind == loop_kind`` -> ``cancel``
   ("this loop's pacer").
3. anything else, including kind null -> ``keep`` ("not identified as this
   loop's pacer; deleting an unidentified cron is the failure #4992 records,
   keeping it costs at most one stray wake").

A deleted or expired job keeps its row with ``action: "gone"``. A job being
the only one, or its prompt starting with ``<loop-wake>``, never changes the
action. A cron with no kind is NOT the loop's pacer by default.

``kind`` is parsed from the FIRST prompt line that starts with
``<loop-meta `` and ends with ``>`` and whose inside is a JSON object; null
when absent, malformed, or not a string. It is never inferred from any other
prompt text.

``deleted``: a successful ``CronDelete`` of that id exists (its own
tool_result says ``Cancelled job <id>``). ``expired``: the job is recurring,
its create result said ``Auto-expires after N days``, and created_at + N days
<= now. ``"unknown"`` when created_at is missing (never guessed; the job is
then reported live, with the reason saying so). Always false for one-shots.

``ScheduleWakeup`` results name no job id, so they cannot be mapped to
CronList ids; only ``schedule_wakeup_used`` is reported (any ScheduleWakeup
tool_use without ``stop: true``). Those are cancelled with
``ScheduleWakeup(stop: true)``, not by id.

**Self-contamination defence** (same two modes as the Monitor enumerator): a
``CronCreate``/``CronDelete`` that appears only as TEXT -- in an ENGRAM node
quote, in this tool's own earlier printed JSON, in a Bash command string --
never counts, because only ``tool_use`` blocks matched by ``name`` and their
own ``tool_result`` matched by ``tool_use_id`` are read. A CronCreate whose
result carries no job id (refused, error) created nothing.

Transcripts can contain the same record twice (once without a timestamp);
jobs are keyed by tool_use id and job id, so a duplicate neither doubles a job
nor loses its timestamp.

Exit 0 on success; exit 2 with a one-line stderr message when the transcript
is missing or unreadable (never an empty-success JSON). Malformed lines are
skipped. Like the Monitor enumerator this sees only THIS session's transcript.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# CronCreate result: "Scheduled recurring job 7fcecbc1 (...)". A one-shot says
# "Scheduled one-shot task 77222f24 (...)" -- so accept job OR task.
_CREATE_ID_RE = re.compile(r"Scheduled\b[^\n]*?\b(?:job|task) ([0-9a-f]{8})\b")
_CANCELLED_RE = re.compile(r"Cancelled job ([0-9a-f]{8})\b")
_EXPIRES_RE = re.compile(r"Auto-expires after (\d+) days?")

_REASON_MORNING = "morning wake must survive sleep"
_REASON_PACER = "this loop's pacer"
_REASON_OTHER = (
    "not identified as this loop's pacer; deleting an unidentified cron is the "
    "failure #4992 records, keeping it costs at most one stray wake"
)


def _tool_result_text(content) -> str:
    """Flatten a ``tool_result`` block's ``content`` (str or list of text blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_kind(prompt) -> str | None:
    """kind of the first well-formed ``<loop-meta {...}>`` line; else None."""
    if not isinstance(prompt, str):
        return None
    for line in prompt.splitlines():
        line = line.rstrip()
        if not (line.startswith("<loop-meta ") and line.endswith(">")):
            continue
        try:
            meta = json.loads(line[len("<loop-meta "):-1])
        except ValueError:
            continue
        if not isinstance(meta, dict):
            continue
        kind = meta.get("kind")
        return kind if isinstance(kind, str) else None
    return None


def _read_records(path: Path):
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def enumerate_session_crons(
    transcript_path: str | Path,
    loop_kind: str | None = None,
    now: str | datetime | None = None,
) -> dict:
    """Return the report dict described in the module docstring.

    Raises OSError / UnicodeDecodeError if the transcript cannot be read.
    """
    # An empty or blank loop kind means none, here as at the CLI: it must not
    # match a cron whose loop-meta kind is also blank.
    if loop_kind is not None and not loop_kind.strip():
        loop_kind = None
    if now is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime):
        now_dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    else:
        now_dt = _parse_ts(now)
        if now_dt is None:
            raise ValueError(f"unparseable --now value: {now!r}")

    creates: dict[str, dict] = {}   # tool_use id -> {input, ts, result}
    deletes: dict[str, dict] = {}   # tool_use id -> {id, result}
    schedule_wakeup_used = False

    for record in _read_records(Path(transcript_path)):
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use" and isinstance(block.get("id"), str):
                name = block.get("name")
                input_ = block.get("input")
                if not isinstance(input_, dict):
                    input_ = {}
                if name == "CronCreate":
                    entry = creates.setdefault(
                        block["id"], {"input": input_, "ts": None, "result": None}
                    )
                    if entry["ts"] is None:
                        entry["ts"] = _parse_ts(record.get("timestamp"))
                elif name == "CronDelete":
                    deletes.setdefault(
                        block["id"], {"id": input_.get("id"), "result": None}
                    )
                elif name == "ScheduleWakeup":
                    if input_.get("stop") is not True:
                        schedule_wakeup_used = True
            elif btype == "tool_result":
                tid = block.get("tool_use_id")
                if tid in creates:
                    creates[tid]["result"] = _tool_result_text(block.get("content"))
                elif tid in deletes:
                    deletes[tid]["result"] = _tool_result_text(block.get("content"))

    deleted_ids: set[str] = set()
    for d in deletes.values():
        m = _CANCELLED_RE.search(d["result"] or "")
        if m and isinstance(d["id"], str) and m.group(1) == d["id"]:
            deleted_ids.add(d["id"])

    jobs: dict[str, dict] = {}
    for entry in creates.values():
        m = _CREATE_ID_RE.search(entry["result"] or "")
        if not m:
            continue  # refused / error / result not delivered: not created
        jid = m.group(1)
        if jid in jobs:
            continue
        input_ = entry["input"]
        recurring = input_.get("recurring", True) is not False
        created = entry["ts"]
        expiry_m = _EXPIRES_RE.search(entry["result"] or "")
        if recurring and expiry_m:
            if created is None:
                expired: bool | str = "unknown"
            else:
                expired = created + timedelta(days=int(expiry_m.group(1))) <= now_dt
        else:
            expired = False
        kind = _parse_kind(input_.get("prompt"))
        deleted = jid in deleted_ids

        if kind == "morning-wake":
            action, reason = "keep", _REASON_MORNING
        elif loop_kind is not None and kind == loop_kind:
            action, reason = "cancel", _REASON_PACER
        else:
            action, reason = "keep", _REASON_OTHER
        if deleted or expired is True:
            reason = (
                "deleted by a later CronDelete" if deleted else "auto-expired"
            ) + f" (would have been: {action}, {reason})"
            action = "gone"
        elif expired == "unknown":
            reason += "; expiry unknown (no create timestamp), reported live"

        jobs[jid] = {
            "id": jid,
            "created_at": (
                created.strftime("%Y-%m-%dT%H:%M:%SZ") if created is not None else None
            ),
            "recurring": recurring,
            "cron": input_.get("cron") if isinstance(input_.get("cron"), str) else None,
            "kind": kind,
            "deleted": deleted,
            "expired": expired,
            "action": action,
            "reason": reason,
        }

    # RECURRING jobs only: a one-shot that already fired still reads as live,
    # because a transcript cannot show that a one-shot fired. One-shots keep
    # their rows in `jobs`; they never stand in for the seat's daily wake.
    morning: dict[str, list[str]] = {"live": [], "deleted": [], "expired": []}
    for j in jobs.values():
        if j["kind"] != "morning-wake" or j["recurring"] is not True:
            continue
        if j["deleted"]:
            morning["deleted"].append(j["id"])
        elif j["expired"] is True:
            morning["expired"].append(j["id"])
        else:
            morning["live"].append(j["id"])

    return {
        "jobs": list(jobs.values()),
        "morning_wake": morning,
        "schedule_wakeup_used": schedule_wakeup_used,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("transcript_path", help="Path to the session .jsonl transcript.")
    parser.add_argument(
        "--loop-kind",
        default=None,
        help="loop-meta kind of the loop being ended; crons of this kind get action=cancel.",
    )
    parser.add_argument(
        "--now", default=None, help="ISO timestamp used for expiry (tests); default: now (UTC)."
    )
    args = parser.parse_args(argv)

    try:
        report = enumerate_session_crons(
            args.transcript_path, loop_kind=args.loop_kind or None, now=args.now
        )
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(
            f"enumerate_session_crons: cannot read {args.transcript_path}: {exc}",
            file=sys.stderr,
        )
        return 2

    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
