#!/usr/bin/env python3
"""
UserPromptSubmit hook: detect speaker identity from name-prefix convention.

Uses sticky session context: a name prefix like "<Name>:" switches
the active user, and all subsequent messages are attributed to that user
until a different prefix overrides it. The marker file (current_user.json)
is cleared on SessionStart so identity doesn't leak across sessions.

Convention: type "Alex: <message>" once to switch context to Alex.
All following messages are treated as Alex's until another "<Name>: ..."
prefix resets.

Primary-user suppression: if $ENGRAM_HOME/config.json has a `primary_user` key,
the sticky context line is suppressed when the active user matches (since
the primary speaker is the default — no need to re-announce them on every
prompt). Set via the first-session skill or by hand editing config.json.

Owner read (U4d, #3197, behind a flag, default OFF): with
`{"engramd": {"user_identity_reads_via_owner": true}}` in
$ENGRAM_HOME/config.json the person-node read goes through the engramd owner
(`engramd_client.read("read", ...)`) instead of this hook opening knowledge.db
itself. Flag ON never falls back to the store and never reads an outage as
"zero people": an owner that is down or refusing yields a loud
additionalContext block instead (docs/internal/2652-engrammanager-design.md SS5.1, SS5.5).
So does a client module that cannot be imported.

Upgrade note: after an upgrade, RESTART the engramd owner BEFORE turning the flag
on. This hook speaks contract 1.1 (the `read` method); a still-running 1.0 owner
passes the MINOR-version check but answers `unknown_operation`, which this hook
reports loudly as a refusal (never as "zero people") -- correct, but avoidable.

Exit codes:
  0 - success (may output empty JSON if no identity detected)
  1 - non-blocking error
"""

import json
import os
import re
import sqlite3
import sys
import time
import uuid

_this_dir = os.path.dirname(os.path.abspath(__file__))
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)
from _hooklib import atomic_write_json, connect_regular_ro, emit_context
from _hooklib import import_owner_flags as _hooklib_import_owner_flags
# #3628: the config / sticky-marker reads are non-blocking and regular-file-only.
from _hooklib import open_regular_text
from _hooklib import engram_home_or_exit
from _harness import detect_harness, get_harness_budgets

ENGRAM_HOME = str(engram_home_or_exit())
DB_PATH = os.path.join(ENGRAM_HOME, "knowledge.db")
CURRENT_USER_PATH = os.path.join(ENGRAM_HOME, "current_user.json")
CONFIG_PATH = os.path.join(ENGRAM_HOME, "config.json")

# The ONE copy of this hook's person-node statement. Both paths use it: the old
# path executes it, the owner path sends it verbatim as the `read` literal
# (U4d D1) -- so the U4c scanner's registered template and what the client sends
# cannot drift apart. A single adjacent-literal constant, which the scanner reads
# as a `module_literal`.
_PERSON_NODES_SQL = (
    "SELECT id, claim, logical_chain, metadata FROM nodes "
    "WHERE type = 'person' AND is_current = 1"
)
_PERSON_NODES_COLUMNS = ("id", "claim", "logical_chain", "metadata")

# Bound for the owner call. This hook is registered with a 3 s timeout
# (hooks/hooks.json); interpreter start, the _hooklib/_harness imports and the
# render sit inside that too, so the owner call gets half of it: 1.5 s leaves
# 1.5 s of margin. The call is end-to-end (the client re-arms the socket timeout
# before every blocking op), so a trickling peer cannot stretch it.
OWNER_READ_TIMEOUT_S = 1.5


def get_primary_user() -> str:
    """Read primary_user from $ENGRAM_HOME/config.json (lowercased; empty if unset)."""
    try:
        with open_regular_text(CONFIG_PATH) as f:
            config = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError, RecursionError):
        return ""
    if not isinstance(config, dict):
        return ""
    return (config.get("primary_user") or "").lower()


def get_person_nodes() -> list[dict]:
    """Read all current person nodes from the ENGRAM database."""
    if not os.path.exists(DB_PATH):
        return []
    try:
        conn = connect_regular_ro(DB_PATH)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(_PERSON_NODES_SQL).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _import_owner_flags():
    """Thin alias (#3665): the body lives once in `_hooklib.import_owner_flags`; the name
    stays a module attribute because callers and tests patch it."""
    return _hooklib_import_owner_flags(ENGRAM_HOME)


# Room reserved in the bounded render for the failure report line (136 chars at most: the
# 55-char prefix + the 80-char class cap + the newline): see _assemble_response.
_IMPORT_REPORT_RESERVE = 160

# Set by _owner_reads_enabled() when engramd_owner_flags cannot be imported (class name only).
_OWNER_FLAGS_IMPORT_ERROR = None


def _owner_flags_import_report(obj):
    """#3663 (in #3521's shape): a failed engramd_owner_flags import is VISIBLE.

    One class-only stderr line plus the same line injected into the hook's single
    additionalContext payload, on every run (no rate limit). The healthy path returns `obj`
    untouched. Never raises: if anything here fails the hook falls back to today's silent
    behaviour (flag OFF, `obj` as it was)."""
    if _OWNER_FLAGS_IMPORT_ERROR is None:
        return obj
    try:
        cls = "".join(ch if ch.isprintable() else "?" for ch in _OWNER_FLAGS_IMPORT_ERROR)[:80]
        line = f"engram-user-identity-hook: engramd_owner_flags failed: {cls}"
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except Exception:
            pass
        inner = dict((obj or {}).get("hookSpecificOutput") or {})
        existing = inner.get("additionalContext") or ""
        return {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": line + ("\n" + existing if existing else ""),
        }}
    except Exception:
        return obj


def _emit(obj) -> None:
    print(json.dumps(_owner_flags_import_report(obj)))


def _owner_reads_enabled() -> bool:
    """The U4d flag: `engramd.user_identity_reads_via_owner` in
    $ENGRAM_HOME/config.json (CONFIG_PATH). ONE source, no env override. Anything
    but the boolean `true` (absent file, absent key, a string, malformed JSON) is
    OFF, which is the old path. The rule lives in engramd_owner_flags.flag_on
    (#3663: one definition shared with the owner launcher); the import is lazy and
    a bundle whose module fails to import or whose `flag_on` fails (Exception AND
    SystemExit, e.g. a helper that calls sys.exit) reads OFF, never raises -- the old
    path -- and the failure is reported visibly (class name only). KeyboardInterrupt is
    deliberately NOT caught: it keeps escaping the hook. After
    an upgrade, restart the owner BEFORE turning this on (a running 1.0 owner
    answers a 1.1 client `unknown_operation`)."""
    global _OWNER_FLAGS_IMPORT_ERROR
    if _FIRE_FLAG is not None:
        return _FIRE_FLAG  # inside main(): the value main() read once for this fire's records (#5259)
    try:
        engramd_owner_flags = _import_owner_flags()
        return engramd_owner_flags.flag_on("user_identity_reads_via_owner", CONFIG_PATH)
    except (Exception, SystemExit) as exc:
        # Flag state is unknown: read OFF (the direct path), and remember the CLASS only so
        # main() reports it visibly (#3663, in #3521's shape). Never the message. SystemExit
        # (a BaseException) is a failed helper too -- a helper that calls sys.exit must not
        # silence the hook. KeyboardInterrupt is deliberately NOT caught.
        _OWNER_FLAGS_IMPORT_ERROR = type(exc).__name__
        return False


def _import_engramd_client():
    """Lazy import (flag OFF must never import it), resolved layout-agnostically
    via the shared resolver -- plugin root first, then a walk-parents search for
    the file; never a fixed parents[N] (project CLAUDE.md, "Plugin build
    restructures code paths")."""
    from _hooklib import resolve_runtime_dir

    runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engramd_client.py")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)
    try:
        import engramd_client
    except ImportError as exc:
        # Carry the path searched to the loud block in read_people_via_owner.
        raise ImportError(
            f"engramd_client.py was not found or could not be imported "
            f"(searched: {runtime_dir}; {type(exc).__name__}: {exc})"
        ) from exc

    return engramd_client


def _lines(title: str, items) -> str:
    return "  " + title + ":\n" + "\n".join(f"    - {i}" for i in items)


def read_people_via_owner() -> tuple[list[dict] | None, dict | None]:
    """The flag-ON read. Returns (people, None) on a real answer, or
    (None, response) where `response` is the loud hook output for an owner that
    is unavailable, refusing, or answering with something unusable. NEVER opens
    knowledge.db and never returns an empty list for a failure."""
    try:
        ec = _import_engramd_client()
    except ImportError as exc:
        # Design 5.5: an unimportable client is as loud as an unreachable owner.
        # Never open the store, never `{}`, never "zero people".
        head = (
            "[ENGRAM UNAVAILABLE: the engramd client module could not be loaded, so NO "
            "identity context was loaded. This is not the same as no people being known.]"
        )
        body = [
            f"  Cause: {exc}",
            _lines("Agent steps", [
                "Do NOT read knowledge.db directly to work around this; tell the human what is shown here.",
                "Do not retry in a loop: the module is missing from the install, so a retry cannot succeed.",
            ]),
            _lines("Human steps", [
                "Check that engramd_client.py exists at the plugin root (the directory above hooks/); "
                "re-run the plugin install or upgrade if it is missing.",
                "To go back to the direct-read path meanwhile, set "
                "engramd.user_identity_reads_via_owner to false in $ENGRAM_HOME/config.json.",
            ]),
        ]
        return None, _assemble_response(head, body)
    try:
        result = ec.read(
            "read",
            {"sql": _PERSON_NODES_SQL, "args": []},
            timeout=OWNER_READ_TIMEOUT_S,
        )
    except Exception as exc:
        # The client documents transport failures as Unavailable but does not
        # guarantee it never raises (e.g. a ValueError out of json.loads). As
        # loud as every other failure: never a traceback with empty stdout,
        # never the store, never "zero people".
        head = (
            "[ENGRAM UNAVAILABLE: the engramd client failed while reading identity context, "
            "so NO identity context was loaded. This is not the same as no people being known.]"
        )
        body = [
            f"  Cause: {type(exc).__name__}: {exc}"[:300],
            _lines("Agent steps", [
                "Do NOT read knowledge.db directly to work around this; tell the human what is shown here.",
                "Do not retry in a loop: the client raised rather than reporting the owner down.",
            ]),
            _lines("Human steps", [
                "This is a client-side bug: report it with the Cause line above.",
                "To go back to the direct-read path meanwhile, set "
                "engramd.user_identity_reads_via_owner to false in $ENGRAM_HOME/config.json.",
            ]),
        ]
        return None, _assemble_response(head, body)
    if isinstance(result, ec.Unavailable):
        head = (
            "[ENGRAM UNAVAILABLE: the engramd owner did not answer the user-identity "
            "read, so NO identity context was loaded. This is not the same as no people "
            "being known.]"
        )
        body = [
            f"  Socket: {result.socket_path} (bound {OWNER_READ_TIMEOUT_S}s)",
            _lines("Agent steps", result.agent_steps),
            _lines("Human steps", result.human_steps),
        ]
        if result.detail:
            body.append(f"  Detail: {result.detail}")
        return None, _assemble_response(head, body)
    if isinstance(result, ec.Rejected):
        head = (
            f"[ENGRAM: the engramd owner REFUSED the user-identity read "
            f"(reason: {result.reason}); NO identity context was loaded and the store "
            f"was not read directly.]"
        )
        body = [
            f"  Reason: {result.reason}",
            f"  Remedy: {result.remedy}",
        ]
        if result.detail:
            body.append(f"  Detail: {result.detail}")
        return None, _assemble_response(head, body)
    rows = result.result
    usable = isinstance(rows, list) and all(
        isinstance(r, list) and len(r) == len(_PERSON_NODES_COLUMNS) for r in rows
    )
    if not usable:
        head = (
            "[ENGRAM: the engramd owner returned an unusable answer to the user-identity "
            "read; NO identity context was loaded.]"
        )
        body = [f"  Expected a list of {len(_PERSON_NODES_COLUMNS)}-cell rows, got: {str(rows)[:200]}"]
        return None, _assemble_response(head, body)
    return [dict(zip(_PERSON_NODES_COLUMNS, r)) for r in rows], None


def detect_speaker(prompt: str, people: list[dict]) -> dict | None:
    """Check if prompt starts with a known person's name prefix.

    Returns person info dict if matched, None otherwise.
    Matching is case-insensitive against name and all aliases.
    """
    # Match pattern: "Name:" or "Name :" at start of prompt
    match = re.match(r"^\s*(\w[\w\s]{0,30}?)\s*:\s*", prompt)
    if not match:
        return None

    prefix_name = match.group(1).strip().lower()

    for person in people:
        try:
            meta = json.loads(person.get("metadata") or "{}")
        except (ValueError, TypeError):  # None / invalid JSON: same as `{}` (#3425)
            meta = {}
        if not isinstance(meta, dict):  # valid JSON, not an object (#3413)
            meta = {}
        name = meta.get("name", "").lower()
        aliases = [a.lower() for a in meta.get("aliases", [])]
        # Prefer `relation`; fall back to the deprecated pre-rename `role` (#3864).
        # Inlined: hooks are standalone files and must not import engram_core.
        role = ""
        for _key in ("relation", "role"):
            _val = meta.get(_key)
            if isinstance(_val, str) and _val.strip():
                role = _val
                break

        # Check against full name and each alias
        all_names = [name] + aliases
        if prefix_name in all_names:
            return {
                "person_id": person["id"],
                "name": meta.get("name", ""),
                "role": role,
                "description": (person.get("logical_chain") or "")[:200],
                "matched_prefix": match.group(1).strip(),
            }

    return None


_MAX_HEAD_NAME_LEN = 100


def _truncate_name_for_head(name: str) -> str:
    """Cap a person name before it goes into the single-line `head` string.

    `head` is one f-string line with no internal `\\n`, so
    `_hooklib._trim_to_line_boundary()` treats any head longer than the
    per-harness head budget as un-boundaried and drops it WHOLE rather than
    truncating it -- an oversized `head` isn't shortened, it's silently
    removed (engram-alpha#2887 colleague review, Ariadne: a ~1722+ char
    person name renders "an identity card with the identity removed").
    Person names carry no length cap at write time (see engram_add_person
    in server.py), so this caps defensively at the call site, comfortably
    short of the ~1800-char drop boundary.
    """
    if len(name) > _MAX_HEAD_NAME_LEN:
        return name[:_MAX_HEAD_NAME_LEN] + "…"
    return name


def _assemble_response(head: str, body_blocks: list) -> dict:
    """Build the UserPromptSubmit response dict for an identity-switch
    announcement, routed through the shared bounded renderer
    `_hooklib.emit_context()` (engram-alpha#2863 WS2).

    This hook only ever fires ONE identity card per prompt (a genuine
    single-atomic-decision block, unlike engram-surface-hook.py's stack of
    independently-firing checks) -- but the card's own `Role:` / `Profile:`
    lines are sourced from free-text person-node metadata with no length
    cap enforced at write time (see engram_add_person in server.py), so the
    render is not the "already a fixed short string" escape-valve case
    either. `head` carries the one must-not-miss fact (WHO the session
    context switched to); `body_blocks` carries the supplementary Role/
    Profile detail, most-important-first, which is what actually absorbs
    any oversized metadata under the bound.

    Returns `{}` when both are empty (mirrors the pre-migration
    early-`{}` paths in `main()` below) -- `emit_context()` is never
    called with two empty inputs.
    """
    if not head and not body_blocks:
        return {}

    harness = detect_harness()
    budgets = get_harness_budgets(harness)
    # When engramd_owner_flags failed (import or call), _emit() PREPENDS one report line (at most
    # 136 chars: the class name is capped at 80) AFTER this render. Reserve room for it up
    # front so the final payload never exceeds the hard per-harness budget, even through
    # allow_single_overflow (which is bounded by `budget`, not `target`).
    reserve = _IMPORT_REPORT_RESERVE if _OWNER_FLAGS_IMPORT_ERROR is not None else 0
    rendered = emit_context(
        head,
        body_blocks,
        budget=budgets["budget"] - reserve,
        # Deliberate DEVIATION from engram-surface-hook.py's target=budget
        # choice (#2876): that hook's content is already what the agent
        # receives in full every prompt today, so its soft ceiling is the
        # hard ceiling. This hook's identity card is the opposite case --
        # in the overwhelming majority of real calls it is a few short
        # lines, already well under head_budget, so target=head_budget
        # changes nothing in practice while buying the "trailer+head
        # survives the harness's own inline preview cut" guarantee
        # _harness.py's docstring names as the reason head_budget exists
        # ("exactly what the tripwire hook does when it folds onto the
        # helper"). Only a pathologically long Role/Profile value (no
        # length cap enforced at write time, see this function's own
        # docstring) would ever make this bind.
        target=min(budgets["head_budget"], budgets["budget"] - reserve),
        # The Role line is the more informative of the two body items;
        # letting it run past the soft head_budget (never past the hard
        # budget) beats hard-truncating a legitimately long free-text
        # value at 1,800 chars when up to 9,500 is available.
        allow_single_overflow=True,
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": rendered,
        }
    }


# ---------------------------------------------------------------------------
# Fire records (#5259, part of #2652): one `engram.hook.start` when main() begins and exactly one
# `engram.hook.fire` from main()'s finally, so every exit the process itself reaches is timed (a kill
# leaves a start with no fire). Counts and flags only: no prompt, person or node content.
# Fail-soft: any failure here costs the records and nothing else. The stdin text is read ONCE, by
# _fire_begin, and handed to _main_impl; sys.stdin itself is left alone.
# ---------------------------------------------------------------------------
_MAIN_MANIFEST_ID = "hooks/claude/engram-user-identity-hook.py:main"
_FIRE_HOOK_NAME = "engram-user-identity-hook"
_FIRE = None  # this fire's record state (None outside main(), or when the emitter is unavailable)
_FIRE_FLAG = None  # the reads flag as main() resolved it for this fire (None: not resolved yet)
_FIRE_RAW = None  # this fire's stdin text, read once by _fire_begin (None: _main_impl reads sys.stdin itself)


def _fire_note(**kwargs) -> None:
    if _FIRE is not None:
        _FIRE.update(kwargs)


def _exit_code_of(exc: SystemExit) -> int:
    """The process exit status a SystemExit means: None is 0, an int is itself, anything else is 1."""
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return int(code)
    return 1


def _fire_begin(flag, t0):
    global _FIRE_RAW
    raw = None
    try:
        raw = sys.stdin.read()
        _FIRE_RAW = raw  # sys.stdin itself is left alone: a caller may own it across fires
    except Exception:
        raw = None
    fire = {"emitter": None, "id": uuid.uuid4().hex, "flag_on": flag is True, "t0": t0, "code": 1}
    # Each step has its own try: a failure in one costs only that step, never the start record.
    try:
        from _hooklib import resolve_runtime_dir

        _tdir = resolve_runtime_dir(ENGRAM_HOME, "engram_telemetry_store.py")
        if _tdir not in sys.path:
            sys.path.insert(0, _tdir)
        from engram_telemetry_store import write_telemetry_record
        write_telemetry_record(manifest_id=_MAIN_MANIFEST_ID, event_type="engram.telemetry.reached", fields={})
    except Exception:
        pass
    sid = "unknown"
    try:
        value = json.loads(raw).get("session_id") if raw else None  # a non-object payload raises here
        from _hooklib import resolve_runtime_dir

        runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_log_emitter.py")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        from engram_log_emitter import is_safe_session_id
        if is_safe_session_id(value):
            sid = value
    except Exception:
        pass
    try:
        from _hooklib import resolve_runtime_dir

        runtime_dir = resolve_runtime_dir(ENGRAM_HOME, "engram_log_emitter.py")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        from engram_log_emitter import Emitter
        fire["emitter"] = Emitter.init(session_id=sid, transcript_path="")
        fire["emitter"].emit(
            event_type="engram.hook.start", level=1,
            data={"hook_name": _FIRE_HOOK_NAME, "fire_id": fire["id"], "flag_on": fire["flag_on"]},
            site="user-identity-hook.hook_start")
    except Exception:
        pass
    return fire


def _fire_end(fire) -> None:
    if fire is None or fire["emitter"] is None:
        return
    try:
        fire["emitter"].emit(
            event_type="engram.hook.fire", level=1,
            data={"hook_name": _FIRE_HOOK_NAME, "hook_type": "UserPromptSubmit", "fire_id": fire["id"],
                  "duration_ms": int((time.perf_counter() - fire["t0"]) * 1000), "exit_code": fire["code"],
                  "flag_on": fire["flag_on"]},
            site="user-identity-hook.hook_fire")
    except Exception:
        pass


def main():
    """One fire. The flag is read ONCE per fire, here; the start record and _main_impl share it. The
    fire record is written from the finally, so it also covers sys.exit(n) and an escaping exception."""
    global _FIRE, _FIRE_FLAG, _FIRE_RAW
    _t0 = time.perf_counter()
    try:
        _FIRE_FLAG = _owner_reads_enabled()
    except Exception:
        _FIRE_FLAG = None  # _main_impl then reads it itself, exactly as it always did
    _FIRE = _fire_begin(_FIRE_FLAG, _t0)
    try:
        _main_impl()
    except SystemExit as exc:
        _fire_note(code=_exit_code_of(exc))
        raise
    else:
        _fire_note(code=0)
    finally:
        _fire_end(_FIRE)
        _FIRE = None
        _FIRE_FLAG = None
        _FIRE_RAW = None


def _main_impl():
    try:
        hook_input = json.loads(_FIRE_RAW) if _FIRE_RAW is not None else json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        print(json.dumps({}))
        sys.exit(0)

    prompt = hook_input.get("prompt", "").strip()
    if not prompt or prompt.startswith("/") or prompt.startswith("!"):
        print(json.dumps({}))
        sys.exit(0)

    if _owner_reads_enabled():
        people, failure = read_people_via_owner()
        if failure is not None:
            _emit(failure)
            sys.exit(0)
    else:
        people = get_person_nodes()
    if not people:
        _emit({})
        sys.exit(0)

    speaker = detect_speaker(prompt, people)

    if speaker:
        # New prefix detected — switch active user
        try:
            atomic_write_json(CURRENT_USER_PATH, speaker)
        except OSError:
            pass
        head = (
            f"[ENGRAM User Identity: {_truncate_name_for_head(speaker['name'])} "
            f"({speaker['person_id']}) — session context switched]"
        )
        body = [
            f"  Role: {speaker['role']}",
            f"  Profile: {speaker['description']}",
        ]
        _emit(_assemble_response(head, body))
    else:
        # No prefix — use sticky session context if available
        if os.path.exists(CURRENT_USER_PATH):
            try:
                with open_regular_text(CURRENT_USER_PATH) as f:
                    sticky = json.load(f)
                # Suppress context for the configured primary user (default
                # speaker — no need to re-announce on every prompt). If no
                # primary_user is configured, show context for all sticky users.
                name_lower = sticky.get("name", "").lower()
                primary = get_primary_user()
                is_primary = primary and name_lower == primary
                if sticky.get("person_id") and not is_primary:
                    head = (
                        f"[ENGRAM User Identity: {_truncate_name_for_head(sticky['name'])} "
                        f"({sticky['person_id']}) — sticky session context]"
                    )
                    body = [
                        f"  Role: {sticky.get('role', '')}",
                        f"  Profile: {sticky.get('description', '')}",
                    ]
                    _emit(_assemble_response(head, body))
                else:
                    _emit({})
            except (json.JSONDecodeError, OSError):
                _emit({})
        else:
            _emit({})


if __name__ == "__main__":
    main()
