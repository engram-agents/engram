"""Shared prologue helpers for the ENGRAM Stop hooks.

SSoT (spec: 2026-07-31-loop-arm-nudge-SPEC.md, PR-A) for the transcript-delta
idiom duplicated -- and already drifted -- across the Stop hooks:

  - hooks/claude/engram-stop-hook.py (the write-nudge; byte-offset delta scan
    over the transcript, JSONL per-line parse, message.content block walk)
  - hooks/claude/engram-deference-detector-stop.py (the deference-phrase
    scanner; its own docstring already calls out the drift: "content
    concatenated; no structural boundary marking tool_use vs text blocks" --
    a limitation engram-stop-hook.py's block walk had already solved)

`_prompthooklib.py` is the established precedent for this kind of extraction
on the UserPromptSubmit side (gh#1680 slice 1); this module is its Stop-side
counterpart. Same scope discipline: SAFE, behavior-preserving extraction of
the concerns that were genuinely duplicated (or, in the case of the
transcript-path session-marker fallback below, genuinely singly-owned by one
hook and worth centralizing before a second consumer needs it) -- it does
NOT merge the two hooks' distinct gates, state files, or business predicates.
Each hook keeps its own main()/gate logic, its own per-hook state-file path
(passed in by the caller -- never owned by this module), and runs as its own
independent process, registered independently in hooks.json.

Extracted here:

  - resolve_transcript_path(): candidate-transcript-path-else-session-marker
    resolution. This is engram-deference-detector-stop.py's EXISTING
    fallback logic (its `_last_assistant_structure`'s path resolution),
    lifted out verbatim so it is shared infrastructure rather than a single
    hook's private helper. engram-stop-hook.py does NOT call this function in
    this extraction -- it has never had a session-marker fallback (it reads
    `payload["transcript_path"]` directly, with no existence check), and
    routing it through this function would silently upgrade its behavior in
    the edge case where the payload path is temporarily missing/nonexistent
    but a session marker resolves a real one. That would violate this hook's
    explicit byte-identical constraint (it is live and load-bearing), so its
    transcript-path extraction is left untouched. See the PR body for this
    judgment call.

  - read_offset_state() / write_offset_state(): the byte-offset state
    file's read/write mechanics (`{transcript_path, byte_offset}`), matching
    engram-stop-hook.py's `_should_suppress`/`_update_state` byte-for-byte.
    The state-file PATH itself stays per-hook -- callers pass their own path
    in; this module never hardcodes or owns a state-file location.

  - read_delta(): read exactly `current_size - stored_offset` bytes starting
    at `stored_offset`. Deliberately takes `current_size` as an explicit
    argument (rather than re-stat'ing internally) so the caller's own
    getsize() call remains the single source of truth for the size used in
    both the rotation-guard comparison and the read length -- avoids a
    second, potentially-different stat() introducing a race the original
    code didn't have.

  - parse_jsonl_records(): decode a transcript delta as UTF-8 (errors=
    "replace"), split into lines, `json.loads` each non-blank line, skipping
    unparseable lines silently. Returns `(records, any_record_parsed)` --
    the `any_record_parsed` sentinel distinguishes "delta had no lines" from
    "delta had lines but every one failed to parse" (load-bearing per
    engram-stop-hook.py's all-garbage-sentinel path; preserved here as a
    first-class return value rather than a side-channel constant).

  - transcript_message() / block_text(): one raw transcript line as
    `(type, content)`, and a block's text, for the two hooks that walk the
    lines themselves (engram-deference-detector-stop.py and
    engram-utility-credit-mention-stop.py). A damaged line or block is
    skipped, never raised on (#5457).

  - walk_content_blocks(): normalize a `message.content` (or a tool_result
    block's own `content` field -- same shape) payload that may be a bare
    string OR a list of block dicts, yielding each block dict in turn. A
    non-empty string is normalized into a single synthetic
    `{"type": "text", "text": <string>}` block; a list yields its dict items
    (non-dict items skipped); anything else yields nothing. This is the
    "bare-string-vs-list" normalization engram-deference-detector-stop.py's
    `_last_assistant_structure` already performs for its LIST branch (its
    STRING branch is untouched by this extraction -- see that hook's inline
    comment for why: its string branch preserves an empty-string edge case
    this generic walker does not reproduce identically).

  - emit_context(): print the `hookSpecificOutput.additionalContext`
    envelope to stdout, with `hookEventName: "Stop"`. **CONFIRMED NON-
    FUNCTIONAL for its intended purpose (2026-08-12 correction) -- do not
    wire this into a new Stop hook's nudge path.** engram-loop-arm-stop-
    hook.py originally used this (the only hook that ever did), on the
    unexamined assumption that Stop-hook `additionalContext` reaches the
    agent the way UserPromptSubmit/SessionStart's does. It does not:
    Claude Code's own Stop-hook docs (`hooks.md`, "Stop decision control")
    do not list `additionalContext` as a supported `hookSpecificOutput`
    field at all -- only `permissionDecision`/`permissionDecisionReason`
    (or this codebase's proven legacy `decision`/`reason` pair) actually
    interrupt a stopping turn; without one, "the turn ends normally" and
    injected `additionalContext` is never delivered. engram-loop-arm-stop-
    hook.py was switched to `{"decision": "block", "reason": ...}` --
    matching engram-stop-hook.py's already-proven pattern -- and no longer
    calls this function. Kept here (unused) only because
    test_emit_context_envelope_shape_uses_stop_event_name() still validates
    its JSON shape is well-formed; that test's assertion is still true, it
    just no longer implies the shape is useful for a Stop hook. Use
    `{"decision": "block", "reason": ...}` directly instead, as both
    existing Stop-hook nudges now do.

Like `_hooklib.py` / `_prompthooklib.py`, this module lives alongside the
hooks it serves in BOTH build topologies (source: `hooks/claude/`; deployed:
`hooks/` -- the plugin build flattens `hooks/claude/* -> hooks/*`). Each hook
must add its own directory to sys.path before importing this module, exactly
as the UserPromptSubmit hooks already do for `_prompthooklib` -- this module
cannot do that for itself.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Optional

# _hooklib.py lives alongside this module in both build topologies (see
# module docstring above), so -- unlike the "each hook must add its own
# directory to sys.path before importing THIS module" bootstrap problem for
# _stophooklib itself -- this module CAN add its own directory before
# importing its sibling _hooklib, once it is already running (gh#2035:
# atomic_write_json for write_offset_state below).
_this_dir = os.path.dirname(os.path.abspath(__file__))
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)
from _hooklib import atomic_write_json, engram_home, open_regular_text


def resolve_transcript_path(
    transcript_path: Optional[str],
    session_id: Optional[str] = None,
    sessions_dir: Optional[str] = None,
) -> Optional[str]:
    """Resolve the transcript path to read.

    Preference order (matches engram-deference-detector-stop.py's existing,
    pre-extraction `_last_assistant_structure` path resolution exactly):

      1. `transcript_path` itself, if truthy AND it exists on disk.
      2. Else, if `session_id` is given: read
         `<sessions_dir>/<session_id>.json`'s `"transcript_path"` field, IF
         that resolved path ALSO exists on disk.
      3. Else `None`.

    `sessions_dir` defaults to `$ENGRAM_HOME/sessions` (`$ENGRAM_HOME` or
    `~/.engram` when $ENGRAM_HOME is unset; a RELATIVE $ENGRAM_HOME is refused and yields `None`) -- the same formula every consumer of this module already
    computes for its own module-level `SESSIONS_DIR` constant. Callers that
    already have their own `SESSIONS_DIR` constant should pass it explicitly
    rather than rely on this default, to avoid any risk of the two diverging.

    Returns `None` on any failure: no `transcript_path` and no `session_id`,
    a missing/corrupt marker file, or a resolved candidate that doesn't
    exist on disk. The caller decides what "unresolvable" means for its own
    control flow.
    """
    if transcript_path and os.path.exists(transcript_path):
        return transcript_path
    if session_id:
        if sessions_dir is None:
            try:
                home = engram_home()
            except ValueError:
                # #3863 step 3a: a RELATIVE ENGRAM_HOME is refused; this is a library a hook imports, so it
                # DEGRADES to the documented "unresolvable" result instead of raising into the hook.
                return None
            sessions_dir = os.path.join(str(home), "sessions")
        marker_path = os.path.join(sessions_dir, f"{session_id}.json")
        try:
            with open_regular_text(marker_path, encoding="utf-8") as f:
                marker = json.load(f)
            candidate = marker.get("transcript_path")
            if candidate and os.path.exists(candidate):
                return candidate
        except (OSError, ValueError, json.JSONDecodeError):
            return None
    return None


def read_offset_state(state_file_path: str) -> tuple[Optional[str], int]:
    """Read a byte-offset state file (`{"transcript_path": ..., "byte_offset": ...}`).

    Raises on any read/parse failure (missing file, corrupt JSON, wrong
    types) -- mirrors engram-stop-hook.py's own pre-extraction
    try/except-then-fail-open control flow. The caller wraps this call in
    its own try/except and applies its own fail-open policy; this function
    does not swallow errors itself so that policy decision stays with the
    caller (different callers may want different fail directions).
    """
    with open_regular_text(state_file_path, encoding="utf-8") as f:
        state = json.load(f)
    return state.get("transcript_path"), int(state.get("byte_offset", 0))


def write_offset_state(
    state_file_path: str, transcript_path: str, offset: Optional[int] = None
) -> None:
    """Write `{"transcript_path": transcript_path, "byte_offset": <offset>}`.

    `offset` is the size the caller's delta scan actually used (the single
    `getsize()` it passed to `read_delta`). Recording THAT value, not a fresh
    stat, is what keeps the offset equal to "scanned up to here": the harness
    writes the transcript asynchronously, so a second stat taken after the
    decision path can land past bytes no scan ever read, hiding them from every
    future delta (engram-agents/engram#1855). A caller with no scan to record
    (first run, seeding) passes nothing, and the transcript is stat'd here. A
    negative or non-int `offset` (bool included) is treated as not given.

    Best-effort: any failure (can't stat the transcript, can't write the
    state file) is silenced, matching engram-stop-hook.py's pre-extraction
    `_update_state` exactly -- state-file bookkeeping must never crash the
    hook. Uses _hooklib.atomic_write_json() (tmp-file + os.replace) so a
    concurrent reader never observes a partial write.
    """
    try:
        if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 0:
            recorded = offset
        else:
            recorded = 0
            if transcript_path:
                try:
                    recorded = os.path.getsize(transcript_path)
                except OSError:
                    pass
        state = {"transcript_path": transcript_path, "byte_offset": recorded}
        atomic_write_json(state_file_path, state, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def read_delta(transcript_path: str, stored_offset: int, current_size: int) -> bytes:
    """Read exactly `current_size - stored_offset` bytes starting at `stored_offset`.

    Raises OSError on any failure (matches engram-stop-hook.py's
    pre-extraction inline read, which the caller wrapped in its own
    try/except OSError -> fail-open). `current_size` is taken as an
    explicit argument rather than re-stat'd here, so the caller's own
    getsize() call is the single source of truth used both for any
    rotation-guard comparison and for the read length here -- avoids a
    second stat() call racing against the first.
    """
    # open_regular_text is non-blocking and regular-file-only (#3628); bytes are
    # read through its .buffer (the BufferedReader open(.., "rb") returned).
    with open_regular_text(transcript_path) as tf:
        f = tf.buffer
        f.seek(stored_offset)
        return f.read(current_size - stored_offset)


def parse_jsonl_records(delta_bytes: bytes) -> tuple[list[dict], bool]:
    """Decode + split a transcript delta into parsed JSON records.

    Decodes as UTF-8 with errors="replace" (never raises on bad bytes).
    Splits on newlines, strips each line, skips blank lines. `json.loads`
    each remaining line; unparseable lines are skipped silently (fail-open
    at the line level -- one bad line must not lose the rest of the delta).

    Returns `(records, any_record_parsed)`:
      - `records`: the successfully-parsed lines that decoded to a JSON
        object (`dict`). Lines that parsed to a non-dict JSON value (e.g. a
        bare list or number) are NOT included in `records`, but DO still
        count toward `any_record_parsed` -- matching engram-stop-hook.py's
        pre-extraction per-line loop, which set its `any_record_parsed`
        flag immediately after a successful `json.loads`, before checking
        `isinstance(rec, dict)`.
      - `any_record_parsed`: True iff at least one line survived
        `json.loads`, regardless of the parsed value's type. Load-bearing:
        this is what lets a caller distinguish "empty delta" / "delta with
        only blank lines" from "delta had content but every line was
        garbage" (format drift) -- the two cases the all-garbage-sentinel
        path in engram-stop-hook.py's `_parse_delta_prose_and_writes`
        depends on.

    This function itself never raises (bad bytes are replaced, bad JSON
    lines are skipped) -- but a caller that goes on to access fields of a
    returned record in a way that isn't defensive (e.g. `rec["message"]["content"]`
    when `rec["message"]` isn't a dict) can still raise from ITS OWN code;
    that is unchanged from the pre-extraction shape and is each caller's own
    concern, not this function's.
    """
    text = delta_bytes.decode("utf-8", errors="replace")
    records: list[dict] = []
    any_record_parsed = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        any_record_parsed = True
        if isinstance(rec, dict):
            records.append(rec)
    return records, any_record_parsed


def transcript_message(line: bytes) -> Optional[tuple]:
    """`(type, content)` of one raw transcript line, or None for a line to skip (#5457).

    Never raises on what a line holds. None: not JSON, nested too deeply to
    parse, not an object, or a `message` that is neither an object nor
    missing/empty (an empty one gives `content` None). A byte that is not
    UTF-8 is replaced, so the rest of its line is still used.

    For a caller that walks the lines itself (backwards, or up to a turn
    boundary) and so must not parse the whole file, as parse_jsonl_records
    does. Read the lines from `open_regular_text(path).buffer`: a text-mode
    read raises on a bad byte before any line can be skipped.
    """
    try:
        rec = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(rec, dict):
        return None
    message = rec.get("message") or {}
    if not isinstance(message, dict):
        return None
    return rec.get("type"), message.get("content")


def block_text(block: dict) -> str:
    """The `text` of a content block; "" when it is missing or not a string (#5457)."""
    text = block.get("text")
    return text if isinstance(text, str) else ""


def walk_content_blocks(content) -> list[dict]:
    """Normalize a `message.content`-shaped payload into a list of block dicts.

    Claude Code's JSONL content fields (both the top-level
    `message.content` on assistant/user records, and a `tool_result`
    block's own inner `content` field) appear in production as EITHER a
    bare string OR a list of typed block dicts. This normalizes both shapes
    into a uniform list of block dicts:

      - Non-empty string -> a single synthetic `{"type": "text", "text":
        <the string>}` block.
      - Empty string / falsy -> `[]`.
      - List -> each item that IS a dict, in order (non-dict items
        skipped); anything else in the list is dropped.
      - Anything else (None, int, ...) -> `[]`.

    This is the "bare-string-vs-list" normalization
    engram-deference-detector-stop.py's `_last_assistant_structure` already
    performs for its list branch (its top-level string-vs-list DISPATCH is
    intentionally left inline in that hook rather than routed through this
    function -- see that hook's comment for the empty-string edge case that
    would otherwise diverge).
    """
    if isinstance(content, str):
        if content:
            return [{"type": "text", "text": content}]
        return []
    if isinstance(content, list):
        return [block for block in content if isinstance(block, dict)]
    return []


def emit_context(text: str) -> None:
    """Emit an additionalContext block on stdout.

    **Do not use this for a new Stop hook's nudge** -- see the module
    docstring's 2026-08-12 correction. `additionalContext` is not a
    documented `hookSpecificOutput` field for the Stop event; without a
    blocking decision, a stopping turn ends regardless of what this prints,
    so the text is never delivered to the agent. Use
    `{"decision": "block", "reason": text}` instead (matches
    engram-stop-hook.py and engram-loop-arm-stop-hook.py, both proven live).

    Mirrors `_prompthooklib.emit_context` exactly, except `hookEventName` is
    `"Stop"` (that module's is `"UserPromptSubmit"`, where additionalContext
    IS the documented, working channel -- the two hookEventName values are
    NOT interchangeable, and neither is which channel actually works for
    each). Currently unused by any hook in this codebase; kept only for its
    shape-validation test (see module docstring).
    """
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "Stop",
            "additionalContext": text,
        }
    }))
