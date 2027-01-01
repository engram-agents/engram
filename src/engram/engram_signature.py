"""engram_signature -- the lineage-transparent signature line (engram-alpha#3450).

One function, ``build_signature``, shared by the ``engram_sign`` MCP tool
(``server.py``) and the ``tools/engram-sign.py`` CLI. It emits ONE predictable
line that an agent appends to every external communication:

    <emoji> <Full Name> . <marketing name> (<model id>) . ENGRAM <version> . <human>'s agent . <site>

(the separator is U+00B7 MIDDLE DOT). When the harness reports no marketing
name, the middle part is just ``<model id>``. When the deployed build is
tagged and clean, the version renders as ``ENGRAM <version> (<tag>)``, one tag
chosen from the stamp's ``alpha_tag`` list (see ``_shown_tag``).
The final ``<site>`` segment is the project website (default ``PROJECT_SITE``),
so a reader of an externally posted signature can find where to get ENGRAM; it
is omitted when ``signature_site`` is set to the empty string. ``<human>`` is
the optional config key ``primary_user_display`` when present (a non-blank
string, stripped; a present-but-broken value REFUSES, no fallback), else
``primary_user`` (engram-alpha#5023).

Every field is read mechanically, none is typed from memory, and an unreadable
field is a REFUSAL naming the field and how to fix it -- never a placeholder
(house rule: a default that hides a failed read is forbidden). Read-only; no
network; no writes.

Field sources:
  emoji / name / human / lineage  <data_dir>/config.json:
                                  signature_emoji, display_name, primary_user,
                                  self_lineage; the human segment is
                                  primary_user_display when present, else
                                  primary_user
  site                            config.json signature_site, else PROJECT_SITE
  model                           the session transcript: newest JSONL row with
                                  attachment.type == "model"
                                  (attachment.identity.modelId + marketingName);
                                  fallback: newest row with message.model
                                  (id only).  Codex rollout (#3922): the newest
                                  top-level type == "turn_context" record's
                                  payload.model (id only; no nested model key
                                  is read).  Claude + Codex evidence in one
                                  transcript refuses ("mixed-harness").
                                  This is a TURN claim: the newest turn record
                                  of the bound transcript, not a statement
                                  about the whole session (true of the Claude
                                  path too).
  family check                    engram_core.model_id_to_lineage(model id)
                                  must equal self_lineage
  version                         <plugin root>/plugin.json "version"; plus
                                  alpha_tag from <data_dir>/.deployed-version

Transcript discovery: the session id is the ``session_id`` argument, else
``CLAUDE_CODE_SESSION_ID``, else ``CLAUDE_SESSION_ID``, else
``ANTHROPIC_SESSION_ID`` in the environment; its marker is
``<data_dir>/sessions/<id>.json``. With no id the tool REFUSES
(``session_marker``). MEASURED (2026-10-06, two seats, Claude Code 2.1.289 and
2.1.291, Linux): the harness sets ``CLAUDE_CODE_SESSION_ID`` in the Bash tool
environment AND in the live MCP server process, so the env read inside
``build_signature`` identifies the calling session on both paths. The older
names are read as fallbacks for harnesses that use them. There is no
marker-guessing fallback (e.g. "newest marker"): with two overlapping sessions
a guess signs the wrong caller with the other session's model, a confidently
wrong line on the one field this tool exists to make trustworthy.

Plugin root: ``CLAUDE_PLUGIN_ROOT`` when set, else the nearest parent of this
file holding BOTH ``plugin.json`` and ``server.py`` (never a fixed
``parents[N]``: the plugin build flattens the source layout, see CLAUDE.md).
A source checkout has no ``plugin.json``, so it refuses -- accepted.

Trust model: the transcript is a local file the user can edit, so the signature
is DECLARED provenance, not attestation or cryptographic proof.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field as _dc_field
from pathlib import Path

SEP = " · "

# --- The model-id printer (#5319): ONE rule for any model id the gate, or the seat-side id list, prints from a
# transcript.  Standard library only (re, hashlib): it ships at the model gate hook's own tier and the hook adds no
# import of its own to reach it.  The text a reader sees is the stripped id when it fits the charset and the length
# bound, else a short sha placeholder: path separators, spaces, newlines, control characters and anything over 120
# characters never reach a message.
_DISPLAYABLE_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,120}$")
# A raw id shown beside its stripped form may differ only by the gate's trailing suffix; its bracket content must
# pass the same charset, or the raw is omitted.
# At most one plain ASCII space may sit before the bracket: any other whitespace (newline, tab, U+2028, NBSP) would
# reach the text output and could split a row, so such a raw is omitted.
# The bracket content is length-bounded as well (at most 40 characters), so a raw id is at most 120 + 1 + 42 long.
# (Only tools/model_ids_seen.py prints a raw form; the gate prints the stripped id alone.)
_RAW_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,120} ?\[[A-Za-z0-9._:@-]{0,40}\]$")


def displayable(stripped_id: str) -> bool:
    """True only if the stripped id fits the model-id charset and length bound.

    That rules out path separators, spaces, control characters and anything longer than 120 characters.  It does not
    rule out a dotted non-model string such as a host name, which fits the charset and can still print.  Keeps
    ``fullmatch``: with ``match`` the ``$`` would accept a trailing newline.
    """
    return bool(_DISPLAYABLE_RE.fullmatch(stripped_id))


def placeholder(stripped_id: str) -> str:
    h = hashlib.sha256(stripped_id.encode("utf-8", "replace")).hexdigest()[:12]
    return f"<withheld id sha256:{h}>"


# The clause a text appends when it printed the placeholder instead of the id (#5333; same words as #5331).
NOT_SHOWN = ("The id is outside the allowed form (characters or length) and is not shown; do not add a row "
             "for it.")


def strip_model_id(model_id: str) -> str:
    """The id as the gates judge it: surrounding whitespace and one trailing ``[...]`` suffix removed."""
    return re.sub(r"\[[^\]]*\]\s*$", "", model_id.strip()).strip()


def shown_model_id(model_id: str) -> tuple[str, bool]:
    """``(text, raw)``: what a gate text prints for ``model_id`` (the printer rule of #5319 C3, shared by the
    write gate and the prompt hook so they cannot drift, #5333).

    The bracket suffix is never printed.  The stripped id prints as it is only if it is ``displayable``, else
    as its ``placeholder`` (``raw`` False); a text that printed the placeholder appends ``NOT_SHOWN``.
    """
    sid = strip_model_id(model_id)
    if displayable(sid):
        return sid, True
    return placeholder(sid), False


def shown_lineage(lineage: str) -> str:
    """What a gate text prints in the family slot for ``lineage`` (#5333, part of #5319).

    ``lineage`` as it is if it is ``displayable``, else its ``placeholder``.  Display-time only: the gates still
    compare and map the raw lineage, so a long suffix cannot change a decision, only what is printed.
    """
    return lineage if displayable(lineage) else placeholder(lineage)


# The project's own public address. A constant is honest here: it is identical
# for every install and shipped by the project, so it is not a per-seat fact and
# not a read that can fail.
#
# Optional config override ``signature_site`` in config.json. CONTRACT:
#   - key ABSENT            -> PROJECT_SITE (a true optional: the default is the
#                              project's address, not a hidden failed read)
#   - non-empty string      -> that string, verbatim after .strip()
#   - "" / whitespace only  -> segment OMITTED; the line ends at "<user>'s agent"
#   - any non-string type   -> REFUSE (field="signature_site"). House rule: a
#     wrong-type value is an unreadable field, not an absent one. This
#     deliberately differs from the config reads in #4232 (wrong-type as
#     absent); do not "fix" it toward #4232.
PROJECT_SITE = "engram-agents.org"

# Optional config key ``primary_user_display`` in config.json (engram-alpha#5023):
# the human's name as it appears in the line's "<human>'s agent" segment.
# ``primary_user`` is also the baton pool marker (tools/baton_gate.py,
# tools/baton.py) and cannot be edited for wording, so the signature has its own
# key.  CONTRACT:
#   - key ABSENT                  -> the segment is primary_user (line unchanged)
#   - non-blank string            -> that string, verbatim after .strip()
#   - "" / whitespace / non-string (incl. null) -> REFUSE
#     (field="primary_user_display").  No fallback to primary_user: a key someone
#     set but got wrong is a configuration error, and a silent fallback would
#     hide it from the one place that shows it.
# primary_user stays REQUIRED.  Nothing else reads the new key.


@dataclass
class SignatureResult:
    ok: bool
    line: str | None = None
    field: str | None = None
    reason: str | None = None
    parts: dict = _dc_field(default_factory=dict)


class _Refusal(Exception):
    def __init__(self, field_name: str, reason: str, code: str | None = None,
                 model_id: str | None = None):
        super().__init__(reason)
        self.field = field_name
        self.reason = reason
        # Machine-readable kind, set only where a caller other than the signature
        # (the #4596 detector) must tell refusals apart: "mixed_harness",
        # "unmapped_model", "no_model_row", "no_usable_model".  None elsewhere.
        self.code = code
        # The offending id of an "unmapped_model" refusal, so the #4596 gate can tell which provider
        # it belongs to; None elsewhere.
        self.model_id = model_id


# ---------------------------------------------------------------- config

def _read_config(data_dir: Path) -> dict:
    path = data_dir / "config.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise _Refusal("config", f"cannot read {path}: {e}")
    if not isinstance(cfg, dict):
        raise _Refusal("config", f"{path} is not a JSON object")
    return cfg


def _cfg_str(cfg: dict, key: str, data_dir: Path) -> str:
    v = cfg.get(key)
    if not isinstance(v, str) or not v.strip():
        raise _Refusal(
            key, f"{key} is missing or empty: set {key} in "
                 f"{data_dir / 'config.json'}")
    return v.strip()


def _cfg_site(cfg: dict, data_dir: Path) -> str:
    """The site segment ("" = omitted). See the PROJECT_SITE contract."""
    if "signature_site" not in cfg:
        return PROJECT_SITE
    v = cfg["signature_site"]
    if not isinstance(v, str):
        raise _Refusal(
            "signature_site",
            f"signature_site in {data_dir / 'config.json'} must be a string "
            f"(or removed), found {type(v).__name__}")
    return v.strip()


def _cfg_human_display(cfg: dict, data_dir: Path) -> str | None:
    """The optional primary_user_display (None = key absent). See its contract."""
    if "primary_user_display" not in cfg:
        return None
    v = cfg["primary_user_display"]
    if not isinstance(v, str) or not v.strip():
        raise _Refusal(
            "primary_user_display",
            f"primary_user_display in {data_dir / 'config.json'} must be a "
            f"non-blank string (or removed), found "
            f"{'a blank string' if isinstance(v, str) else type(v).__name__}")
    return v.strip()


# ------------------------------------------------------------ transcript

def _load_marker(path: Path) -> dict | None:
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return m if isinstance(m, dict) else None


_SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                "ANTHROPIC_SESSION_ID")


def _resolve_session_id(session_id: str | None) -> str:
    """payload/arg id, else the first non-blank env name in ``_SESSION_ENV``.
    No id is a refusal: a marker without the id is not an identity."""
    for cand in (session_id, *(os.environ.get(n) for n in _SESSION_ENV)):
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    raise _Refusal(
        "session_marker",
        "no session id: pass session_id (MCP payload / --session-id) or run "
        "where the harness sets CLAUDE_CODE_SESSION_ID")


def _find_marker(data_dir: Path, session_id: str | None) -> dict:
    sdir = data_dir / "sessions"
    sid = _resolve_session_id(session_id)
    if "/" in sid or "\\" in sid or sid in (".", ".."):
        raise _Refusal("session_marker", f"invalid session_id {sid!r}")
    marker = _load_marker(sdir / f"{sid}.json")
    if marker is None:
        raise _Refusal(
            "session_marker",
            f"no readable session marker {sdir / (sid + '.json')}: pass a "
            "session_id whose marker exists")
    return marker


def _has_claude_source(rows: list) -> bool:
    """True when any row is a Claude model source (the two shapes the Claude
    path reads): an attachment model row with a non-blank ``identity.modelId``,
    or a ``message.model`` starting ``claude-``."""
    for r in rows:
        att = r.get("attachment")
        if isinstance(att, dict) and att.get("type") == "model":
            ident = att.get("identity")
            mid = ident.get("modelId") if isinstance(ident, dict) else None
            if isinstance(mid, str) and mid.strip():
                return True
        msg = r.get("message")
        mid = msg.get("model") if isinstance(msg, dict) else None
        if isinstance(mid, str) and mid.strip().startswith("claude-"):
            return True
    return False


def _lineage_of(model_id: str) -> str:
    import engram_core as core
    return core.model_id_to_lineage(model_id)


def _read_model(transcript: Path) -> tuple[str, str | None]:
    """(model_id, marketing_name|None) for the bound transcript.

    Claude transcripts: the newest model attachment row, else the newest
    assistant ``message.model`` (marketing name None).  Codex rollouts (#3922):
    the newest top-level ``type == "turn_context"`` record's ``payload.model``
    (marketing name None); ONLY that key is read -- never
    ``payload.collaboration_mode.settings.model`` or any other nested ``model``
    -- and a newest turn_context record with no usable model REFUSES rather
    than falling back to an older turn.  A transcript holding BOTH a Claude
    source and a Codex turn_context refuses ("mixed-harness"); no format is
    preferred.

    This is a TURN claim, not a session claim: the evidence is the newest turn
    record of the bound transcript (a pre-existing property of the Claude path
    too -- the newest attachment/assistant row), not a statement that the whole
    session ran on that model.  The transcript is a user-editable local file;
    the result is declared provenance, not attestation.
    """
    try:
        raw = transcript.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        raise _Refusal("transcript", f"cannot read transcript {transcript}: {e}")
    return _model_from_rows(_parse_rows(raw.splitlines()), transcript)


def _parse_rows(lines) -> list:
    """The JSON-object rows among ``lines``; a malformed line or a non-object is skipped."""
    rows = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict):
            rows.append(r)
    return rows


def _model_from_rows(rows: list, transcript) -> tuple[str, str | None]:
    """The row-level model rules, over already-parsed rows (shared by ``_read_model``,
    which reads the whole file, and ``read_model_tail``, which reads a window).
    ``transcript`` is only the name used in refusal messages.  See ``_read_model``
    for the precedence rules; raises ``_Refusal`` exactly as it always has."""
    turns = [r for r in rows if r.get("type") == "turn_context"]
    if turns:
        if _has_claude_source(rows):
            raise _Refusal(
                "model",
                f"transcript {transcript} holds both Claude model evidence and "
                "Codex turn_context records (mixed-harness): cannot determine "
                "the running model, refusing rather than ranking the sources",
                code="mixed_harness")
        payload = turns[-1].get("payload")
        mid = payload.get("model") if isinstance(payload, dict) else None
        if isinstance(mid, str) and mid.strip():
            return mid.strip(), None
        raise _Refusal(
            "model",
            f"the newest turn_context record in {transcript} has no usable "
            "payload.model (missing, non-string or blank): refusing rather "
            "than falling back to an older turn or a nested model key",
            code="no_usable_model")
    # Primary: harness model attachment (id + marketing name).
    for r in reversed(rows):
        att = r.get("attachment")
        if isinstance(att, dict) and att.get("type") == "model":
            ident = att.get("identity")
            mid = ident.get("modelId") if isinstance(ident, dict) else None
            if isinstance(mid, str) and mid.strip():
                name = ident.get("marketingName")
                name = name.strip() if isinstance(name, str) else ""
                return mid.strip(), (name or None)
    # Fallback: newest assistant row's message.model (id only).  Walk newest to
    # oldest and skip ONLY a non-string, blank or exactly "<synthetic>" (the
    # harness's own placeholder) model; the first remaining id is the running
    # model and decides.  An unmapped real id refuses -- an older row never
    # signs for a model that is no longer running.  The attachment pass above
    # does not skip: that row is the harness's own identity statement, so a
    # synthetic id there would be a real anomaly worth refusing.
    saw_assistant = False
    for r in reversed(rows):
        msg = r.get("message")
        if isinstance(msg, dict) and "model" in msg:
            saw_assistant = True
        mid = msg.get("model") if isinstance(msg, dict) else None
        if not isinstance(mid, str):
            continue
        mid = mid.strip()
        if not mid or mid == "<synthetic>":
            continue
        if mid.startswith("claude-") or _lineage_of(mid):
            return mid, None
        raise _Refusal(
            "model",
            f"the newest assistant row with a usable model id in {transcript} "
            f"has model id {mid!r}, "
            "which does not map to a lineage: refusing rather than signing "
            "with an older row's model", code="unmapped_model", model_id=mid)
    if saw_assistant:
        raise _Refusal(
            "model",
            f"every assistant row in {transcript} has a placeholder, blank or "
            "non-string model (no usable model id): cannot determine the "
            "running model", code="no_usable_model")
    raise _Refusal(
        "model",
        f"transcript {transcript} has neither a model attachment row nor an "
        "assistant row with message.model: cannot determine the running model",
        code="no_model_row")


# ------------------------------------------------------- bounded tail read

@dataclass
class TailResult:
    """``read_model_tail``'s answer: ``reason is None`` means ``model_id`` is the
    running model of the newest turn in the window (``marketing_name`` or None);
    otherwise ``reason`` is the UNKNOWN reason (the #4596 closed set):
    ``transcript_not_found``, ``transcript_unreadable``, ``no_model_row``,
    ``window_exceeded``, ``unmapped_model`` or ``mixed_harness``.  For ``unmapped_model``
    (and only that reason) ``model_id`` carries the offending id, so a caller can tell which
    provider it belongs to."""
    model_id: str | None = None
    marketing_name: str | None = None
    reason: str | None = None


def read_model_tail(transcript, max_bytes: int) -> TailResult:
    """``_read_model`` over at most ``max_bytes`` taken from the END of the file (#4596).

    Same row rules (``_model_from_rows``), different window.  When the read starts
    past offset 0 the first, partial line is discarded; a malformed line is
    skipped as always.  A window with no complete line, or whose rows carry no
    model while the file is larger than the window, is ``window_exceeded`` (a
    newest entry larger than the bound lands here): never an older row's id, and
    never a guess.  Never raises.  Opens non-blocking and refuses anything that is
    not a regular file, so a FIFO cannot hang a hook."""
    # #4635: the one bounded read shared with the calling-entry scan (``_read_window_sized``), so a
    # hardening fix to the open / regular-file check / chunked read / partial-line drop reaches both.
    data, truncated, reason, _size = _read_window_sized(transcript, max(0, int(max_bytes)))
    if reason is not None:
        return TailResult(reason=reason)
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        return TailResult(reason="window_exceeded" if truncated else "no_model_row")
    try:
        model_id, name = _model_from_rows(_parse_rows(text.splitlines()), transcript)
    except _Refusal as r:
        code = r.code
        if code in ("no_model_row", "no_usable_model"):
            code = "window_exceeded" if truncated else "no_model_row"
        elif code not in ("mixed_harness", "unmapped_model"):
            code = "internal_error"  # a refusal this reader does not recognise (or one with no code)
        return TailResult(model_id=r.model_id if code == "unmapped_model" else None, reason=code)
    return TailResult(model_id=model_id, marketing_name=name)


# ----------------------------------------------- the calling entry (#4596)

CALL_WINDOW_BYTES = 262144  # the tail window both the calling-row scan and its fallback read


def _read_window(transcript) -> tuple:
    """(data, truncated, reason): the last ``CALL_WINDOW_BYTES`` of ``transcript``, opened non-blocking
    and refused unless a regular file (a FIFO cannot hang a hook).  When ``truncated`` the first, partial
    line is already dropped.  ``reason`` is ``transcript_not_found`` / ``transcript_unreadable`` or None."""
    return _read_window_sized(transcript)[:3]


def _read_window_sized(transcript, window=CALL_WINDOW_BYTES) -> tuple:
    """``_read_window`` plus the file size the read saw (None when the read failed): (data, truncated,
    reason, size).  The size is the poll loop's own, for the #5081 fallback log."""
    import errno
    import stat
    try:
        fd = os.open(os.fspath(transcript), os.O_RDONLY | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return b"", False, "transcript_not_found", None
    except OSError:
        return b"", False, "transcript_unreadable", None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return b"", False, "transcript_unreadable", None
        size = st.st_size
        start = max(0, size - window)
        os.lseek(fd, start, os.SEEK_SET)
        chunks, left = [], size - start
        while left > 0:
            b = os.read(fd, min(left, 1 << 20))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        data = b"".join(chunks)
    except OSError as e:
        return b"", False, ("transcript_not_found" if e.errno == errno.ENOENT else "transcript_unreadable"), None
    finally:
        os.close(fd)
    truncated = start > 0
    if truncated:
        nl = data.find(b"\n")
        data = b"" if nl < 0 else data[nl + 1:]
    return data, truncated, None, size


def _calling_row_model(data: bytes, needle: bytes, tool_use_id: str):
    """(found, model_id_or_None): the newest assistant row in ``data`` holding a ``tool_use`` block whose id
    is ``tool_use_id``.  Bytes prefilter first (``needle`` is the id's bytes); only a matching line is parsed.
    ``model_id`` is None when that row carries no usable ``message.model`` (missing, blank, or the harness
    placeholder ``<synthetic>``)."""
    for line in reversed(data.split(b"\n")):
        if needle not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") if isinstance(row, dict) else None
        if not isinstance(msg, dict) or (row.get("type") != "assistant" and msg.get("role") != "assistant"):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        if not any(isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") == tool_use_id
                   for b in content):
            continue
        mid = msg.get("model")
        mid = mid.strip() if isinstance(mid, str) else ""
        return True, (mid if mid and mid != "<synthetic>" else None)
    return False, None


def model_of_call(transcript_path, tool_use_id, budget_s, step_s, agent_id=None, session_id=None,
                  stats=None) -> tuple:
    """``(model_id | None, source, reason | None)``: the model that made one tool call (#4596).

    The harness starts a PreToolUse hook before the calling assistant row reaches the transcript, so a
    single read never sees it.  This polls every ``step_s`` seconds, for up to ``budget_s``, a seek-bounded
    read of the last ``CALL_WINDOW_BYTES`` for the assistant row holding a ``tool_use`` block with id
    ``tool_use_id`` (the id's bytes first, then parse only that line) and returns its ``message.model`` with
    source ``calling_entry``.  The scan always runs at least once.

    * A found row with no usable model returns ``(None, "calling_entry", "no_model_row")`` at once: waiting
      would not change it.
    * On budget expiry it falls back to the newest model row of the same window (``read_model_tail``) with
      source ``fallback_newest_row``: that is the PREVIOUS reply's model, not this call's.  A fallback that
      finds no model row after a poll reports ``budget_expired_no_row``.  An unmapped id is returned WITH its
      id and reason ``unmapped_model``.
    * A calling row larger than the window cannot be found by the scan; it ends in the fallback.
    * A missing or unreadable transcript returns at once (the fallback would say the same).
    * A helper-agent (sub-agent) call (``agent_id`` is a non-empty string, or any non-None non-string, which
      is invalid): the transcript read is the helper's own, ``<dirname(transcript_path)>/<session_id>/
      subagents/agent-<agent_id>.jsonl`` (``transcript_path`` and ``session_id`` are the PARENT's, as the
      harness sends them), never the parent's file: same poll, budget and fallback, the fallback's newest
      row taken from that file.  Its extra reason codes: ``subagent_id_invalid`` (an id that is not a string,
      or holds ``/``, ``\\``, NUL or ``..``; ``session_id`` empty or absent too), ``subagent_transcript_missing``,
      ``subagent_transcript_unreadable``.
    * Never raises: every failure is a reason code (the closed set of ``read_model_tail``, plus
      ``transcript_path_missing``, ``budget_expired_no_row``, ``internal_error`` and the three above).
    * ``stats`` (optional dict, #5081): filled with ``polls`` (window reads in the poll loop, 0 when it
      never ran) and, after at least one successful read, ``size_at_expiry`` (the file size the LAST poll
      read saw).  Diagnostics only: the return value never depends on it; anything but a dict is ignored."""
    try:
        return _model_of_call(transcript_path, tool_use_id, budget_s, step_s, agent_id, session_id,
                              stats if isinstance(stats, dict) else None)
    except Exception:  # noqa: BLE001
        return None, "fallback_newest_row", "internal_error"


def _bad_id(v) -> bool:
    return (not isinstance(v, str) or not v or "/" in v or "\\" in v or "\x00" in v or ".." in v)


def _subagent_transcript(transcript_path, agent_id, session_id):
    """``(path | None, reason | None)``: the helper agent's own transcript, built only from the parent's
    ``transcript_path`` directory and the two payload ids (each checked for a path separator, NUL, ``..``)."""
    if _bad_id(agent_id) or _bad_id(session_id):
        return None, "subagent_id_invalid"
    return (Path(os.fspath(transcript_path)).parent / session_id / "subagents" / f"agent-{agent_id}.jsonl"), None


_SUBAGENT_CODES = {"transcript_not_found": "subagent_transcript_missing",
                   "transcript_unreadable": "subagent_transcript_unreadable"}


def _model_of_call(transcript_path, tool_use_id, budget_s, step_s, agent_id=None, session_id=None,
                   stats=None) -> tuple:
    fb = "fallback_newest_row"
    if stats is None:
        stats = {}
    stats["polls"] = 0
    if isinstance(transcript_path, str):
        if not transcript_path.strip():
            return None, fb, "transcript_path_missing"
    elif not isinstance(transcript_path, os.PathLike):
        return None, fb, "transcript_path_missing"
    helper = agent_id is not None and agent_id != ""
    if helper:
        transcript_path, bad = _subagent_transcript(transcript_path, agent_id, session_id)
        if bad:
            return None, fb, bad
    try:
        budget = max(0.0, float(budget_s))
    except (TypeError, ValueError):
        budget = 0.0
    try:
        step = max(0.001, float(step_s))
    except (TypeError, ValueError):
        step = 0.02
    polled = False
    if isinstance(tool_use_id, str) and tool_use_id:
        needle = tool_use_id.encode("utf-8", errors="replace")
        deadline = time.monotonic() + budget
        while True:
            data, _truncated, reason, size = _read_window_sized(transcript_path)
            stats["polls"] += 1
            if size is not None:
                stats["size_at_expiry"] = size
            if reason is not None:
                return None, fb, (_SUBAGENT_CODES.get(reason, reason) if helper else reason)
            found, mid = _calling_row_model(data, needle, tool_use_id)
            if found:
                return (mid, "calling_entry", None) if mid else (None, "calling_entry", "no_model_row")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(step, remaining))
        polled = True
    res = read_model_tail(transcript_path, CALL_WINDOW_BYTES)
    if res.reason is None:
        return res.model_id, fb, None
    if res.reason == "unmapped_model":
        return res.model_id, fb, "unmapped_model"
    if res.reason == "no_model_row" and polled:
        return None, fb, "budget_expired_no_row"
    return None, fb, (_SUBAGENT_CODES.get(res.reason, res.reason) if helper else res.reason)


def classify_fallback(transcript_path, tool_use_id, size_at_expiry, window=CALL_WINDOW_BYTES) -> str:
    """Offline (#5081 step b): why the calling row of a logged ``fallback_newest_row`` was not found.

    Reads the whole transcript as it is NOW and places the newest assistant row holding a ``tool_use`` block
    with id ``tool_use_id`` (the row the scan answers with, r17) against ``size_at_expiry``, the size the
    poll loop last saw:

    * ``late``: the row starts at or after ``size_at_expiry``; it was not in the file yet.
    * ``in_flight``: it starts before and its JSON text ends after; the line was partial at expiry.
    * ``out_of_window``: it starts at or before ``size_at_expiry - window`` (window start > 0): the scan
      drops the line holding the window's first byte (r16), so the row was not read.
    * ``missed``: complete and inside the window at expiry, and still not found: read it by hand.
    * ``absent``: no such row in the file now (a line still partial NOW fails to parse and reads as absent
      too); ``unreadable``: the file cannot be read.

    Never used by the gate at write time."""
    try:
        data = Path(os.fspath(transcript_path)).read_bytes()
    except (OSError, TypeError, ValueError):
        return "unreadable"
    needle = str(tool_use_id).encode("utf-8", errors="replace")
    found, offset = None, 0
    for text in data.split(b"\n"):
        if needle in text and _calling_row_model(text, needle, tool_use_id)[0]:
            found = (offset, offset + len(text))  # the newest match wins (r17)
        offset += len(text) + 1
    if found is None:
        return "absent"
    start, end = found
    if start >= size_at_expiry:
        return "late"
    if end > size_at_expiry:
        return "in_flight"
    if size_at_expiry - window > 0 and start <= size_at_expiry - window:
        return "out_of_window"
    return "missed"


# --------------------------------------------------------------- version

# Inline copy, not an import: this is a stdlib-only leaf module that server.py and the tools import, so it
# cannot depend on a sibling helper. Pinned identical to every other copy by tests/test_bounded_sibling_lookups_3983.py.
def _bounded_parents(here):
    """Directories to search for a sibling runtime file: `here`'s own directory
    up to and INCLUDING its own tree root, nearest first, never above it (#3983).
    The tree root is the nearest ancestor holding engram_core.py (the plugin root
    installed, src/engram/ in a source checkout; an essential-tier file, so every
    build ships it).  server.py is no marker: viz/server.py exists.  With no
    engram_core.py above, only the own directory and its parent are searched
    (the conservative case).  An unreadable directory is skipped
    (never taken for the root), so the walk still ends at the first readable root."""
    chain = []
    for d in here.parents:
        chain.append(d)
        try:
            if (d / "engram_core.py").exists():
                return chain
        except OSError:
            continue  # unreadable: not a root we can see; keep climbing
    return chain[:2]


def _find_plugin_root() -> Path:
    env = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for d in _bounded_parents(here):
        try:
            if (d / "plugin.json").is_file() and (d / "server.py").is_file():
                return d
        except OSError:
            continue
    raise _Refusal(
        "version",
        f"no plugin root found walking up from {here} (looked for a directory "
        "holding plugin.json and server.py): set CLAUDE_PLUGIN_ROOT")


def _read_plugin_version(plugin_root: Path) -> str:
    path = plugin_root / "plugin.json"
    try:
        v = json.loads(path.read_text(encoding="utf-8")).get("version")
    except Exception as e:
        raise _Refusal("version", f"cannot read ENGRAM version from {path}: {e}")
    if not isinstance(v, str) or not v.strip():
        raise _Refusal("version", f"{path} has no non-empty \"version\"")
    return v.strip()


_RELEASE_TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)(?:-rc([0-9]+))?")


def _shown_tag(recorded: str) -> str | None:
    """The one tag to show from the stamp's ``alpha_tag`` value.

    The installer records every deployable tag on the commit, comma-joined, and
    the sentinel ``none`` for an untagged build (#5247). Order of preference:
    the highest final release ``vX.Y.Z``, else the highest candidate
    ``vX.Y.Z-rcN`` (both compared as numbers), else the first tag listed.
    """
    tags = [t for t in (p.strip() for p in recorded.split(","))
            if t and t != "none"]
    releases = []
    for t in tags:
        m = _RELEASE_TAG.fullmatch(t)
        if m:
            x, y, z, rc = m.groups()
            releases.append(((rc is None, int(x), int(y), int(z), int(rc or 0)), t))
    if releases:
        return max(releases)[1]
    return tags[0] if tags else None


def _alpha_tag(data_dir: Path) -> str | None:
    """The deploy tag, only when the stamp says the build was clean.

    A missing/unreadable ``.deployed-version`` is NOT a refusal: it is the
    deploy stamp, absent on a never-stamped install, and the plugin version
    alone is the identity -- a true optional, not a failed read of a required
    field.
    """
    try:
        text = (data_dir / ".deployed-version").read_text(encoding="utf-8")
    except OSError:
        return None
    kv = {}
    for ln in text.splitlines():
        k, sep, v = ln.partition("=")
        if sep and k.strip():
            kv[k.strip()] = v.strip()
    if kv.get("alpha_dirty") == "clean":
        return _shown_tag(kv.get("alpha_tag", ""))
    return None


# ------------------------------------------------------------------ main

def build_signature(data_dir: Path, session_id: str | None = None,
                    plugin_root: Path | None = None) -> SignatureResult:
    """Build the signature line, or refuse naming the field to fix."""
    data_dir = Path(data_dir)
    try:
        cfg = _read_config(data_dir)
        emoji = _cfg_str(cfg, "signature_emoji", data_dir)
        name = _cfg_str(cfg, "display_name", data_dir)
        # Read order: ... primary_user, then primary_user_display, then
        # self_lineage -- if two fields are broken, the earlier one refuses first.
        primary_user = _cfg_str(cfg, "primary_user", data_dir)
        display = _cfg_human_display(cfg, data_dir)
        human = display if display is not None else primary_user
        lineage = _cfg_str(cfg, "self_lineage", data_dir)
        site = _cfg_site(cfg, data_dir)

        marker = _find_marker(data_dir, session_id)
        tp = marker.get("transcript_path")
        if not isinstance(tp, str) or not tp.strip():
            raise _Refusal(
                "transcript_path",
                f"session marker for {marker.get('session_id')!r} has no "
                "transcript_path: the SessionStart hook did not record it")
        model_id, marketing = _read_model(Path(tp))

        import engram_core as core
        measured = core.model_id_to_lineage(model_id)
        if not measured:
            raise _Refusal(
                "model_family",
                f"model id {model_id} does not map to a provider:family lineage")
        if measured != lineage:
            raise _Refusal(
                "model_family",
                f"running model {model_id} is family {measured} but "
                f"self_lineage is {lineage}: a seat under a foreign family "
                "must not sign (model-identity gate)")

        root = Path(plugin_root) if plugin_root is not None else _find_plugin_root()
        try:
            version = _read_plugin_version(root)
        except _Refusal:
            raise
        except Exception as e:
            raise _Refusal("version", f"cannot read ENGRAM version: {e}")
        tag = _alpha_tag(data_dir)
    except _Refusal as r:
        return SignatureResult(ok=False, field=r.field, reason=r.reason)
    except Exception as e:  # never let an unforeseen read become a line
        return SignatureResult(ok=False, field="unknown", reason=str(e))

    model_part = f"{marketing} ({model_id})" if marketing else model_id
    ver_part = f"ENGRAM {version}" + (f" ({tag})" if tag else "")
    segs = [f"{emoji} {name}", model_part, ver_part, f"{human}'s agent"]
    if site:
        segs.append(site)
    line = SEP.join(segs)
    return SignatureResult(ok=True, line=line, parts={
        "emoji": emoji, "display_name": name, "model_id": model_id,
        "marketing_name": marketing, "family": measured,
        "version": version, "alpha_tag": tag, "primary_user": primary_user,
        "human": human, "site": site,
    })
