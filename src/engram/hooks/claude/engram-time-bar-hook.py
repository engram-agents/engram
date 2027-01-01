#!/usr/bin/env python3
"""
engram-time-bar-hook.py (MECH-1 of the time-awareness design, the time-awareness derivation)

Prepends a one-line ambient time bar to the UserPromptSubmit output so the agent
has real-world temporal grounding on every turn without having to query it.
Closes the Welcome-Back failure mode and the FROZEN-NOW-IN-
COMPACTION-SUMMARY risk (the CLOCK-DRIFT-hygiene derivation) by re-rendering every turn against wall-clock.

Output (one line, prepended to the injected context):
  Configured tz:   [Time: <weekday> <local_date> <local_12h> <tz_abbr> (<utc_hhmmZ>) | session started <hms> ago | last user msg <hms> ago]
  Unconfigured tz: [Time: <weekday> <utc_date> <utc_HHMM> UTC (tz not configured) | session started <hms> ago | last user msg <hms> ago]

User-local time is PROMINENT — weekday, date, 12-hour clock, and tz abbr are all
derived from the user's timezone (not UTC), so the agent reads the human's actual
time-of-day directly. UTC is a small parenthetical, kept only for correlating
UTC-stamped surfaces (forum / inter-agent letters / git). If the local tz can't
be resolved, the bar falls back to a clearly-labelled UTC. (Origin: an agent read
the leading UTC field as the local time and confabulated 'it's 2am'; #721.)

Signal sources:
  - UTC now: datetime.now(timezone.utc)
  - Session start: ~/.engram/sessions/<session_id>.json (under $ENGRAM_HOME) 'started_at'
    (SessionStart hook writes per-session marker; session_id read from this
    hook's stdin payload per issue #140)
  - Last user msg: ~/.engram/last-user-msg.json (under $ENGRAM_HOME; self-maintained by this hook)
  - User-local tz: ~/.engram/config.json (under $ENGRAM_HOME) 'user.timezone' (None when absent →
    UTC shown with '(tz not configured)' label rather than a silently-wrong
    default coast; set user.timezone to an IANA name, e.g. 'America/New_York')

Additive-only: if any signal fails to read, the bar renders with a best-effort
label ('unknown', 'parse-error', etc) rather than crashing. The hook writes to
stdout only; stderr is reserved for diagnostics the agent shouldn't see.
"""
import html
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# A RELATIVE ENGRAM_HOME is refused (alpha #3863 6b, step 3a): it would resolve against this process's cwd, a
# different home than the daemon's or the server's. Fail open: one stderr line, nothing written, exit 0.
# (Inline, not from _hooklib: this hook must still run when the sibling lib cannot import. engram_home() is a
# VERBATIM copy of tools/_owner_read.engram_home(), pinned by tests/test_engram_home_parity_3863.py.)
def engram_home() -> Path:
    """The ENGRAM home: $ENGRAM_HOME (default ~/.engram) when set and non-empty, expanded and absolute;
    a RELATIVE value is refused (ValueError naming it). Verbatim pinned copy (see the comment above)."""
    raw = os.environ.get("ENGRAM_HOME") or "~/.engram"
    home = os.path.expanduser(raw)
    if not os.path.isabs(home):
        raise ValueError("ENGRAM_HOME must be an absolute path, got %r" % (raw,))
    return Path(os.path.abspath(home))


try:
    _ENGRAM_HOME_PATH = engram_home()
except ValueError as _exc:
    sys.stderr.write("engram hook: %s; doing nothing\n" % (_exc,))
    sys.exit(0)
if os.environ.get("ENGRAM_HOME"):
    os.environ["ENGRAM_HOME"] = str(_ENGRAM_HOME_PATH)  # `~/x` -> absolute for every raw reader

# #3628: every read and write here is non-blocking and regular-file-only. This
# file's own directory is sys.path[0] when run as a script; insert it so test
# loaders (spec_from_file_location) resolve the sibling lib the same way.
_this_dir = str(Path(__file__).resolve().parent)
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)
from _hooklib import read_regular_text, open_regular_text_write, bounded_parents

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

ENGRAM_DIR = _ENGRAM_HOME_PATH
SESSIONS_DIR = ENGRAM_DIR / "sessions"
LAST_USER_MSG = ENGRAM_DIR / "last-user-msg.json"
LAST_USER_ACTIVITY = ENGRAM_DIR / "last-user-activity"
CONFIG = ENGRAM_DIR / "config.json"

# ---------------------------------------------------------------------------
# loop_prompt import — SSoT for the loop-wake marker.
#
# Resolve tools/ in BOTH deploy topologies (same pattern as
# engram-baton-prompt-hook.py / engram-forum-prompt-hook.py):
#   Source:  src/engram/hooks/claude/<name>.py → src/engram/tools/
#   Plugin:  <root>/hooks/<name>.py             → <root>/tools/
# A fixed parents[N] overshoots in the deployed (flattened) tree.
# Prefer $CLAUDE_PLUGIN_ROOT/tools when set; else walk parents and take the
# first dir that actually contains loop_prompt.py.
#
# FAIL-SAFE: if the import fails for any reason the hook must NOT crash.
# Fall back to the locally-defined _LOOP_WAKE_MARKER_FALLBACK constant so
# prefix-based classification still works.  A regression test asserts this
# fallback equals loop_prompt.LOOP_WAKE_MARKER so the two can't silently
# diverge (#1592).
# ---------------------------------------------------------------------------

_LOOP_WAKE_MARKER_FALLBACK: str = "<loop-wake>"

_lp_candidates = []
_lp_plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
if _lp_plugin_root:
    _lp_candidates.append(Path(_lp_plugin_root) / "tools")
# Own tree only: up to and including the tree root, never above it (#3983).
for _lp_parent in bounded_parents(Path(__file__).resolve()):
    _lp_candidates.append(_lp_parent / "tools")
# (c / "loop_prompt.py").exists() raises OSError -- not False -- on an
# unreadable candidate directory, and this whole block runs at bare
# module-import time, so an unguarded raise here must never crash the
# hook process. PER-CANDIDATE guard, not a single try/except around the
# whole search: _lp_candidates puts $CLAUDE_PLUGIN_ROOT FIRST and the
# __file__-relative walk-parents fallbacks after, so if the plugin-root
# candidate is the unreadable one (exactly this issue's reported case),
# a whole-search try/except aborts on that first raise and never tries
# the later, normally-readable fallbacks -- discarding a candidate that
# would have resolved. Skipping just the failing candidate and
# continuing the search is what actually degrades gracefully
# (engram-alpha#2671 review round: reproduced the whole-search variant
# returning None on an unreadable-then-readable candidate order, where
# the per-candidate variant correctly finds the readable one).
_LP_TOOLS_DIR = None
for _lp_candidate in _lp_candidates:
    try:
        _lp_found = (_lp_candidate / "loop_prompt.py").exists()
    except OSError:
        continue
    if _lp_found:
        _LP_TOOLS_DIR = _lp_candidate
        break
if _LP_TOOLS_DIR is not None and str(_LP_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_LP_TOOLS_DIR))
try:
    from loop_prompt import LOOP_WAKE_MARKER as _LOOP_WAKE_MARKER
except Exception:
    _LOOP_WAKE_MARKER = _LOOP_WAKE_MARKER_FALLBACK

# Prompt-body prefixes that identify non-human events (loop self-wakes and
# monitor notifications). Used as the fallback discriminator when promptSource
# is absent from the hook payload.
#
# _PEER_MESSAGE_PREAMBLE (#4369): Claude Code delivers a message from another
# session as a UserPromptSubmit prompt whose body begins with this harness
# line (https://code.claude.com/docs/en/cross-session-messaging). It is not a
# human keystroke, so it must not stamp last-user-activity. Brittleness: this
# keys on the harness's English wording, so an upstream wording change would
# bring the false human stamp back.
_PEER_MESSAGE_PREAMBLE = "Another Claude session sent a message:"

# Pinned equal to engram-deference-detector-prompt.py's copy by
# tests/test_nonhuman_prompt_vocabulary_4686.py: add a member to one, add it to
# both, or the test reddens. This tuple is the ONLY place a shape is listed
# (#4719 round 2 -- the detector's per-shape branches were folded into its copy).
# The reasons, kept with the shapes so a later cleanup does not delete one:
#   - "<task-notification" / "<command-message" / "<command-name" /
#     "<local-command": the harness envelopes #4686 enumerated -- monitor task
#     notifications and slash-command / local-command blocks.
#   - "Stop hook feedback": a blocking Stop-hook re-invocation is not a human
#     message (#2451) -- e.g. engram-loop-arm-stop-hook.py's own nudge.
#   - "Loop continuation.": the canonical ScheduleWakeup stub prefix, for loop
#     continuations that do not set loop_prompt in the marker (the standard
#     engram-loop skill uses the stub "Loop continuation. Read ...").
#   - "<<autonomous-loop>>" / "<<autonomous-loop-dynamic>>": autonomous-loop
#     sentinels kept for back-compat with loops that predate the
#     format_loop_prompt SSoT (#1594).
#   - _LOOP_WAKE_MARKER: format_loop_prompt prepends it (tools/loop_prompt.py).
#   - _PEER_MESSAGE_PREAMBLE: the cross-session peer-message envelope (#4369;
#     see its comment above, including its English-wording brittleness).
#   - "engram-compaction continuation:": the engram-compaction mod's own continuation
#     (part of #4426). A plugin-origin prompt reaches this hook with no promptSource and
#     the bare submitted text, so without this prefix it would stamp as human activity.
#
# Matching is by PREFIX on the raw prompt (after html.unescape + lstrip), so
# the sentinels widen ("<<autonomous-loop>>junk" matches too -- acceptable: a
# prompt beginning with the sentinel is machine-sent either way), and a human
# prompt literally beginning with an envelope classifies non-human, so no
# `last-user-activity` stamp is written. src/engram/tools/presence.py derives
# `user` only while that stamp is fresh and fails OPEN to `auto` otherwise, so
# the direction is that the seat reads as LESS engaged, not more -- the loop
# keeps running when it could have narrowed. That is the fail-open the presence
# spine is designed around (#1469's discipline: degrade toward more autonomy),
# so it is acceptable here. Note this hook has no cooldown; only the deference
# detector does.
_NON_HUMAN_PREFIXES = (
    "<task-notification",
    "<command-message",
    "<command-name",
    "<local-command",
    "Stop hook feedback",
    "Loop continuation.",
    "<<autonomous-loop>>",
    "<<autonomous-loop-dynamic>>",
    _LOOP_WAKE_MARKER,
    _PEER_MESSAGE_PREAMBLE,
    "engram-compaction continuation:",
)


def _read_json(path: Path):
    if not path.exists():
        return None
    try:
        return json.loads(read_regular_text(path))
    except Exception:
        return None


def _hms_ago(now_utc: datetime, then_iso):
    if not then_iso:
        return "unknown"
    try:
        then = datetime.fromisoformat(then_iso.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
    except Exception:
        return "parse-error"
    secs = int((now_utc - then).total_seconds())
    if secs < 0:
        return "future?"
    if secs < 60:
        return f"{secs}s"
    mins, s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m"
    hrs, mins = divmod(mins, 60)
    if hrs < 24:
        return f"{hrs}h{mins}m" if mins else f"{hrs}h"
    days, hrs = divmod(hrs, 24)
    return f"{days}d{hrs}h" if hrs else f"{days}d"


def _get_user_tz():
    """Return the user's IANA timezone name, or None if not configured."""
    cfg = _read_json(CONFIG) or {}
    user = cfg.get("user") or {}
    tz = user.get("timezone")
    return tz if isinstance(tz, str) and tz.strip() else None


def _format_time_field(now_utc: datetime, tz_name) -> str:
    """Render the time field with USER-LOCAL prominent and UTC parenthetical.

    weekday / date / 12-hour clock / tz abbr are all derived from the user's
    timezone (so the agent reads the human's real time-of-day, including the
    correct local date — which can differ from the UTC date near midnight).
    UTC is reduced to a small ``(HH:MMZ)`` tail.

    When tz_name is None (user.timezone absent from config.json), the bar
    shows UTC with a visible '(tz not configured)' label — an actionable
    signal, never a silently-wrong local time defaulting to the wrong coast.
    Set user.timezone in config.json to an IANA name (e.g. 'America/New_York').

    If the timezone can't be resolved (no zoneinfo module, bad tz name), fall
    back to a clearly-labelled UTC so the failure is visible rather than
    silently mis-rendered as local.
    """
    if tz_name is None:
        # Not configured — show UTC with an actionable label.
        return (
            f"{now_utc.strftime('%a')} {now_utc.strftime('%Y-%m-%d')} "
            f"{now_utc.strftime('%H:%M')} UTC (tz not configured)"
        )
    if ZoneInfo is not None:
        try:
            local = now_utc.astimezone(ZoneInfo(tz_name))
            weekday = local.strftime("%a")
            local_date = local.strftime("%Y-%m-%d")
            # 12-hour clock, strip the leading zero ("07:34 PM" -> "7:34 PM").
            # Safe: %I produces "01".."12" (never "00"), so there is at most one
            # leading zero and lstrip("0") never eats a meaningful digit
            # ("10"/"11"/"12" start with 1; "12:00 AM/PM" survive intact).
            local_12h = local.strftime("%I:%M %p").lstrip("0")
            tz_abbr = local.strftime("%Z") or tz_name
            utc_short = now_utc.strftime("%H:%MZ")
            return f"{weekday} {local_date} {local_12h} {tz_abbr} ({utc_short})"
        except Exception:
            pass
    # Local tz unavailable — show UTC prominently and SAY so (don't pretend it's local).
    return f"{now_utc.strftime('%a')} {now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} UTC (local tz unavailable)"


def _read_stdin_payload() -> dict:
    """Read and parse the hook's stdin payload once. Returns {} on any error."""
    try:
        raw = sys.stdin.read()
        if not raw:
            return {}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _is_human_prompt(payload: dict) -> bool:
    """Return True if the payload represents a genuine human-typed prompt.

    Discriminator (per spec, verified in transcript 2026-06-13):
      1. If promptSource is present: stamp only when promptSource == "typed".
         - "typed" = genuine human keyboard input
         - "system" = monitor task-notification event
         - absent = loop self-wake (ScheduleWakeup) carrying a <command-*> body
      2. Fallback when promptSource absent: check whether the prompt body starts
         with any known non-human prefix (<task-notification>, <command-message>,
         <command-name>, <local-command>, "Stop hook feedback"). If yes → not human.

    The prompt body is HTML-unescaped before the prefix check, so a marker
    mangled into its escaped form (e.g. &lt;loop-wake&gt; instead of real
    angle brackets) still classifies as non-human rather than falling through
    to a false "human" stamp (gh#1649).

    Fail-safe: on any parsing problem, returns False (no stamp) rather than
    risking a false "human" classification.
    """
    try:
        prompt_source = payload.get("promptSource")
        if prompt_source is not None:
            # promptSource is present in payload — trust it directly.
            return prompt_source == "typed"
        # promptSource absent: fall back to body-prefix exclusion.
        prompt = payload.get("prompt") or ""
        if isinstance(prompt, str):
            stripped = html.unescape(prompt).lstrip()
            for prefix in _NON_HUMAN_PREFIXES:
                if stripped.startswith(prefix):
                    return False
            # No known non-human prefix AND a non-empty body = positive
            # evidence of a human prompt. An empty/absent body (absence of
            # evidence — e.g. an unreadable or empty payload) is NOT treated
            # as human: stamping on it would falsely mark 'engaged'.
            return bool(stripped)
    except Exception:
        pass
    return False


def _stamp_user_activity(now_epoch: float) -> None:
    """Write epoch seconds to LAST_USER_ACTIVITY. Fail-safe: swallow all errors."""
    try:
        with open_regular_text_write(LAST_USER_ACTIVITY) as f:
            f.write(str(int(now_epoch)))
    except Exception:
        pass


def main():
    now_utc = datetime.now(timezone.utc)
    utc_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")  # retained: stamps last-user-msg.json below

    # Read stdin once; extract all needed fields from it.
    payload = _read_stdin_payload()

    # --- Stamp last-user-activity EARLY, before any other work (spec requirement).
    # Only on genuine human-typed prompts — loop self-wakes and monitor events
    # must NOT update the stamp (they would falsely mark the agent as "engaged").
    if _is_human_prompt(payload):
        _stamp_user_activity(now_utc.timestamp())

    # Per-session marker keyed by session_id (issue #140 retired the global
    # active-session.json). Falls through to unknown when stdin is empty.
    session = {}
    session_id = payload.get("session_id")
    if isinstance(session_id, str) and session_id:
        session = _read_json(SESSIONS_DIR / f"{session_id}.json") or {}
    session_ago = _hms_ago(now_utc, session.get("started_at"))

    prev = _read_json(LAST_USER_MSG) or {}
    last_msg_ago = _hms_ago(now_utc, prev.get("ts")) if prev.get("ts") else "(this msg)"
    # Gate the write on genuine human prompts — loop-wakes and monitor events
    # must NOT advance the "last user msg" display (fixes the secondary display
    # bug where loop-wakes reset the clock, making it always show 'this msg').
    if _is_human_prompt(payload):
        try:
            with open_regular_text_write(LAST_USER_MSG) as f:
                f.write(json.dumps({"ts": utc_iso}))
        except Exception:
            pass

    time_field = _format_time_field(now_utc, _get_user_tz())
    bar = (
        f"[Time: {time_field} | "
        f"session started {session_ago} ago | "
        f"last user msg {last_msg_ago} ago]"
    )
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": bar}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never crash the hook chain — emit a stub so the agent sees something.
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": f"[Time: (hook-error: {type(exc).__name__})]"}}))
        sys.exit(0)
