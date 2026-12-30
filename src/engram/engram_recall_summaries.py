"""engram_recall_summaries — recall-summary write (family I) impl for the ENGRAM MCP server.

Extracted from server.py in #872 wave 2.

HOUSE RULES (mirror engram_core.py § HOUSE RULES):
- Access shared state ONLY via ``import engram_core as core; core.NAME`` — never
  via ``from engram_core import NAME``.
- This module must not import server.py (acyclic: server → family → core).
- No module-level mutable assignments — all state lives in engram_core.
"""

import json
import os

import engram_core as core
import engram_embedding_publish as publish
from engram_tool_reads import _take_override_lesson
from tools.recall_summary_validator import validate_summary_entry


# ---------------------------------------------------------------------------
# Recall summary write tool (batch)
# ---------------------------------------------------------------------------
# Constants and per-entry validation live in tools/recall_summary_validator.py
# (single source of truth).


# DESIGN INTENT — engram_set_recall_summaries
# -------------------------------------------
# Batch-write recall_summary + recall_keywords across multiple nodes. These
# are the agent-curated short-form representations that drive the recall
# surfaces (auto-surface lossy hints + tier-1/tier-2 query result formatting).
# Quality of recall_summary directly determines whether the right nodes
# surface when the agent needs them.
#
# Sleep-cycle workflow: the engram-sleep skill's batch-summary-fairy dispatches
# generate recall_summary/keywords for the day's cohort, then the dream-master
# applies via this batch tool. Bulk-backfill workflow: when an agent first
# enables recall_summary curation, this tool seeds the whole graph at once.
#
# Best-effort semantics (no all-or-nothing): per-item validation; valid
# entries apply, invalid entries return per-item errors. Doesn't roll back
# the whole batch on one bad row.
#
# Idempotent at the curated-field level: re-writing the same node leaves the
# same summary/keywords, but still performs a strict embedding refresh so a
# same-input replay can repair stale vector data.
# Constants + per-entry validation live in tools/recall_summary_validator.py
# (single source of truth — used both here and by the batch-summary-fairy).
#
# File-based input (payload_json["summaries_file"]): an alternative to inline
# "summaries" for large batches (the sleep cycle's cohort-dispatch workflow
# writes its output to final_payload.json on disk — with the cohort cap
# removed this can run 40KB+, and re-typing that verbatim through the model
# to pass it inline is pure transcription waste with a silent failure mode).
# When "summaries_file" is given, this reads that path, parses it as JSON,
# and expects the SAME {"summaries": [...], "failures": [...]} shape that
# tools/recall_summary_payload.PayloadBuilder.to_json() emits (also what
# cohort_dispatch's "validate" subcommand writes to final_payload.json) —
# then proceeds down the identical apply path as the inline case. The path
# MUST be absolute: the MCP server is a long-lived process whose working
# directory is fixed at launch and is not guaranteed to track the calling
# agent's own (mutable, per-call) cwd — a relative path could silently
# resolve to an unrelated file. "summaries" and "summaries_file" together is
# a loud, ambiguous-input error; neither present is the existing
# missing-"summaries" error.

def _refresh_item(result) -> dict:
    """The reply fields of a refresh result: `refreshed`, or `pending` with the reason."""
    if result.status == "refreshed":
        return {"embedding_refresh": "refreshed"}
    return {"embedding_refresh": "pending", "embedding_refresh_reason": result.reason}


def _strict_refresh_embedding(conn, node_id: str, metadata_raw) -> tuple[dict, str | None]:
    """Refresh and verify one full recipe; restore both vector stores on failure.

    Thin wrapper over the shared primitive (#4651 part A) in compute mode: the
    strict refresh, its savepoint, the verification and the single
    marker-clearing path now live in engram_embedding_publish. ``metadata_raw``
    is kept only so the caller does not change; the primitive reads the row's
    metadata itself inside the same transaction (the summary UPDATE does not
    touch metadata, so it equals the value passed in).
    """
    result = publish.publish_embedding(conn, node_id)
    return _refresh_item(result), result.warning


class SummaryEntryRefused(Exception):
    """One entry was not written, for a named reason: `not_found` (no such node) or `not_current` (superseded).
    The text is the reason and nothing else, so a caller builds its own wording."""

    REASONS = frozenset({"not_found", "not_current"})

    def __init__(self, reason: str):
        if reason not in self.REASONS:
            raise ValueError("unknown summary entry refusal reason")
        super().__init__(reason)
        self.reason = reason


#: The closed reasons of a refused entry, each with ONE fixed detail and remedy (no text of the call is in them). The
#: owner turns each into a named refusal of the whole write. None of them is a name the owner uses for its own faults
#: (`unavailable`, `internal_error`, `busy`). Every remedy that names a flag names this tool's.
_FLAG_OFF = "set engramd.summaries_via_owner to false in $ENGRAM_HOME/config.json"
_SAME_BUILD = "put the MCP server and the owner on the same build and repeat the call, or " + _FLAG_OFF
ENTRY_REFUSALS = {
    "not_found": ("no node has this id; nothing was written", "check the id with engram_query, then repeat the call"),
    "not_current": ("the node is not current (superseded); nothing was written",
                    "write the summary of its current successor instead"),
    "malformed_metadata": ("the node's metadata is not a JSON object; nothing was written",
                           "repair the node's metadata, then repeat the call"),
    "recipe_changed": ("the vector is not of the text of the node as written; nothing was written",
                       "repeat the call, in case the node changed while it ran; if it persists, " + _SAME_BUILD),
    "epoch_changed": ("the vector was made by another embedding model or dimension than this store's; nothing was "
                      "written",
                      "reconnect the MCP server and restart the owner so both read the same embedding config, then "
                      "repeat the call, or " + _FLAG_OFF),
    "invalid_vector": ("the vector sent with the call is not one the store can hold; nothing was written",
                       "check the embedding model in $ENGRAM_HOME/config.json, then repeat the call"),
    "empty_text": ("the node has no text to embed; nothing was written", "give the node text, then repeat the call"),
    "check_failed": ("a check on the vector could not be run; nothing was written",
                     "repeat the call with a fresh request_id; if it persists, " + _FLAG_OFF),
    "no_vector_block": ("the call carried no vector block to the body; nothing was written", _SAME_BUILD),
    "invalid_params": ("the vector block is none of the three kinds; nothing was written", _SAME_BUILD),
    "invalid_payload": ("the payload is not exactly one entry under 'summaries'; nothing was written",
                        'send {"summaries": [<one entry>]} and nothing else'),
    "invalid_entry": ("the entry is not a valid summary entry; nothing was written",
                      "correct the entry as the field named here asks, then repeat the call"),
}


def entry_refusal(reason: str, subject: "str | None" = None) -> "core.PreparedVectorRefused":
    """The named refusal of the whole write for a closed reason. `subject` is a field or key NAME, never a value."""
    detail, remedy = ENTRY_REFUSALS[reason]
    return core.PreparedVectorRefused(reason, f"{detail} ({subject})" if subject else detail, remedy)


#: Refusals of one entry that the server or the owner's own checks make, besides `ENTRY_REFUSALS`: the vector rules of the
#: owner's parameter check, a busy owner, a write the owner rolled back, and a request the client would not send. Each has ONE fixed detail and remedy.
LOOP_REFUSALS = {
    "bad_dimension": ENTRY_REFUSALS["invalid_vector"],
    "non_finite": ENTRY_REFUSALS["invalid_vector"],
    "unusable_norm": ENTRY_REFUSALS["invalid_vector"],
    "vector_not_prepared": ("the vector for this entry could not be prepared in this server process; nothing was "
                            "written", "see the MCP server's stderr, then repeat the call"),
    "busy": ("the owner was busy and nothing was written for this entry", "repeat the call for this entry"),
    "tool_body_rolled_back": ("the owner rolled the write back; nothing was written",
                              "repeat the call for this entry"),
    # the client's own checks, before it opens a socket
    "request_too_large": ("the entry is larger than one request to the owner may be; nothing was sent",
                          "shorten the entry, then repeat the call for it"),
    "request_not_serializable": ("the entry could not be made into a request; nothing was sent",
                                 "correct the entry, then repeat the call for it"),
}
#: Every reason that refuses ONE entry and lets the batch go on.
REFUSED_REASONS = frozenset(ENTRY_REFUSALS) | frozenset(LOOP_REFUSALS)
#: The reasons that say the owner cannot serve this tool here at all: every later entry would fail the same way.
NOT_SERVED_REASONS = frozenset({"owner_store_mismatch", "unknown_operation", "unregistered_template",
                                "create_guard_unavailable", "vec_unavailable", "vector_index_unavailable"})
_RESTART = "restart the owner on the current build"
#: What the entry that stopped the batch says, by its closed reason, and what the entries after it say. The last four
#: of the first group are not stops: they are the words of an entry that was sent and not confirmed or not known.
STOP_WORDS = {
    "unavailable": ("the engramd owner could not be reached (for example not running, or too busy), so this entry "
                    "was not written and nothing after it was attempted; start the owner if it is not running, and "
                    "repeat the call for this entry and the ones after it, or " + _FLAG_OFF),
    "owner_store_mismatch": ("the owner on this home's socket serves another store, so nothing was sent; start the owner "
                             "of THIS home and repeat the call for this entry and the ones after it, or " + _FLAG_OFF),
    "unknown_operation": ("the running owner does not know this tool and nothing after this entry was attempted; "
                          + _RESTART + " and repeat the call, or " + _FLAG_OFF),
    "unregistered_template": ("the running owner does not know the read this tool needs and nothing was written; "
                              + _RESTART + " and repeat the call, or " + _FLAG_OFF),
    "create_guard_unavailable": ("the owner's Python cannot protect the index tables during a vector write, so nothing "
                                 "was written; run the owner with Python 3.12 or newer, or " + _FLAG_OFF),
    "vec_unavailable": ("the owner has no vector extension, so nothing was written; " + _RESTART + " where it loads, or "
                        + _FLAG_OFF),
    "vector_index_unavailable": ("the owner's vector index is not available, so nothing was written; " + _RESTART
                                 + " where it loads, or " + _FLAG_OFF),
    "outcome_unknown": ("outcome unknown: it may have been written. Nothing after it was attempted. Read the node back "
                        "with engram_inspect before repeating this entry"),
    "unverified": ("committed, but the read-back did not confirm it (not confirmed as durable), so it is not sent "
                   "again; read the node back with engram_inspect: its vector is not known to be good"),
    "not_attempted": "not attempted: nothing was sent for this entry",
}


def refusal_row(node_id: str, reason: str) -> dict:
    """The error row of one entry that was refused. A node that is missing or superseded gets today's words and, as
    today, no `reason` key. Every other row names its closed reason."""
    if reason in ("not_found", "not_current"):
        return {"node_id": node_id, "error": _refusal_error_text(reason)}
    detail, remedy = (ENTRY_REFUSALS.get(reason) or LOOP_REFUSALS[reason])
    return {"node_id": node_id, "error": f"{detail} ({remedy})", "reason": reason}


def stop_row(node_id: str, reason: str) -> dict:
    """The error row of an entry that stopped the batch, was not confirmed, or was never attempted."""
    return {"node_id": node_id, "error": STOP_WORDS[reason], "reason": reason}


def _block_kind(block) -> str:
    """"vector", "skipped" or "failure" for one of the three closed kinds of block; any other shape is refused."""
    if isinstance(block, dict):
        if set(block) == {"skipped"} and block["skipped"] is True:
            return "skipped"
        if set(block) == {"failure"} and isinstance(block["failure"], dict):
            return "failure"
        if (set(block) == {"vector", "text_sha256", "epoch"} and isinstance(block["epoch"], dict)
                and set(block["epoch"]) == {"model", "dimension", "normalisation"}):
            return "vector"
    raise entry_refusal("invalid_params")


def _refresh_from_block(conn, node_id: str, block: dict, kind: str, epoch) -> tuple[dict, str | None]:
    """The vector half of an entry whose vector was made elsewhere. A vector the primitive refuses refuses the whole
    entry. No vector (`skipped`, `failure`) keeps the summary and sets the node's own mark; the failure's text is
    never read."""
    if kind == "vector":
        prepared = publish.PreparedVector(
            vector=block["vector"], text_sha256=block["text_sha256"], epoch=publish.EmbeddingEpoch(**block["epoch"]))
        result = publish.publish_embedding(conn, node_id, prepared=prepared, epoch=epoch)
        if result.status == "deferred":
            raise entry_refusal(result.reason if result.reason in ENTRY_REFUSALS else "check_failed")
    else:
        result = publish.mark_refresh_pending(conn, node_id, reason="unavailable" if kind == "skipped" else "embed")
    return _refresh_item(result), result.warning


def write_summary_entry(conn, node_id: str, recall_summary: str, recall_keywords: list, *,
                        block: "dict | None" = None, epoch=None) -> tuple[dict, str | None]:
    """Write ONE already-validated entry: read the row, update it, refresh the vector.

    Returns (item, warning). Raises SummaryEntryRefused for a missing or superseded node, before any write. It
    opens no savepoint, commits nothing and builds no error text: the caller owns the transaction boundary.

    `block=None` computes the vector here (the in-process tool). With a `block`, one of the three closed kinds the
    server computed, nothing is computed: a node whose metadata is no object, or a block of another shape, is refused
    before the UPDATE; a vector the primitive refuses is refused after it, so the caller must abort the transaction.
    The refusals are `core.PreparedVectorRefused`. `epoch` is the caller's one read of the current epoch."""
    row = conn.execute(
        "SELECT id, is_current, metadata FROM nodes WHERE id = ?",
        (node_id,),
    ).fetchone()
    if row is None:
        raise SummaryEntryRefused("not_found")
    if row["is_current"] != 1:
        raise SummaryEntryRefused("not_current")
    if block is not None:
        kind = _block_kind(block)
        if not publish.metadata_is_object_or_null(row["metadata"]):
            raise entry_refusal("malformed_metadata")
    # Clear needs_tightening/summary_missing on successful apply
    # (#1952 PR3): both flags exist to queue a node into the
    # batch-summary fairy's reviewer-of-outliers cohort
    # (engram-sleep SKILL.md Step 5). Before PR3 the cohort
    # query never consulted needs_tightening, so a stuck flag
    # was inert; now that it does, an un-cleared flag would
    # re-select an already-fixed node forever, defeating the
    # "near-zero most nights" design goal. Treat a
    # successfully-applied summary as fully reviewed
    # regardless of its exact length (this tool's own
    # 200-char hard cap already bounds it) — the 140-char
    # write-time target/280 hard-reject gate is a distinct,
    # deliberately-not-unified regime (see engram_core.py's
    # RECALL_SUMMARY_TARGET comment) that this path does not
    # re-derive.
    conn.execute(
        "UPDATE nodes SET recall_summary = ?, recall_keywords = ?, "
        "needs_tightening = 0, summary_missing = 0 WHERE id = ?",
        (recall_summary, json.dumps(recall_keywords), node_id),
    )
    if block is None:
        refresh, warning = _strict_refresh_embedding(conn, node_id, row["metadata"])
    else:
        refresh, warning = _refresh_from_block(conn, node_id, block, kind, epoch)
    return {"node_id": node_id, **refresh}, warning


def _refusal_error_text(reason: str) -> str:
    """The batch reply's words for a refusal reason. Every reason in SummaryEntryRefused.REASONS has words here."""
    return {
        "not_found": "node not found",
        "not_current": "node is not current (superseded)",
    }[reason]


def _apply_in_process(valid_entries: list) -> tuple:
    """Apply the valid entries in this process, each in its own savepoint: (ok, errors, debt, warnings). `debt` is one
    stable-order state per target node, overwritten only by a successfully applied entry."""
    ok: list[dict] = []
    errors: list[dict] = []
    # Per-entry `ok` retains every attempt.  The response-level debt is instead
    # one stable-order state per target, overwritten only by a successfully
    # applied entry, so a later strict refresh can resolve earlier batch debt.
    response_debt_by_node: dict[str, bool] = {}
    warnings: list[str] = []
    conn = core._get_db()
    try:
        # Each outermost entry savepoint commits independently on RELEASE.
        # This is the best-effort peer-isolation transaction boundary.
        with conn:
            for entry in valid_entries:
                node_id = entry["node_id"].strip()
                recall_summary = entry["recall_summary"]
                recall_keywords = entry["recall_keywords"]
                conn.execute("SAVEPOINT recall_summary_entry")
                try:
                    item, warning = write_summary_entry(conn, node_id, recall_summary, recall_keywords)
                    if warning is not None:
                        warnings.append(warning)
                    conn.execute("RELEASE recall_summary_entry")
                    ok.append(item)
                    response_debt_by_node[node_id] = (
                        item["embedding_refresh"] == "pending"
                    )
                except SummaryEntryRefused as refused:
                    errors.append({"node_id": node_id, "error": _refusal_error_text(refused.reason)})
                    conn.execute("RELEASE recall_summary_entry")
                except Exception as exc:  # noqa: BLE001
                    conn.execute("ROLLBACK TO recall_summary_entry")
                    conn.execute("RELEASE recall_summary_entry")
                    errors.append({"node_id": node_id, "error": str(exc)})
    finally:
        conn.close()
    return ok, errors, response_debt_by_node, warnings


def _set_recall_summaries_impl(payload_json: str, apply_entries=None) -> str:
    """Impl for engram_set_recall_summaries — takes raw payload_json string. `apply_entries`: where the valid entries
    are applied, a function of the list that returns what `_apply_in_process` returns (default: in this process)."""
    # -- Parse payload --
    try:
        payload = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        return json.dumps({
            "error": "invalid JSON in payload_json",
            "got": str(payload_json)[:100],
        })

    if not isinstance(payload, dict):
        return json.dumps({"error": "payload_json must have 'summaries' as a list"})

    # This tool reads its own payload, so it takes the reserved key out itself.
    override_err = _take_override_lesson(payload)
    if override_err:
        return override_err

    has_inline = "summaries" in payload
    has_file = "summaries_file" in payload

    if has_inline and has_file:
        return json.dumps({
            "error": (
                "payload_json must not include both 'summaries' and "
                "'summaries_file' — ambiguous input, applying nothing"
            ),
        })

    summaries_file_path = None

    if has_file:
        raw_path = payload["summaries_file"]
        if not isinstance(raw_path, str) or not raw_path:
            return json.dumps({
                "error": "'summaries_file' must be a non-empty string path",
                "got": raw_path,
            })
        if not os.path.isabs(raw_path):
            return json.dumps({
                "error": (
                    "'summaries_file' must be an absolute path — the MCP server "
                    "runs as its own long-lived process whose working directory "
                    "is not guaranteed to match the calling agent's cwd, so a "
                    "relative path could silently resolve to the wrong file"
                ),
                "got": raw_path,
            })
        if not os.path.exists(raw_path):
            return json.dumps({"error": f"summaries_file not found: {raw_path}"})
        if not os.path.isfile(raw_path):
            return json.dumps({"error": f"summaries_file is not a regular file: {raw_path}"})
        try:
            with open(raw_path, "r", encoding="utf-8") as fh:
                file_text = fh.read()
        except PermissionError as exc:
            return json.dumps({"error": f"summaries_file is not readable: {raw_path} ({exc})"})
        except OSError as exc:
            return json.dumps({"error": f"could not read summaries_file {raw_path}: {exc}"})
        try:
            file_payload = json.loads(file_text)
        except json.JSONDecodeError as exc:
            return json.dumps({"error": f"summaries_file is not valid JSON: {raw_path} ({exc})"})
        if not isinstance(file_payload, dict) or not isinstance(file_payload.get("summaries"), list):
            return json.dumps({
                "error": (
                    f"summaries_file must be a JSON object with 'summaries' as a "
                    f"list (the shape cohort_dispatch validate / PayloadBuilder "
                    f"emit): {raw_path}"
                ),
            })
        payload = file_payload
        summaries_file_path = raw_path
    elif not has_inline:
        return json.dumps({"error": "payload_json must have 'summaries' as a list"})

    if not isinstance(payload.get("summaries"), list):
        return json.dumps({"error": "payload_json must have 'summaries' as a list"})

    summaries = payload["summaries"]
    pre_flight_failures = payload.get("failures") or []

    # -- Validate all entries, partition into valid / error --
    valid_entries: list[dict] = []
    errors: list[dict] = []

    for entry in summaries:
        err = validate_summary_entry(entry)
        if err is not None:
            errors.append({"node_id": entry.get("node_id") if isinstance(entry, dict) else None,
                            **err})
        else:
            valid_entries.append(entry)

    # -- Apply the valid entries: in this process (today), or where the caller says (the owner) --
    ok, apply_errors, response_debt_by_node, warnings = (apply_entries or _apply_in_process)(valid_entries)
    errors.extend(apply_errors)

    needs_reembed = [
        node_id for node_id, is_pending in response_debt_by_node.items() if is_pending
    ]
    result = {
        "ok": ok,
        "errors": errors,
        "applied": len(ok),
        "failed": len(errors),
        "pre_flight_failures": pre_flight_failures,
        "needs_reembed": needs_reembed,
    }
    if warnings:
        result["warnings"] = warnings
    # File-based responses always echo the resolved path, even when applied=0 —
    # so a genuinely-empty final_payload.json ("nothing to summarize tonight")
    # is distinguishable in the response from a misread/empty file, and never
    # silently indistinguishable from an inline no-op call (which carries no
    # such field, unchanged from before this feature).
    if summaries_file_path is not None:
        result["summaries_file"] = summaries_file_path
    return json.dumps(result)
