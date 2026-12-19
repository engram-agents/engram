#!/usr/bin/env python3
"""PreToolUse hook: block ENGRAM writes made by a model of the wrong family (#4596).

Design principle: the harness detects and code writes the text, so a session running on the wrong model
never speaks in the agent's voice.  Every message below is a fixed text filled by code.

hooks.json starts this hook only for the ENGRAM WRITE tools (a generated matcher, both prefixes
``mcp__engram__`` and ``mcp__plugin_engram_engram__``; see ``tools/gen_model_gate_write_tools.py``), so a read
tool or any other tool never pays for it.  The hook still checks the name against the same generated list
(``model_gate_write_tools.json``) and lets any other tool through silently.

Decision, in order (the PreToolUse payload carries ``tool_name``, ``tool_use_id``, ``transcript_path``):

  1. ``self_lineage`` from ``$ENGRAM_HOME/config.json``.  No config, or ``self_lineage`` absent or empty:
     DORMANT, allow, no output.  Config unreadable or not JSON: allow, NEVER SILENT (``config_unreadable``).
     ``self_lineage`` present but malformed: allow, NEVER SILENT (``self_lineage_malformed``).
  2. The model of THIS call: ``engram_signature.model_of_call`` polls the transcript (the harness starts
     this hook before the calling row is written) for ``BUDGET_S`` seconds every ``STEP_S``; on expiry it
     falls back to the newest model row, which is the PREVIOUS reply's model.  The family comes from
     ``engram_core.model_id_to_lineage`` (the one table; this file holds none).
  3. From the calling entry: MATCH allow silently; MISMATCH deny (text 2.1, "This call").
  4. From the fallback: MATCH allow, never silent (``fallback_newest_row``); MISMATCH deny (text 2.1,
     "The previous reply in this session").
  5. UNKNOWN.  An id the table does not map, judged by the provider ``engram_trust._parse_model_id`` reports
     and by the family word of ``self_lineage`` as a ``-``-separated token of the id:
       a. the parsed provider is known and is not self's provider: DENY (a family word such as ``flash``
          can be shared across providers);
       b. same provider and the family token is present: allow, never silent (``unmapped_model``);
       c. provider not recognised and the family token is present (rule U): allow, never silent
          (``unmapped_model``) only when the id's first ``-`` token is one of the seat's own first tokens;
          otherwise DENY with the branch-(c) text (three remedies, fixed order);
       d. the family token is absent: DENY with the same branch-(c) text (three remedies, fixed order);
          branch (a) keeps the relaunch / ``self_lineage`` text, because the parser already knows the id is
          another vendor's, so a table row cannot be the fix.
     Texts (#5319): the ``unmapped_model`` notice names the id, says the table has no row for it and names
     the remedy (a reviewed row in ``_NON_CLAUDE_MODEL_TABLE``); every deny adds its branch's own reason beside
     its remedy.  Any id (or fragment of one) a text prints goes through ``engram_signature``'s one printer
     rule: the bracket-stripped id if it fits ``[A-Za-z0-9._:@-]{1,120}``, else a sha placeholder.
     ``mixed_harness``: DENY.  Every other code (``no_model_row``, ``transcript_path_missing``,
     ``transcript_not_found``, ``transcript_unreadable``, ``window_exceeded``, ``budget_expired_no_row``,
     ``internal_error``): allow, NEVER SILENT, text 2.2 with the code.

An import failure of the helpers (round 3) is not silent either: ``gate_import_failed``, text 2.2, printed with
the standard library only, plus the stderr line, exit 0.  Dormancy still wins when it can be decided without
the failed import: a config that the standard library reads, with ``self_lineage`` absent or empty, stays silent.

Helper agents (round 2, R2.1-R2.3): a payload with a non-empty ``agent_id`` is a call made by a sub-agent.  The
model is read from THAT helper's own transcript (``engram_signature.model_of_call(..., agent_id=, session_id=)``:
``<dirname(transcript_path)>/<session_id>/subagents/agent-<agent_id>.jsonl``), never the parent's, with the
same poll, budget, fallback and unmapped rules.  Extra allow-never-silent codes: ``subagent_id_invalid``,
``subagent_transcript_missing``, ``subagent_transcript_unreadable``.  A deny names the helper (``agent_type``,
``agent_id``) and says the main session's own model is not affected.

"Allow, never silent" is an ``additionalContext`` block with no permission decision, so the harness's own
permission flow still applies.  A deny is ``permissionDecision: deny`` with the text as its reason.  The hook
always exits 0.

Not covered (said in the PR): writes that reach the graph outside the MCP tools (sleep and nap scripts, CLI
tools, direct database tools); harnesses other than Claude Code.
"""
import json
import os
import re
import sys
import time

_this_dir = os.path.dirname(os.path.abspath(__file__))
if _this_dir not in sys.path:
    sys.path.insert(0, _this_dir)

BUDGET_S = 1.0
STEP_S = 0.02
STDIN_MAX_BYTES = 1 << 20
FALLBACK_LOG_KEEP_DAYS = 14  # #5081 step (b): day files of the fallback log kept, today included
WRITE_TOOLS_FILE = "model_gate_write_tools.json"
_DEFAULT_PREFIXES = ("mcp__engram__", "mcp__plugin_engram_engram__")

try:
    import _model_gatelib as _gate
    from _hooklib import emit_context as _emit_context, engram_home_or_exit as _engram_home_or_exit
    from _harness import detect_harness, get_harness_budgets
    _IMPORT_ERROR = None
except (Exception, SystemExit) as _exc:  # noqa: BLE001 - `_hooklib` exits (SystemExit) at import on a relative ENGRAM_HOME; main() reports it on stderr and still exits 0
    _IMPORT_ERROR = type(_exc).__name__

# Filled by _load_runtime() on first use: a dormant seat and a read tool never pay for the engram_core import.
_core = None
model_of_call = None
_parse_model_id = None
_trust = None   # the ``engram_trust`` module: branch (c) reads its ``_NON_CLAUDE_MODEL_TABLE`` at call time
_sig = None     # the ``engram_signature`` module: the one printer rule for any model id a text names (#5319)


# ------------------------------------------------------------------ fixed texts

_SOURCE_CALL = "This call"
_SOURCE_PREVIOUS = "The previous reply in this session"


_OWN_TOKEN_CAP = 8   # at most this many of the seat's own first tokens are named in a branch-(c) reason (#5319 L7)
# Byte-copy of ``engram_signature.NOT_SHOWN`` (``_sig`` loads lazily, so no alias at import; a test pins equality).
_NOT_SHOWN = ("The id is outside the allowed form (characters or length) and is not shown; do not add a row for it.")


def _strip_id(model_id):
    """The id as the gate judges it: surrounding whitespace and one trailing ``[...]`` suffix removed."""
    return _sig.strip_model_id(model_id)


def _shown(model_id):
    """``(text, raw)``: what a gate text prints for ``model_id`` (#5319 C3).  Delegates to the one shared
    printer, ``engram_signature.shown_model_id``, so this hook and the prompt hook cannot drift (#5333)."""
    return _sig.shown_model_id(model_id)


def _remedy(self_lineage, home):
    return (f"Nothing was written. To continue: relaunch the session on a `{self_lineage}` model. If the "
            f"change of model family is deliberate, that is the human's decision: change `self_lineage` "
            f"in `{home}/config.json`. Reading memory still works.")


def _own_suffix_row(model_id, lineage, self_lineage):
    """The table-row remedy sentence (plus a trailing space) when ``lineage`` is the seat's own family plus a suffix, else "" (#5335)."""
    lp, _, lf = lineage.partition(":")
    sp, _, sf = self_lineage.partition(":")
    if lp != sp or not lf.startswith(sf + "-"):
        return ""
    shown, raw = _shown(model_id)
    # Row sentence then the not-shown clause is intended: the same pairing _deny_unmapped_own_text uses (the seat is told not to add a row for an id that is not shown).
    return (f"If `{shown}` is your own vendor's `{self_lineage}` model with a suffix the gate does not know yet, "
            f"add its exact id to the model table (`_NON_CLAUDE_MODEL_TABLE` in `engram_trust.py`, a reviewed "
            f"change)." + ("" if raw else f" {_NOT_SHOWN}") + " ")


def _deny_text(source, model_id, lineage, self_lineage, home, helper=None):
    row = _own_suffix_row(model_id, lineage, self_lineage)
    model_id = _shown(model_id)[0]
    lineage = _sig.shown_lineage(lineage)   # print-site bound (#5333); `row` above used the raw lineage
    if helper:
        return (f"ENGRAM write blocked by the model-family gate. {_helper_lead(source, helper)} running on "
                f"model `{model_id}` (family `{lineage}`); this ENGRAM memory is locked to `{self_lineage}`. "
                + row + _helper_remedy(self_lineage))
    return (f"ENGRAM write blocked by the model-family gate. {source} came from model `{model_id}` "
            f"(family `{lineage}`); this ENGRAM memory is locked to `{self_lineage}`. "
            + row + _remedy(self_lineage, home))


def _deny_unmapped_text(source, model_id, self_lineage, home, helper=None, reason=""):
    """Branch (a) deny.  ``reason`` is the branch's own sentence (#5319 C2), set beside the unchanged remedy."""
    model_id = _shown(model_id)[0]
    reason = f"{reason} " if reason else ""
    if helper:
        return (f"ENGRAM write blocked by the model-family gate. {_helper_lead(source, helper)} running on "
                f"model `{model_id}`, which the gate does not recognise as family `{self_lineage}`. {reason}"
                + _helper_remedy(self_lineage))
    return (f"ENGRAM write blocked by the model-family gate. {source} came from model `{model_id}`, "
            f"which the gate does not recognise as family `{self_lineage}`. {reason}" + _remedy(self_lineage, home))


def _deny_unmapped_own_text(source, model_id, self_lineage, home, helper=None, reason=""):
    """Branch (c) and (d) deny: the branch's own reason, relaunch / agent definition, then a table row, then the
    human's decision.  A placeholder id gets one more clause: no row can be added for an id that is not shown."""
    model_id, raw = _shown(model_id)
    reason = f"{reason} " if reason else ""
    table_row = (f"If `{model_id}` is your own vendor's `{self_lineage}` model and the gate does not know it "
                 f"yet, add its exact id to the model table (`_NON_CLAUDE_MODEL_TABLE` in `engram_trust.py`, "
                 f"a reviewed change)." + ("" if raw else f" {_NOT_SHOWN}"))
    if helper:
        return (f"ENGRAM write blocked by the model-family gate. {_helper_lead(source, helper)} running on "
                f"model `{model_id}`, which the gate does not recognise as family `{self_lineage}`. {reason}"
                f"Nothing was written. The main session's own model is not affected by this block. To let this "
                f"helper write, its agent definition must run on a `{self_lineage}` model. {table_row} "
                f"Changing `self_lineage` is the human's decision.")
    return (f"ENGRAM write blocked by the model-family gate. {source} came from model `{model_id}`, which "
            f"the gate does not recognise as family `{self_lineage}`. {reason}Nothing was written. To continue: "
            f"relaunch the session on a `{self_lineage}` model. {table_row} If the change of model family "
            f"is deliberate, that is the human's decision: change `self_lineage` in `{home}/config.json`. "
            f"Reading memory still works.")


def _helper_shown(v):
    """What a helper deny text prints for ``agent_type`` or ``agent_id`` (#5334): the one printer for the pair.
    Both come from the harness payload.  A non-str value is checked first and goes to the placeholder branch
    (``placeholder(str(v))``, so a dict or list cannot reach ``displayable``'s regex and the call cannot crash).
    A str prints as it is only if it fits ``engram_signature``'s charset and length bound, else as the sha
    placeholder.  No bracket strip (``_strip_id`` is model-id normalization only).  The path-safety check on
    ``agent_id`` is separate and unchanged: ``engram_signature._bad_id``."""
    if not isinstance(v, str):
        return _sig.placeholder(str(v))
    return v if _sig.displayable(v) else _sig.placeholder(v)


def _helper_lead(source, helper):
    """The subject of a helper-agent (sub-agent) deny: names the HELPER, so the parent session does not
    read the text as its own model being wrong.  ``helper`` is ``(agent_type, agent_id)``."""
    agent_type, agent_id = helper
    who = f"helper agent (`{_helper_shown(agent_type)}`, id `{_helper_shown(agent_id)}`)"
    return f"This call came from a {who}" if source == _SOURCE_CALL else f"The previous reply of a {who}"


def _helper_remedy(self_lineage):
    return ("Nothing was written. The main session's own model is not affected by this block. To let this "
            f"helper write, its agent definition must run on a `{self_lineage}` model; that is the human's "
            "decision.")


def _deny_mixed_text(self_lineage, home):
    return ("ENGRAM write blocked by the model-family gate. The transcript of this session mixes Claude and "
            f"Codex model records, so the gate cannot tell which model made this call; this ENGRAM memory is "
            f"locked to `{self_lineage}`. " + _remedy(self_lineage, home))


def _unverified_text(code):
    return (f"ENGRAM model-family gate: this write went through UNVERIFIED (`{code}`): the gate could not "
            f"confirm which model made the call.")


def _unmapped_notice_text(source, model_id, self_lineage, helper=None):
    """The ``unmapped_model`` notice (#5319 C1): the model WAS read; the table has no row for it.  Same lead as
    the denies (the source text, or the helper's lead).  The code-only ``_unverified_text`` is unchanged."""
    model_id, raw = _shown(model_id)
    lead = (f"{_helper_lead(source, helper)} running on model" if helper else f"{source} came from model")
    return (f"ENGRAM model-family gate: this write went through UNVERIFIED (`unmapped_model`): {lead} "
            f"`{model_id}`, which is not in the model table, so the gate cannot map it to a family; it was "
            f"allowed because the id's name fits this seat's `{self_lineage}`. If it is your own vendor's "
            f"model, the remedy is a reviewed row for its exact id in `_NON_CLAUDE_MODEL_TABLE` "
            f"(`engram_trust.py`)." + ("" if raw else f" {_NOT_SHOWN}"))


def _deny(text):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": text}}


def _unverified(code, text=None):
    """Allow, but say so.  The notice is rendered by the bounded renderer (trailer first, notice whole), as in
    engram-model-gate-prompt.py; the notice is far under the head budget, so it is never cut.  ``text`` replaces
    the code-only sentence (only the ``unmapped_model`` notice, which has an id to name)."""
    budget = get_harness_budgets(detect_harness())["budget"]
    block = _emit_context(text if text is not None else _unverified_text(code), [], budget=budget, target=budget)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": block}}


# --------------------------------------------------------------- fallback log (#5081 step b)

_FALLBACK_LOG_HEADER = ("ENGRAM model-family gate fallback log (#5081 step b): one line per write allowed with the "
                        "fallback_newest_row notice, with the transcript size the poll loop last saw. A diagnostics "
                        "side channel, not the record of the write; nothing reads it at write time. Kept "
                        f"{FALLBACK_LOG_KEEP_DAYS} days. This line is the one with the key 'header'; when two "
                        "sessions create the day file at once it may not be the first line.")
_DAY_FILE_RE = re.compile(r"\Afallbacks-(\d{8})\.jsonl\Z")


def _now():
    return time.time()


def _log_fallback(home, payload, stats, helper):
    """Append one line to ``<home>/logs/fallbacks-YYYYMMDD.jsonl`` (UTC day).  The writer that creates the
    day file (O_EXCL) writes the header; a second session racing it can append its row between the create and
    the header, so readers find the header by its ``header`` key, never by position.  Never raises: any failure
    (no directory, read-only, disk full) skips the line and leaves the gate's result as it is.  The write is
    synchronous, so a hung filesystem would add its latency to the hook (named residual)."""
    try:
        now = _now()
        day = time.strftime("%Y%m%d", time.gmtime(now))
        tpath = payload.get("transcript_path")
        if helper is not None:
            base = f"agent-{helper[1]}.jsonl"
        else:
            base = os.path.basename(str(tpath)) if tpath else ""
        row = {"t": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z",
               "id": payload.get("tool_use_id"), "size_at_expiry": stats.get("size_at_expiry"),
               "budget_s": BUDGET_S, "polls": stats.get("polls"), "transcript": base}
        if helper is not None:
            row["session_id"] = payload.get("session_id")
        from engram_regular_io import append_regular_line  # on sys.path: _load_runtime ran before this
        logs = os.path.join(os.fspath(home), "logs")
        os.makedirs(logs, exist_ok=True)
        path = os.path.join(logs, f"fallbacks-{day}.jsonl")
        try:  # O_EXCL: exactly one writer creates the day file and writes its header (two sessions may race)
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
        except FileExistsError:
            pass
        else:
            append_regular_line(path, json.dumps({"header": _FALLBACK_LOG_HEADER}))
            _prune_fallback_logs(logs, now)
        append_regular_line(path, json.dumps(row))
    except Exception:  # noqa: BLE001 - a side channel never changes the decision
        pass


def _prune_fallback_logs(logs, now):
    """Delete day files older than ``FALLBACK_LOG_KEEP_DAYS`` days (today counts as one).  Runs only on the
    write that creates a new day file; only ``fallbacks-YYYYMMDD.jsonl`` names are touched."""
    oldest = time.strftime("%Y%m%d", time.gmtime(now - (FALLBACK_LOG_KEEP_DAYS - 1) * 86400))
    for name in os.listdir(logs):
        m = _DAY_FILE_RE.match(name)
        if m and m.group(1) < oldest:
            try:
                os.unlink(os.path.join(logs, name))
            except OSError:
                pass


# --------------------------------------------------------------- tool list

def _load_write_tools():
    """``(prefixes, set_of_bare_names)`` from the generated list, or ``(prefixes, None)`` when it cannot be
    found or read: then every call that reached the hook is gated (the matcher already chose it)."""
    try:
        d = _gate.find_dir(__file__, WRITE_TOOLS_FILE)
        if d is None:
            return _DEFAULT_PREFIXES, None
        with open(os.path.join(d, WRITE_TOOLS_FILE), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        prefixes = tuple(p for p in data.get("prefixes", ()) if isinstance(p, str)) or _DEFAULT_PREFIXES
        names = {n for n in data.get("write_tools", ()) if isinstance(n, str)}
        return prefixes, (names or None)
    except Exception:  # noqa: BLE001
        return _DEFAULT_PREFIXES, None


def _is_write_tool(tool_name):
    """False only when ``tool_name`` is known NOT to be an ENGRAM write tool."""
    if not isinstance(tool_name, str):
        return True  # cannot tell: gate it (the matcher chose this call)
    prefixes, names = _load_write_tools()
    if names is None:
        return True
    for p in prefixes:
        if tool_name.startswith(p):
            return tool_name[len(p):] in names
    return False


# ---------------------------------------------------------------- runtime

def _load_runtime():
    """Import ``engram_core`` and ``engram_signature``; True when both are usable (cached)."""
    global _core, model_of_call, _parse_model_id, _trust, _sig
    if _core is not None:
        return True
    d = _gate.find_dir(__file__, "engram_core.py", "engram_signature.py")
    if d is None:
        return False
    if d not in sys.path:
        sys.path.insert(0, d)
    import engram_core
    import engram_signature
    from engram_signature import model_of_call as _moc
    import engram_trust
    from engram_trust import _parse_model_id as _pmi
    _core = engram_core
    _trust = engram_trust
    _sig = engram_signature
    _parse_model_id = _pmi
    if model_of_call is None:  # (a test may have replaced it)
        model_of_call = _moc
    return True


# --------------------------------------------------------------- decision

def _own_first_tokens(self_lineage):
    """The first ``-`` tokens that count as the seat's own: those of the table keys whose value maps to
    ``self_lineage``, the seat's provider, and ``claude`` for an Anthropic seat.  Never empty."""
    self_provider = self_lineage.partition(":")[0]
    own = {self_provider}
    if self_provider == "anthropic":
        own.add("claude")
    for key, (prov, fam, _ver) in _trust._NON_CLAUDE_MODEL_TABLE.items():
        if f"{prov}:{fam}" == self_lineage:
            own.add(key.split("-")[0])
    return own


def _own_tokens_clause(self_lineage):
    """The seat's own first tokens for a branch-(c) reason: sorted, at most ``_OWN_TOKEN_CAP`` named (each
    through the printer rule), the rest counted."""
    toks = sorted(_own_first_tokens(self_lineage))
    shown = ", ".join(f"`{_shown(t)[0]}`" for t in toks[:_OWN_TOKEN_CAP])
    return shown + (f", and {len(toks) - _OWN_TOKEN_CAP} more" if len(toks) > _OWN_TOKEN_CAP else "")


def _unmapped(model_id, source_text, self_lineage, home, helper=None):
    """Branches a-d of the unmapped-id rule (after ``model_id_to_lineage`` returned "").

    a. provider known and not the seat's provider: DENY with ``_deny_unmapped_text`` (relaunch /
       ``self_lineage``; no table-row sentence, since the id is known to be another vendor's).
    d. the family token (``self_family`` split on ``-``) is absent from the id's ``-`` tokens: DENY with the
       branch-(c) text (``_deny_unmapped_own_text``: the same three remedies as (c)).
    b. provider is the seat's and the family token is present: allow with the notice ``unmapped_model``.
    c. provider EMPTY and the family token present (rule U): allow with the notice only when the id's first
       ``-`` token is one of the seat's own first tokens (``_own_first_tokens``: table keys of this lineage,
       the provider, ``claude`` for anthropic); otherwise DENY with the branch-(c) text (``_deny_unmapped_own_text``).

    NAMED RESIDUAL: an id whose first token is itself one of the seat's own first tokens passes with the
    notice, e.g. ``gpt-neox-20b`` on ``openai:gpt`` (narrow, never silent; pinned by a test).  Accepted loud
    false denies: an own-vendor id with a prefix the table has never seen (``ds-v5-flash``, a bare
    ``opus-6``, ``o5-mini``); the remedy is a table row.

    The gate is an identity backstop against an accidental launch on another model family, never a security
    boundary against a process that can write the transcript.
    """
    mid = re.sub(r"\[[^\]]*\]\s*$", "", model_id.strip()).strip()
    provider = (_parse_model_id(mid).get("provider") or "")
    self_provider, _, self_family = self_lineage.partition(":")
    if provider and provider != self_provider:                    # a
        reason = (f"The id's provider is `{_shown(provider)[0]}`, not this seat's provider "
                  f"`{self_provider}`.")
        return _deny(_deny_unmapped_text(source_text, model_id, self_lineage, home, helper, reason))
    fam, toks = self_family.split("-"), mid.split("-")
    if any(toks[i:i + len(fam)] == fam for i in range(len(toks) - len(fam) + 1)):  # b, c
        if provider or toks[0] in _own_first_tokens(self_lineage):
            return _unverified("unmapped_model",
                               _unmapped_notice_text(source_text, model_id, self_lineage, helper))
        reason = (f"The id's first token `{_shown(toks[0])[0]}` is not one of this seat's own first tokens "
                  f"({_own_tokens_clause(self_lineage)}).")
        return _deny(_deny_unmapped_own_text(source_text, model_id, self_lineage, home, helper, reason))   # c, foreign
    reason = f"The family word `{_shown(self_family)[0]}` is not a token of the id."
    return _deny(_deny_unmapped_own_text(source_text, model_id, self_lineage, home, helper, reason))   # d: remedy text as c


def _decide(payload, home):
    if not _is_write_tool(payload.get("tool_name")):
        return None
    state, self_lineage = _gate.config_state(home)
    if state == _gate.DORMANT:
        return None
    if state != _gate.OK:
        return _unverified(state)
    if not _load_runtime():
        return _unverified("internal_error")
    tpath, tid = payload.get("transcript_path"), payload.get("tool_use_id")
    agent_id = payload.get("agent_id")
    helper = None
    stats = {}
    if agent_id is None or agent_id == "":
        mid, source, reason = model_of_call(tpath, tid, BUDGET_S, STEP_S, stats=stats)
    else:  # a helper agent's call: its own transcript, never the parent's (R2.1)
        at = payload.get("agent_type")
        helper = (at if isinstance(at, str) and at.strip() else "unknown", agent_id)
        mid, source, reason = model_of_call(tpath, tid, BUDGET_S, STEP_S, agent_id=agent_id,
                                            session_id=payload.get("session_id"), stats=stats)
    source_text = _SOURCE_CALL if source == "calling_entry" else _SOURCE_PREVIOUS
    if reason == "mixed_harness":
        return _deny(_deny_mixed_text(self_lineage, home))
    if mid and reason in (None, "unmapped_model"):
        lineage = _core.model_id_to_lineage(mid)
        if not lineage:
            return _unmapped(mid, source_text, self_lineage, home, helper)
        if lineage != self_lineage:
            return _deny(_deny_text(source_text, mid, lineage, self_lineage, home, helper))
        if source == "calling_entry":
            return None
        _log_fallback(home, payload, stats, helper)
        return _unverified("fallback_newest_row")
    return _unverified(reason or "internal_error")


def decide(payload, home):
    """The hook's output object for one PreToolUse payload (None = allow, no output).  Never raises: an
    error after the gate is known to be set up becomes an allow that says ``internal_error``."""
    try:
        return _decide(payload if isinstance(payload, dict) else {}, home)
    except Exception:  # noqa: BLE001
        return _unverified("internal_error")


def _stdlib_dormant():
    """True only when ``config.json`` in the layer's ENGRAM home can be read with the standard library alone AND
    ``self_lineage`` is absent, null or blank.  Used only when an import failed.  The home comes from
    ``_hooklib.engram_home`` (a separate module from the one that failed; it refuses a relative value), imported
    here on its own: if that import fails (it also exits, ``SystemExit``, on a relative home), or the home is
    refused, nothing is judged and the answer is False.
    Same rule as ``_model_gatelib.config_state``'s dormant states, nothing else counts as dormant."""
    try:
        from _hooklib import engram_home as _home_of
        home = str(_home_of())
        try:
            with open(os.path.join(home, "config.json"), "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (FileNotFoundError, NotADirectoryError):
            return True
        if not isinstance(cfg, dict):
            return False
        val = cfg.get("self_lineage")
        return val is None or (isinstance(val, str) and not val.strip())
    except (Exception, SystemExit):  # noqa: BLE001 - importing `_hooklib` exits on a relative home; never dormant
        return False


# This path runs because a helper import (possibly `_hooklib`) failed, so it cannot use the bounded renderer;
# its length is pinned by a test instead (tests/test_model_gate_4596.py, K2).
_IMPORT_FAILED_TEXT = (
    "ENGRAM model-family gate: this write went through UNVERIFIED (`gate_import_failed`): the gate's own "
    "helper modules failed to import, so it could not check which model made the call. Tell the human: the "
    "ENGRAM plugin install may be broken.")


def _emit_import_failure(skip_dormancy=False):
    """An import failure is never silent (code ``gate_import_failed``), unless the gate is dormant.  Standard
    library plus `_hooklib.engram_home` (imported on its own): it must not depend on the import that failed.  The text is the constant ``_IMPORT_FAILED_TEXT``.
    ``skip_dormancy``: the failed import was a refusal (``SystemExit``), so the home is known to be refused and
    the answer is "not dormant" without a second `_hooklib` import, which would print the refusal line again."""
    try:
        if not skip_dormancy and _stdlib_dormant():
            return
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                            "additionalContext": _IMPORT_FAILED_TEXT}}) + "\n")
    except Exception:  # noqa: BLE001 - a hook never raises
        pass


def main():
    try:
        raw = sys.stdin.read(STDIN_MAX_BYTES)
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:  # noqa: BLE001
        payload = {}
    if _IMPORT_ERROR:
        # A SystemExit is `_hooklib`'s refusal of a relative ENGRAM_HOME: it already wrote its one stderr line,
        # which names the value (the #3863 rule), so this hook adds no line of its own and does not re-import
        # `_hooklib` to ask about dormancy (that would print the refusal again).  Any other failure: own line.
        # On this path the shipped server routes refuse to start (pinned by tests/test_model_gate_4596.py
        # ::test_r7_a_direct_server_start_on_a_relative_engram_home_refuses_non_zero_and_serves_nothing and the
        # launcher cell in test_launchers_relative_engram_home_3863.py); the notice is printed anyway because a
        # server started with its own environment could still be live (Kepler 27718, Borges's PR amendment).
        refused = _IMPORT_ERROR == "SystemExit"
        if not refused:
            sys.stderr.write("engram model-gate: helper import failed (%s); the gate did not run\n" % _IMPORT_ERROR)
        _emit_import_failure(skip_dormancy=refused)
        return 0
    try:
        res = decide(payload, _engram_home_or_exit())
        if res is not None:
            sys.stdout.write(json.dumps(res) + "\n")
    except Exception:  # noqa: BLE001 - a hook never raises
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
