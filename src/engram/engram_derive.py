"""engram_derive — family B: derive/inference + contradiction + question impls.

Extracted from server.py as part of #872 wave 5.

Family B covers: derive, contradict, ask — the reasoning + contradiction +
open-question impls.

NOTE: module name collides with the @mcp.tool ``engram_derive`` in server.py.
The wave-2 alias convention is mandatory: import this module as
``import engram_derive as _derive_mod``.

Rolling promotion to engram_core (same wave): _validate_premises,
_trace_evidence_roots, _validate_reasoning_structure, and _create_derivation
are shared with family E (_resolve_impl, wave 6) — their canonical copies
live in engram_core; server.py originals deleted same-commit.

House rules (wave pattern):
  - Shared state ONLY via ``import engram_core as core`` + call-time ``core.X``.
  - Never import from server.py (acyclic: server → family → core).
  - Stateless beyond constants.
"""

from __future__ import annotations

import json
import sqlite3

import engram_core as core

from engram_confidence import (
    REASONING_TYPES,
)

from engram_log_emitter import Emitter, emit_if_initialized

# alpha #2574 WS5: engram_telemetry_store.py ships at tier=convenience (WS1's
# own tiering judgment call -- src/build/packaging/tiers.json), while THIS
# file ships at tier=essential. A plain top-level import here would make an
# essential-tier module hard-depend on a convenience-tier one, breaking an
# Essential-only build (tests/test_tiers_manifest.py's
# test_import_dep_tier_consistency enforces exactly this). Guarded import +
# no-op stub keeps this module's own tool functions gating-nothing-T1
# (docs/internal/2574-telemetry-design.md §8) even if the store ships without it.
try:
    from engram_telemetry_store import write_telemetry_record
except Exception:  # pragma: no cover -- import-failure fallback
    def write_telemetry_record(manifest_id, event_type, fields=None):
        return False


# ---------------------------------------------------------------------------
# B impls
# ---------------------------------------------------------------------------

#: Beside a refusal that the owner's body returns: the premises an unblock run would take. The owner moves it out of
#: the reply, and the server runs the unblock step with it.
_REFUSAL_TARGETS_KEY = "$unblock_targets"


def _derive_ids(supporting_ids) -> list:
    """`supporting_ids` as `_derive_impl` reads it: split, stripped, empties dropped, order and repeats kept."""
    return [s.strip() for s in core._as_csv(supporting_ids).split(",") if s.strip()]


def _derive_reasoning_type(reasoning_type, derivation_mode):
    """The reasoning type of a call: the one given, else the one the legacy `derivation_mode` stands for."""
    if reasoning_type:
        return reasoning_type
    if derivation_mode == "corroboration":
        return "inductive_generalization"
    return "deductive_hypothetical_syllogism"


def _with_unblock_guidance(block: dict, step) -> dict:
    """`step(block)`, the unblock part of a refusal. The refusal is already decided: a failure there only adds a line
    that says so."""
    try:
        return step(block)
    except Exception as exc:  # pragma: no cover -- defensive
        block["unblock_run_error"] = f"{type(exc).__name__}: {exc}"
        return block


def _emit_derive_blocked(supporting_ids_count: int, reasoning_type: str, result_status: str) -> None:
    """The `engram.tool.engram_call` event of one refused (blocked) derivation. Never raises."""
    # alpha #2574 WS5: site attestation + outcome recording + protection
    # (docs/internal/2574-telemetry-design.md §1/§4/§5). emit_if_initialized() and write_telemetry_record()
    # never raise by their own contracts, so this is defense-in-depth.
    _site = "server.engram_derive.blocked"
    try:
        _had_emitter = Emitter.get() is not None
        _uid = emit_if_initialized(
            event_type="engram.tool.engram_call",
            level=1,
            data={
                "tool_name": "engram_derive",
                "supporting_ids_count": supporting_ids_count,
                "reasoning_type": reasoning_type,
                "premise_validation_warnings": [],
                "result_status": result_status,
                "result_node_id": None,
            },
            site="server.engram_derive.blocked",
        )
        write_telemetry_record(
            manifest_id=_site,
            event_type="engram.tool.engram_call",
            fields={
                "outcome": (
                    "delivered" if _uid is not None
                    else "dropped" if _had_emitter
                    else "no_emitter"
                )
            },
        )
    except Exception:
        try:
            write_telemetry_record(
                manifest_id=_site,
                event_type="engram.tool.engram_call",
                fields={"outcome": "init_failed"},
            )
        except Exception:
            pass


def _emit_derive_created(supporting_ids_count: int, reasoning_type: str, warnings: list, node_id: str) -> None:
    """The `engram.tool.engram_call` event of one created derivation. Never raises."""
    # alpha #2574 WS5: see `_emit_derive_blocked` (identical shape).
    _site = "server.engram_derive.created"
    try:
        _had_emitter = Emitter.get() is not None
        _uid = emit_if_initialized(
            event_type="engram.tool.engram_call",
            level=1,
            data={
                "tool_name": "engram_derive",
                "supporting_ids_count": supporting_ids_count,
                "reasoning_type": reasoning_type,
                "premise_validation_warnings": warnings,
                "result_status": "created",
                "result_node_id": node_id,
            },
            site="server.engram_derive.created",
        )
        write_telemetry_record(
            manifest_id=_site,
            event_type="engram.tool.engram_call",
            fields={
                "outcome": (
                    "delivered" if _uid is not None
                    else "dropped" if _had_emitter
                    else "no_emitter"
                )
            },
        )
    except Exception:
        try:
            write_telemetry_record(
                manifest_id=_site,
                event_type="engram.tool.engram_call",
                fields={"outcome": "init_failed"},
            )
        except Exception:
            pass


def _emit_derive_events(events: list) -> None:
    """Emit what `_derive_impl` reported in `events`. Only the server calls this, once for the agent's call, with
    `engramd.creates_via_owner` OFF or ON; the body never does."""
    for kind, fields in events:
        if kind == "blocked":
            _emit_derive_blocked(**fields)
        else:
            _emit_derive_created(**fields)


def _derive_impl(
    claim: str = "",
    supporting_ids: str = "",
    logical_chain: str = "",
    reasoning_type: str = "",
    derivation_mode: str = "chain",
    context_ids: str = "",
    use_stale: bool = False,
    use_contested: bool = False,
    warrant: str = "",
    recall_summary: str = "",
    recall_keywords: list = None,
    events: list | None = None,
) -> str:
    """Internal implementation — see engram_derive MCP tool for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Create a new derived claim by combining evidence from existing nodes.

    A derivation is an inference the agent makes by reasoning over multiple
    observations or other derivations. The logical chain must explicitly show
    how the cited premises lead to the conclusion.

    You MUST specify the reasoning_type to classify the logical argument.
    This determines how confidence is computed:

    Deductive (discount 0.98 — truth-preserving):
      deductive_modus_ponens, deductive_modus_tollens,
      deductive_hypothetical_syllogism, deductive_disjunctive, deductive_reductio,
      deductive_conjunction (weakest-link over N≥2 premises for a claim that IS
        the conjunction of its premises — e.g. a universal over an explicitly
        enumerated, complete set. NOT for independent witnesses to the same
        claim — that's corroboration: use inductive_generalization,
        inductive_enumeration, or authority_consensus instead.)

    Inductive (discount 0.70–0.95 — evidence strengthens but never proves):
      inductive_generalization (0.95, corroborative, multi-source),
      inductive_enumeration (0.93, corroborative, single authoritative source
        that enumerates structurally-independent items — use when one SEP/textbook
        entry decomposes a property into n distinct instances),
      inductive_statistical (0.90), inductive_causal (0.85),
      inductive_analogy (0.70, weakest legitimate form)

    Abductive (capped — best explanation, alternatives may exist):
      abductive_best_explanation (cap 0.80), abductive_elimination (cap 0.90)

    Authority (trust transfer):
      authority_expert (0.95), authority_consensus (0.98, corroborative, multi-source)

    To resolve an open question, contradiction, or prediction, use engram_resolve
    instead — it wires a 'resolves' edge from a derivation like this one. For a
    question it also states `coverage` ("full" if the derivation settles the
    whole question, "partial" if it answers only a part).

    Args:
        claim: The atomic, falsifiable claim being derived.
        supporting_ids: Comma-separated list of claim-bearing node IDs (e.g. 'ob_NNNN_A,ob_NNNN_B,dv_NNNN').
        logical_chain: Explicit reasoning connecting the cited premises to the conclusion. Show your work.
        reasoning_type: The type of logical argument (see list above). This determines confidence computation.
        derivation_mode: LEGACY — use reasoning_type instead. If reasoning_type is provided, this is ignored.
            Kept for backward compatibility: "chain" or "corroboration".
        context_ids: Optional comma-separated node IDs for context references (e.g. definitions).
            Creates 'about' edges (not 'derives_from'; an evidence id is also 'about' here, since 'cites'
            is observation->evidence only) — these don't affect confidence computation.
        use_stale: RETIRED (#2324) — accepted for compatibility, but it has NO EFFECT.
            A stale premise is now a hard block, and passing this flag returns a loud
            `use_stale_retired` notice on both the refusal and the success payload
            rather than silently doing nothing. The cascade machine replaced the
            force-through with resolution: for a premise that carries a cascade
            marker, read its frontier (mode C) and adjudicate with
            engram_cascade_resolve — a plain supersede/retract is refused while
            markers are pending — or cite the successor of a premise that is itself
            superseded. It no longer writes metadata.built_on_stale — that stamp is
            read-only history now. Removed from this signature in #2013 slice 2.
        use_contested: Opt-in override for MECH-5 contradicted-premise guard (#1654).
            Set to True ONLY when you're deliberately building on a premise that sits
            on an open, unresolved contradiction (a live ct_ node with no resolves
            closure yet) — e.g. composing the very derivation that will resolve it.
            Auto-stamps metadata.built_on_contested (never author-supplied — this is
            a security property, not a courtesy: it lets the graph count how many
            derivations are knowingly riding on a still-open dispute, making
            resolution pressure measurable). Has no effect on tainted premises.
        warrant: The Toulmin warrant — the general principle or rule that licenses this
            inference (why do these premises support this claim?). Stored in derive_meta
            for audit. Leave blank if the bridging principle is fully captured in
            logical_chain.
        recall_summary: Always provide when you can — ≤140-char recall scent (#1952 PR1).
            Omission clean-accepts as 0 chars; soft-accepted up to 279 chars
            (flagged needs_tightening); rejected at 280+ chars.
        recall_keywords: Always provide when you can — 3-6 short content keywords.
            Never rejected regardless of count.
        events: If given, what the call's tool event would say is appended
            (at most one entry, for `_emit_derive_events`). This function
            emits no tool event; the caller does.

    Returns:
        JSON with the new derivation node ID, computed confidence, reasoning type, and supporting nodes.
        If premises are compromised, returns a structured block response:
          - BLOCKED_TAINTED: any premise was retracted; no override path.
          - BLOCKED_CONTRADICTED: premise(s) sit on an open contradiction and use_contested=False.
          - BLOCKED_STALE: premise(s) carry an unresolved cascade marker, or have
            themselves been superseded. Hard block since #2324 — no override; each
            entry carries a per-case `route`.
    """
    # Per the bool-string-truthy lesson: bool-string truthy trap at wrapper boundary. JSON-string
    # "false" is truthy in Python; without this check, a use_stale: "false"
    # payload would silently bypass the MECH-5 stale-premise guard.
    # Same guard pattern as _resolve_impl (server.py:9456).
    if not isinstance(use_stale, bool):
        return json.dumps({
            "error": (
                f"use_stale must be a JSON boolean (true/false), got "
                f"{type(use_stale).__name__}: {use_stale!r}. "
                "Some MCP clients emit booleans as strings — make sure your "
                "JSON encodes `true`/`false` not `\"true\"`/`\"false\"`."
            )
        })
    if not isinstance(use_contested, bool):
        return json.dumps({
            "error": (
                f"use_contested must be a JSON boolean (true/false), got "
                f"{type(use_contested).__name__}: {use_contested!r}. "
                "Some MCP clients emit booleans as strings — make sure your "
                "JSON encodes `true`/`false` not `\"true\"`/`\"false\"`."
            )
        })
    if warrant and not isinstance(warrant, str):
        return json.dumps({"error": f"warrant must be a string, got {type(warrant).__name__}"})
    # Refused before the store is opened: unchecked, the node is written and the call then fails (#5520).
    if not isinstance(claim, str) or not claim.strip():
        return json.dumps({"error": "claim is required and cannot be empty."})
    if not isinstance(logical_chain, str):
        return json.dumps({"error": f"logical_chain must be a string, got {type(logical_chain).__name__}"})

    _recall_summary, _recall_keywords, _needs_tightening, _summary_missing, _recall_error = (
        core._validate_recall_fields(recall_summary, recall_keywords)
    )
    if _recall_error:
        return json.dumps({"error": _recall_error})

    if reasoning_type and reasoning_type not in REASONING_TYPES:
        return json.dumps({
            "error": f"Invalid reasoning_type '{reasoning_type}'.",
            "valid_types": sorted(REASONING_TYPES),
        })
    reasoning_type = _derive_reasoning_type(reasoning_type, derivation_mode)

    ids = _derive_ids(supporting_ids)
    if not ids:
        return json.dumps({"error": "At least one supporting node ID is required."})
    repeated = list(dict.fromkeys(s for s in ids if ids.count(s) > 1))
    if repeated:  # one edge per premise: a second one breaks the edges UNIQUE constraint and raises
        return json.dumps({"error": f"supporting_ids names the same node more than once: {', '.join(repeated)}. "
                                    "Give each supporting node once."})
    # Each context id once: a second edge would only raise, and be swallowed.
    ctx = list(dict.fromkeys(s.strip() for s in core._as_csv(context_ids).split(",") if s.strip()))

    conn = core._get_db()
    try:
        missing, wrong_type = [], []
        for sid in ids:
            row = conn.execute("SELECT id, type FROM nodes WHERE id = ?", (sid,)).fetchone()
            if not row:
                missing.append(sid)
            elif not core._is_claim_bearing(row["type"]):
                wrong_type.append(f"{sid} (type: {row['type']})")
        if missing:
            return json.dumps({"error": f"Supporting node(s) not found: {', '.join(missing)}"})
        if wrong_type:
            return json.dumps({
                "error": f"Protocol violation: derivations can only cite claim-bearing nodes "
                         f"(observations, derivations, theories, axioms, conjectures). "
                         f"Cannot cite: {', '.join(wrong_type)}. "
                         f"If you want to reference a definition, use context_ids instead of supporting_ids.",
            })

        block, success = core._create_derivation(
            conn,
            claim=claim,
            supporting_ids=ids,
            logical_chain=logical_chain,
            reasoning_type=reasoning_type,
            context_ids=ctx,
            use_stale=use_stale,
            use_contested=use_contested,
            extra_meta={"warrant": warrant} if warrant else None,
            recall_summary=_recall_summary,
            recall_keywords=_recall_keywords,
            needs_tightening=_needs_tightening,
            summary_missing=_summary_missing,
        )
        if block is not None:
            # #4421: a refusal on marked premises starts (or, with a run already active, names the choice about) the
            # session's unblock run. Under an owner write the body only names the premises: the run is the server's,
            # which has the session, and the owner holds the write lock the run's start would wait for.
            def unblock_step(refusal):
                import engram_revision
                if not core.in_owner_write():
                    return engram_revision._cascade_unblock_on_derive_refusal(conn, refusal, ids)
                targets = engram_revision._derive_refusal_targets(conn, refusal, ids)
                if targets:
                    refusal[_REFUSAL_TARGETS_KEY] = targets
                return refusal

            block = _with_unblock_guidance(block, unblock_step)
            if events is not None:
                events.append(("blocked", {
                    "supporting_ids_count": len(ids),
                    "reasoning_type": reasoning_type,
                    "result_status": block.get("status", "blocked"),
                }))
            return json.dumps(block)

        conn.commit()

        # Durability dual read-back (alpha#2193; supersedes the single
        # same-connection read of #2074/#1947). Same-conn alone is BLIND to
        # writer-side displacement; fresh-conn alone FALSE-ALARMS on
        # reader-side corruption. Disagreement is reported, not guessed.
        # See core.verify_write_durability.
        # Under an owner write (#2652) the commit above is the owner's, which reads back after it.
        _verdict, _durability = ((core.DURABILITY_DURABLE, {}) if core.in_owner_write()
                                 else core.verify_write_durability(conn, success["node_id"]))
        if _verdict != core.DURABILITY_DURABLE:
            _indeterminate = _verdict == core.DURABILITY_INDETERMINATE
            return json.dumps({
                "status": (
                    "durability_indeterminate" if _indeterminate
                    else "failed_not_durable"
                ),
                "derivation_id": success["node_id"],
                "durability": _durability,
                "error": (
                    (
                        "Write COMMITTED but its durability cannot be "
                        "confirmed: the writing connection and a fresh "
                        "connection DISAGREE about whether the row is "
                        "present, and nothing available here says which "
                        "view is correct. The node id above may or may not "
                        "resolve. Do NOT cite it until re-verified, and do "
                        "NOT retry automatically -- a retry risks a "
                        "double-write if the row did land. Re-read after a "
                        "checkpoint, or escalate. See alpha#2193."
                    ) if _indeterminate else (
                        "Write did not verify as durable on read-back after "
                        "commit -- the row is missing or its claim is empty "
                        "on BOTH the writing connection and a fresh one. Do "
                        "NOT retry automatically; a retry after a partial "
                        "commit risks a double-write. See alpha#1947, #2142."
                    )
                ),
            })

        result = {
            "status": "created",
            "derivation_id": success["node_id"],
            "claim": claim,
            "confidence": success["confidence"],
            "reasoning_type": success["reasoning_type"],
            "reasoning_class": success["reasoning_class"],
            "supporting_nodes": ids,
            "context_nodes": success["context_nodes"],
            "logical_chain_preview": logical_chain[:200],
        }
        if success["bumped_count"]:
            result["utility_bumped_count"] = success["bumped_count"]
        # Under an owner write the list is empty here and the key only holds its place in the reply: the owner
        # fills it after the commit, or leaves it out.
        if success["structure_warnings"] or core.in_owner_write():
            result["structure_warnings"] = success["structure_warnings"]
        # Success path with use_stale=True: the premises were clean, so the
        # flag changed nothing — but say so LOUDLY rather than accepting a
        # retired parameter in silence. A caller still passing it holds a
        # false belief about what protects their derivation, and the only
        # moment we can correct that is the call where they passed it.
        if use_stale:
            result["use_stale_retired"] = core.USE_STALE_RETIRED_NOTICE
        if use_contested and success["contested_ids"]:
            result["built_on_contested"] = success["contested_ids"]
        if success.get("embedding_failure"):  # #345 PR3 B4 (R1: renamed key)
            result["embedding_failure"] = success["embedding_failure"]
        _overrun = core._recall_summary_overrun_note(len(_recall_summary or ""))
        if _overrun:  # #3537
            result["recall_summary_overrun"] = _overrun

        # The event is the caller's: the owner runs this body too, and it is not the process that was called.
        if events is not None:
            events.append(("created", {
                "supporting_ids_count": len(ids),
                "reasoning_type": success["reasoning_type"],
                "warnings": success.get("structure_warnings") or [],
                "node_id": success["node_id"],
            }))

        return json.dumps(result)
    finally:
        conn.close()


#: The `root_cause` the success reply shows when the call gave none; the owner path refills it
#: (`engram_tool_writes.echo_values`).
_ROOT_CAUSE_NOT_ANALYZED = "Not analyzed yet"


def _contradiction_claim(description: str, root_cause) -> str:
    """The claim a contradiction stores, and so the text of its vector: the description, with `root_cause` joined on
    when it is truthy. Nothing is stripped."""
    if root_cause:
        return f"{description}\n\nRoot cause analysis: {root_cause}"
    return description


def _emit_contradict_event(node_id_a: str, node_id_b: str, node_id: str) -> None:
    """The `engram.tool.engram_call` event of one created contradiction. Only the server calls it, once for the
    agent's call, with `engramd.creates_via_owner` OFF or ON; the body never does. Never raises."""
    # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
    # target_id captures both conflicting nodes; the new contradiction node
    # id is emitted as result_node_id. Includes both node IDs since
    # contradictions link two targets (not a single "target").
    # alpha #2574 WS5: see `_emit_derive_blocked` (above, this
    # file) for the full protection/outcome-recording rationale.
    _site = "server.engram_contradict"
    try:
        _had_emitter = Emitter.get() is not None
        _uid = emit_if_initialized(
            event_type="engram.tool.engram_call",
            level=1,
            data={
                "tool_name": "engram_contradict",
                "target_id": node_id_a,
                "target_id_b": node_id_b,
                "action_type": "contradict",
                "result_status": "created",
                "result_node_id": node_id,
            },
            site="server.engram_contradict",
        )
        write_telemetry_record(
            manifest_id=_site,
            event_type="engram.tool.engram_call",
            fields={
                "outcome": (
                    "delivered" if _uid is not None
                    else "dropped" if _had_emitter
                    else "no_emitter"
                )
            },
        )
    except Exception:
        try:
            write_telemetry_record(
                manifest_id=_site,
                event_type="engram.tool.engram_call",
                fields={"outcome": "init_failed"},
            )
        except Exception:
            pass


def _contradict_impl(
    node_id_a: str = "",
    node_id_b: str = "",
    description: str = "",
    root_cause: str = "",
    created: list | None = None,
) -> str:
    """Internal implementation — see engram_contradict MCP tool for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Explicitly flag a conflict between two nodes in the knowledge graph.

    Creates a Contradiction node linking both conflicting claims. Both sides
    are preserved with their evidence chains. Resolution is a deliberate act
    requiring future reasoning, not an automatic overwrite.

    Use this when you discover that two claims in your graph cannot both be
    true, whether they disagree on facts or reach opposing conclusions.

    Args:
        node_id_a: ID of the first conflicting node.
        node_id_b: ID of the second conflicting node.
        description: Clear description of the contradiction — what conflicts and why.
        root_cause: Optional analysis of the root cause: do the sources cite different evidence, or interpret the same evidence differently?
        created: If given, the new node id is appended once the write has
            read back. This function emits no tool event; the caller does.

    Returns:
        JSON with the new contradiction node ID and linked claims.
    """
    if not node_id_a or not node_id_a.strip():
        return json.dumps({"error": "node_id_a is required and cannot be empty."})
    if not node_id_b or not node_id_b.strip():
        return json.dumps({"error": "node_id_b is required and cannot be empty."})
    if not description or not description.strip():
        return json.dumps({"error": "description is required and cannot be empty."})
    # Refused before the database is opened: the second 'contradicts' edge
    # would break the edges UNIQUE constraint and raise (#5513).
    if node_id_a == node_id_b:
        return json.dumps({
            "error": f"A contradiction needs two different nodes; node_id_a and "
                     f"node_id_b are both '{node_id_a}'.",
        })

    conn = core._get_db()
    try:
        # Validate both nodes exist and are claim-bearing
        node_a = conn.execute("SELECT id, type, claim, is_current FROM nodes WHERE id = ?", (node_id_a,)).fetchone()
        node_b = conn.execute("SELECT id, type, claim, is_current FROM nodes WHERE id = ?", (node_id_b,)).fetchone()
        if not node_a:
            return json.dumps({"error": f"Node '{node_id_a}' not found."})
        if not node_b:
            return json.dumps({"error": f"Node '{node_id_b}' not found."})
        if not core._is_claim_bearing(node_a["type"]):
            return json.dumps({
                "error": f"Protocol violation: contradictions can only link claim-bearing nodes "
                         f"(observations, derivations, theories, axioms, conjectures). Node '{node_id_a}' is type '{node_a['type']}'. "
                         f"Extract observations from evidence sources first, then flag contradictions between those observations.",
            })
        if not core._is_claim_bearing(node_b["type"]):
            return json.dumps({
                "error": f"Protocol violation: contradictions can only link claim-bearing nodes "
                         f"(observations, derivations, theories, axioms, conjectures). Node '{node_id_b}' is type '{node_b['type']}'. "
                         f"Extract observations from evidence sources first, then flag contradictions between those observations.",
            })
        # #1010: is_current guard — contradicting a superseded/retracted node
        # corrupts bookkeeping on a claim that is no longer live. Hard-reject;
        # walk the superseded_by chain to name the current successor so the
        # caller has a one-step path to the legitimate target.
        for nid, node in ((node_id_a, node_a), (node_id_b, node_b)):
            if node["is_current"] != 1:
                successor_id = core._current_successor(conn, nid)
                if successor_id:
                    hint = (
                        f"Its current successor is '{successor_id}' — "
                        f"contradict that node instead."
                    )
                else:
                    hint = (
                        "It has no current successor (retracted, or the "
                        "supersede chain ends non-current) — filing a "
                        "contradiction against a retracted node has no "
                        "epistemic effect."
                    )
                return json.dumps({
                    "error": f"Node '{nid}' is not current "
                             f"(superseded or retracted). {hint}",
                })

        full_desc = _contradiction_claim(description, root_cause)

        node_id = core._next_id(conn, "contradiction")
        now = core._now()

        core._refuse_ncb_confidence("contradiction", None)  # #2252 Stage 1.3 write-path guard
        conn.execute(
            """INSERT INTO nodes (id, type, claim, created_at, status)
               VALUES (?, 'contradiction', ?, ?, 'active')""",
            (node_id, full_desc, now),
        )

        # Create contradiction edges to both nodes
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'contradicts', ?)",
            (node_id, node_id_a, now),
        )
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'contradicts', ?)",
            (node_id, node_id_b, now),
        )

        _emb_outcome = core._stamp_new_node(conn, node_id, confidence=0.5, surprise=1.0)
        core._utility_reward(conn, [node_id_a, node_id_b], action="contradict")
        conn.commit()

        # Durability dual read-back (alpha#2193; supersedes the single
        # same-connection read of #2074/#1947). Same-conn alone is BLIND to
        # writer-side displacement; fresh-conn alone FALSE-ALARMS on
        # reader-side corruption. Disagreement is reported, not guessed.
        # See core.verify_write_durability.
        # Under an owner write (#2652) the commit above is the owner's, which reads back after it.
        _verdict, _durability = ((core.DURABILITY_DURABLE, {}) if core.in_owner_write()
                                 else core.verify_write_durability(conn, node_id))
        if _verdict != core.DURABILITY_DURABLE:
            _indeterminate = _verdict == core.DURABILITY_INDETERMINATE
            return json.dumps({
                "status": (
                    "durability_indeterminate" if _indeterminate
                    else "failed_not_durable"
                ),
                "contradiction_id": node_id,
                "durability": _durability,
                "error": (
                    (
                        "Write COMMITTED but its durability cannot be "
                        "confirmed: the writing connection and a fresh "
                        "connection DISAGREE about whether the row is "
                        "present, and nothing available here says which "
                        "view is correct. The node id above may or may not "
                        "resolve. Do NOT cite it until re-verified, and do "
                        "NOT retry automatically -- a retry risks a "
                        "double-write if the row did land. Re-read after a "
                        "checkpoint, or escalate. See alpha#2193."
                    ) if _indeterminate else (
                        "Write did not verify as durable on read-back after "
                        "commit -- the row is missing or its claim is empty "
                        "on BOTH the writing connection and a fresh one. Do "
                        "NOT retry automatically; a retry after a partial "
                        "commit risks a double-write. See alpha#1947, #2142."
                    )
                ),
            })

        # The event is the caller's: the owner runs this body too, and it is not the process that was called.
        if created is not None:
            created.append(node_id)

        _result = {
            "status": "created",
            "contradiction_id": node_id,
            "conflicts": {
                "node_a": {"id": node_id_a, "claim": node_a["claim"]},
                "node_b": {"id": node_id_b, "claim": node_b["claim"]},
            },
            "description": description,
            "root_cause": root_cause or _ROOT_CAUSE_NOT_ANALYZED,
        }
        _emb_block = core._embedding_response_block(_emb_outcome)  # #345 PR3 B4
        if _emb_block:
            _result["embedding_failure"] = _emb_block  # R1: renamed key
        return json.dumps(_result)
    finally:
        conn.close()


#: The success reply's fixed text; the owner path refills it (`engram_tool_writes.echo_values`).
_ASK_QUEUED_MESSAGE = "Question registered. Research this during your next inquiry or reflection cycle."


def _ask_context_ids(context_ids) -> list:
    """`context_ids` as `_ask_impl` reads it: split, stripped, empties dropped, order and repeats kept."""
    return [s.strip() for s in core._as_csv(context_ids).split(",") if s.strip()]


def _ask_bears_on_ids(bears_on) -> list:
    """`bears_on` as `_ask_impl` reads it: split, stripped, empties and repeats dropped, order kept."""
    targets: list[str] = []
    for tid in (s.strip() for s in core._as_csv(bears_on).split(",")):
        if tid and tid not in targets:
            targets.append(tid)
    return targets


def _ask_impl(
    question: str = "",
    context_ids: str = "",
    category: str = "",
    lacks: str = "",
    bears_on: str = "",
) -> str:
    """Internal implementation — see engram_ask MCP tool for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Register an open question as a node in the knowledge graph.

    Questions are research directives — signposts that guide investigation.
    They are NOT claim-bearing: no node can cite a question as a premise.
    Their value is in driving future research (dream sessions, deep dives).
    When answered, the answer (a new observation, derivation, etc.) enters
    the reasoning graph — not the question itself.

    Use this when you have an open-ended gap to investigate. If you have a
    specific claim you believe and want to derive from before proving, use
    engram_add_conjecture instead.

    Args:
        question: The specific, answerable question to investigate.
        context_ids: Optional comma-separated node IDs that are relevant but insufficient to answer the question.
        category: Optional question category — what kind of question. One of:
            research (needs external sources), design (architecture/protocol decision),
            implementation (known design, needs code), planning (needs human decision),
            meta (about ENGRAM itself or the process).
        lacks: Optional blocker — what's missing to resolve. One of:
            external_evidence, empirical_data, human_decision, implementation,
            synthesis, prerequisite. Can be updated later during sweeps.
        bears_on: Optional comma-separated node IDs of claim-bearing nodes (or
            contradictions) the eventual answer will count for or against
            (#3615). Writes `bears_on` edges in the same transaction as the
            question. STRICT, unlike context_ids: every id must exist, be
            current, and pass the shared endpoint rule
            (engram_core._relation_endpoint_error); otherwise the whole
            call is refused naming the offending id and NO question is created.

    Returns:
        JSON with the new question node ID.
    """
    if not question or not question.strip():
        return json.dumps({"error": "question is required and cannot be empty."})

    VALID_CATEGORIES = {"research", "design", "implementation", "planning", "meta"}
    VALID_LACKS = {"external_evidence", "empirical_data", "human_decision",
                   "implementation", "synthesis", "prerequisite"}

    if category and category not in VALID_CATEGORIES:
        return json.dumps({"error": f"Invalid category '{category}'. Must be one of: {sorted(VALID_CATEGORIES)}"})
    if lacks and lacks not in VALID_LACKS:
        return json.dumps({"error": f"Invalid lacks '{lacks}'. Must be one of: {sorted(VALID_LACKS)}"})

    conn = core._get_db()
    try:
        # #3615: strict, all-or-nothing `bears_on` validation, BEFORE any id is
        # allocated or row written, so a refused call leaves no question and no
        # edges. Held to the same endpoint rule as engram_add_edge /
        # engram_retype_edge (one shared helper, in engram_core).
        bears_targets = _ask_bears_on_ids(bears_on)
        if bears_targets:
            for tid in bears_targets:
                trow = conn.execute(
                    "SELECT id, type, is_current FROM nodes WHERE id = ?", (tid,)
                ).fetchone()
                if not trow:
                    return json.dumps({"error": (
                        f"bears_on target '{tid}' not found. No question was "
                        f"created (bears_on is strict, unlike context_ids)."
                    )})
                if not trow["is_current"]:
                    return json.dumps({"error": (
                        f"bears_on target '{tid}' is not current (retracted or "
                        f"superseded). No question was created. Use "
                        f"engram_inspect('{tid}') to find the current successor."
                    )})
                ep_err = core._relation_endpoint_error(
                    "bears_on", {"id": "(new question)", "type": "question"}, trow
                )
                if ep_err is not None:
                    return json.dumps({"error": (
                        f"{ep_err} No question was created."
                    )})

        node_id = core._next_id(conn, "question")
        now = core._now()

        core._refuse_ncb_confidence("question", None)  # #2252 Stage 1.3 write-path guard
        conn.execute(
            """INSERT INTO nodes (id, type, claim, created_at, status,
                       question_category, question_lacks, last_assessed_turn, last_assessed_at)
               VALUES (?, 'question', ?, ?, 'open', ?, ?, ?, ?)""",
            (node_id, question, now,
             category or None, lacks or None,
             core._get_current_turn(), now),
        )

        # Link to context nodes if provided
        context = core._without_self_id(_ask_context_ids(context_ids), node_id)
        for cid in context:
            exists = conn.execute("SELECT id FROM nodes WHERE id = ?", (cid,)).fetchone()
            if exists:
                try:
                    core._insert_context_edge(conn, node_id, cid, now)
                except sqlite3.IntegrityError:
                    pass

        # `bears_on` edges (#3615): same transaction as the question node.
        for tid in bears_targets:
            conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, created_at) "
                "VALUES (?, ?, 'bears_on', ?)",
                (node_id, tid, now),
            )

        _emb_outcome = core._stamp_new_node(conn, node_id, confidence=0.5, surprise=0.5)
        if context:
            core._utility_reward(conn, context, action="citation")
        conn.commit()

        # Durability dual read-back (alpha#2193; supersedes the single
        # same-connection read of #2074/#1947). Same-conn alone is BLIND to
        # writer-side displacement; fresh-conn alone FALSE-ALARMS on
        # reader-side corruption. Disagreement is reported, not guessed.
        # See core.verify_write_durability.
        # Under an owner write (#2652) the commit above is the owner's, which reads back after it.
        _verdict, _durability = ((core.DURABILITY_DURABLE, {}) if core.in_owner_write()
                                 else core.verify_write_durability(conn, node_id))
        if _verdict != core.DURABILITY_DURABLE:
            _indeterminate = _verdict == core.DURABILITY_INDETERMINATE
            return json.dumps({
                "status": (
                    "durability_indeterminate" if _indeterminate
                    else "failed_not_durable"
                ),
                "question_id": node_id,
                "durability": _durability,
                "error": (
                    (
                        "Write COMMITTED but its durability cannot be "
                        "confirmed: the writing connection and a fresh "
                        "connection DISAGREE about whether the row is "
                        "present, and nothing available here says which "
                        "view is correct. The node id above may or may not "
                        "resolve. Do NOT cite it until re-verified, and do "
                        "NOT retry automatically -- a retry risks a "
                        "double-write if the row did land. Re-read after a "
                        "checkpoint, or escalate. See alpha#2193."
                    ) if _indeterminate else (
                        "Write did not verify as durable on read-back after "
                        "commit -- the row is missing or its claim is empty "
                        "on BOTH the writing connection and a fresh one. Do "
                        "NOT retry automatically; a retry after a partial "
                        "commit risks a double-write. See alpha#1947, #2142."
                    )
                ),
            })

        result = {
            "status": "created",
            "question_id": node_id,
            "question": question,
            "context_nodes": context,
            "message": _ASK_QUEUED_MESSAGE,
        }
        if category:
            result["category"] = category
        if lacks:
            result["lacks"] = lacks
        if bears_targets:
            result["bears_on"] = bears_targets
        # #345 PR3 B4: the message key here lives INSIDE this block, not
        # merged at top level -- this tool already uses a top-level
        # "message" key for its own unrelated success text (see above).
        _emb_block = core._embedding_response_block(_emb_outcome)
        if _emb_block:
            result["embedding_failure"] = _emb_block  # R1: renamed key
        return json.dumps(result)
    finally:
        conn.close()
