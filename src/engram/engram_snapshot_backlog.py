"""Read-only view of the snapshot worker's pending queue (#4843).

A snapshot job that cannot commit stays pending (by design: the captured binary is the
durability backstop). Before #4843 nothing printed that fact except server stderr and a
lag field that warns only at two distinct pending turns. This module reads the worker's
queue file directly and reports a backlog once a pending job is old enough that a healthy
worker cannot explain it.

Stdlib only, and deliberately does NOT import the worker: SessionStart and the sleep
skill run it where the engram runtime (sqlite_vec, the venv) may not load. It never
creates a directory or a file (unlike the worker's ``_pending_dir``).

The pending-set rule mirrors ``engram_snapshot_worker._pending_jobs``: job entries with
no done entry of the same (turn, seq); blank lines ignored; a line that is not valid JSON
is skipped.

#4960 adds the set-aside record. A job the worker set aside after a discriminator (its next
job committed, so the fault is in this job alone) carries a ``set_aside`` queue entry and is no
longer pending; until a person discards it (``set_aside_cleared``) it is a hole in the git
history, reported on its own line. The worker's ``.pending/worker-state.json`` (advisory) adds
"worker backing off, next try ..." to the backlog line.

CLI: ``python3 engram_snapshot_backlog.py [ENGRAM_HOME]`` prints every line there is (a backlog
line, a set-aside line, or both); exit 0 ok, 1 backlog or set aside, 2 unreadable.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Basis, measured 2026-11-17 on dev c18102c8, a 23.5 MB store, Linux, idle host: a healthy
# job is pending 0.26-1.38 s from enqueue to done (n=11, median 0.51 s); the worker retries
# a failed job at its next wake, at most 30 s later (`_work_event.wait(timeout=30.0)`);
# 300 s is ten retry wakes and over 200x the measured healthy maximum.
# Unmeasured: macOS, larger graphs.
BACKLOG_THRESHOLD_SECS = 300

_MAX_LINE = 300
_UNREADABLE_PREFIX = "Snapshot commits: queue could not be read ("
# The set-aside line is NOT clipped as a whole: only its reason is, so the by-hand command at the end
# survives. The reason is clipped to what is left of _MAX_LINE, but never below _MIN_REASON, and the
# command and the rest of the line are fixed text, so the line can pass _MAX_LINE. 300 is not
# reachable (the fixed text alone is about 270 characters). _MAX_SET_ASIDE_LINE is the stated maximum
# instead: measured 313 characters with a five-digit turn and seq, 316 with 9999 set-aside jobs, at
# the maximum reason; tests/test_snapshot_set_aside_4960_round3.py pins it.
_MAX_SET_ASIDE_LINE = 320
_MAX_REASON = 100
_MIN_REASON = 30  # the reason is clipped to what is left of the line, but never below this
# The by-hand command named on the set-aside line (a discard request; the worker acts on it).
#
# The plugin-root fallback is the one the health-exam step uses, so the line pastes into a shell where
# CLAUDE_PLUGIN_ROOT is unset.
_DISCARD_COMMAND = ('python3 "${{CLAUDE_PLUGIN_ROOT:-${{ENGRAM_HOME:-$HOME/.engram}}/marketplace/plugins/engram}}'
                    '/tools/snapshot_set_aside.py" discard {turn} {seq} --yes')


def _clip(line: str) -> str:
    line = line.replace("\r", " ").replace("\n", " ")
    return line if len(line) <= _MAX_LINE else line[: _MAX_LINE - 3] + "..."


def _result(status: str, pending: int = 0, oldest: Optional[float] = None,
            nbytes: int = 0, line: Optional[str] = None,
            set_aside: Optional[list] = None, lines: Optional[list] = None) -> dict:
    """``line`` is the first line (old callers); ``lines`` is every line to print; ``set_aside``
    lists the uncleared set-aside jobs (#4960)."""
    return {"status": status, "pending": pending, "oldest_age_secs": oldest,
            "bytes": nbytes, "line": line, "set_aside": set_aside or [],
            "lines": lines if lines is not None else ([line] if line is not None else [])}


def _unreadable(exc: BaseException) -> dict:
    return _result("unreadable", line=_clip(f"{_UNREADABLE_PREFIX}{type(exc).__name__}: {exc})"))


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def read_backlog(engram_home, now: Optional[float] = None,
                 threshold: float = BACKLOG_THRESHOLD_SECS) -> dict:
    """Return {status, pending, oldest_age_secs, bytes, line, set_aside, lines} for the pending
    queue. status is ok | backlog | set_aside | unreadable (#4960 added set_aside, and the
    last two keys: ``lines`` is everything to print, ``line`` its first entry)."""
    pending_dir = Path(engram_home) / "db-backup" / ".pending"
    queue = pending_dir / "queue.jsonl"
    try:
        # lstat first: opening a FIFO for read blocks forever, and a symlink, socket or
        # device is not the regular file the worker writes. Never open anything else.
        try:
            st = os.lstat(queue)
        except (FileNotFoundError, NotADirectoryError):
            return _result("ok")
        if not stat.S_ISREG(st.st_mode):
            kind = ("directory" if stat.S_ISDIR(st.st_mode) else
                    "symlink" if stat.S_ISLNK(st.st_mode) else
                    "FIFO" if stat.S_ISFIFO(st.st_mode) else
                    "socket" if stat.S_ISSOCK(st.st_mode) else
                    "device" if (stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode)) else
                    "non-regular file")
            return _unreadable(OSError(f"queue is a {kind}, not a regular file"))
        text = queue.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _unreadable(exc)
    try:
        return _scan(text, pending_dir, now, threshold)
    except Exception as exc:  # total: a crash here must read as unreadable, never as ok or a traceback
        return _unreadable(exc)


def _utc_date(epoch) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _backoff_suffix(pending_dir: Path, now: float) -> str:
    """"; worker backing off, next try HH:MM:SS UTC" from the worker's advisory state file, or ""
    when it says nothing, is absent, cannot be read, or names a time that is already past (a state
    file left by a worker that is gone): it must never hide the line or raise."""
    try:
        st = os.lstat(pending_dir / "worker-state.json")
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            return ""
        state = json.loads((pending_dir / "worker-state.json").read_text(encoding="utf-8"))
        nt = state.get("next_try_at") if isinstance(state, dict) else None
        if isinstance(nt, bool) or not isinstance(nt, (int, float)):
            return ""
        if nt <= now:
            return ""  # stale: no "next try" time in the past
        return "; worker backing off, next try " + datetime.fromtimestamp(nt, tz=timezone.utc).strftime("%H:%M:%S UTC")
    except Exception:  # noqa: BLE001 - advisory
        return ""


def _set_aside_record(e: dict, job: Optional[dict]) -> dict:
    """One uncleared set-aside job, with the date the checkpoint was captured (the job's ts) when
    the job line is still in the queue, else the date it was set aside."""
    when = None
    for cand in ((job or {}).get("ts"), e.get("set_aside_at")):
        if not isinstance(cand, bool) and isinstance(cand, (int, float)):
            when = cand
            break
    return {"turn": e.get("turn"), "seq": e.get("seq"), "reason": str(e.get("reason") or ""),
            "set_aside_at": e.get("set_aside_at"), "snapshot": e.get("snapshot"),
            "date": _utc_date(when) if when is not None else "unknown date", "_when": when}


def _set_aside_line(records: list) -> str:
    oldest = min(records, key=lambda r: (r["_when"] is None, r["_when"] or 0))
    reason = " ".join(oldest["reason"].split())
    cmd = _DISCARD_COMMAND.format(turn=oldest["turn"], seq=oldest["seq"])
    first = f"Snapshot commits: {len(records)} job(s) set aside; oldest from {oldest['date']} (turn {oldest['turn']}): "
    last = f". History has a gap there; to discard after reading the reason: {cmd}."
    # The reason gives way, never the command: the clip falls on the reason alone.
    room = max(_MIN_REASON, min(_MAX_REASON, _MAX_LINE - len(first) - len(last)))
    if len(reason) > room:
        reason = reason[: room - 3] + "..."
    return (first + reason + last).replace("\r", " ").replace("\n", " ")


def _scan(text: str, pending_dir: Path, now: Optional[float], threshold: float) -> dict:
    if now is None:
        now = time.time()
    # The pending rule mirrors the worker's, position by position (#4960 round 2): a set_aside or
    # set_aside_cleared entry applies to the job lines before it, so a new job that later reuses a
    # cleared (turn, seq) is pending.
    done: set = set()
    aside_at: dict = {}      # key -> (position, entry) of the latest set_aside
    cleared_at: dict = {}    # key -> position of the latest set_aside_cleared
    jobs: list = []          # (position, job)
    n = 0
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            e = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(e, dict):
            continue
        n += 1
        key = (e.get("turn"), e.get("seq"))
        if e.get("type") == "done":
            done.add(key)
        elif e.get("type") == "set_aside":
            aside_at[key] = (n, e)
        elif e.get("type") == "set_aside_cleared":
            cleared_at[key] = n
        elif e.get("type") == "job":
            jobs.append((n, e))
    records = []
    for k, (pos, e) in aside_at.items():
        if cleared_at.get(k, -1) > pos:
            continue
        before = [j for p, j in jobs if (j.get("turn"), j.get("seq")) == k and p < pos]
        records.append(_set_aside_record(e, before[-1] if before else None))
    aside_line = _set_aside_line(records) if records else None
    public = [{k: v for k, v in r.items() if k != "_when"} for r in records]
    pending = [j for p, j in jobs if (j.get("turn"), j.get("seq")) not in done
               and aside_at.get((j.get("turn"), j.get("seq")), (-1, None))[0] < p]
    if not pending:
        if aside_line is not None:
            return _result("set_aside", set_aside=public, line=aside_line, lines=[aside_line])
        return _result("ok")

    oldest = None
    nbytes = 0
    for j in pending:
        ts = j.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            # A pending job whose age cannot be read must not let the status read ok.
            return _result("unreadable", line=_clip(
                f"{_UNREADABLE_PREFIX}pending job turn={j.get('turn')},seq={j.get('seq')} "
                "has no readable timestamp)"))
        age = now - ts
        oldest = age if oldest is None else max(oldest, age)
        name = j.get("snapshot") or f"snapshot-{j.get('turn')}-{j.get('seq')}.db"
        # Confine to the pending dir: only the final path component of the name counts;
        # an empty, "." or ".." name counts 0 bytes.
        base = Path(str(name)).name
        if base in ("", ".", ".."):
            continue
        snap = pending_dir / base
        nbytes += (_size(snap) + _size(snap.with_name(snap.name + "-wal"))
                   + _size(snap.with_name(snap.name + "-shm")))

    if oldest is not None and oldest > threshold:
        line = _clip(f"Snapshot commits: {len(pending)} job(s) pending, oldest {int(oldest)}s old, "
                     f"{nbytes} bytes held; git history is not advancing{_backoff_suffix(pending_dir, now)}")
        all_lines = [line] + ([aside_line] if aside_line is not None else [])
        return _result("backlog", len(pending), oldest, nbytes, line, set_aside=public, lines=all_lines)
    if aside_line is not None:
        # A young pending job is not a backlog; the hole is still reported.
        return _result("set_aside", len(pending), oldest, nbytes, aside_line, set_aside=public,
                       lines=[aside_line])
    return _result("ok", len(pending), oldest, nbytes)


def main(argv: Optional[list] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        home = argv[0]
    else:
        # The home comes from the one resolver (raw-home-read gate, #3863); imported here so read_backlog
        # stays importable with no extra module.
        import engram_home_resolver

        try:
            home = str(engram_home_resolver.engram_home())
        except ValueError as exc:
            print(_clip(f"{_UNREADABLE_PREFIX}{type(exc).__name__}: {exc})"))
            return 2
    try:
        r = read_backlog(home)
    except Exception as exc:
        print(_clip(f"{_UNREADABLE_PREFIX}{type(exc).__name__}: {exc})"))
        return 2
    for line in r.get("lines") or ([r["line"]] if r["line"] is not None else []):
        print(line)
    return {"ok": 0, "backlog": 1, "set_aside": 1}.get(r["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
