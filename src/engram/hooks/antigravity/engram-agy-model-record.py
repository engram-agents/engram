#!/usr/bin/env python3
"""PostToolUse hook for the Antigravity harness: one line per newly created ENGRAM node, saying which model
made the call (#3074).

THE RULE: a point no run has measured ends in UNKNOWN or NO RECORD, never in a model name.  Nothing here
reads an earlier line or another conversation's model, and nothing is trimmed or guessed.  Built from the
vendor's documentation; no run in Antigravity has checked it.

Contract: one JSON object on stdin; stdout is exactly ``{}`` and the exit status is 0 on EVERY path.  The
tool's output is never replaced.  A failure to write is one fixed stderr line carrying a fixed phrase or an
exception class name, never payload content.  Only the standard library is used until the call is known to
be a creating tool.

The record is ``<ENGRAM_HOME>/model-record/agy.jsonl``, mode 0600 in a 0700 folder.  It holds the state of
the whole seat: every conversation appends to the one file and each line names its conversation.  It is a
record made after the write, not a guard, and the seat's own user can change it.

This file must not be what creates a home, and it is not a place for arguments, result text, user input,
paths or environment values.
"""
import io
import json
import os
import re
import stat
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

STDIN_MAX_BYTES = 8 * 1024 * 1024
TEXT_MAX_CHARS = 200
RECORD_DIR = "model-record"
RECORD_FILE = "agy.jsonl"

# The tools that create a node, each with the response key that names the new node.  The ids are read from
# these keys and from nowhere else: a response also lists OLD nodes.
CREATES = {
    "engram_add_axiom": "axiom_id",
    "engram_add_conjecture": "conjecture_id",
    "engram_add_cornerstone": "cornerstone_id",
    "engram_add_definition": "definition_id",
    "engram_add_goal": "goal_id",
    "engram_add_lesson": "lesson_id",
    "engram_add_observation": "observation_id",
    "engram_add_observation_batch": "observation_id",
    "engram_add_person": "person_id",
    "engram_add_task": "task_id",
    "engram_add_trust_signal": "trust_signal_id",
    "engram_ask": "question_id",
    "engram_contradict": "contradiction_id",
    "engram_derive": "derivation_id",
    "engram_goal_tension": "tension_id",
    "engram_outgrow_cornerstone": "new_cornerstone_id",
    "engram_report_feeling": "feeling_id",
}
BATCH_TOOL = "engram_add_observation_batch"
# These two also name a prediction, which is recorded only when the response says it was created.
OBSERVATION_TOOLS = ("engram_add_observation", BATCH_TOOL)
# Every other write tool.  A write tool belongs to exactly one of the two lists (a test compares them with
# the generated list of write tools).
NOT_CREATING = (
    "engram_activate_goal",
    "engram_add_edge",
    "engram_add_special_moment",
    "engram_advance_turn",
    "engram_cascade_end_unblock",
    "engram_cascade_resolve",
    "engram_cascade_start_unblock",
    "engram_checkpoint",
    "engram_deactivate_goal",
    "engram_focus",
    "engram_focus_delete_set",
    "engram_focus_load",
    "engram_focus_save",
    "engram_focus_swap",
    "engram_lesson_register_incident",
    "engram_link_about",
    "engram_nap",
    "engram_reflect",
    "engram_register_exemplar",
    "engram_remove_edge",
    "engram_requote",
    "engram_resolve",
    "engram_retract",
    "engram_retype_edge",
    "engram_set_person_lineage",
    "engram_set_recall_summaries",
    "engram_set_trust_tier",
    "engram_supersede",
    "engram_unfocus",
    "engram_update_lesson",
    "engram_update_person",
    "engram_update_task",
)

_TOOL_PREFIX = "engram_"
_ID_RE = re.compile(r"[a-z]{2}_[0-9]{1,12}")


class _Refused(Exception):
    """A write this hook will not do.  Its text is a fixed phrase."""


def tool_of(data):
    """The creating tool this payload reports, as a key of CREATES, else None."""
    call = data.get("toolCall")
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    if name == "call_mcp_tool":
        args = call.get("args")
        name = args.get("ToolName") if isinstance(args, dict) else None
    if not isinstance(name, str):
        return None
    # An eager call is ``mcp_<server>_<tool>``, and a server may be renamed, so the server's name is not used.
    # The tool is all of the text from the last prefix to the END of the name, at the start or after a ``_``.
    # Plain string search: a pattern here took seconds on a long odd name.
    start = name.rfind(_TOOL_PREFIX)
    if start < 0 or (start > 0 and name[start - 1] != "_") or name[start:] not in CREATES:
        return None
    return name[start:]


def _ids_in(obj, tool):
    """The readable new ids one response object (or batch item) names."""
    found = [obj.get(CREATES[tool])]
    if tool in OBSERVATION_TOOLS and obj.get("prediction_status") == "created":
        found.append(obj.get("prediction_id"))
    return [i for i in found if isinstance(i, str) and _ID_RE.fullmatch(i)]


def results_of(data, tool):
    """``[(node_id or None, reason or None)]``, never empty: one pair per line to write."""
    result = data.get("result")
    obj = None
    if isinstance(result, str) and result:
        # Parsed whole or not at all: no cutting, trimming or searching for JSON inside the text.
        try:
            obj = json.loads(result)
        except (ValueError, RecursionError):
            obj = None
    out = []
    if isinstance(obj, dict):
        if tool == BATCH_TOOL:
            items = obj.get("results")
            items = items if isinstance(items, list) else []
        else:
            items = [obj]
        for item in items:
            if not isinstance(item, dict):
                continue
            status = item.get("status")
            if status == "failed_not_durable":
                # The row was not found on read-back, so the id could be given to a later node.
                out.append((None, "call_errored"))
                continue
            # In a batch, an item with its own error gives no line, unless its write is only unconfirmed.
            if tool == BATCH_TOOL and item.get("error") and status != "durability_indeterminate":
                continue
            out.extend((node_id, None) for node_id in _ids_in(item, tool))
    if out:
        return out
    if data.get("error") or (isinstance(obj, dict) and "error" in obj):
        return [(None, "call_errored")]
    if not isinstance(result, str) or not result:
        return [(None, "result_missing")]
    return [(None, "result_unparsed")]


def _has_control(text):
    return any(unicodedata.category(c) == "Cc" for c in text)


def _plain_or_none(value):
    """A payload id: a non-empty string of at most TEXT_MAX_CHARS without control characters, else None."""
    if isinstance(value, str) and value and len(value) <= TEXT_MAX_CHARS and not _has_control(value):
        return value
    return None


def model_of(data):
    """``(model_id, lineage, reason)`` for the payload's ``modelName``, kept exactly as sent."""
    name = data.get("modelName")
    if name is None or name == "":
        return None, None, "model_not_given"
    if not isinstance(name, str) or len(name) > TEXT_MAX_CHARS or _has_control(name):
        return None, None, "model_invalid"
    ran = False
    lineage = ""
    try:
        import engram_core

        lineage = engram_core.model_id_to_lineage(name)
        ran = True
    except (Exception, SystemExit):  # noqa: BLE001 - any failure of the mapper is the same answer
        pass
    if not ran:
        return name, None, "mapper_unavailable"
    if not lineage:
        return name, None, "model_not_mapped"
    return name, lineage, None


def _add_path(directory):
    if directory not in sys.path:
        sys.path.insert(0, directory)


def _find_modules():
    """Put ``_hooklib`` and the runtime root on sys.path.  A bundle holds the hooks side by side; a source
    checkout keeps the shared hook helpers in the sibling ``claude`` folder.  Only this file's own tree is
    searched, so the code loaded is the code this file was built with."""
    here = os.path.dirname(os.path.abspath(__file__))
    for directory in (here, os.path.join(os.path.dirname(here), "claude")):
        if os.path.isfile(os.path.join(directory, "_hooklib.py")):
            _add_path(directory)
            break
    from _hooklib import bounded_parents

    for directory in bounded_parents(Path(__file__).resolve()):
        if (directory / "engram_regular_io.py").is_file():
            _add_path(str(directory))
            break


def _self_lineage(home):
    try:
        import _model_gatelib

        state, value = _model_gatelib.config_state(home)
        return value if state == _model_gatelib.OK else None
    except (Exception, SystemExit):  # noqa: BLE001 - an unknown setting is null, and the line is still written
        return None


def _write(home, lines):
    """Append the lines to the record with ONE call of the shared helper.  Raises on any refusal."""
    import engram_regular_io

    folder = os.path.join(home, RECORD_DIR)
    try:
        os.mkdir(folder, 0o700)  # the leaf only: never makedirs
    except FileExistsError:
        pass
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise _Refused("the record folder is not a directory of this user")
    os.chmod(folder, 0o700)

    path = os.path.join(folder, RECORD_FILE)
    # The file is created here, on every call if need be, so that the helper never is what creates it: the
    # helper's mode follows the umask.
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Refused("the record file is not a single regular file")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)

    # A half-written last line must not swallow the next good one.
    prefix = ""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _Refused("the record file is not a single regular file")
        if info.st_size and os.pread(fd, 1, info.st_size - 1) != b"\n":
            prefix = "\n"
    finally:
        os.close(fd)

    # Default ASCII escaping: no value can hold a line break.
    engram_regular_io.append_regular_line(path, prefix + "\n".join(json.dumps(line) for line in lines))


def record(raw):
    """Handle one payload (the bytes of stdin).  Writes nothing for anything but a creating tool."""
    if len(raw) > STDIN_MAX_BYTES:
        while sys.stdin.buffer.read(1024 * 1024):  # to the end, so that the writer gets no broken pipe
            pass
        return
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return
    if not isinstance(data, dict):
        return
    tool = tool_of(data)
    if tool is None:
        return

    _find_modules()
    from _hooklib import engram_home_or_exit

    home = str(engram_home_or_exit())
    # Before any core import: a missing home is left missing.
    if not os.path.isdir(home):
        raise _Refused("the ENGRAM home is not a directory")

    model_id, lineage, model_reason = model_of(data)
    self_lineage = _self_lineage(home)
    call_id = _plain_or_none(data["toolCall"].get("id"))
    conversation = _plain_or_none(data.get("conversationId"))
    root_conversation = _plain_or_none(data.get("rootConversationId"))
    recorded_at = datetime.now(timezone.utc).isoformat()
    lines = []
    for node_id, result_reason in results_of(data, tool):
        # Why there is no node wins over why there is no model.
        reason = result_reason or model_reason
        lines.append({
            "v": 1,
            "node_id": node_id,
            "call_id": call_id,
            "harness": "antigravity",
            "model_id": model_id,
            "model_source": "hook_payload" if model_id is not None else "none",
            "lineage": lineage,
            "self_lineage": self_lineage,
            "status": "ok" if node_id is not None and lineage is not None else "unknown",
            "reason": reason,
            "gate_verdict": "no_gate",
            "gate_reason": None,
            "call_at": None,
            "recorded_at": recorded_at,
            "conversation_id": conversation,
            "root_conversation_id": root_conversation,
            "tool": tool,
        })
    _write(home, lines)


def main():
    real_stdout = sys.stdout
    sys.stdout = io.StringIO()  # nothing imported below may add to the hook's answer
    try:
        record(sys.stdin.buffer.read(STDIN_MAX_BYTES + 1))
    except SystemExit:
        pass  # a relative ENGRAM_HOME: _hooklib has printed its own line
    except BaseException as exc:  # noqa: BLE001 - the hook never raises
        why = str(exc) if isinstance(exc, _Refused) else type(exc).__name__
        try:
            sys.stderr.write(f"engram model record: not written ({why})\n")
        except OSError:
            pass
    finally:
        sys.stdout = real_stdout
    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
