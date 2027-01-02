"""The bodies and registries of the fourteen in-place-update and edge tools (#5437, unit S-4.1 of #2652) and of
the six focus tools that write (#5449, unit S-4.2; flag `engramd.focus_via_owner`), and of the node-creating tools
(unit S-4.3 of #2652; flag `engramd.creates_via_owner`; `engram_ask`, `engram_goal_tension`,
`engram_add_conjecture`, `engram_contradict`, `engram_add_axiom`, `engram_add_definition`,
`engram_add_goal`, `engram_derive`, `engram_add_trust_signal`, `engram_add_person`,
`engram_add_cornerstone`, `engram_add_task`, `engram_report_feeling`, `engram_add_observation` and
`engram_add_lesson` so far).

The decorated wrappers stay in `server.py` with the same name, signature and docstring. Each calls `run_body` here
(flag `engramd.updates_via_owner` OFF, the default) or asks the engramd owner to run it (flag ON). The owner calls
the same `run_body` on a write `LentConnection`, inside one transaction, so both arms run the same statements.

Around the bodies, this module holds what the owner path needs and nothing else may restate:

  * RETRY_CLASSES / READ_TOOLS: what a committed-but-unverified reply tells the agent (`failure_reply`).
  * REPLY_FIELDS: one class per reply field. `scalar` is stored in the write ledger (ids, numbers, enums,
    timestamps); `echo` is refilled from the call's own params; `store_read` is read from the store after the
    commit, and read again on replay. `minimal_form` builds the stored form and `render` builds the reply from
    it, for the fresh answer and the replay alike.
  * POST_COMMIT_TOOLS / `run_post_commit`: the cache rebuilds and the enactment reset, run after the commit.

This module must import NEITHER `server` NOR `fastmcp`: the owner imports it lazily.
"""
import hashlib
import json
import logging
import re
import sqlite3
import time
import unicodedata

import engram_core as core
import engram_cornerstone as _cornerstone_mod
import engram_derive as _derive_mod
import engram_epistemic as _epistemic_mod
import engram_focus as _focus_mod
import engram_ids as _ids
import engram_observation as _observation_mod
import engram_recall_summaries as _summaries_mod
import engram_tasks as _tasks_mod
import engram_trust as _trust_mod
from engram_tool_reads import _parse_payload
from engramd_ledger import CREATE_WRITE_OPS, FOCUS_WRITE_OPS, SUMMARIES_WRITE_OP, TOOL_WRITE_OPS
from tools.recall_summary_validator import validate_summary_entry

_LOG = logging.getLogger("engramd_owner")

#: The fourteen tools.
TOOL_WRITES = TOOL_WRITE_OPS
#: The six focus tools.
FOCUS_WRITES = FOCUS_WRITE_OPS
#: The node-creating tools. Each takes, beside its payload, the block with the vector the server computed.
CREATE_WRITES = CREATE_WRITE_OPS
#: The `engramd` key that moves the recall-summaries tool into the owner: its own, so a seat that has another flag ON
#: is not switched over by an upgrade.
SUMMARIES_FLAG_KEY = "summaries_via_owner"
#: The `engramd` key that moves the SINGLE observation tool into the owner: its own, default off. The batch tool
#: (`engram_add_observation_batch`) keeps the direct path whatever this says.
OBSERVATION_FLAG_KEY = "observation_single_via_owner"
#: The `engramd` key that moves the BATCH observation tool into the owner: its own, default off, independent of the
#: single tool's key in both directions. The batch writes each item through the op of the single tool, but this key
#: alone decides whether it does.
OBSERVATION_BATCH_FLAG_KEY = "observation_batch_via_owner"
#: The reply key that holds the id each create hands out.
CREATED_ID_KEYS = {"engram_ask": "question_id", "engram_goal_tension": "tension_id",
                   "engram_add_conjecture": "conjecture_id", "engram_contradict": "contradiction_id",
                   "engram_add_axiom": "axiom_id",
                   "engram_add_definition": "definition_id", "engram_add_goal": "goal_id",
                   "engram_derive": "derivation_id",
                   "engram_add_trust_signal": "trust_signal_id", "engram_add_person": "person_id",
                   "engram_add_cornerstone": "cornerstone_id", "engram_add_task": "task_id",
                   "engram_report_feeling": "feeling_id", "engram_add_observation": "observation_id",
                   "engram_add_lesson": "lesson_id"}
#: Per tool, the reply keys that name ids the call MENTIONS beside the one it creates, which the create's read-back
#: follows too (an evidence row, a prediction row). Mentioned, not new: an `evidence_id` can be an old row.
MENTIONED_ID_KEYS: dict = {"engram_add_observation": ("evidence_id", "prediction_id")}
#: The key of a blocked derive's unblock targets in the body's reply; the owner moves it out of the reply.
REFUSAL_TARGETS_KEY = _derive_mod._REFUSAL_TARGETS_KEY

_DEACTIVATE_GOAL_FIELDS = frozenset({"goal_id", "reason"})
_ACTIVATE_GOAL_FIELDS = frozenset({"goal_id", "reason"})
_UPDATE_PERSON_FIELDS = frozenset({"node_id", "updates", "reason"})
_ADD_SPECIAL_MOMENT_FIELDS = frozenset({"person_id", "description", "node_id"})
_SET_TRUST_TIER_FIELDS = frozenset({"target_pn", "tier", "justification_obs_id", "primary_user_approval_obtained"})
_SET_PERSON_LINEAGE_FIELDS = frozenset({"target_pn", "model_id"})
_LINK_ABOUT_FIELDS = frozenset({"node_id", "person_id"})
_REMOVE_EDGE_FIELDS = frozenset({"source_id", "target_id", "relation"})
_ADD_EDGE_FIELDS = frozenset({"source_id", "target_id", "relation"})
_RETYPE_EDGE_FIELDS = frozenset({"source_id", "target_id", "relation", "new_relation", "reason"})
_LESSON_REGISTER_INCIDENT_FIELDS = frozenset({"lesson_id", "incident_id", "note"})
_UPDATE_LESSON_FIELDS = frozenset({"node_id", "updates", "reason", "bypass_prose_check"})
_REGISTER_EXEMPLAR_FIELDS = frozenset({"target_id", "exemplar_id", "note"})
_UPDATE_TASK_FIELDS = frozenset({"task_id", "new_status", "note"})
_FOCUS_FIELDS = frozenset({"node_ids", "reason"})
_UNFOCUS_FIELDS = frozenset({"node_ids"})
_FOCUS_SAVE_FIELDS = frozenset({"name", "description", "overwrite"})
_FOCUS_LOAD_FIELDS = frozenset({"name", "if_active"})
_FOCUS_SWAP_FIELDS = frozenset({"save_as", "load", "description"})
_FOCUS_DELETE_SET_FIELDS = frozenset({"name"})
_ASK_FIELDS = frozenset({"question", "context_ids", "category", "lacks", "bears_on"})
_GOAL_TENSION_FIELDS = frozenset({"goal_id_a", "goal_id_b", "description", "analysis"})
_ADD_CONJECTURE_FIELDS = frozenset({
    "claim", "basis", "initial_confidence", "context_ids", "recall_summary", "recall_keywords"})
_CONTRADICT_FIELDS = frozenset({"node_id_a", "node_id_b", "description", "root_cause"})
_ADD_AXIOM_FIELDS = frozenset({"claim", "basis", "context_ids"})
_ADD_DEFINITION_FIELDS = frozenset({"term", "definition", "context_ids", "recall_summary", "recall_keywords"})
_ADD_GOAL_FIELDS = frozenset({"claim", "motivation", "context_ids"})
_DERIVE_FIELDS = frozenset({
    "claim", "supporting_ids", "logical_chain", "reasoning_type", "derivation_mode", "context_ids", "use_stale",
    "use_contested", "warrant", "recall_summary", "recall_keywords"})
_ADD_TRUST_SIGNAL_FIELDS = frozenset({
    "subject_pn", "source_obs_id", "kind", "polarity", "weight", "claim"})
_ADD_PERSON_FIELDS = frozenset({
    # Required
    "name",
    # Typed relational fields (shared human + agent; mutable-with-trace)
    "relation", "pronouns", "aliases", "location_contact",
    # Accepted at creation, but NOT mutable-with-trace via engram_update_person
    # (alpha#1825 — one gate for trust_tier). Internal-circle tiers are
    # refused here too; see engram_add_person's capability text.
    "trust_tier",
    # Agent-specific identity fields (immutable)
    "lineage", "architecture", "first_session_date",
    # Immutable identity
    "birthday",
    # Structural flags
    "context_ids", "is_self",
    # Deprecated alias for relation (accepted, flagged in response)
    "role",
})
_SUMMARY_ENTRY_KEYS = frozenset({"node_id", "recall_summary", "recall_keywords"})
_SUMMARY_FIELD_NAMES = frozenset({"entry", "node_id", "recall_summary", "recall_keywords"})
_KEY_NAME_CAP = 64


_ADD_CORNERSTONE_FIELDS = frozenset({
    "tag", "title", "new_frame",
    "prior_frame", "triggering_experience", "supporting_ids", "generalized_by",
})
_ADD_TASK_FIELDS = frozenset({"description", "goal_id", "implements_ids", "parent_task_id", "scope"})
_ADD_LESSON_FIELDS = frozenset({
    "claim", "incident_ids", "scaffolding_nudge", "logical_chain",
    "reasoning_type", "context_ids", "situation_pattern", "bypass_prose_check",
    "prevention_type", "tripwire_priority", "recall_summary", "recall_keywords",
    "generalized_by",
})
_REPORT_FEELING_FIELDS = frozenset({
    "reported_state", "trigger", "categorical_tag",
    "intensity_hint", "context_ids",
})

#: The keys of the `server_facts` block of `engram_report_feeling`: what the server read about its own process.
_SERVER_FACT_KEYS = frozenset({"nudge_source", *_tasks_mod._FINGERPRINT_KEYS})
_GIT_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SESSION_ID_MAX_CHARS = 256
_TURN_MAX = 2 ** 63 - 1  # the largest integer a column holds


def server_facts_ok(facts) -> bool:
    """True when `facts` is the closed `server_facts` block. This checks type, length and vocabulary, NOT truth:
    nothing security-relevant may gate on the block."""
    if not isinstance(facts, dict) or set(facts) != _SERVER_FACT_KEYS:
        return False
    source = facts["nudge_source"]
    if not (isinstance(source, str) and (source == "voluntary" or source in core.FEELING_NUDGE_SOURCES)):
        return False
    for key in ("ctx_claude_md_sha", "ctx_skill_md_sha"):
        sha = facts[key]
        if not (sha is None or (isinstance(sha, str) and (sha == "dirty" or _GIT_SHA.fullmatch(sha)))):
            return False
    turn, session, prior = facts["ctx_turn"], facts["ctx_session_id"], facts["ctx_had_prior_summary"]
    return ((turn is None or (type(turn) is int and 0 <= turn <= _TURN_MAX))
            and (session is None or (isinstance(session, str) and len(session) <= _SESSION_ID_MAX_CHARS
                                     and not any(unicodedata.category(char) in ("Cc", "Cs") for char in session)))
            and (prior is None or type(prior) is bool))


# --- the bodies -------------------------------------------------------------------------------------------
# `finish` is applied to a reply where the tool attaches the degraded-store banner (`server` passes
# `_attach_walguard_banner`); the parse and unknown-field refusals are returned without it.


def _checked(payload_json, fields):
    """(params, None), or (None, <the refusal reply>)."""
    params, err = _parse_payload(payload_json)
    if err:
        return None, err
    unknown = set(params.keys()) - fields
    if unknown:
        return None, json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(fields)}"
        })
    return params, None


def _updates_not_a_dict(params):
    """Ensure updates is a dict, not a string or list."""
    if "updates" in params and not isinstance(params["updates"], dict):
        return json.dumps({
            "error": (
                f"'updates' must be a JSON object (dict of field → value), "
                f"got {type(params['updates']).__name__}."
            )
        })
    return None


def engram_deactivate_goal(payload_json, finish):
    params, err = _checked(payload_json, _DEACTIVATE_GOAL_FIELDS)
    if err:
        return err
    return finish(_tasks_mod._deactivate_goal_impl(**params))


def engram_activate_goal(payload_json, finish):
    params, err = _checked(payload_json, _ACTIVATE_GOAL_FIELDS)
    if err:
        return err
    return finish(_tasks_mod._activate_goal_impl(**params))


def engram_update_person(payload_json, finish):
    params, err = _checked(payload_json, _UPDATE_PERSON_FIELDS)
    if err:
        return err
    err = _updates_not_a_dict(params)
    if err:
        return err
    return finish(_trust_mod._update_person_impl(
        node_id=params.get("node_id", ""),
        updates=params.get("updates", {}),
        reason=params.get("reason", ""),
    ))


def engram_add_special_moment(payload_json, finish):
    params, err = _checked(payload_json, _ADD_SPECIAL_MOMENT_FIELDS)
    if err:
        return err
    return finish(_trust_mod._add_special_moment_impl(**params))


def engram_set_trust_tier(payload_json, finish):
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _SET_TRUST_TIER_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_SET_TRUST_TIER_FIELDS - {'primary_user_approval_obtained'})}"
        })
    target_pn = params.get("target_pn", "")
    tier = params.get("tier", "")
    justification_obs_id = params.get("justification_obs_id", "") or ""
    approval_flag = params.get("primary_user_approval_obtained", False)
    return finish(_trust_mod._set_trust_tier_impl(
        target_pn=target_pn,
        tier=tier,
        justification_obs_id=justification_obs_id,
        primary_user_approval_obtained=approval_flag,
    ))


def engram_set_person_lineage(payload_json, finish):
    params, err = _checked(payload_json, _SET_PERSON_LINEAGE_FIELDS)
    if err:
        return err
    return finish(_trust_mod._set_person_lineage_impl(
        target_pn=params.get("target_pn", ""),
        model_id=params.get("model_id", ""),
    ))


def engram_link_about(payload_json, finish):
    params, err = _checked(payload_json, _LINK_ABOUT_FIELDS)
    if err:
        return err
    return finish(_cornerstone_mod._link_about_impl(**params))


def engram_remove_edge(payload_json, finish):
    params, err = _checked(payload_json, _REMOVE_EDGE_FIELDS)
    if err:
        return err
    return finish(_cornerstone_mod._remove_edge_impl(**params))


def engram_add_edge(payload_json, finish):
    params, err = _checked(payload_json, _ADD_EDGE_FIELDS)
    if err:
        return err
    return finish(_cornerstone_mod._add_edge_impl(**params))


def engram_retype_edge(payload_json, finish):
    params, err = _checked(payload_json, _RETYPE_EDGE_FIELDS)
    if err:
        return err
    return finish(_cornerstone_mod._retype_edge_impl(**params))


def engram_lesson_register_incident(payload_json, finish):
    params, err = _checked(payload_json, _LESSON_REGISTER_INCIDENT_FIELDS)
    if err:
        return err

    # Validate required fields using alias field names for backward-compat
    # error messages that callers may depend on.
    if "lesson_id" not in params or not (params.get("lesson_id") or "").strip():
        return json.dumps({"error": "lesson_id is required and cannot be empty."})
    if "incident_id" not in params or not (params.get("incident_id") or "").strip():
        return json.dumps({"error": "incident_id is required and cannot be empty."})

    # Field translation: lesson_id → target_id, incident_id → exemplar_id
    unified_params: dict = {
        "target_id": params["lesson_id"],
        "exemplar_id": params["incident_id"],
    }
    if "note" in params:
        unified_params["note"] = params["note"]

    raw = _epistemic_mod._register_exemplar_impl(**unified_params)
    # Backward-compat: translate "already_exists" → "noop" for lesson callers
    # that depend on the original lesson-tool idempotency contract.
    try:
        result = json.loads(raw)
        if isinstance(result, dict) and result.get("status") == "already_exists":
            result["status"] = "noop"
            result["reason"] = "edge already exists"
            raw = json.dumps(result)
    except (json.JSONDecodeError, TypeError):
        pass
    return finish(raw)


def engram_update_lesson(payload_json, finish):
    params, err = _checked(payload_json, _UPDATE_LESSON_FIELDS)
    if err:
        return err
    err = _updates_not_a_dict(params)
    if err:
        return err
    return finish(_epistemic_mod._update_lesson_impl(
        node_id=params.get("node_id", ""),
        updates=params.get("updates", {}),
        reason=params.get("reason", ""),
        bypass_prose_check=params.get("bypass_prose_check", False),
    ))


def engram_register_exemplar(payload_json, finish):
    params, err = _checked(payload_json, _REGISTER_EXEMPLAR_FIELDS)
    if err:
        return err
    return finish(_epistemic_mod._register_exemplar_impl(**params))


def engram_update_task(payload_json, finish):
    params, err = _checked(payload_json, _UPDATE_TASK_FIELDS)
    if err:
        return err
    return finish(_tasks_mod._update_task_impl(**params))


def _checked_required(payload_json, fields, *required):
    """`_checked`, then the focus tools' required-field refusals, in order."""
    params, err = _checked(payload_json, fields)
    if err:
        return None, err
    for field in required:
        if field not in params:
            return None, json.dumps({"error": f"payload_json must include required field '{field}'"})
    return params, None


def engram_focus(payload_json, finish):
    params, err = _checked_required(payload_json, _FOCUS_FIELDS, "node_ids", "reason")
    if err:
        return err
    return finish(_focus_mod._focus_impl(**params))


def engram_unfocus(payload_json, finish):
    params, err = _checked_required(payload_json, _UNFOCUS_FIELDS, "node_ids")
    if err:
        return err
    return finish(_focus_mod._unfocus_impl(**params))


def engram_focus_save(payload_json, finish):
    params, err = _checked_required(payload_json, _FOCUS_SAVE_FIELDS, "name")
    if err:
        return err
    return finish(_focus_mod._focus_save_impl(**params))


def engram_focus_load(payload_json, finish):
    params, err = _checked_required(payload_json, _FOCUS_LOAD_FIELDS, "name")
    if err:
        return err
    return finish(_focus_mod._focus_load_impl(**params))


def engram_focus_swap(payload_json, finish):
    params, err = _checked_required(payload_json, _FOCUS_SWAP_FIELDS, "save_as")
    if err:
        return err
    return finish(_focus_mod._focus_swap_impl(**params))


def engram_focus_delete_set(payload_json, finish):
    params, err = _checked_required(payload_json, _FOCUS_DELETE_SET_FIELDS, "name")
    if err:
        return err
    return finish(_focus_mod._focus_delete_set_impl(**params))


def engram_ask(payload_json, finish):
    params, err = _checked(payload_json, _ASK_FIELDS)
    if err:
        return err
    return finish(_derive_mod._ask_impl(**params))


def engram_goal_tension(payload_json, finish):
    params, err = _checked(payload_json, _GOAL_TENSION_FIELDS)
    if err:
        return err
    return finish(_epistemic_mod._goal_tension_impl(**params))


def engram_add_conjecture(payload_json, finish):
    params, err = _checked(payload_json, _ADD_CONJECTURE_FIELDS)
    if err:
        return err
    return finish(_epistemic_mod._add_conjecture_impl(**params))


def engram_contradict(payload_json, finish):
    params, err = _checked(payload_json, _CONTRADICT_FIELDS)
    if err:
        return err
    return finish(_derive_mod._contradict_impl(**params))


def engram_add_axiom(payload_json, finish):
    params, err = _checked(payload_json, _ADD_AXIOM_FIELDS)
    if err:
        return err
    return finish(_epistemic_mod._add_axiom_impl(**params))


def engram_add_definition(payload_json, finish):
    params, err = _checked(payload_json, _ADD_DEFINITION_FIELDS)
    if err:
        return err
    return finish(_epistemic_mod._add_definition_impl(**params))


def engram_add_goal(payload_json, finish):
    params, err = _checked(payload_json, _ADD_GOAL_FIELDS)
    if err:
        return err
    return finish(_tasks_mod._add_goal_impl(**params))


def engram_derive(payload_json, finish):
    params, err = _checked(payload_json, _DERIVE_FIELDS)
    if err:
        return err
    return finish(_derive_mod._derive_impl(**params))


def engram_add_trust_signal(payload_json, finish):
    params, err = _checked(payload_json, _ADD_TRUST_SIGNAL_FIELDS)
    if err:
        return err
    return finish(_trust_mod._add_trust_signal_impl(**params))


def engram_add_person(payload_json, finish):
    params, err = _checked(payload_json, _ADD_PERSON_FIELDS)
    if err:
        return err
    # PR #68 fairy round-1 blocker: is_self is the only non-string field, and a
    # JSON-string "false" or "true" is truthy in Python — silently creates a
    # spurious self-anchor. Reject non-bool explicitly before splat.
    if "is_self" in params and not isinstance(params["is_self"], bool):
        return json.dumps({
            "error": "is_self must be a JSON boolean (true/false), not a string or other type."
        })
    return finish(_trust_mod._add_person_impl(**params))


def _encodable(text) -> bool:
    """False for a string SQLite cannot encode (a lone surrogate)."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _one_summary_entry(payload_json) -> dict:
    """The one entry of a recall-summaries write, or a named refusal (`core.PreparedVectorRefused`) that names a key or
    a field and never a value. The owner takes exactly {"summaries": [<one entry>]}: no file path, no `failures`, no
    other key, and an entry of exactly the three known keys."""
    refuse = _summaries_mod.entry_refusal
    try:
        payload = json.loads(payload_json)
    except (ValueError, TypeError, RecursionError):
        raise refuse("invalid_payload") from None
    if not isinstance(payload, dict):
        raise refuse("invalid_payload")
    for key in ("summaries_file", "failures"):
        if key in payload:
            raise refuse("invalid_payload", key)
    for key in sorted(payload, key=str):
        if key != "summaries":
            raise refuse("invalid_payload", str(key)[:_KEY_NAME_CAP])
    summaries = payload.get("summaries")
    if not isinstance(summaries, list) or len(summaries) != 1:
        raise refuse("invalid_payload", "summaries")
    entry = summaries[0]
    if isinstance(entry, dict):
        for key in sorted(set(entry) - _SUMMARY_ENTRY_KEYS, key=str):
            raise refuse("invalid_entry", str(key)[:_KEY_NAME_CAP])
    invalid = validate_summary_entry(entry)
    if invalid is not None:
        field = invalid.get("field")
        raise refuse("invalid_entry", field if field in _SUMMARY_FIELD_NAMES else "entry")
    # The keywords column holds escaped JSON, so a keyword that cannot be encoded does not stop the row; the id and
    # the summary are bound as text and do.
    for field in ("node_id", "recall_summary"):
        if not _encodable(entry[field]):
            raise refuse("invalid_entry", field)
    return entry


def engram_set_recall_summaries(payload_json, finish):
    """One entry, written whole or refused whole. A refusal leaves as an exception, so the owner aborts the
    transaction and writes no ledger row. The vector is the one the server computed and lent to this context: no
    block lent is a refusal, never a vector computed under the owner's lock."""
    entry = _one_summary_entry(payload_json)
    block = core.lent_prepared_embedding()
    if block is None:
        raise _summaries_mod.entry_refusal("no_vector_block")
    conn = core._get_db()
    try:
        item, _warning = _summaries_mod.write_summary_entry(
            conn, entry["node_id"], entry["recall_summary"], entry["recall_keywords"], block=block)
    except _summaries_mod.SummaryEntryRefused as refused:
        raise _summaries_mod.entry_refusal(refused.reason) from None
    conn.commit()
    return finish(json.dumps({"status": "ok", **item}))


def engram_add_cornerstone(payload_json, finish):
    params, err = _checked(payload_json, _ADD_CORNERSTONE_FIELDS)
    if err:
        return err
    return finish(_cornerstone_mod._add_cornerstone_impl(**params))


def engram_add_task(payload_json, finish):
    params, err = _checked(payload_json, _ADD_TASK_FIELDS)
    if err:
        return err
    return finish(_tasks_mod._add_task_impl(**params))


def engram_report_feeling(payload_json, finish, server_facts=None):
    params, err = _checked(payload_json, _REPORT_FEELING_FIELDS)
    if err:
        return err
    return finish(_tasks_mod._report_feeling_impl(**params, server_facts=server_facts))


def engram_add_observation(payload_json, finish):
    """The op of the owner (not a body of the tool): the checks, the fill-in under the lock and the one write. The
    vector blocks of the call are the set the owner lent; a refusal is raised and answered by name."""
    return finish(json.dumps(_observation_mod._observation_op_body(payload_json)))


def engram_add_lesson(payload_json, finish):
    params, err = _checked(payload_json, _ADD_LESSON_FIELDS)
    if err:
        return err
    return finish(_epistemic_mod._add_lesson_impl(**params))


def _filled(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_number(value) -> bool:
    """True when `float(value)`, which the conjecture body applies to its confidence, succeeds."""
    try:
        float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def new_node_fields(tool: str, params: dict) -> "dict | None":
    """The fields of the node `tool` would create that its vector is made from, as `_embedding_text_from_fields`
    takes them; None when the body will refuse the call for want of them."""
    if tool == "engram_ask":
        question = params.get("question")
        if _filled(question):
            return {"node_type": "question", "claim": question}
    if tool == "engram_goal_tension":
        # `analysis` is joined as the body joins it, whatever its type: a number or a bool is stored as text.
        # One goal given twice is refused too, compared as the body compares the two ids (nothing is stripped).
        if (all(_filled(params.get(key)) for key in ("goal_id_a", "goal_id_b", "description"))
                and params["goal_id_a"] != params["goal_id_b"]):
            return {"node_type": "goal_tension",
                    "claim": _epistemic_mod._goal_tension_claim(params["description"], params.get("analysis"))}
    if tool == "engram_add_conjecture":
        # The summary and keywords are normalised by the body's own function: the row holds those, not the typed ones.
        summary, keywords, _, _, error = core._validate_recall_fields(
            params.get("recall_summary"), params.get("recall_keywords"))
        if (_filled(params.get("claim")) and _filled(params.get("basis")) and not error
                and _is_number(params.get("initial_confidence", core.CONJECTURE_CONFIDENCE_DEFAULT))):
            return {"node_type": "conjecture", "claim": params["claim"], "recall_summary": summary or None,
                    "recall_keywords": json.dumps(keywords) if keywords else None}
    if tool == "engram_contradict":
        # `root_cause` is joined as the body joins it, whatever its type. One node named twice is refused, compared
        # as the body compares the two ids.
        if (all(_filled(params.get(key)) for key in ("node_id_a", "node_id_b", "description"))
                and params["node_id_a"] != params["node_id_b"]):
            return {"node_type": "contradiction",
                    "claim": _derive_mod._contradiction_claim(params["description"], params.get("root_cause"))}
    if tool == "engram_add_axiom":
        if _filled(params.get("claim")) and _filled(params.get("basis")):
            return {"node_type": "axiom", "claim": params["claim"]}
    if tool == "engram_add_definition":
        summary, keywords, _, _, error = core._validate_recall_fields(
            params.get("recall_summary"), params.get("recall_keywords"))
        if _filled(params.get("term")) and _filled(params.get("definition")) and not error:
            return {"node_type": "definition",
                    "claim": _epistemic_mod._definition_claim(params["term"], params["definition"]),
                    "recall_summary": summary or None,
                    "recall_keywords": json.dumps(keywords) if keywords else None}
    if tool == "engram_add_goal":
        if _filled(params.get("claim")) and _filled(params.get("motivation")):
            return {"node_type": "goal", "claim": params["claim"]}
    if tool == "engram_derive":
        return _derivation_fields(params)
    if tool == "engram_add_trust_signal":
        # The other checks of the body are not repeated: a call it refuses may be embedded.
        claim = _trust_mod._trust_claim(params.get("claim"))
        if isinstance(claim, str):
            return {"node_type": "trust_signal", "claim": claim}
    if tool == "engram_add_person":
        # Whether a self-anchor already exists is a look in the store: such a call is embedded, then refused.
        # With a filled relation the body never looks at the role, so a role of any type is accepted there.
        relation, role = params.get("relation"), params.get("role")
        if (_filled(params.get("name"))
                and (_filled(relation) or all(not value or isinstance(value, str) for value in (relation, role)))
                and isinstance(params.get("is_self", False), bool)
                and _trust_mod._person_tier_refusal(params.get("trust_tier")) is None):
            return {"node_type": "person", "claim": _trust_mod._person_claim(params["name"], relation, role)}
    if tool == "engram_add_cornerstone":
        # The body's own condition. Its other refusals are a look in the store: such a call is embedded, then refused.
        if all(_filled(params.get(key)) for key in ("tag", "title", "new_frame")):
            return {"node_type": "cornerstone", "claim": params["title"]}
    if tool == "engram_add_task":
        # The body's own two tests. The goal and the parent are a look in the store: such a call is embedded, then
        # refused.
        if _filled(params.get("description")) and params.get("scope", "routine") in ("milestone", "routine"):
            return {"node_type": "task", "claim": params["description"]}
    if tool == "engram_add_observation":
        # The text of the observation's own vector, as `_observation_prepare` makes it. The evidence row's and the
        # prediction's texts come from their own fields, and the server makes those blocks itself.
        summary, keywords, _, _, error = core._validate_recall_fields(
            params.get("recall_summary"), params.get("recall_keywords"))
        if _filled(params.get("claim")) and not error and isinstance(params.get("is_predictive", False), bool):
            return {"node_type": "observation_predictive" if params.get("is_predictive") else "observation_factual",
                    "claim": params["claim"], "recall_summary": summary or None,
                    "recall_keywords": json.dumps(keywords) if keywords else None}
    if tool == "engram_report_feeling":
        # The body's own tests of the fields. A tag that is no string raises there.
        state, tag = params.get("reported_state"), params.get("categorical_tag")
        if (_filled(state) and _filled(params.get("trigger")) and (not tag or isinstance(tag, str))
                and _tasks_mod._feeling_intensity(params.get("intensity_hint", -1.0))[1] is None):
            return {"node_type": "feeling_report", "claim": _tasks_mod._feeling_claim(state)}
    if tool == "engram_add_lesson":
        return _lesson_fields(params)
    return None


def _lesson_fields(params: dict) -> "dict | None":
    """`new_node_fields` for `engram_add_lesson`: None for each refusal `_add_lesson_impl` makes from the params alone,
    and for a value it raises on. The incidents and parents are a look in the store: such a call is embedded, then
    refused."""
    try:
        refusal, checked = _epistemic_mod._check_lesson_payload(**params)
        if refusal is not None:
            return None
        # These run in the body after its looks in the store, and raise there on some values.
        core.REASONING_CLASS.get(params.get("reasoning_type", "inductive_generalization"))
        _epistemic_mod._lesson_ids(params.get("context_ids", ""))
        _epistemic_mod._lesson_ids(params.get("generalized_by", ""))
    except Exception:  # noqa: BLE001 -- the body raises on the same value
        return None
    _ids, summary, keywords = checked[:3]
    return {"node_type": "lesson", "claim": params["claim"], "recall_summary": summary or None,
            "recall_keywords": json.dumps(keywords) if keywords else None}


def _derivation_fields(params: dict) -> "dict | None":
    """`new_node_fields` for `engram_derive`: None for each refusal `_derive_impl` makes from the params alone (and for
    a value it raises on there)."""
    warrant, chain = params.get("warrant", ""), params.get("logical_chain", "")
    reasoning_type = params.get("reasoning_type", "")
    supporting = params.get("supporting_ids", "")
    if not (all(isinstance(params.get(key, False), bool) for key in ("use_stale", "use_contested"))
            and (not warrant or isinstance(warrant, str))
            and _filled(params.get("claim")) and isinstance(chain, str)
            and (not reasoning_type or (isinstance(reasoning_type, str) and reasoning_type in core.REASONING_TYPES))
            and (not supporting or isinstance(supporting, (str, list)))):
        return None
    summary, keywords, _, _, error = core._validate_recall_fields(
        params.get("recall_summary"), params.get("recall_keywords"))
    ids = _derive_mod._derive_ids(supporting)
    if error or not ids or len(set(ids)) != len(ids):
        return None
    return {"node_type": "derivation", "claim": params["claim"], "recall_summary": summary or None,
            "recall_keywords": json.dumps(keywords) if keywords else None}


def run_body(tool: str, payload_json: str, finish=None, server_facts=None) -> str:
    """Run the body of one of the fourteen tools, the six focus tools or the creating tools by name. KeyError for any
    other name. `server_facts`: the block of `engram_report_feeling`; no other tool takes it.

    STATIC calls, one per tool (no `getattr`, no table of functions): the telemetry gate of
    tests/test_tiers_manifest.py refuses an undeclared dynamic dispatch."""
    finish = finish or (lambda reply: reply)
    if tool == "engram_update_task":
        return engram_update_task(payload_json, finish)
    if tool == "engram_update_lesson":
        return engram_update_lesson(payload_json, finish)
    if tool == "engram_update_person":
        return engram_update_person(payload_json, finish)
    if tool == "engram_set_trust_tier":
        return engram_set_trust_tier(payload_json, finish)
    if tool == "engram_set_person_lineage":
        return engram_set_person_lineage(payload_json, finish)
    if tool == "engram_add_special_moment":
        return engram_add_special_moment(payload_json, finish)
    if tool == "engram_activate_goal":
        return engram_activate_goal(payload_json, finish)
    if tool == "engram_deactivate_goal":
        return engram_deactivate_goal(payload_json, finish)
    if tool == "engram_link_about":
        return engram_link_about(payload_json, finish)
    if tool == "engram_add_edge":
        return engram_add_edge(payload_json, finish)
    if tool == "engram_remove_edge":
        return engram_remove_edge(payload_json, finish)
    if tool == "engram_retype_edge":
        return engram_retype_edge(payload_json, finish)
    if tool == "engram_lesson_register_incident":
        return engram_lesson_register_incident(payload_json, finish)
    if tool == "engram_register_exemplar":
        return engram_register_exemplar(payload_json, finish)
    if tool == "engram_focus":
        return engram_focus(payload_json, finish)
    if tool == "engram_unfocus":
        return engram_unfocus(payload_json, finish)
    if tool == "engram_focus_save":
        return engram_focus_save(payload_json, finish)
    if tool == "engram_focus_load":
        return engram_focus_load(payload_json, finish)
    if tool == "engram_focus_swap":
        return engram_focus_swap(payload_json, finish)
    if tool == "engram_focus_delete_set":
        return engram_focus_delete_set(payload_json, finish)
    if tool == "engram_ask":
        return engram_ask(payload_json, finish)
    if tool == "engram_goal_tension":
        return engram_goal_tension(payload_json, finish)
    if tool == "engram_add_conjecture":
        return engram_add_conjecture(payload_json, finish)
    if tool == "engram_contradict":
        return engram_contradict(payload_json, finish)
    if tool == "engram_add_axiom":
        return engram_add_axiom(payload_json, finish)
    if tool == "engram_add_definition":
        return engram_add_definition(payload_json, finish)
    if tool == "engram_add_goal":
        return engram_add_goal(payload_json, finish)
    if tool == "engram_derive":
        return engram_derive(payload_json, finish)
    if tool == "engram_add_trust_signal":
        return engram_add_trust_signal(payload_json, finish)
    if tool == "engram_add_person":
        return engram_add_person(payload_json, finish)
    if tool == "engram_set_recall_summaries":
        return engram_set_recall_summaries(payload_json, finish)
    if tool == "engram_add_cornerstone":
        return engram_add_cornerstone(payload_json, finish)
    if tool == "engram_add_task":
        return engram_add_task(payload_json, finish)
    if tool == "engram_report_feeling":
        return engram_report_feeling(payload_json, finish, server_facts)
    if tool == "engram_add_observation":
        return engram_add_observation(payload_json, finish)
    if tool == "engram_add_lesson":
        return engram_add_lesson(payload_json, finish)
    raise KeyError(tool)


# --- retry classes and the committed-but-unverified reply -------------------------------------------------
# Declared from what each body writes. `appends`: a second run adds a second entry. `refused_if_landed`: a
# second run is refused, or answers that there is nothing to do, because the change is there. `converges`:
# a second run leaves the same content.

RETRY_CLASSES = {
    "engram_update_task": "appends_with_note",  # a note appends a status_history entry
    "engram_update_lesson": "converges",  # sets fields; the trace gains a true record of the second call
    "engram_update_person": "converges",  # sets fields; the trace and the citing nodes' flags record the second call
    "engram_set_trust_tier": "converges",
    "engram_set_person_lineage": "converges",
    "engram_add_special_moment": "appends",
    "engram_activate_goal": "refused_if_landed",
    "engram_deactivate_goal": "refused_if_landed",
    "engram_link_about": "converges",
    "engram_add_edge": "refused_if_landed",
    "engram_remove_edge": "refused_if_landed",
    "engram_retype_edge": "refused_if_landed",
    "engram_lesson_register_incident": "converges",
    "engram_register_exemplar": "converges",
    "engram_focus": "converges",
    "engram_unfocus": "converges",
    "engram_focus_save": "converges_with_overwrite",  # without it, a second run is refused: the name exists
    "engram_focus_load": "converges",
    "engram_focus_swap": "by_set_names",  # two different names: a repeat of a landed swap is refused
    "engram_focus_delete_set": "refused_if_landed",
    "engram_ask": "appends",  # a second run creates a second question
    "engram_goal_tension": "appends",  # a second run creates a second tension
    "engram_add_conjecture": "appends",  # a second run creates a second conjecture
    "engram_contradict": "appends",  # a second run creates a second contradiction
    "engram_add_axiom": "appends",  # a second run creates a second axiom
    "engram_add_definition": "appends",  # a second run creates a second definition
    "engram_add_goal": "appends",  # a second run creates a second goal
    "engram_derive": "appends",  # a second run creates a second derivation
    "engram_add_trust_signal": "appends",  # a second run creates a second trust signal
    "engram_add_person": "appends",  # a second run creates a second person
    SUMMARIES_WRITE_OP: "converges",  # a second run leaves the same summary, keywords and vector
    "engram_add_cornerstone": "appends",  # a second run creates a second cornerstone
    "engram_add_task": "appends",  # a second run creates a second task
    "engram_report_feeling": "appends",  # a second run creates a second report
    "engram_add_observation": "appends",  # a second run creates a second observation
    "engram_add_lesson": "appends",  # a second run creates a second lesson
}

_LIST_FOCUSED, _FOCUS_SETS = "engram_list_focused", "engram_focus_sets"
READ_TOOLS = {
    **{tool: "engram_inspect" for tool in RETRY_CLASSES},
    "engram_focus": _LIST_FOCUSED,
    "engram_unfocus": _LIST_FOCUSED,
    "engram_focus_save": _FOCUS_SETS,
    "engram_focus_load": _LIST_FOCUSED,
    "engram_focus_swap": _FOCUS_SETS,
    "engram_focus_delete_set": _FOCUS_SETS,
}


def retry_class(tool: str, params: dict) -> str:
    """"refused_if_landed", "converges" or "appends" for this call."""
    declared = RETRY_CLASSES[tool]
    if declared == "appends_with_note":
        return "appends" if params.get("note") else "converges"
    if declared == "converges_with_overwrite":
        return "converges" if params.get("overwrite") else "refused_if_landed"
    if declared == "by_set_names":
        load = _text(params.get("load"))
        return "refused_if_landed" if load and load != _text(params.get("save_as")) else "converges"
    return declared


def retry_remedy(tool: str, params: dict) -> str:
    if tool in FOCUS_WRITES:
        return _focus_remedy(tool, params)
    read_tool = READ_TOOLS[tool]
    kind = retry_class(tool, params)
    if kind == "appends":
        return f"Do NOT retry; read it back with {read_tool}; a retry adds a second entry."
    if kind == "converges":
        return f"Read it back with {read_tool}; re-applying is safe."
    return (f"Read it back with {read_tool}. A retry that reports the change is already there (the edge already "
            "exists, there is no such edge to remove or retype, or the goal is already in that state) means the "
            "first write landed; that refusal is the confirmation.")


#: The read tool a create names when it can give no id.
SEARCH_TOOL = "engram_query"
#: The text of a create that a search can be made with, per tool.
_CREATED_TEXT_FIELDS = {"engram_ask": "question", "engram_goal_tension": "description",
                        "engram_add_conjecture": "claim", "engram_contradict": "description",
                        "engram_add_axiom": "claim",
                        "engram_add_definition": "term", "engram_add_goal": "claim",
                        "engram_derive": "claim",
                        "engram_add_trust_signal": "claim", "engram_add_person": "name",
                        "engram_add_cornerstone": "title", "engram_add_task": "description",
                        "engram_report_feeling": "reported_state", "engram_add_observation": "claim",
                        "engram_add_lesson": "claim"}


def search_step(tool: str) -> str:
    """What a create's reply says when the outcome is not known and it has no id to give."""
    return (f"Search for it with {SEARCH_TOOL}, using the {_CREATED_TEXT_FIELDS[tool]} text, before repeating the "
            "call: it may have been created, and a repeat creates a second one.")


def _create_remedy(tool: str, params: dict, node_id) -> str:
    """The remedy of a create that committed but was not verified. It names the id's read tool only when there is
    an id to give."""
    read = (f"read it back with {READ_TOOLS[tool]}" if node_id
            else f"search for it with {SEARCH_TOOL}, using the {_CREATED_TEXT_FIELDS[tool]} text")
    return f"Do NOT retry; {read}; a retry adds a second entry. Do NOT cite it until re-verified."


def _focus_remedy(tool: str, params: dict) -> str:
    read_tool = READ_TOOLS[tool]
    if retry_class(tool, params) == "refused_if_landed":
        if tool == "engram_focus_swap":
            return (f"A retry that reports the set to load is already the active one means the first write landed; "
                    f"that refusal is the confirmation. Retry before you change the focus list; otherwise read it "
                    f"back first with {_FOCUS_SETS} and {_LIST_FOCUSED}.")
        already = ("the set already exists" if tool == "engram_focus_save" else "there is no focus set with that name")
        return (f"Read it back with {read_tool}. A retry that reports {already} means the first write landed; "
                "that refusal is the confirmation.")
    # These save or load whatever is there at the time, so they converge only if nothing changed in between.
    if (tool == "engram_focus_swap" or (tool == "engram_focus_save" and params.get("overwrite"))
            or (tool == "engram_focus_load" and params.get("if_active") == "overwrite")):
        return (f"Read it back first with {read_tool}: a repeat gives the same result only if nothing changed in "
                "between.")
    return f"Read it back with {read_tool}; re-applying is safe."


def _text(value) -> "str | None":
    return value.strip() if isinstance(value, str) else value


def _focus_subject(tool: str, params: dict) -> dict:
    """`_subject` for a focus write. `attempted` is left out when the call passed no value of its own."""
    if tool in ("engram_focus", "engram_unfocus"):
        subject, keys = {"node_ids": _focus_ids(params)}, ("reason",)
    elif tool == "engram_focus_swap":
        subject = {key: _text(params[key]) for key in ("save_as", "load") if key in params}
        keys = ("description",)
    else:
        subject = {"name": _text(params.get("name"))}
        keys = {"engram_focus_save": ("description", "overwrite"), "engram_focus_load": ("if_active",)}.get(tool, ())
    attempted = {key: params[key] for key in keys if key in params}
    return {**subject, "attempted": attempted} if attempted else subject


def _subject(tool: str, params: dict, reply: dict) -> dict:
    """The fields that name what the call changed, and the values it tried to write. Ids come from the request;
    `reply` (the committed reply, {} when there is none) only supplies an id the request left to the default."""
    def given(*keys):
        return {key: params[key] for key in keys if key in params}

    if tool in FOCUS_WRITES:
        return _focus_subject(tool, params)
    if tool in CREATE_WRITES:
        key = CREATED_ID_KEYS[tool]
        subject = {key: reply[key]} if reply.get(key) else {}
        return {**subject, "attempted": given(_CREATED_TEXT_FIELDS[tool])}
    if tool == SUMMARIES_WRITE_OP:
        entries = params.get("summaries")
        entry = entries[0] if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict) else {}
        return {"node_id": _text(entry.get("node_id")) or reply.get("node_id")}  # the id only: no text of the entry
    if tool == "engram_update_task":
        return {"task_id": _text(params.get("task_id")), "attempted": given("new_status", "note")}
    if tool in ("engram_activate_goal", "engram_deactivate_goal"):
        state = "active" if tool == "engram_activate_goal" else "paused"
        return {"node_id": _text(params.get("goal_id")), "attempted": {"lifecycle_state": state}}
    if tool in ("engram_update_person", "engram_update_lesson"):
        return {"node_id": _text(params.get("node_id")), "attempted": given("updates")}
    if tool == "engram_set_trust_tier":
        return {"target_pn": _text(params.get("target_pn")), "attempted": given("tier")}
    if tool == "engram_set_person_lineage":
        return {"person_id": _text(params.get("target_pn")) or reply.get("person_id"),
                "attempted": given("model_id")}
    if tool == "engram_add_special_moment":
        return {"person_id": _text(params.get("person_id")), "attempted": given("node_id", "description")}
    if tool == "engram_link_about":
        return {"node_id": params.get("node_id"), "person_id": params.get("person_id") or reply.get("person_id"),
                "relation": "about"}
    if tool in ("engram_add_edge", "engram_remove_edge"):
        return given("source_id", "target_id", "relation")
    if tool == "engram_retype_edge":
        return given("source_id", "target_id", "relation", "new_relation")
    if tool == "engram_register_exemplar":
        return {**given("target_id", "exemplar_id"), "attempted": given("note")}
    if tool == "engram_lesson_register_incident":
        return {"target_id": params.get("lesson_id"), "exemplar_id": params.get("incident_id"),
                "attempted": given("note")}
    raise KeyError(tool)


#: What an observation call that committed but did not read back says. One verdict for the whole call: the read-back
#: compares every row it made, so "not durable" means "not all as written", never "nothing is there".
_OBSERVATION_LOST = (
    "The write committed, but the read-back after it did not match what was written: at least one part of it could "
    "not be confirmed. The other parts may be in the store, and it is not known which. Inspect each id listed in "
    "`created` with engram_inspect, and do not repeat the call before that: a repeat could make a second "
    "observation. Do NOT cite any of them until re-verified.")
_OBSERVATION_LOST_NO_IDS = (
    "The write may have committed, but its outcome could not be confirmed, and no id of it is known. It may have "
    f"made an observation, an evidence row and a prediction. {{search}}")


def _observation_failure_reply(params: dict, reply: "dict | None", verdict: str) -> dict:
    """The answer for an observation call that did not verify: the ids THIS call made, each with its role (a row it
    only reused is not in the list), and one sentence for the whole call."""
    reply = reply or {}
    made = []
    if isinstance(reply.get("observation_id"), str):
        made.append({"id": reply["observation_id"], "role": "observation"})
    if reply.get("evidence_created") is True and isinstance(reply.get("evidence_id"), str):
        made.append({"id": reply["evidence_id"], "role": "evidence"})
    if reply.get("prediction_status") == "created" and isinstance(reply.get("prediction_id"), str):
        made.append({"id": reply["prediction_id"], "role": "prediction"})
    attempted = {"claim": params["claim"]} if "claim" in params else {}
    error = _OBSERVATION_LOST if made else _OBSERVATION_LOST_NO_IDS.format(search=search_step("engram_add_observation"))
    return {**({"created": made} if made else {}), "attempted": attempted,
            "status": "durability_indeterminate" if verdict == core.DURABILITY_INDETERMINATE else "failed_not_durable",
            "durability": {"readback": verdict, "commit": "committed_unverified"}, "error": error}


def failure_reply(tool: str, params: dict, reply: "dict | None", verdict: str) -> dict:
    """The reply for a write that committed but did not read back as durable (`verdict`)."""
    if tool == "engram_add_observation":
        return _observation_failure_reply(params, reply, verdict)
    detail = {"readback": verdict, "commit": "committed_unverified"}
    reply = reply or {}
    remedy = (_create_remedy(tool, params, reply.get(CREATED_ID_KEYS[tool])) if tool in CREATE_WRITES
              else retry_remedy(tool, params))
    return core.durability_failure_response(verdict, detail, subject=_subject(tool, params, reply), remedy=remedy)


# --- reply field classes ------------------------------------------------------------------------------------
# A reply path is dot-joined keys; a list level adds nothing. A declared path covers its whole subtree and the
# longest declared path wins.

_S, _E, _R = "scalar", "echo", "store_read"


def _fields(scalar="", echo="", store_read="") -> dict:
    out = {path: _S for path in scalar.split()}
    out.update({path: _E for path in echo.split()})
    out.update({path: _R for path in store_read.split()})
    return out


_GOAL_FIELDS = _fields("status node_id lifecycle_state")
_REGISTER_FIELDS = _fields("status edge target_id exemplar_count support_lost_discharge", "edge.note",
                           "target_claim")

REPLY_FIELDS = {
    # The node's id, `refreshed` or `pending`, and the closed reason code. Never the summary or the keywords.
    SUMMARIES_WRITE_OP: _fields("status node_id embedding_refresh embedding_refresh_reason"),
    "engram_update_task": _fields("status task_id old_status new_status importance_base importance_score",
                                  store_read="description scope"),
    "engram_update_lesson": _fields("status node_id field_traces_delta prose_bypass_exercised", "updated_fields",
                                    "field_traces_delta.*.prior_value"),
    "engram_update_person": _fields(
        "status node_id field_traces_delta cascade_flagged_nodes cascade_flag_type trust_tier_elevated",
        "updated_fields", "field_traces_delta.*.prior_value"),
    "engram_set_trust_tier": _fields("status from_tier to_tier edit_history_id", "message"),
    "engram_set_person_lineage": _fields("status person_id", "model_provider model_family model_version"),
    "engram_add_special_moment": _fields("status person_id cap", store_read="special_moments slot_count"),
    "engram_activate_goal": _GOAL_FIELDS,
    "engram_deactivate_goal": _GOAL_FIELDS,
    "engram_link_about": _fields("status node_id person_id relation", store_read="special_moment_suggestion"),
    "engram_add_edge": _fields("status source_id target_id relation created_at", "message"),
    "engram_remove_edge": _fields("status source_id target_id relation", "message"),
    "engram_retype_edge": _fields("status source_id target_id old_relation new_relation confidence_recompute",
                                  "reason", "confidence_recompute.reason"),
    "engram_lesson_register_incident": {**_REGISTER_FIELDS, "reason": _S},
    "engram_register_exemplar": _REGISTER_FIELDS,
    "engram_focus": _fields("status focus_list_size cap", "reason focused refreshed missing", "active_set_name"),
    "engram_unfocus": _fields("status focus_list_size", "released already_unfocused missing", "active_set_name"),
    "engram_focus_save": _fields("status action node_count node_ids", "name active_set_name"),
    "engram_focus_load": _fields(
        "status loaded auto_followed_supersede dropped_retracted dropped_missing focus_list_size focused",
        "name active_set_name"),
    "engram_focus_swap": _fields(
        "status saved saved.node_count saved.node_ids loaded loaded.node_count loaded.loaded_ids "
        "loaded.auto_followed_supersede loaded.dropped_retracted loaded.dropped_missing",
        "saved.name loaded.name active_set_name"),
    "engram_focus_delete_set": _fields("status node_count was_active", "deleted", "active_set_name"),
    # `embedding_failure.detail` is an exception's text: never stored (the owner's own store failure stores a
    # code), and `message` is rebuilt from the stored fields.
    "engram_ask": _fields("status question_id embedding_failure",
                          "question message category lacks bears_on context_nodes embedding_failure.detail "
                          "embedding_failure.message"),
    # Both goals' claims are node text: never stored, read back for the reply.
    "engram_goal_tension": _fields(
        "status tension_id embedding_failure goals goals.goal_a.id goals.goal_b.id",
        "description analysis embedding_failure.detail embedding_failure.message",
        "goals.goal_a.claim goals.goal_b.claim"),
    # The overrun note is made from the call's own summary, so a replay says what was true of that call.
    "engram_add_conjecture": _fields(
        "status conjecture_id confidence embedding_failure",
        "claim context_nodes recall_summary_overrun embedding_failure.detail embedding_failure.message"),
    # Both sides' claims are node text: never stored, read back for the reply.
    "engram_contradict": _fields(
        "status contradiction_id embedding_failure conflicts conflicts.node_a.id conflicts.node_b.id",
        "description root_cause embedding_failure.detail embedding_failure.message",
        "conflicts.node_a.claim conflicts.node_b.claim"),
    "engram_add_axiom": _fields(
        "status axiom_id confidence embedding_failure",
        "claim context_nodes embedding_failure.detail embedding_failure.message"),
    "engram_add_definition": _fields(
        "status definition_id embedding_failure",
        "term definition context_nodes recall_summary_overrun embedding_failure.detail "
        "embedding_failure.message"),
    "engram_add_goal": _fields(
        "status goal_id embedding_failure",
        "claim motivation context_nodes embedding_failure.detail embedding_failure.message"),
    # The three read-back fields hold stored text or ids: `structure_warnings` can carry a premise's stored column,
    # `context_nodes` is the passed ids that got an edge, `built_on_contested` is what the node recorded.
    "engram_derive": _fields(
        "status derivation_id confidence reasoning_type reasoning_class utility_bumped_count embedding_failure",
        "claim logical_chain_preview supporting_nodes use_stale_retired recall_summary_overrun "
        "embedding_failure.detail embedding_failure.message",
        "context_nodes structure_warnings built_on_contested"),
    "engram_add_trust_signal": _fields(
        "status trust_signal_id embedding_failure",
        "embedding_failure.detail embedding_failure.message"),
    "engram_add_person": _fields(
        "status person_id embedding_failure",
        "name relation aliases context_nodes deprecation_warning embedding_failure.detail "
        "embedding_failure.message"),
    # The three supporting lists are rebuilt from the call's ids and one letter per id (`_supporting_codes`).
    "engram_add_cornerstone": _fields(
        "status cornerstone_id embedding_failure",
        "tag title supporting_nodes missing_supporting_ids non_current_supporting_ids generalized_by "
        "embedding_failure.detail embedding_failure.message"),
    # Which of the goal and parent keys a reply holds is a fact of the first run: the stored form's keys say it.
    "engram_add_task": _fields(
        "status task_id scope task_status importance_base embedding_failure",
        "description serves_goal non_current_goal_id implements parent_task non_current_parent_task_id "
        "embedding_failure.detail embedding_failure.message"),
    # `nudge_source` and the fingerprint are refilled from the call's `server_facts`, so the session id is never in
    # the row. `context_nodes` holds only ids of rows that exist, never an unknown id as typed.
    "engram_report_feeling": _fields(
        "status feeling_id no_confidence context_nodes embedding_failure",
        "claim nudge_source categorical_tag intensity_hint context_fingerprint embedding_failure.detail "
        "embedding_failure.message"),
    # Every nested path is declared one by one (no container is a class of its own, so no sub-key goes unnamed). The
    # conflicts' `existing` values are node text: read back, never stored. The people are named by id only in the row.
    "engram_add_observation": _fields(
        "status observation_id evidence_id evidence_created prediction_id prediction_status node_type confidence "
        "evidence_source_type metadata_replaced similar_existing_incomplete.ran similar_existing_incomplete.reason "
        "person_mentions.person_id "
        + " ".join(f"{role}_embedding_failure.{key}" for role in ("observation", "evidence", "prediction")
                   for key in ("status", "revive_attempted_at", "revive_result", "next_revive_not_before")),
        "evidence_type_conflict.attempted original_url_conflict.attempted "
        + " ".join(f"{role}_embedding_failure.{key}" for role in ("observation", "evidence", "prediction")
                   for key in ("detail", "message")),
        "evidence_type_conflict.existing original_url_conflict.existing person_mentions.person_name "
        "person_mentions.message"),
    # The similar lessons are not here: the server reads them itself and adds them to the reply.
    "engram_add_lesson": _fields(
        "status lesson_id reasoning_class importance_anchored embedding_failure",
        "claim reasoning_type scaffolding_nudge prevention_type tripwire_priority incident_nodes context_nodes "
        "generalized_by unarmed_warning recall_summary_overrun embedding_failure.detail embedding_failure.message"),
}

# --- the focus replies ------------------------------------------------------------------------------------
# A set name, a reason and a description never reach the row. `focus` and `unfocus` split the ids the call
# named into lists, and an id that names no node is whatever the caller typed: the row holds ONE letter per
# id, by position, and the lists are rebuilt from the call's own params.
_ID_LISTS = {
    "engram_focus": {"focused": "f", "refreshed": "r", "missing": "m"},
    "engram_unfocus": {"released": "r", "already_unfocused": "a", "missing": "m"},
}
_STORED_CODES_KEY = "$ids"


def _focus_ids(params: dict) -> list:
    """The ids of a `focus` / `unfocus` call, split as the bodies split them."""
    return [s.strip() for s in core._as_csv(params.get("node_ids")).split(",") if s.strip()]


# `engram_add_cornerstone` splits the supporting ids the call named the same way, but an id given twice is not in one
# list twice over: a linked id given again fails its insert and is in NO list, a missing or not-current one is in its
# list again. So the row holds one letter per POSITION, with a letter of its own for the dropped one ("d").
_SUPPORT_LISTS = {"supporting_nodes": "l", "missing_supporting_ids": "m", "non_current_supporting_ids": "n"}
_DROPPED = "d"
#: The closed table of the stored letters, for the write and the read.
_SUPPORT_LETTERS = frozenset(_SUPPORT_LISTS.values()) | {_DROPPED}
#: The creating tools whose stored form holds position letters.
CODED_CREATES = frozenset({"engram_add_cornerstone"})


def _csv_ids(value) -> list:
    """An id field, split as the bodies split one."""
    return [s.strip() for s in core._as_csv(value).split(",") if s.strip()]


#: The closed table of each tool that stores letters: a letter of another tool's table is refused.
_LETTERS = {
    **{tool: frozenset(lists.values()) for tool, lists in _ID_LISTS.items()},
    "engram_add_cornerstone": _SUPPORT_LETTERS,
}


def _checked_letters(tool: str, codes, count: "int | None" = None) -> str:
    """`codes` if it is a string of letters of `tool`'s closed table, `count` of them when a count is given;
    ValueError otherwise. The text holds no letter and no id."""
    if not isinstance(codes, str) or not _LETTERS[tool].issuperset(codes):
        raise ValueError(f"{tool}: the stored letters are not a string of the known letters")
    if count is not None and len(codes) != count:
        raise ValueError(f"{tool}: the stored letters are not one for each id of the call")
    return codes


#: The one id list a reply may do without: the cornerstone body leaves it out when it is empty.
_LISTS_LEFT_OUT_WHEN_EMPTY = frozenset({"non_current_supporting_ids"})


def _checked_lists(tool: str, form: dict, rebuilt: dict) -> dict:
    """`rebuilt` if the stored form has a key for each id list of the reply; ValueError otherwise. A reply is built from
    the form's keys, so a list without one would silently leave it."""
    if any(key not in form and (ids or key not in _LISTS_LEFT_OUT_WHEN_EMPTY) for key, ids in rebuilt.items()):
        raise ValueError(f"{tool}: the stored form lacks an id list")
    return rebuilt


def _rebuilt_support_lists(params: dict, codes) -> dict:
    """The three supporting lists from the call's ids and the stored letters. Exactly one letter per id of the call:
    anything else is refused, never rebuilt as far as it goes."""
    ids = _csv_ids(params.get("supporting_ids"))
    _checked_letters("engram_add_cornerstone", codes, len(ids))
    return {key: _at(ids, codes, letter) for key, letter in _SUPPORT_LISTS.items()}


def _supporting_codes(params: dict, reply: dict) -> str:
    ids = _csv_ids(params.get("supporting_ids"))
    missing, non_current = set(reply["missing_supporting_ids"]), set(reply.get("non_current_supporting_ids", ()))
    linked, placed, codes = set(reply["supporting_nodes"]), set(), ""
    for node_id in ids:
        if node_id in missing:
            codes += "m"
        elif node_id in non_current:
            codes += "n"
        elif node_id in linked and node_id not in placed:
            codes += "l"
            placed.add(node_id)
        else:
            codes += _DROPPED
    # Rebuilt as a replay rebuilds them: lists the letters would not give back fail the write.
    rebuilt = _rebuilt_support_lists(params, codes)
    if any(rebuilt[key] != reply.get(key, []) for key in _SUPPORT_LISTS):
        raise ValueError("engram_add_cornerstone: the reply's id lists are not those of the call")
    return codes


def id_codes(tool: str, params: dict, reply: dict) -> str:
    """The position letters of a `focus` / `unfocus` reply ("" for the other focus tools) or of a cornerstone's
    supporting ids. Every id of the call has one letter; lists that the letters would not rebuild fail the write."""
    if tool == "engram_add_cornerstone":
        return _supporting_codes(params, reply)
    lists = _ID_LISTS.get(tool)
    if not lists:
        return ""
    letter_of = {node_id: letter for key, letter in lists.items() for node_id in reply[key]}
    ids = _focus_ids(params)
    codes = "".join(letter_of[node_id] for node_id in ids)
    # Rebuilt as a replay rebuilds them: lists the letters would not give back fail the write.
    rebuilt = _rebuilt_focus_lists(tool, params, codes)
    if any(rebuilt[key] != reply[key] for key in lists):
        raise ValueError(f"{tool}: the reply's id lists are not those of the call")
    return codes


def _rebuilt_focus_lists(tool: str, params: dict, codes) -> dict:
    """The id lists of a `focus` / `unfocus` reply from the call's ids and the stored letters. Exactly one letter
    per id of the call: anything else is refused before any list is built."""
    ids = _focus_ids(params)
    _checked_letters(tool, codes, len(ids))
    return {key: _at(ids, codes, letter) for key, letter in _ID_LISTS[tool].items()}


def _at(ids: list, codes: str, letter: str) -> list:
    return [node_id for node_id, code in zip(ids, codes) if code == letter]


def _focus_minimal_form(tool: str, reply: dict, codes: str) -> dict:
    declared = REPLY_FIELDS[tool]
    lists = _ID_LISTS.get(tool, {})
    form: dict = {}
    for key, value in reply.items():
        if key not in declared:
            raise ValueError(f"{tool}: the reply key {key!r} has no declared field class")
        if key in lists:
            form[key] = None
        elif declared[key] == _E:
            form[key] = None
        elif declared[key] == _R:
            form[key] = value is not None  # only `active_set_name`: whether there is a name to read
        elif isinstance(value, dict):
            nested = {}
            for k, v in value.items():
                path = f"{key}.{k}"
                if path not in declared:
                    raise ValueError(f"{tool}: the reply key {path!r} has no declared field class")
                nested[k] = None if declared[path] == _E else v
            form[key] = nested
        else:
            form[key] = value
    if lists:
        # Inside the write's transaction: nothing is stored. Each id of the call is in exactly one list of the reply.
        form[_STORED_CODES_KEY] = _checked_letters(tool, codes, sum(len(reply[key]) for key in lists))
    return form


def _focus_echo_values(tool: str, params: dict) -> dict:
    """The `echo` fields that are not id lists, normalised as the bodies normalise them."""
    if tool == "engram_focus":
        return {"reason": _text(params.get("reason"))}
    if tool in ("engram_focus_save", "engram_focus_load"):
        name = _text(params.get("name"))
        return {"name": name, "active_set_name": name}
    if tool == "engram_focus_swap":
        save_as, load = _text(params.get("save_as")), _text(params.get("load")) or ""
        return {"saved.name": save_as, "loaded.name": load, "active_set_name": load or save_as}
    if tool == "engram_focus_delete_set":
        return {"deleted": _text(params.get("name"))}
    return {}


def _focus_store_values(conn, form: dict) -> dict:
    """The one `store_read` field of a focus reply: the active set's name, when the reply had one."""
    if not form.get("active_set_name"):
        return {}
    row = conn.execute("SELECT active_set_name FROM focus_state WHERE singleton_key = 1").fetchone()
    return {"active_set_name": row[0] if row else None}


def _focus_render(tool: str, form: dict, params: dict, stored: dict) -> dict:
    declared = REPLY_FIELDS[tool]
    lists = _ID_LISTS.get(tool, {})
    echoed = _focus_echo_values(tool, params)
    rebuilt = {}
    if lists:
        rebuilt = _checked_lists(tool, form, _rebuilt_focus_lists(tool, params, form.get(_STORED_CODES_KEY)))
    reply: dict = {}
    for key, value in form.items():
        if key == _STORED_CODES_KEY:
            continue
        if key in lists:
            reply[key] = rebuilt[key]
        elif declared[key] == _E:
            reply[key] = echoed[key]
        elif declared[key] == _R:
            reply[key] = stored.get(key) if value else None
        elif isinstance(value, dict):
            reply[key] = {k: echoed.get(f"{key}.{k}", v) for k, v in value.items()}
        else:
            reply[key] = value
    return reply


def focus_snapshot(conn, names_and_ids) -> list:
    """The read-back of a focus write: the active set name, every focused node, and each of `names_and_ids` as a node
    (its focus columns) and as a saved set (its whole row). A cleared node shows up by being focused again, a
    deleted set by being there again.
    A write by another process between the commit and the read-back reads as not durable."""
    snapshot: list = [tuple(row) for row in conn.execute(
        "SELECT active_set_name FROM focus_state WHERE singleton_key = 1").fetchall()]
    snapshot.extend(tuple(row) for row in conn.execute(
        "SELECT id, focused_at, focus_reason FROM nodes WHERE focused_at IS NOT NULL ORDER BY id").fetchall())
    for value in names_and_ids:
        snapshot.extend(tuple(row) for row in conn.execute(
            "SELECT id, focused_at, focus_reason FROM nodes WHERE id = ?", (value,)).fetchall())
        snapshot.extend(tuple(row) for row in conn.execute(
            "SELECT name, node_ids, description, created_at, last_loaded_at, load_count FROM focus_sets "
            "WHERE name = ?", (value,)).fetchall())
    return snapshot

# Values the row holds only when they are one of these: each comes from a column or a metadata blob that an
# old row could fill with anything.
_TASK_STATUSES = frozenset({"planned", "active", "done", "blocked"})


def _skip_code(reason) -> "str | None":
    """The code of a confidence-recompute skip sentence, or None for a sentence this build does not know."""
    for code in core.CONFIDENCE_SKIP_CODES:
        sentence = core.confidence_skip_reason(code)
        fixed = sentence.split("'")[0] if code == "no_formula" else sentence.split("(")[0]
        if code in ("no_formula", "no_quote_type"):
            if str(reason).startswith(fixed):
                return code
        elif reason == sentence:
            return code
    return None


#: Two keys of a task reply that say two things of one target: at most one of each pair is there.
_TASK_EITHER_KEYS = (("serves_goal", "non_current_goal_id"), ("parent_task", "non_current_parent_task_id"))


def _checked_task_form(form: dict) -> dict:
    """`form` of an `engram_add_task` reply if its stored values are ones the body gives and each of its keys is a
    declared one; ValueError otherwise. The text holds no value and no key of the form. Used when the row is written
    and when it is read."""
    node_id, base = form.get("task_id"), form.get("importance_base")
    if not (form.get("status") == "created" and isinstance(node_id, str) and node_id
            and form.get("scope") in ("milestone", "routine") and form.get("task_status") == "planned"
            and type(base) is float and base == _tasks_mod.TASK_IMPORTANCE["planned"]
            and not any(first in form and second in form for first, second in _TASK_EITHER_KEYS)
            and all(key in REPLY_FIELDS["engram_add_task"] for key in form)):
        raise ValueError("engram_add_task: the stored form of the reply holds a value this tool never gives")
    return form


def _task_implements(form: dict, params: dict) -> list:
    """The ids the body lists under `implements`: those of the call, without the new task's own id (#5524)."""
    return core._without_self_id(_tasks_mod._task_implements_ids(params.get("implements_ids", "")), form.get("task_id"))


def _checked_task_keys(form: dict, params: dict) -> None:
    """ValueError unless `form` has the keys and the scope that the body gives for this call: a key that the row has
    lost is refused, never left out of the reply. One lost key cannot be told from the call and is not refused:
    `embedding_failure`, which only the first run knew."""
    goal, parent = (any(key in form for key in pair) for pair in _TASK_EITHER_KEYS)
    if not ("description" in form and form["scope"] == params.get("scope", "routine")
            and goal == bool(params.get("goal_id")) and parent == bool(params.get("parent_task_id"))
            and ("implements" in form) == bool(_task_implements(form, params))):
        raise ValueError("engram_add_task: the stored form of the reply is not one of this call")


#: The keys every lesson reply has that the call's params fill.
_LESSON_KEYS = ("claim", "reasoning_type", "scaffolding_nudge", "prevention_type", "tripwire_priority",
                "incident_nodes", "context_nodes")


def _checked_lesson_form(form: dict) -> dict:
    """`form` of an `engram_add_lesson` reply if its stored values are ones the body gives, each of its keys is a
    declared one and no `echo` field holds a value; ValueError otherwise. The text holds no value and no key of the
    form. Used when the row is written and when it is read."""
    declared, node_id = REPLY_FIELDS["engram_add_lesson"], form.get("lesson_id")
    if not (form.get("status") == "created" and isinstance(node_id, str) and node_id
            and form.get("importance_anchored") is True
            and form.get("reasoning_class") in (*core.REASONING_CLASS.values(), "unknown")
            and all(key in declared for key in form)
            and all(value is None for key, value in form.items() if declared[key] == _E)):
        raise ValueError("engram_add_lesson: the stored form of the reply holds a value this tool never gives")
    return form


def _checked_lesson_keys(form: dict, params: dict) -> None:
    """ValueError unless `form` has the keys that the body gives for this call: a key that the row has lost is refused,
    never left out of the reply. `embedding_failure` cannot be told from the call."""
    echoed = echo_values("engram_add_lesson", params)
    command = not params.get("situation_pattern") and _epistemic_mod._is_command_shaped(params.get("claim"))
    if not (all(key in form for key in _LESSON_KEYS)
            and ("generalized_by" in form) == bool(echoed["generalized_by"])
            and ("unarmed_warning" in form) == command
            and ("recall_summary_overrun" in form) == (echoed["recall_summary_overrun"] is not None)):
        raise ValueError("engram_add_lesson: the stored form of the reply is not one of this call")


#: The keys of a feeling report's reply, `embedding_failure` aside.
_FEELING_KEYS = frozenset({
    "status", "feeling_id", "claim", "no_confidence", "nudge_source", "categorical_tag", "intensity_hint",
    "context_nodes", "context_fingerprint"})
#: The keys of its `embedding_failure` block.
_FEELING_FAILURE_KEYS = frozenset({
    "status", "detail", "revive_attempted_at", "revive_result", "next_revive_not_before", "message"})


def _checked_feeling(form: dict, params: dict) -> None:
    """ValueError unless `form` has the keys and values that the body gives for this call: a lost or added key, and a
    node that the call does not name, are refused. The text holds no value of the form. Used when the row is written
    and when it is read."""
    node_id, nodes = form.get("feeling_id"), form.get("context_nodes")
    failure = form.get(_FAILURE_KEY)
    if not (set(form) - {_FAILURE_KEY} == _FEELING_KEYS and form["status"] == "created"
            and (_FAILURE_KEY not in form
                 or (isinstance(failure, dict) and set(failure) == _FEELING_FAILURE_KEYS))
            and isinstance(node_id, str) and node_id and form["no_confidence"] is True
            and isinstance(nodes, list) and all(isinstance(n, str) for n in nodes) and len(set(nodes)) == len(nodes)
            and set(nodes) <= set(_csv_ids(params.get("context_ids")))):
        raise ValueError("engram_report_feeling: the stored form of the reply is not one of this call")


def check_reply(tool: str, params: dict, reply: dict) -> None:
    """The check of a create's reply that needs the call, inside the write's transaction: a ValueError fails the
    write as a whole."""
    if tool == "engram_report_feeling":
        _checked_feeling(reply, params)
    if tool == "engram_add_observation":
        check_observation_reply(params, reply)


#: The keys of an observation's reply, `embedding_failure` blocks, conflicts, mentions and the search outcome aside.
_OBSERVATION_KEYS = frozenset({
    "status", "observation_id", "evidence_id", "evidence_created", "prediction_id", "prediction_status", "node_type",
    "confidence", "evidence_source_type", "metadata_replaced"})
_OBSERVATION_FAILURES = {role: f"{role}_embedding_failure" for role in ("observation", "evidence", "prediction")}
_OBSERVATION_CONFLICTS = ("evidence_type_conflict", "original_url_conflict")
_OBSERVATION_MENTION_KEYS = frozenset({"person_id", "person_name", "message"})
_OBSERVATION_FAILURE_KEYS = frozenset({
    "status", "detail", "revive_attempted_at", "revive_result", "next_revive_not_before", "message"})
_OBSERVATION_PREDICTION_STATUSES = ("created", "linked_to_existing")
_OBSERVATION_OPTIONAL = (*_OBSERVATION_FAILURES.values(), *_OBSERVATION_CONFLICTS, "similar_existing_incomplete",
                         "person_mentions")


def _observation_failure_form(value) -> dict:
    """The stored form of one `<role>_embedding_failure` block: the declared keys only. The exception text and the
    message are the call's own and are left out; the owner's own store-failure code is kept. An undeclared sub-key is
    an error."""
    if not (isinstance(value, dict) and set(value) == _OBSERVATION_FAILURE_KEYS and value["status"] == "failed"
            and value["revive_result"] in _REVIVE_RESULTS):
        raise ValueError("engram_add_observation: an embedding failure block is not the declared one")
    return {"status": value["status"],
            "detail": value["detail"] if value["detail"] == core.EMBED_STORE_FAILED_CODE else None,
            "revive_attempted_at": value["revive_attempted_at"], "revive_result": value["revive_result"],
            "next_revive_not_before": value["next_revive_not_before"], "message": None}


def _observation_form(reply: dict) -> dict:
    """The stored form of an observation op's reply, built from the declared paths: every `scalar` as it is, every
    `echo` and `store_read` leaf empty. A key or a sub-key with no declaration is an error, and no text of the error
    holds a key or a value of the reply."""
    form: dict = {}
    for key, value in reply.items():
        if key in _OBSERVATION_KEYS:
            form[key] = value
        elif key in _OBSERVATION_FAILURES.values():
            form[key] = _observation_failure_form(value)
        elif key in _OBSERVATION_CONFLICTS:
            if not isinstance(value, dict) or set(value) != {"existing", "attempted"}:
                raise ValueError("engram_add_observation: a conflict block is not the declared one")
            keeps = key == "evidence_type_conflict" and _observation_mod._op_in(
                value["existing"], _observation_mod._OP_EVIDENCE_TYPES)
            form[key] = {"existing": value["existing"] if keeps else None, "attempted": None}
        elif key == "similar_existing_incomplete":
            if not (_observation_mod._search_outcome_ok(value) and value["ran"] != "full"):
                raise ValueError("engram_add_observation: the search outcome is not a declared one")
            form[key] = {"ran": value["ran"], "reason": value["reason"]}
        elif key == "person_mentions":
            if not (isinstance(value, list) and all(isinstance(m, dict) and set(m) == _OBSERVATION_MENTION_KEYS
                                                     for m in value)):
                raise ValueError("engram_add_observation: a person mention is not the declared one")
            form[key] = [{"person_id": m["person_id"], "person_name": None, "message": None} for m in value]
        else:
            raise ValueError("engram_add_observation: the reply holds a key this tool does not declare")
    return form


def _checked_observation_form(form: dict, params: dict) -> None:
    """ValueError unless `form` is a stored form of this call: exactly the declared keys, each of the declared
    values, and facts that agree with the call (a failure only for a row the call made). Used when the row is
    written and when it is read; the text holds no value of the form."""
    bad = ValueError("engram_add_observation: the stored form of the reply is not one of this call")
    if not isinstance(form, dict) or not set(form) <= _OBSERVATION_KEYS | set(_OBSERVATION_OPTIONAL):
        raise bad
    node_id, evidence_id, prediction_id = form.get("observation_id"), form.get("evidence_id"), form.get("prediction_id")
    ids = [value for value in (node_id, evidence_id, prediction_id) if value is not None]
    if not (form.get("status") == "created" and all(isinstance(v, str) and _ids.NODE_ID_RE.fullmatch(v) for v in ids)
            and isinstance(node_id, str) and isinstance(evidence_id, str)
            and type(form.get("evidence_created")) is bool and form.get("node_type") == params.get("node_type")
            and type(form.get("confidence")) in (int, float) and _observation_mod._op_in(form.get("node_type"), _observation_mod._OP_NODE_TYPES)
            and (form.get("evidence_source_type") is None or _observation_mod._op_in(
                form["evidence_source_type"], core.VALID_SOURCE_TYPES))
            and (form.get("metadata_replaced") is None or _observation_mod._op_in(
                form["metadata_replaced"], _observation_mod.METADATA_KINDS))
            and ("prediction_id" in form) == ("prediction_status" in form)
            and form.get("prediction_status", "created") in _OBSERVATION_PREDICTION_STATUSES
            and (prediction_id is None or (form["node_type"] == "observation_predictive" and params.get("predicted_event")))
            and (not form["evidence_created"] or params.get("evidence_form") == "url")
            and (params.get("evidence_form") != "id" or evidence_id == params.get("evidence_id"))):
        raise bad
    made = {"observation": True, "evidence": form["evidence_created"], "prediction": form.get("prediction_status") == "created"}
    for role, key in _OBSERVATION_FAILURES.items():
        if key in form:
            if not made[role]:
                raise bad
            block = form[key]
            if not (isinstance(block, dict) and set(block) == _OBSERVATION_FAILURE_KEYS and block["status"] == "failed"
                    and block["revive_result"] in _REVIVE_RESULTS and block["message"] is None
                    and (block["detail"] is None or block["detail"] == core.EMBED_STORE_FAILED_CODE)):
                raise bad
    for key in _OBSERVATION_CONFLICTS:
        if key in form:
            conflict = form[key]
            if not (isinstance(conflict, dict) and set(conflict) == {"existing", "attempted"} and conflict["attempted"] is None
                    and (conflict["existing"] is None or (key == "evidence_type_conflict"
                                                          and _observation_mod._op_in(
                                                              conflict["existing"], _observation_mod._OP_EVIDENCE_TYPES)))):
                raise bad
    if "similar_existing_incomplete" in form and form["similar_existing_incomplete"] != params.get("similar_outcome"):
        raise bad
    if "similar_existing_incomplete" not in form and params.get("similar_outcome", {}).get("ran") != "full":
        raise bad
    mentions = form.get("person_mentions")
    if mentions is not None and not (
            isinstance(mentions, list) and all(
                isinstance(m, dict) and set(m) == _OBSERVATION_MENTION_KEYS and isinstance(m["person_id"], str)
                and m["person_name"] is None and m["message"] is None for m in mentions)):
        raise bad


def check_observation_reply(params: dict, reply: dict) -> None:
    """The check of a fresh observation reply, inside the write's transaction."""
    _checked_observation_form(_observation_form(reply), params)


_REBUILD_KEY = "cache_rebuild"
_STORED_REBUILD_KEY = "$rebuild"


def trace_indexes(conn, reply: dict) -> dict:
    """{field: index} of the entry this call appended to the node's `field_traces`, for each field of the reply's
    `field_traces_delta`. Read inside the write's transaction, so it is the last entry of each list."""
    delta = reply.get("field_traces_delta")
    if not delta:
        return {}
    node = _node(conn, reply.get("node_id"))
    traces = core._metadata_dict(node[1]).get("field_traces", {})
    return {field: len(traces[field]) - 1 for field in delta}


_FAILURE_KEY = "embedding_failure"
#: The values of a failure block's `revive_result`. "recovered" is none of them: it goes with an embedded node only.
_REVIVE_RESULTS = (None, "still-failing", "cooldown")


def _failure_block(form: dict, block: "dict | None") -> dict:
    """The `embedding_failure` of a create's reply, built by the one function from the stored fields. The outcome is
    what happened when the node was written; an embedder's exception text comes from the call's own block, and is
    left out when this call's block holds none. A stored status or revive result that the body never gives raises
    ValueError, whose text holds no value of the form."""
    if form.get("status") != "failed" or form.get("revive_result") not in _REVIVE_RESULTS:
        raise ValueError("embedding_failure: the stored form holds a value this block never has")
    stored_code = form.get("detail") == core.EMBED_STORE_FAILED_CODE
    sent = None if stored_code else (block or {}).get("failure")
    reply = core._embedding_response_block(core.EmbeddingOutcome(
        status=form.get("status"), node_id="", stage="store" if stored_code else "embed",
        detail=form["detail"] if stored_code else (sent or {}).get("detail"),
        revive_attempted_at=form.get("revive_attempted_at"), revive_result=form.get("revive_result"),
        next_revive_not_before=form.get("next_revive_not_before")))
    if not stored_code and sent is None:
        del reply["detail"]
    return reply


#: The reply fields that hold one block per linked node, `{side: {id, claim}}`.
_LINKED_KEYS = ("goals", "conflicts")


def _linked_form(tool: str, declared: dict, field: str, linked) -> dict:
    """The stored form of a nested linked-nodes field, by its declared sub-paths. A sub-key with no declared class,
    or a value that is no dict, raises ValueError."""
    if not isinstance(linked, dict):
        raise ValueError(f"{tool}: the reply key {field!r} has no declared field class for a non-dict value")
    form: dict = {}
    for side, node in linked.items():
        form[side] = {}
        for key, value in node.items():
            path = f"{field}.{side}.{key}"
            if path not in declared:
                raise ValueError(f"{tool}: the reply key {path!r} has no declared field class")
            form[side][key] = None if declared[path] in (_E, _R) else value
    return form


def minimal_form(tool: str, reply: dict, indexes: "dict | None" = None) -> dict:
    """The stored form of a success reply: every `scalar` value as it is, every `echo` and `store_read` field
    present (so key order is kept) but empty, and the post-commit slot under its stored name. No free text: a key
    with no declared class raises ValueError, inside the write's transaction."""
    if tool in FOCUS_WRITES:
        return _focus_minimal_form(tool, reply, indexes)
    if tool == "engram_add_observation":
        return _observation_form(reply)
    declared = REPLY_FIELDS[tool]
    form: dict = {}
    for key, value in reply.items():
        if key == _REBUILD_KEY:
            form[_STORED_REBUILD_KEY] = value[core.POST_COMMIT_SLOT]
        elif key not in declared:  # before every by-name branch below: they are not declarations
            raise ValueError(f"{tool}: the reply key {key!r} has no declared field class")
        elif declared[key] in (_E, _R):
            form[key] = None
        elif key == _FAILURE_KEY and isinstance(value, dict):
            form[key] = {k: (v if declared.get(f"{key}.{k}") != _E or v == core.EMBED_STORE_FAILED_CODE else None)
                         for k, v in value.items()}
        elif key == "edge" and isinstance(value, dict):
            form[key] = {k: (None if declared.get(f"edge.{k}") == _E else v) for k, v in value.items()}
        elif key in _LINKED_KEYS:
            form[key] = _linked_form(tool, declared, key, value)
        elif key == "field_traces_delta":
            # The old value stays in the node: the row holds where to read it.
            form[key] = {field: {"index": (indexes or {}).get(field), "changed_at": entry.get("changed_at")}
                         for field, entry in value.items()}
        elif key == "confidence_recompute" and isinstance(value, dict):
            form[key] = {k: ({"code": _skip_code(v)} if k == "reason" else v) for k, v in value.items()}
        elif key == "old_status":
            form[key] = value if value in _TASK_STATUSES else None
        elif key == "from_tier":
            form[key] = value if value in _trust_mod.TIER_RANK else None
        else:
            form[key] = value
    if tool in CODED_CREATES:
        form[_STORED_CODES_KEY] = _checked_letters(tool, indexes)  # inside the write's transaction: nothing is stored
    if tool == "engram_add_task":
        _checked_task_form(form)  # inside the write's transaction, like the letters
    if tool == "engram_add_lesson":
        _checked_lesson_form(form)
    return form


def echo_values(tool: str, params: dict, facts: "dict | None" = None) -> dict:
    """The `echo` fields of this call's reply, from its own params (and the body's own normalisation). `facts`: the
    call's `server_facts` block, for `engram_report_feeling`."""
    if tool == "engram_report_feeling":
        return {"claim": _tasks_mod._feeling_claim(params["reported_state"]),
                "nudge_source": facts["nudge_source"],
                "categorical_tag": _tasks_mod._feeling_tag(params.get("categorical_tag")),
                "intensity_hint": _tasks_mod._feeling_intensity(params.get("intensity_hint", -1.0))[0],
                "context_fingerprint": {key: facts[key] for key in _tasks_mod._FINGERPRINT_KEYS}}
    if tool == "engram_update_person":
        updates = params.get("updates") or {}
        return {"updated_fields": {f: _trust_mod._person_field_value(f, v) for f, v in updates.items()}}
    if tool == "engram_update_lesson":
        return {"updated_fields": dict(params.get("updates") or {})}
    if tool == "engram_set_person_lineage":
        parsed = _trust_mod._parse_model_id(str(params.get("model_id", "")).strip())
        return {f"model_{k}": v for k, v in parsed.items()}
    if tool == "engram_retype_edge":
        return {"reason": params.get("reason", "")}
    if tool == "engram_ask":
        return {"question": params.get("question"), "message": _derive_mod._ASK_QUEUED_MESSAGE,
                "category": params.get("category"), "lacks": params.get("lacks"),
                "bears_on": _derive_mod._ask_bears_on_ids(params.get("bears_on", "")),
                "context_nodes": _derive_mod._ask_context_ids(params.get("context_ids", ""))}
    if tool == "engram_goal_tension":
        return {"description": params.get("description"),
                "analysis": params.get("analysis") or _epistemic_mod._NOT_ANALYZED}
    if tool == "engram_add_conjecture":
        summary = core._validate_recall_fields(params.get("recall_summary"), None)[0]
        return {"claim": params.get("claim"),
                "context_nodes": _derive_mod._ask_context_ids(params.get("context_ids", "")),
                "recall_summary_overrun": core._recall_summary_overrun_note(len(summary or ""))}
    if tool == "engram_contradict":
        return {"description": params.get("description"),
                "root_cause": params.get("root_cause") or _derive_mod._ROOT_CAUSE_NOT_ANALYZED}
    if tool == "engram_add_axiom":
        return {"claim": params.get("claim"),
                "context_nodes": _derive_mod._ask_context_ids(params.get("context_ids", ""))}
    if tool == "engram_add_definition":
        summary = core._validate_recall_fields(params.get("recall_summary"), None)[0]
        return {"term": params.get("term"), "definition": params.get("definition"),
                "context_nodes": _derive_mod._ask_context_ids(params.get("context_ids", "")),
                "recall_summary_overrun": core._recall_summary_overrun_note(len(summary or ""))}
    if tool == "engram_add_goal":
        return {"claim": params.get("claim"), "motivation": params.get("motivation"),
                "context_nodes": _derive_mod._ask_context_ids(params.get("context_ids", ""))}
    if tool == "engram_derive":
        summary = core._validate_recall_fields(params.get("recall_summary"), None)[0]
        return {"claim": params.get("claim"),
                "logical_chain_preview": params.get("logical_chain", "")[:200],
                "supporting_nodes": _derive_mod._derive_ids(params.get("supporting_ids", "")),
                "use_stale_retired": core.USE_STALE_RETIRED_NOTICE,
                "recall_summary_overrun": core._recall_summary_overrun_note(len(summary or ""))}
    if tool == "engram_add_person":
        return {"name": params.get("name", "").strip(),
                "relation": _trust_mod._person_relation(params.get("relation"), params.get("role")),
                "aliases": _trust_mod._person_aliases(params.get("aliases")),
                "context_nodes": _derive_mod._ask_context_ids(params.get("context_ids", "")),
                "deprecation_warning": _trust_mod._ROLE_DEPRECATION}
    if tool == "engram_add_cornerstone":
        return {"tag": params.get("tag"), "title": params.get("title"),
                "generalized_by": list(dict.fromkeys(_csv_ids(params.get("generalized_by"))))}
    if tool in ("engram_register_exemplar", "engram_lesson_register_incident"):
        return {"edge.note": params.get("note") or None}
    if tool == "engram_add_task":
        goal_id, parent_id = params.get("goal_id"), params.get("parent_task_id")
        return {"description": params.get("description"),
                "serves_goal": goal_id, "non_current_goal_id": goal_id,
                "parent_task": parent_id, "non_current_parent_task_id": parent_id}
    if tool == "engram_add_lesson":
        ids = _epistemic_mod._lesson_ids
        summary = core._validate_recall_fields(params.get("recall_summary"), None)[0]
        return {"claim": params.get("claim"),
                "reasoning_type": params.get("reasoning_type", "inductive_generalization"),
                "scaffolding_nudge": params.get("scaffolding_nudge"),
                "prevention_type": params.get("prevention_type", "advisory"),
                "tripwire_priority": params.get("tripwire_priority", "normal"),
                "incident_nodes": list(dict.fromkeys(ids(params.get("incident_ids", "")))),
                "context_nodes": ids(params.get("context_ids", "")),
                # From the call, not from a new look in the store: a parent may have been superseded since.
                "generalized_by": list(dict.fromkeys(ids(params.get("generalized_by", "")))),
                "unarmed_warning": _epistemic_mod._UNARMED_WARNING,
                "recall_summary_overrun": core._recall_summary_overrun_note(len(summary or ""))}
    return {}


def _node(conn, node_id) -> "tuple | None":
    row = conn.execute("SELECT claim, metadata, type, quote_type FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return None if row is None else (row[0], row[1], row[2], row[3])


#: The clock of the structure walk's deadline; read at call time, so a test can give its own.
_walk_clock = time.monotonic
#: SQLite virtual-machine instructions between two clock reads inside one statement.
_WALK_PROGRESS_INSTRUCTIONS = 1000
_WALK_CUT_WARNING = ("Structure warnings were NOT computed (the walk ran past its deadline); "
                     "the derivation was created.")


class _WalkCut(BaseException):
    """The walk's deadline passed between two statements. Not an `Exception`: no handler inside the walk
    may take it for a failed read and go on."""


class _WalkConn:
    """The lent connection as the structure walk sees it: each statement starts only before the deadline."""

    def __init__(self, conn, expired):
        self._conn, self._expired = conn, expired

    def execute(self, *args):
        if self._expired():
            raise _WalkCut
        return self._conn.execute(*args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _walk_structure(conn, reasoning_type: str, premise_ids: list, deadline: float) -> list:
    """`core._validate_reasoning_structure` with an end. `deadline` is absolute on `_walk_clock`. Past it the
    answer is the one `_WALK_CUT_WARNING`: never an empty list, never the part that was found. Two checks,
    because neither covers the other: the progress handler stops one long statement, and `_WalkConn` stops a
    Python loop of short ones, which the handler may never be called for. Any other error is raised."""
    cut: list = []

    def expired() -> bool:
        if _walk_clock() < deadline:
            return False
        cut.append(True)
        return True

    conn.set_progress_handler(lambda: 1 if expired() else 0, _WALK_PROGRESS_INSTRUCTIONS)
    try:
        warnings = core._validate_reasoning_structure(_WalkConn(conn, expired), reasoning_type, premise_ids)
    except _WalkCut:
        pass
    except sqlite3.OperationalError as exc:
        # Ours only if our own check said so and SQLite reports an interrupt.
        if not (cut and (getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_INTERRUPT", 9)
                         or str(exc) == "interrupted")):
            raise
    finally:
        conn.set_progress_handler(None, 0)
    return [_WALK_CUT_WARNING] if cut else warnings


def _derive_store_values(conn, form: dict, params: dict, walk_deadline: float) -> dict:
    """The `store_read` fields of a derive reply. `context_nodes`: the passed ids, in the passed order, each once, that
    have an edge from the new node (one that is also a premise gets its context edge too).
    `structure_warnings`: computed again from the current store, up to `walk_deadline` (`_walk_structure`)."""
    node_id = form.get("derivation_id")
    node = _node(conn, node_id)
    if node is None:
        return {}
    out: dict = {
        "context_nodes": [
            cid for cid in dict.fromkeys(_derive_mod._ask_context_ids(params.get("context_ids", "")))
            if _bindable(cid) and conn.execute(
                "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ?",
                (node_id, cid)).fetchone()],
    }
    if "structure_warnings" in form:
        try:
            warnings = _walk_structure(
                conn, form["reasoning_type"], _derive_mod._derive_ids(params.get("supporting_ids", "")),
                walk_deadline)
        except Exception as exc:  # noqa: BLE001 -- committed: advice that cannot be had must not cost the reply its id
            _LOG.warning("%s: the structure warnings could not be computed", node_id, exc_info=True)
            warnings = [f"Structure warnings could not be computed ({type(exc).__name__}); the derivation was created."]
        if warnings:
            out["structure_warnings"] = warnings
    if "built_on_contested" in form:
        contested = core._metadata_dict(node[1]).get("built_on_contested")
        if contested:
            out["built_on_contested"] = contested
    return out


def _observation_store_values(conn, form: dict, params: dict) -> dict:
    """The `store_read` fields of an observation reply: what the evidence row holds now for each conflict, and the
    people the claim mentions among the current ones (a plain read)."""
    out: dict = {}
    node = _node(conn, form.get("evidence_id"))
    metadata = core._metadata_dict(node[1]) if node is not None else {}
    for key, field in (("evidence_type_conflict", "evidence_type"), ("original_url_conflict", "original_url")):
        if key in form and field in metadata:
            out[f"{key}.existing"] = metadata[field]
    mentions = _observation_mod._observation_person_mentions(conn, params.get("claim", ""))
    if mentions:
        out["person_mentions"] = mentions
    return out


def store_values(conn, tool: str, form: dict, params: "dict | None" = None,
                 walk_deadline: float = float("inf")) -> dict:
    """The `store_read` fields of the reply `form` describes, read from the committed store. A field whose node
    is no longer there is left out. `params`: the call's own params (`engram_derive` needs them). `walk_deadline`:
    where `engram_derive`'s structure walk stops."""
    if tool in FOCUS_WRITES:
        return _focus_store_values(conn, form)
    if tool == "engram_derive":
        return _derive_store_values(conn, form, params or {}, walk_deadline)
    out: dict = {}
    if tool == "engram_add_observation":
        return _observation_store_values(conn, form, params or {})
    if tool == "engram_update_task":
        node = _node(conn, form.get("task_id"))
        if node is not None:
            out["description"] = node[0]
            out["scope"] = core._metadata_dict(node[1]).get("scope", "routine")
    elif tool in ("engram_register_exemplar", "engram_lesson_register_incident"):
        node = _node(conn, form.get("target_id"))
        if node is not None:
            out["target_claim"] = node[0]
    elif tool in ("engram_goal_tension", "engram_contradict"):
        for field in _LINKED_KEYS:
            for side, linked in form.get(field, {}).items():
                node = _node(conn, linked.get("id"))
                if node is not None:
                    out[f"{field}.{side}.claim"] = node[0]
    elif tool == "engram_add_special_moment":
        node = _node(conn, form.get("person_id"))
        if node is not None:
            moments = core._metadata_dict(node[1]).get("special_moments", [])
            out["special_moments"] = moments
            out["slot_count"] = len(moments)
    elif tool in ("engram_update_person", "engram_update_lesson"):
        out["field_traces_delta"] = _old_values(conn, form)
    elif tool == "engram_link_about" and "special_moment_suggestion" in form:
        person_id = form.get("person_id")
        node = _node(conn, person_id)
        if node is not None:
            name = core._metadata_dict(node[1]).get("name", person_id)
            out["special_moment_suggestion"] = _cornerstone_mod._special_moment_suggestion(
                person_id, name, form.get("node_id"))
    elif tool == "engram_retype_edge":
        recompute = form.get("confidence_recompute") or {}
        code = (recompute.get("reason") or {}).get("code")
        node = _node(conn, form.get("source_id")) if code else None
        if node is not None:
            out["confidence_recompute.reason"] = core.confidence_skip_reason(code, node[2], node[3])
    return out


def _old_values(conn, form: dict) -> dict:
    """{field: old value} from the node's own trace: the entry at the stored index, and only if it carries the
    stored `changed_at`. A field with no such entry is left out (an old value of null is a value, and is kept)."""
    node = _node(conn, form.get("node_id"))
    traces = core._metadata_dict(node[1]).get("field_traces") if node is not None else None
    out: dict = {}
    for field, stored in form.get("field_traces_delta", {}).items():
        entries = traces.get(field) if isinstance(traces, dict) else None
        index = stored.get("index")
        entry = entries[index] if isinstance(entries, list) and isinstance(index, int) \
            and 0 <= index < len(entries) else None
        if isinstance(entry, dict) and "prior_value" in entry and entry.get("changed_at") == stored.get("changed_at"):
            out[field] = entry["prior_value"]
        else:
            _LOG.warning("%s: the old value of field %r is not in the node's trace; left out of the reply",
                         form.get("node_id"), field)
    return out


def _observation_render(form: dict, params: dict, stored: dict, blocks: "dict | None") -> dict:
    """The agent's reply of an observation op, from the stored form, the call's own params and blocks, and what the
    store gives now (`stored`). The fresh answer and a replay both come through here. The people are worked out from
    the claim over the people now, so a replay may name another list; the conflicts say what the row holds now."""
    _checked_observation_form(form, params)
    reply: dict = {}
    for key, value in form.items():
        if key in _OBSERVATION_FAILURES.values():
            role = key.removesuffix("_embedding_failure")
            reply[key] = _failure_block(value, (blocks or {}).get(role))
        elif key in _OBSERVATION_CONFLICTS:
            existing = value["existing"] if value["existing"] is not None else stored.get(f"{key}.existing")
            reply[key] = {**({"existing": existing} if existing is not None or f"{key}.existing" in stored else {}),
                          "attempted": params["evidence_type" if key == "evidence_type_conflict" else "original_url"]}
        elif key == "person_mentions":
            continue  # worked out from the claim below, whatever the row held
        else:
            reply[key] = value
    if stored.get("person_mentions"):
        reply["person_mentions"] = stored["person_mentions"]
    return reply


def render(tool: str, form: dict, params: dict, post_results: list, stored: dict,
           block: "dict | None" = None, facts: "dict | None" = None) -> dict:
    """The agent's reply from the stored form, the call's params, the post-commit results and the values read
    from the store (`stored`, from `store_values`). The fresh answer and a replay both come through here.
    `block`: the vector block of a create's call. `facts`: its `server_facts` block, if it has one."""
    if tool in FOCUS_WRITES:
        return _focus_render(tool, form, params, stored)
    if tool == "engram_add_observation":
        return _observation_render(form, params, stored, block)
    declared = REPLY_FIELDS[tool]
    echoed = echo_values(tool, params, facts)
    if tool == "engram_report_feeling":
        _checked_feeling(form, params)
        # A stored form holds no value in an `echo` field; one that does is not a row this code wrote.
        if any(value is not None for key, value in form.items() if declared.get(key) == _E):
            raise ValueError("engram_report_feeling: the stored form of the reply holds a value in an echo field")
    if tool == "engram_add_task":
        _checked_task_keys(_checked_task_form(form), params)
        echoed["implements"] = _task_implements(form, params)  # needs the new id, so it is not in `echo_values`
    if tool == "engram_add_lesson":
        _checked_lesson_keys(_checked_lesson_form(form), params)
    if "context_nodes" in echoed:  # #5524: these come from the params, so the new node's own id is taken out again
        echoed["context_nodes"] = core._without_self_id(echoed["context_nodes"], form.get(CREATED_ID_KEYS[tool]))
    if tool in CODED_CREATES:
        echoed.update(_checked_lists(tool, form, _rebuilt_support_lists(params, form.get(_STORED_CODES_KEY))))
    reply: dict = {}
    for key, value in form.items():
        if key == _STORED_CODES_KEY:
            continue
        if key == _STORED_REBUILD_KEY:
            if value < len(post_results):
                reply[_REBUILD_KEY] = post_results[value]
        elif declared.get(key) == _E:
            reply[key] = echoed.get(key)
        elif declared.get(key) == _R:
            if key in stored:
                reply[key] = stored[key]
        elif key == _FAILURE_KEY and isinstance(value, dict):
            reply[key] = _failure_block(value, block)
        elif key == "edge" and isinstance(value, dict):
            reply[key] = {k: echoed.get(f"edge.{k}", v) for k, v in value.items()}
        elif key in _LINKED_KEYS and isinstance(value, dict):
            # A `store_read` sub-field whose node is no longer there is left out.
            reply[key] = {
                side: {k: stored.get(f"{key}.{side}.{k}", v) for k, v in node.items()
                       if declared[f"{key}.{side}.{k}"] != _R or f"{key}.{side}.{k}" in stored}
                for side, node in value.items()}
        elif key == "field_traces_delta":
            old = stored.get("field_traces_delta", {})
            reply[key] = {field: {**({"prior_value": old[field]} if field in old else {}),
                                  "changed_at": entry["changed_at"]}
                          for field, entry in value.items()}
        elif key == "confidence_recompute" and isinstance(value, dict):
            block = {}
            for k, v in value.items():
                if k != "reason":
                    block[k] = v
                elif "confidence_recompute.reason" in stored:
                    block[k] = stored["confidence_recompute.reason"]
            reply[key] = block
        else:
            reply[key] = value
    skipped = [r["detail"] for r in post_results if isinstance(r, dict) and r.get("status") == _SKIPPED]
    if skipped:
        reply["post_commit"] = {
            "status": _SKIPPED,
            "detail": "The write committed; do not repeat the call. Skipped after the commit: " + "; ".join(skipped),
        }
    return reply


# --- the post-commit part -----------------------------------------------------------------------------------

#: The tools whose body reaches a cache rebuild or the enactment reset. A cell measures this against the bodies.
POST_COMMIT_TOOLS = frozenset({
    "engram_add_edge", "engram_remove_edge", "engram_retype_edge", "engram_update_lesson",
    "engram_lesson_register_incident", "engram_register_exemplar", "engram_goal_tension", "engram_add_task",
    "engram_add_lesson",
})

#: Run when a committed write's own list of post-commit calls cannot be recovered (its reply was too large to
#: store). Rebuilds are derived from the store, so running all of them is safe.
ALL_REBUILDS = (["incidents"], ["anchors"], ["triggers"])


_SKIPPED = "skipped"


def skipped_step(call) -> dict:
    """The result of a post-commit call that did not run because a lock it needs was not free in time."""
    name, *args = call
    if name == "reset":
        what = (f"the enactment count of {args[0]} was not reset; it stays as it was until the next exemplar or "
                "incident registered against it")
    else:
        what = f"the {name} cache was not rebuilt; the next write that rebuilds it brings it up to date"
    return {"status": _SKIPPED, "detail": f"a lock was not free in time, so {what}"}


def run_post_commit(calls, lock_deadline: "float | None" = None) -> list:
    """Run the deferred calls in order, after the commit, with a connection lent to `_get_db`. A failure is the
    call's own result, never the write's: the bodies keep `{"status": "error", ...}` for a failed rebuild. With
    `lock_deadline` (time.monotonic()) the enactment reset gives up on its file lock then, and says it was
    skipped."""
    results = []
    for name, *args in calls:
        try:
            if name == "incidents":
                result = core._rebuild_incidents_cache()
            elif name == "anchors":
                result = core._rebuild_cornerstone_anchors_cache()
            elif name == "triggers":
                result = core._rebuild_principle_triggers()
            elif name == "reset":
                result = core._reset_principle_enactments(*args, lock_deadline=lock_deadline)
            else:
                raise KeyError(name)
        except core.PostCommitLockBusy:
            _LOG.warning("post-commit %s skipped: its lock was not free in time", name)
            result = skipped_step((name, *args))
        except Exception as exc:  # noqa: BLE001 -- best-effort, as in the bodies
            _LOG.warning("post-commit %s failed (%s)", name, type(exc).__name__)
            result = {"status": "error", "detail": str(exc)}
        results.append(result)
    return results


# --- read-back ----------------------------------------------------------------------------------------------


def _bindable(text: str) -> bool:
    """False for a string SQLite cannot encode (a lone surrogate): no node has it as its id."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def mentioned_ids(*values) -> list:
    """Every short string in the params and the reply: the candidates for the read-back. They are only ever
    bound as parameters; one that names no node matches no row, and one that cannot be bound is left out."""
    found: set = set()
    pending = list(values)
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and 0 < len(value.strip()) <= 256 and _bindable(value):
            found.add(value.strip())
    return sorted(found)


class CreatedIdRefused(ValueError):
    """A reply key a tool declared in `MENTIONED_ID_KEYS` holds no node id, or an id that no row has. The message
    names the key and never repeats the value."""


def created_ids(conn, tool: str, reply: dict) -> list:
    """The ids the read-back of a create follows: the id the tool creates (`CREATED_ID_KEYS`, KeyError when the
    reply lacks it, as before) and then the ids it declares in `MENTIONED_ID_KEYS`. A declared key the reply lacks is
    skipped. A declared value that is not a node id, or an id that no row has, raises `CreatedIdRefused`."""
    found = [reply[CREATED_ID_KEYS[tool]]]
    for key in MENTIONED_ID_KEYS.get(tool, ()):
        if key not in reply:
            continue
        value = reply[key]
        if not isinstance(value, str) or _ids.NODE_ID_RE.fullmatch(value) is None:
            raise CreatedIdRefused(f"the reply holds no node id under {key}")
        if conn.execute("SELECT 1 FROM nodes WHERE id = ?", (value,)).fetchone() is None:
            raise CreatedIdRefused(f"no row has the id the reply names under {key}")
        if value not in found:
            found.append(value)
    return found


def create_snapshot(conn, ids, new_ids) -> list:
    """The read-back of a create: `write_snapshot` over `ids` and the new ids, and what each of them holds as text:
    the claim, or for an evidence row the sha256 of its url and its title, and for a prediction the sha256 of its
    event (neither has a claim). `new_ids` is a list; one id gives what it always gave. An id that no row has adds
    nothing, so a row lost after the commit changes the snapshot."""
    if isinstance(new_ids, str):
        new_ids = [new_ids]
    texts: list = []
    for node_id in new_ids:
        for row in conn.execute("SELECT type, claim, source_url, source_title, predicted_event FROM nodes "
                                "WHERE id = ?", (node_id,)).fetchall():
            if row[0] == "evidence":
                texts.append((row[0], _digest(row[2]), _digest(row[3])))
            elif row[0] == "prediction":
                texts.append((row[0], _digest(row[4])))
            else:
                texts.append((row[0], row[1]))
    return texts + write_snapshot(conn, sorted(set(ids) | set(new_ids)))


def _digest(text) -> "str | None":
    return None if text is None else hashlib.sha256(str(text).encode("utf-8", "surrogatepass")).hexdigest()


def summaries_snapshot(conn, ids) -> list:
    """The read-back of a recall-summaries write: `write_snapshot` (which holds the node's metadata, so its refresh
    mark) and, for each of `ids` that is a node, the summary, the keywords, the two "needs work" marks and the vector.
    The texts are held as their sha256 only: the snapshot is compared and dropped, never stored, logged or returned."""
    extra = []
    for node_id in ids:
        row = conn.execute("SELECT id, recall_summary, recall_keywords, needs_tightening, summary_missing, embedding "
                           "FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if row is not None:
            extra.append((row[0], _digest(row[1]), _digest(row[2]), row[3], row[4], _digest(row[5])))
    return write_snapshot(conn, ids) + extra


def write_snapshot(conn, ids) -> list:
    """The columns a write of this unit sets, for each of `ids` that is a node, and the edges leaving it. The
    columns a read also restamps (utility, recall, importance score) are left out."""
    snapshot: list = []
    for node_id in ids:
        row = conn.execute(
            "SELECT id, status, is_current, metadata, trust_tier, importance_base, confidence "
            "FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            continue
        snapshot.append(tuple(row))
        snapshot.extend(tuple(edge) for edge in conn.execute(
            "SELECT source_id, target_id, relation, metadata FROM edges WHERE source_id = ? "
            "ORDER BY target_id, relation", (node_id,)).fetchall())
    return snapshot
