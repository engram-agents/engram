#!/usr/bin/env python3
"""Request a plugin compaction at the nap boundary (part of #3640).

Half A of agent-decided compaction. The engram-nap skill calls this as its
LAST step, after the checkpoint, the warm-briefing sync and the focus rotation.
It assembles the post-compaction context deterministically and leaves three
files under ``$ENGRAM_HOME/compact/``:

    context.md       the text the compaction will carry
    context.sha256   its sha256 (hex)
    request.json     {requested_at, session_id, loop, context_sha256[, wake_for]}; written LAST,
                     because its presence is what the mod (tools/mods/engram-compaction)
                     acts on. A kill before that rename leaves no request. ``wake_for`` (a full
                     UTC timestamp, date derived from the clock) is present only when BOTH wake
                     flags parse; otherwise it is absent and one stderr line says so.

Usage:
    compact-request.py --clear [--session <id>]     (a declined nap: remove any pending request; exit 0, or 4 if a file could not be removed; --session is ignored)
    compact-request.py --session <id> [--backup-ok true|false]
                       [--checkpoint-at <ISO>] [--wake-armed-at HH:MMZ] [--wake-for HH:MMZ]

A wake is DECLARED when ``$ENGRAM_HOME/loop-mode.json`` exists (readable or not: under a loop marker the
heartbeat is the wake and the two flags stay optional), or when BOTH ``--wake-armed-at`` and ``--wake-for``
are given and non-empty (a one-shot wake the caller armed; no shape check beyond non-empty). A marker
that is certainly another session's than ``--session`` (#5368) is not a wake, and the context then says
that this session has no loop. Without a
declared wake the tool refuses: a compaction that nothing wakes afterwards can leave the seat idle (part
of #4426, interim until the compaction mod submits its own continuation).

--backup-ok is optional (#4012): the checkpoint records its own verdict in
``$ENGRAM_HOME/compact/last-checkpoint.json``, and omitting the flag reads it. A record counts only
when its ``checkpoint_at`` is the same instant as the latest session_log.md nap header.

Refusals (exit 3, one stderr line naming the check, nothing written):
    * --session is not a full session id (a lower-case UUID; checked first). It is typed by hand, and the mod
      ignores a request with any other id, while the nap backstop hook takes a written request as done.
    * --backup-ok false, or a record saying the backup failed (the checkpoint's backup verdict)
    * --backup-ok omitted and no record for the latest checkpoint
    * --backup-ok given and disagreeing with a record for the latest checkpoint
    * the warm briefing fails any of: exactly one ``^## From this session`` anchor,
      a non-empty arc below it, a file mtime at or after the last checkpoint
    * no wake declared: no loop marker of this session, and not both wake flags (checked last)
Exit codes: 0 written (or cleared, with --clear), 2 usage, 3 refused, 4 could not remove a file
(any run: the old request; with --clear: also inflight/context.md/context.sha256; stderr names it) or
could not assemble or write (nothing written).

Any older request.json is removed first, whatever the outcome, so a stale
request can never fire beside a newer (or refused) one. The context never
carries the loop marker's ``loop_prompt`` or any ``loop-wake`` text: a literal
wake token in a post-compaction message would be misread as a wake.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# The ENGRAM home has ONE definition: tools/_owner_read.engram_home() (#3863). `tools` is found one directory above
# this file in BOTH layouts (src/engram/ and the deployed plugin root). Appended, not inserted: an in-process load
# (a test) must not leave src/engram at sys.path[0] (#4029).
_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.append(_PKG_ROOT)
from tools import _owner_read as owner_read  # noqa: E402

HOOK_NAME = "engram-session-start-hook.py"
# One compaction must stay one compaction: a context past this many UTF-8 bytes is refused.
MAX_CONTEXT_BYTES = 60_000

_ANCHOR_RE = re.compile(r"^## From this session", re.MULTILINE)
# The server's own checkpoint-header rule (a nap or a sleep checkpoint).
_CHECKPOINT_HEADER_RE = re.compile(r"^## (?:Nap \(turn \d+\)|Turn \d+) — (\S+)", re.MULTILINE)
_LOOP_WAKE_RE = re.compile(r"loop[-_]?wake", re.IGNORECASE)
_LOOP_FIELDS = ("kind", "pacer", "cadence_seconds", "activated")
# Claude Code and Codex session ids both have this form.
_FULL_SESSION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


# The first stderr line is all a seat may ever see of this refusal (the nap backstop hook surfaces it once), so it
# carries the check, why it matters and the remedy by itself (at most 250 characters with the prefix).
NO_WAKE_REASON = (
    "no wake declared, so a compaction now could leave the seat idle: arm a one-shot wake and pass "
    "both --wake-armed-at HH:MMZ --wake-for HH:MMZ"
)


NOT_A_FULL_ID_REASON = (
    "--session is not a full session id (a lower-case UUID), and a request with any other id is never used: "
    "pass the id given at session start"
)


class Refused(Exception):
    """A rider check failed (exit 3)."""


class CouldNotAssemble(Exception):
    """Nothing could be built or written (exit 4)."""


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


_CLOCK_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])Z")
NOT_UNDERSTOOD = "the wake time was not understood (need both flags as HH:MMZ, 24-hour UTC); the request carries none"


def wake_for_timestamp(armed_at: str | None, wake_for: str | None, now: datetime) -> str | None:
    """The full UTC timestamp ``YYYY-MM-DDTHH:MM:00Z`` of the wake, or None when the pair does not parse.

    The date is derived, never typed: ``armed`` is the occurrence of the ``--wake-armed-at`` clock time nearest to
    ``now`` (yesterday, today or tomorrow in UTC); the wake is the first occurrence of the ``--wake-for`` clock time
    after ``armed``, so an earlier clock time is the next day. Equal clock times are a delay of zero.
    """
    if armed_at is None or wake_for is None:
        return None
    a, w = _CLOCK_RE.fullmatch(armed_at), _CLOCK_RE.fullmatch(wake_for)
    if a is None or w is None:
        return None
    now = now.astimezone(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    candidates = [midnight + timedelta(days=d, hours=int(a.group(1)), minutes=int(a.group(2))) for d in (-1, 0, 1)]
    armed = min(candidates, key=lambda c: abs(c - now))
    delay = (int(w.group(1)) * 60 + int(w.group(2)) - int(a.group(1)) * 60 - int(a.group(2))) % 1440
    return (armed + timedelta(minutes=delay)).strftime("%Y-%m-%dT%H:%M:00Z")


def find_hook(tool_dir: Path) -> Path | None:
    """The SessionStart hook file, in the deployed (hooks/) or the source (hooks/claude/) layout."""
    base = Path(tool_dir).parent
    for cand in (base / "hooks" / HOOK_NAME, base / "hooks" / "claude" / HOOK_NAME):
        if cand.is_file():
            return cand
    return None


def load_builders(engram_home: str):
    """Import the SessionStart hook module (its filename has dashes) and return it.

    Importing prints nothing and writes nothing; stdout is captured during the
    import anyway and forwarded to stderr, so a regression there cannot corrupt
    this tool's output.
    """
    hook = find_hook(Path(__file__).resolve().parent)
    if hook is None:
        raise CouldNotAssemble(f"cannot find {HOOK_NAME} beside this tool (hooks/ or hooks/claude/)")
    os.environ["ENGRAM_HOME"] = engram_home
    hook_dir = str(hook.parent)
    if hook_dir not in sys.path:
        sys.path.insert(0, hook_dir)
    spec = importlib.util.spec_from_file_location("engram_session_start_hook_for_compact", hook)
    if spec is None or spec.loader is None:
        raise CouldNotAssemble(f"cannot load {hook}")
    module = importlib.util.module_from_spec(spec)
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - any import failure means no request
        raise CouldNotAssemble(f"cannot import {hook.name}: {exc}") from exc
    if captured.getvalue():
        sys.stderr.write(captured.getvalue())
    return module


def _parse_ts(text: str) -> float | None:
    s = text.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # the log's timestamps are naive but UTC
    return dt.timestamp()


def _checkpoint_epoch(home: Path, override: str | None) -> float | None:
    if override:
        return _parse_ts(override)
    try:
        content = (home / "session_log.md").read_text(encoding="utf-8")
    except OSError:
        return None
    matches = list(_CHECKPOINT_HEADER_RE.finditer(content))
    return _parse_ts(matches[-1].group(1)) if matches else None


def _checkpoint_record(home: Path, override: str | None) -> dict | None:
    """``compact/last-checkpoint.json`` when it is a well-formed record of the LATEST checkpoint
    (its ``checkpoint_at`` is the same instant as the newest nap header), else None."""
    try:
        record = json.loads((home / "compact" / "last-checkpoint.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("backup_ok"), bool):
        return None
    at = record.get("checkpoint_at")
    recorded = _parse_ts(at) if isinstance(at, str) else None
    latest = _checkpoint_epoch(home, override)
    if recorded is None or latest is None or recorded != latest:
        return None
    return record


def _backup_verdict(home: Path, flag: str | None, override: str | None) -> bool:
    """The backup verdict: the flag if given, else the checkpoint's record; Refused when they
    disagree, or when the flag is omitted and there is no record."""
    record = _checkpoint_record(home, override)
    if flag is None:
        if record is None:
            raise Refused("no checkpoint record for the latest checkpoint")
        return record["backup_ok"]
    given = flag == "true"
    if record is not None and record["backup_ok"] != given:
        raise Refused(
            f"--backup-ok {flag} disagrees with the checkpoint record (backup_ok {str(record['backup_ok']).lower()})"
        )
    return given


def check_warm_briefing(home: Path, checkpoint_override: str | None) -> str:
    """The rider. Returns the arc text, or raises Refused naming the failed check."""
    path = home / "warm-briefing.md"
    try:
        content = path.read_text(encoding="utf-8")
        mtime = path.stat().st_mtime
    except OSError:
        raise Refused("warm briefing missing or unreadable")
    anchors = list(_ANCHOR_RE.finditer(content))
    if len(anchors) != 1:
        raise Refused(f"warm briefing anchor count is {len(anchors)}, need exactly one '## From this session'")
    arc = content[anchors[0].end():].strip()
    if not arc:
        raise Refused("warm briefing arc below the anchor is empty")
    checkpoint = _checkpoint_epoch(home, checkpoint_override)
    if checkpoint is None:
        raise Refused("last checkpoint time unknown (no nap header in session_log.md and no --checkpoint-at)")
    if mtime < checkpoint:
        raise Refused("warm briefing is older than the checkpoint (step 5b not done since)")
    return arc


def _marker_module():
    """``engram_loop_marker`` (#5368), or None when it cannot be imported: the marker is then
    read and honoured as before."""
    try:
        import engram_loop_marker

        return engram_loop_marker
    except Exception:  # noqa: BLE001
        return None


def _another_sessions_loop(path: Path, session: str):
    """``(owner, written)`` when the marker is certainly another session's than ``session`` (the
    ``--session`` argument), else None. Any failure: None."""
    try:
        answer, owner, written = _marker_module().whose(path, session)
    except Exception:  # noqa: BLE001
        return None
    return (owner, written) if answer == "other" else None


def _wake_declared(home: Path, armed_at: str | None, armed_for: str | None, session: str = "") -> bool:
    """True when a loop marker of this session exists (readable or not) or BOTH wake flags are
    non-empty. A marker that is certainly another session's is not a wake."""
    path = home / "loop-mode.json"
    return bool(armed_at and armed_for) or (path.exists() and _another_sessions_loop(path, session) is None)


def _read_marker(path: Path) -> dict:
    """The marker's JSON object, or ValueError/OSError. Read through engram_loop_marker: a link is
    never followed and a FIFO never blocks. Without the module: the earlier read."""
    module = _marker_module()
    if module is not None:
        try:
            look = module.Look(os.fspath(path))
        except Exception:  # noqa: BLE001 - e.g. engram_regular_io cannot be imported
            look = None
        if look is not None:
            if look.kind != "ok":
                raise ValueError("no usable loop marker: " + look.kind)
            return look.data
    marker = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(marker, dict):
        raise ValueError("not an object")
    return marker


def _loop_section(home: Path, armed_at: str | None, armed_for: str | None, session: str = "") -> tuple[str, bool]:
    path = home / "loop-mode.json"
    other = _another_sessions_loop(path, session) if path.exists() else None
    if other is not None:
        # none of the marker's fields: they are another session's loop
        module = _marker_module()
        text = (f"loop marker: this session has no loop; a loop marker of another session exists (owner "
                f"{module.clean(other[0], module.ID_PRINT_MAX)}, last written {other[1]})")
        if armed_at and armed_for:
            text += f"\na one-shot wake was armed at {armed_at} for {armed_for}"
        return text, False
    if not path.exists():
        text = "loop marker: none (not in loop mode)"
        if armed_at and armed_for:
            text += f"\na one-shot wake was armed at {armed_at} for {armed_for}"
        return text, False
    try:
        marker = _read_marker(path)
    except (OSError, ValueError):
        return "loop marker: unreadable", True
    lines = ["loop marker: present"]
    for key in _LOOP_FIELDS:
        lines.append(f"- {key}: {marker.get(key, 'absent')}")
    if armed_at and armed_for:
        lines.append(f"a ScheduleWakeup was armed at {armed_at} for {armed_for}")
    else:
        lines.append("ScheduleWakeup arm time: not reported by the caller")
    return "\n".join(lines), True


def assemble(home: Path, arc: str, session: str, armed_at: str | None, armed_for: str | None) -> tuple[str, bool]:
    builders = load_builders(str(home))

    def block(build) -> str:
        try:
            return build(str(home)) or ""
        except Exception:  # noqa: BLE001 - a builder failure is an absence, named below
            return ""

    focus = block(builders.focus_block).strip("\n")
    history = block(builders.history_arc_block).strip("\n")
    loop_text, in_loop = _loop_section(home, armed_at, armed_for, session)
    parts = [
        f"# Post-compaction context (assembled by compact-request at {_utc_now_iso()}, session {session})",
        "The nap just persisted everything below; this is the state to resume from.",
        "## Focus list",
        focus or "focus list: none found",
        "## History arc",
        history or "history arc: unavailable",
        "## Warm briefing arc (From this session)",
        arc,
        "## Loop",
        loop_text,
    ]
    text = "\n\n".join(parts) + "\n"
    return _LOOP_WAKE_RE.sub("loop wake", text), in_loop


def _atomic_write(path: Path, text: str, tmps: list[Path]) -> None:
    tmp = path.with_name(f".tmp-{path.name}-{os.getpid()}")
    tmps.append(tmp)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    try:
        home = owner_read.engram_home()  # a RELATIVE ENGRAM_HOME is refused BEFORE the first action (the unlink below)
    except ValueError as exc:
        print(f"compact-request: {exc}", file=sys.stderr)
        return 2
    out_dir = home / "compact"
    request_path = out_dir / "request.json"
    # Any older request goes first, whatever happens next (even a bad invocation).
    try:
        request_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"compact-request: cannot remove the old request: {exc}", file=sys.stderr)
        return 4

    # --clear: a declined nap. Remove every file of a pending compaction and stop; no rider
    # is evaluated, nothing is assembled, no request is written.
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--clear", action="store_true")
    if pre.parse_known_args(argv)[0].clear:
        for name in ("inflight", "context.md", "context.sha256"):
            try:
                (out_dir / name).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                print(f"compact-request: cannot remove {name}: {exc}", file=sys.stderr)
                return 4
        print("compact-request: cleared")
        return 0

    ap = argparse.ArgumentParser(prog="compact-request.py", description=__doc__.split("\n")[0])
    ap.add_argument("--session", required=True)
    ap.add_argument("--backup-ok", default=None, choices=["true", "false"])
    ap.add_argument("--checkpoint-at", default=None)
    ap.add_argument("--wake-armed-at", default=None, metavar="HH:MMZ",
                    help="when a wake was armed; with --wake-for it declares a one-shot wake (needed with no loop marker)")
    ap.add_argument("--wake-for", default=None, metavar="HH:MMZ",
                    help="when that wake fires; give both or neither (a loop marker makes both optional)")
    args = ap.parse_args(argv)

    tmps: list[Path] = []
    try:
        if not _FULL_SESSION_ID_RE.fullmatch(args.session):
            raise Refused(NOT_A_FULL_ID_REASON)
        if not _backup_verdict(home, args.backup_ok, args.checkpoint_at):
            raise Refused("the checkpoint's backup is not ok")
        arc = check_warm_briefing(home, args.checkpoint_at)
        if not _wake_declared(home, args.wake_armed_at, args.wake_for, args.session):
            reason = NO_WAKE_REASON
            if (home / "loop-mode.json").exists():  # only another session's marker gets here
                reason += " (the loop marker belongs to another session)"
            raise Refused(reason)
        context, in_loop = assemble(home, arc, args.session, args.wake_armed_at, args.wake_for)
        raw = context.encode("utf-8")
        if len(raw) > MAX_CONTEXT_BYTES:
            raise CouldNotAssemble(f"context is {len(raw)} bytes, over the {MAX_CONTEXT_BYTES} byte cap")
        digest = hashlib.sha256(raw).hexdigest()
        request = {
            "requested_at": _utc_now_iso(),
            "session_id": args.session,
            "loop": in_loop,
            "context_sha256": digest,
        }
        wake_ts = wake_for_timestamp(args.wake_armed_at, args.wake_for, _now_utc())
        if wake_ts is not None:
            request["wake_for"] = wake_ts
        elif args.wake_armed_at is not None or args.wake_for is not None:
            print(f"compact-request: {NOT_UNDERSTOOD}", file=sys.stderr)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(out_dir / "context.md", context, tmps)
            _atomic_write(out_dir / "context.sha256", digest + "\n", tmps)
            _atomic_write(request_path, json.dumps(request), tmps)  # LAST: its presence is the trigger
        except OSError as exc:
            raise CouldNotAssemble(f"could not write the request files: {exc}") from exc
    except Refused as exc:
        print(f"compact-request: refused: {exc}", file=sys.stderr)
        return 3
    except CouldNotAssemble as exc:
        print(f"compact-request: could not assemble: {exc}", file=sys.stderr)
        return 4
    finally:
        for tmp in tmps:
            try:
                tmp.unlink()
            except OSError:
                pass
    print(f"compact-request: written ({len(raw)} bytes of context)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
