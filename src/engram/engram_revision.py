"""engram_revision — family E: retract / supersede / resolve + cascade helpers.

Extracted from server.py as part of #872 wave 6.

Family E covers the transactional retraction-cascade invariant — the most
delicate wave.  Moved atomically per D6 ("never split _walk_cascade_downstream
from its callers"): all three cascade helpers and all three impls ship together
in one commit.  Since #4727 the walker itself, and the two-step walk from a
root (``_walk_cascade_from_root``), live in engram_core so a migration rung
there can run the same walk; every caller here moved to the helper in one
commit, which keeps D6's atomicity.

NOTE: module name ``engram_revision`` was chosen because the three obvious
alternatives collide with @mcp.tool function names in server.py:
``engram_retract``, ``engram_supersede``, and ``engram_resolve`` are all
@mcp.tool-decorated in server.py.  The wave convention therefore mandates the
alias form: ``import engram_revision as _revision_mod``.

Rolling promotions to engram_core (wave 5, already done): ``_create_derivation``
and its callee chain live in core and are consumed by ``_resolve_impl`` here via
``core._create_derivation``.  ``_count_live_exemplars`` is in core (wave 3) and
consumed by ``_detect_zero_support`` here via ``core._count_live_exemplars``.

``_retract_impl`` replacement path is purely relational, like
``_supersede_impl``: it accepts ``replacement_id``, naming a node the caller
already created via that node's own canonical creation tool
(``engram_add_observation`` for observations). ``_retract_impl`` never mints a
node itself — no callable injection across the module boundary is needed for
this (#2612 retired the earlier mint-inside-retraction path, which took this
role via an injected creator callable).

House rules (wave pattern):
  - Shared state ONLY via ``import engram_core as core`` + call-time ``core.X``.
  - Never import from server.py (acyclic: server → family → core).
  - Stateless beyond constants.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import sys
import uuid

import engram_core as core
import engram_unblock_run as _unblock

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


# #2252 Stage 1.0b: the cascade walk's walked-relation set, DERIVED from
# EDGE_CLASSIFICATIONS's `cascade` flag (engram_core.CASCADE_RELATIONS)
# instead of hardcoded as a SQL literal — flipping a relation's `cascade`
# flag now changes which edges the three walkers below traverse.
# sorted() gives a stable placeholder order; set iteration order must never
# leak into generated SQL.
_CASCADE_RELATIONS_SORTED = sorted(core.CASCADE_RELATIONS)
_CASCADE_RELATION_PLACEHOLDERS = ",".join("?" * len(_CASCADE_RELATIONS_SORTED))

# #2406: of CLAIM_BEARING_TYPES, the identity-layer subset that must surface
# to a human rather than be adjudicated by the machine or an agent —
# currently just 'axiom' (cornerstone/goal are NOT in CLAIM_BEARING_TYPES,
# so the cascade walk returns early on them and they can never carry a
# marker at all; see engram_core._is_claim_bearing). A named set rather than
# an inline == "axiom" check so a future type promoted to identity-layer
# status is one addition here, not a re-derivation at every call site.
_IDENTITY_LAYER_CLAIM_BEARING_TYPES = frozenset({"axiom"})


# ---------------------------------------------------------------------------
# Family-E constants (moved from server.py — originals deleted same-commit)
# ---------------------------------------------------------------------------

VALID_ERROR_TYPES = {
    "fabricated_quote",   # quoted_text not in evidence source
    "wrong_citation",     # claim doesn't follow from the quote
    "wrong_evidence",     # cited wrong source
    "hallucinated_claim", # claim not supported by any evidence
    "duplicate",          # same claim already existed
    "other",              # anything else
}

VALID_INITIATION_TYPES = frozenset({"user_prompted", "gate_prompted", "unprompted"})

RESOLVABLE_TYPES = {"question", "contradiction", "prediction", "conjecture", "goal_tension"}
# One definition of the outcome words, in core (the resolution rule reads them from edge metadata, #5562).
VALID_PREDICTION_OUTCOMES = set(core.PREDICTION_OUTCOMES)
VALID_CONJECTURE_OUTCOMES = set(core.CONJECTURE_OUTCOMES)

# #2613: the retraction replacement contract. A closed set, deliberately with
# no free-text sibling (docs/internal/2613-retraction-replacement-contract.md §4) — the
# set exists to be scanned ("which retractions had no replacement, and why?"),
# and a closed-set-plus-note splits the answer across two fields. Members are
# founded on distinct epistemic situations, not frequency data:
#   NONE_BECAUSE_NO_SUCCESSOR        — the claim was simply wrong; nothing
#                                       true stands in its place.
#   NONE_BECAUSE_DUPLICATE           — the surviving node already existed.
#   NONE_BECAUSE_SUPERSEDED_ELSEWHERE — a successor exists but is not this
#                                       retraction's to name.
#   NONE_BECAUSE_UNKNOWN             — no successor could be determined; the
#                                       escape hatch, and the only member that
#                                       requires replacement_absent_note (§4's
#                                       "naming the escape hatch costs a
#                                       sentence; naming a real category costs
#                                       nothing").
VALID_REPLACEMENT_ABSENT_REASONS = frozenset({
    "NONE_BECAUSE_NO_SUCCESSOR",
    "NONE_BECAUSE_DUPLICATE",
    "NONE_BECAUSE_SUPERSEDED_ELSEWHERE",
    "NONE_BECAUSE_UNKNOWN",
})

# Discipline hint returned when the threshold gate fires on engram_resolve.
# Surfaces in the result JSON as "discipline_hint" alongside "note" to guide
# callers away from chain-dilution and toward legitimate paths forward.
_THRESHOLD_GATE_DISCIPLINE_HINT = (
    "Do NOT refile another low-confidence resolution — that's chain dilution. "
    "Either (a) deepen supporting nodes' confidence first, "
    "(b) file a task tracking the structural blocker "
    "(e.g. needs primary source / needs human decision / needs empirical replication), "
    "or (c) accept partial-resolution as the calibrated state. "
    "Best practice: inspect-first before composing resolution."
)


# ---------------------------------------------------------------------------
# Cascade helpers
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Cascade markers (engram-alpha#2013 / #2009 slice 1)
# ---------------------------------------------------------------------------
#
# Replaces the old metadata.stale_by / metadata.tainted_by / metadata.
# stale_replacement fields (issue #231's dict-keyed form included) with rows
# in the cascade_markers table (schema: engram_core._init_db). One marker
# per (node_id, cascade_event); see the table's own docstring in
# engram_core.py for the full design rationale, the never-delete-resolved
# invariant, and the deliberately-unresolved orphan-marker residue.
#
# _add_stale_replacement is retired, not migrated: the concept it served
# (a downstream node's replacement, cached at marking time) doesn't survive
# the redesign in the same shape. A downstream node's OWN eventual
# replacement is decided when THAT node resolves — a later event, not
# knowable at the time the original cascade marks it. What a downstream
# node's *premise* was replaced by is now the immediate_cause/dead_premises
# derived read below, computed from the premise's own resolution rather
# than cached onto the downstream node at write time.


def _new_cascade_event() -> str:
    """Generate a fresh cascade_event id — one per retract/supersede call,
    shared by every marker that call's downstream walk writes. Not a graph
    node id (doesn't follow the `xx_NNNN` TYPE_PREFIX convention in
    engram_ids.py) — cascade_event never appears as a nodes.id.
    """
    return f"cev_{uuid.uuid4().hex[:16]}"


def _write_cascade_marker(conn, node_id: str, cascade_event: str,
                           root_node: str, root_op: str, now: str) -> None:
    """Write one pending cascade marker for node_id. Called once per
    downstream node visited by _walk_cascade_downstream's on_live_node
    callback (marking is idempotent per event because the walker's visited
    set already guarantees on_live_node fires at most once per node — see
    _walk_cascade_downstream's docstring). Also used to mark contradiction
    (ct_) nodes reached via the parallel contradicts-edge cascade, same
    cascade_event as the derivation-cascade call in the same revision.

    root_op must be 'retract' or 'supersede' — enforced by the table's own
    CHECK constraint; this function does not re-validate.
    """
    conn.execute(
        "INSERT OR IGNORE INTO cascade_markers "
        "(node_id, cascade_event, root_node, root_op, status, created_at) "
        "VALUES (?, ?, ?, ?, 'pending', ?)",
        (node_id, cascade_event, root_node, root_op, now),
    )


def _order_basis(new_id: str, new_stamp: str, old_id: str, old_stamp: str) -> str:
    """What decided that `new_id` is the older node, for the two refusals below (#4019)."""
    if core.ids_give_the_order(new_id, old_id):
        return "(the numbers in the ids give the order)."
    return f"(at {new_stamp} and {old_stamp}). {core.CLOCK_STEP_HINT}"


def _cascade_reaches(conn, ancestor_id: str, candidate_id: str) -> bool:
    """True iff `candidate_id` is DOWNSTREAM of `ancestor_id` over the cascade
    relations — i.e. candidate transitively derives from ancestor.

    §12.3's guardrail predicate. Walks upstream from `candidate_id` and asks
    whether `ancestor_id` is reachable, which is cheaper than enumerating a
    node's whole descendant set and is the direction the question is asked in
    ("may this replacement replace that node?").

    RANGES OVER THE DERIVED CASCADE SET, NEVER A RELATION LITERAL. §12.6, and
    here it is load-bearing rather than stylistic: §12.4's sufficiency proof
    rests on `marked ⇒ downstream via cascade relations`, and
    `acknowledged_derives_from` JOINS that set. A guard written against
    `derives_from` alone would keep passing while silently ceasing to be
    sufficient the moment a relation is added — the proof would become a
    coincidence and nothing would say so.

    NO DEPTH BUDGET, DELIBERATELY. The shared `core._walk_cascade_upstream`
    carries `max_depth=4096` as a total-node budget whose exhaustion is
    SILENT — a truncated walk returns a partial set indistinguishable from a
    complete one (engram-alpha#2339). That is tolerable for a derived READ and
    unacceptable for a GUARD: a partial ancestor set would simply miss
    `ancestor_id` and wave the cycle through, which is the one outcome this
    function exists to prevent. Termination does not need the budget — the
    visited set bounds the walk at one visit per node on a finite graph, and it
    does so even if a cycle already exists, which is precisely the state this
    guard is deployed into.
    """
    if ancestor_id == candidate_id:
        return True
    seen = {candidate_id}
    frontier = [candidate_id]
    while frontier:
        current = frontier.pop()
        for _s, t, _r in core.dag_edge_set(
                conn, _CASCADE_RELATIONS_SORTED, live_only=True, source_id=current):
            if t == ancestor_id:
                return True
            if t not in seen:
                seen.add(t)
                frontier.append(t)
    return False


def _affected_contradiction_ids(conn, node_id: str) -> list:
    """Contradiction nodes that have node_id as one of their contradicting
    sides (issue #229's parallel cascade).

    WHY THIS IS A SEPARATE WALK AND NOT PART OF THE DERIVATION CASCADE:
    contradictions are NON-claim-bearing, so _walk_cascade_downstream stops
    before ever reaching one (#2252 W0). They are only ever marked by this
    query, run against the edges of the node being operated on — which is
    what makes the covered-set proof in §6 NOT extend to them. That proof is
    about the derivation walk: everything downstream of a node already
    carries the root event's markers. A contradiction attached to a
    MID-CHAIN node was never marked by the root's cascade, because the root
    ran this query against its OWN edges, not the mid-chain node's.

    Extracted into one named helper because the same query was hand-copied
    into _supersede_impl and _retract_impl, and the resolution path now
    needs a third caller — three copies of a walk whose subtlety is exactly
    that it does not follow the rule the other walk follows.
    """
    # #4075: `acknowledged_contradicts` is a side edge too. When a contradiction was
    # acknowledged after a side was superseded, the original `contradicts` edge points at
    # the now non-current side; this edge points at the live successor, so a later revision
    # of the successor marks the contradiction again.
    rows = conn.execute(
        "SELECT source_id, target_id FROM edges "
        "WHERE relation IN ('contradicts', 'acknowledged_contradicts') "
        "AND (source_id = ? OR target_id = ?)",
        (node_id, node_id),
    ).fetchall()
    out = set()
    for ce in rows:
        ct_id = ce["source_id"] if ce["source_id"].startswith("ct_") else ce["target_id"]
        if not ct_id.startswith("ct_"):
            continue  # contradicts edges only attach contradictions to claim-bearers
        if ct_id == node_id:
            # SELF-MATCH. A contradiction node owns the contradicts edges, so
            # calling this with a ct_ id returns that node itself — which is
            # not "a contradiction that has node_id as a side", and directly
            # contradicts this function's own docstring. Harmless at today's
            # three call sites only because each re-fetches with is_current=1
            # and the ct is still current, i.e. it is defused by an unrelated
            # guard rather than by anything here. Excluded explicitly so the
            # helper means what it says on its own. (Round-2 reviewer.)
            continue
        out.add(ct_id)
    return sorted(out)


def _resolve_own_markers(conn, node_id: str, resolution_kind: str, now: str,
                          replacement_id: str = None) -> list:
    """Resolve every PENDING marker sitting on node_id as resolution_kind.
    Returns the cascade_event ids that were resolved (for the caller's
    response payload). Callers: the supersede and retract paths, the
    frontier verb, and the trivial auto-resolve rule.

    WHY THIS EXISTS (#2324, spec revision 2026-08-28 16:29Z): with
    backfilled and live markers both hard-blocking, a marked node's ONLY
    resolution routes before the frontier verb ships are supersede and
    retract. If those two verbs did not clear the node's own markers, a
    marked node would have no route at all — the guard would keep refusing
    citations of a node that has since been properly re-derived, forever.

    The resolution_kind vocabulary is the schema's, and the mapping is the
    obvious one: superseding a marked node means the concern was addressed
    by a NEW claim ('superseded', replacement recorded); retracting it means
    the node was withdrawn rather than fixed ('retracted', no replacement).
    'acknowledged' leaves the node unchanged and has two writers: the
    frontier verb, where an agent judged that the drift does not change the
    claim, and _cascade_auto_resolve_trivial, where no affected premise was
    superseded or retracted and nobody was asked to read the node. The two are stored alike on purpose (see
    docs/cascade-machine.md, "Two ways to reach acknowledged"). The fourth
    kind, 'resolved', is for contradictions only: the frontier verb writes
    it with the settling node as replacement_id.

    NOTE this makes an existing read live rather than merely adding one:
    _dead_premises filters on status='resolved' AND resolution_kind IN
    ('superseded','retracted'), and until this function existed NOTHING in
    the codebase wrote status='resolved' — so that predicate could never be
    satisfied and the function always returned []. A structurally vacuous
    production read, of the same shape as the three vacuous test guards
    #2009 already fixed.
    """
    pending = conn.execute(
        "SELECT cascade_event FROM cascade_markers "
        "WHERE node_id = ? AND status = 'pending'",
        (node_id,),
    ).fetchall()
    if not pending:
        return []
    conn.execute(
        "UPDATE cascade_markers "
        "SET status = 'resolved', resolution_kind = ?, "
        "    resolution_replacement_id = ?, resolved_at = ? "
        "WHERE node_id = ? AND status = 'pending'",
        (resolution_kind, replacement_id, now, node_id),
    )
    return [r["cascade_event"] for r in pending]


def _immediate_cause(conn, node_id: str, cascade_event: str) -> list:
    """Derived read (never stored): the direct premises of node_id that
    themselves carry a marker for cascade_event — i.e. which of node_id's
    OWN premises is the reason node_id was marked. One-hop by construction
    (Ariadne, correcting the relayed premises(X) phrasing to direct_premises
    (X) — the one-hop read is the whole point of the field it replaces,
    #1969's direct-premise marking refinement).

    Core primitives (_direct_premise_ids, table access) live in
    engram_core.py — this module may call core.X per the family→core
    dependency direction, never the reverse (house rule at module top).
    """
    premises = core._direct_premise_ids(conn, node_id)
    if not premises:
        return []
    placeholders = ",".join("?" for _ in premises)
    rows = conn.execute(
        f"SELECT node_id FROM cascade_markers "
        f"WHERE cascade_event = ? AND node_id IN ({placeholders}) "
        f"ORDER BY node_id",
        (cascade_event, *premises),
    ).fetchall()
    return [r["node_id"] for r in rows]


def _dead_premises(conn, node_id: str, cascade_event: str) -> list:
    """Derived read (never stored): which of node_id's direct premises
    GENUINELY moved under cascade_event — i.e. resolved with kind in
    {superseded, retracted}. Excludes 'acknowledged' deliberately: an
    acknowledged premise's marker resolved, but the premise itself never
    substantively changed, so it isn't dead. This is why the field cannot
    be written at marking time (Lei's diamond argument, via #2013 comment
    2026-08-14T21:23:31Z / Kepler's world crossing seq 1911): at marking
    time a merely-marked premise is not yet known to be dead at all.
    """
    premises = core._direct_premise_ids(conn, node_id)
    if not premises:
        return []
    placeholders = ",".join("?" for _ in premises)
    rows = conn.execute(
        f"SELECT node_id FROM cascade_markers "
        f"WHERE cascade_event = ? AND node_id IN ({placeholders}) "
        f"AND status = 'resolved' "
        f"AND resolution_kind IN ('superseded', 'retracted') "
        f"ORDER BY node_id",
        (cascade_event, *premises),
    ).fetchall()
    return [r["node_id"] for r in rows]


# ---------------------------------------------------------------------------
# engram_cascade_frontier (engram-alpha#2013 slice 3 — derived reads)
# ---------------------------------------------------------------------------
# READ-ONLY throughout: no INSERT/UPDATE/DELETE anywhere below. The frontier
# is a PURE FUNCTION of cascade_markers + edges + nodes state — no queue, no
# cursor, no persisted frontier state. Composes with core._walk_cascade_upstream
# (the shared premise-direction primitive) and the existing derived reads
# above (_immediate_cause, _dead_premises) — neither is modified.
#
# Frontier definition (spec, verbatim): a node is on the frontier iff it
# carries >=1 PENDING cascade marker AND none of its cascade-ancestors (full
# transitive closure via CASCADE_RELATIONS, not merely direct premises — the
# spec explicitly names _walk_cascade_upstream as the mechanism) currently
# carries a pending marker, for ANY cascade_event, against ANY root. Checked
# per-NODE across ALL of that node's own events at once (a node touched by
# two cascade events is frontier only once every pending direct-and-indirect
# ancestor, across both events, has resolved) — never per-event.

_CASCADE_FRONTIER_DEFAULT_LIMIT = 5
_CASCADE_FRONTIER_CLAIM_GIST_LEN = 160


def _cascade_ancestors(conn, node_id: str, *, strict: bool = False,
                       max_depth: int = core._CASCADE_WALK_DEFAULT_BUDGET) -> set:
    """ancestors(node_id): the full transitive closure over CASCADE_RELATIONS
    via the shared core._walk_cascade_upstream primitive (full-ancestor mode:
    collect_if=descend_if=lambda row: True). INCLUDES node_id itself — this
    matches the walk's own established "ancestors(X)" terminology/precedent
    (tests/test_cascade_derived_sets.py::test_walk_cascade_upstream_full_ancestor_mode,
    whose full_mode assertion includes the start node). Callers that need
    PROPER ancestors (excluding node_id) subtract {node_id} themselves at
    the call site — kept out of this helper so there is exactly one place
    (here) deciding what "ancestors(X)" means, and every call site is
    explicit about whether it wants the self-inclusive or self-exclusive
    reading.

    ``strict=True`` raises ``core.CascadeWalkTruncated`` instead of returning
    a set understated by an exhausted walk budget (#2339); ``max_depth`` is
    that node budget (a parameter so a test can exhaust it on a small graph).
    """
    return core._walk_cascade_upstream(
        conn, node_id,
        collect_if=lambda row: True,
        descend_if=lambda row: True,
        max_depth=max_depth,
        strict=strict,
    )


# #2339: the blocked-decision is three-valued. UNKNOWN_TRUNCATED is not a
# kind of BLOCKED or CLEAR: the ancestor walk ran out of budget, so whether
# a pending ancestor exists cannot be said.
BLOCKED = "BLOCKED"
CLEAR = "CLEAR"
UNKNOWN_TRUNCATED = "UNKNOWN_TRUNCATED"


@dataclasses.dataclass(frozen=True)
class BlockedResult:
    """The one answer to "is this node blocked by a pending ancestor".

    ``state``: BLOCKED / CLEAR / UNKNOWN_TRUNCATED.
    ``blocking``: sorted pending ancestors (non-empty only when BLOCKED).
    ``truncated``: the ``core.CascadeWalkTruncated`` (budget, visited,
    remaining_queue, partial) when UNKNOWN_TRUNCATED, else None.

    Deliberately NOT truthy/falsy: ``if _cascade_blocked(...)`` would read
    UNKNOWN_TRUNCATED as one of the other two, so ``__bool__`` raises.
    """

    state: str
    blocking: tuple = ()
    truncated: "core.CascadeWalkTruncated | None" = None

    def __bool__(self):
        raise TypeError(
            "BlockedResult has three states; branch on .state, not truthiness"
        )


def _cascade_blocked(conn, node_id: str, pending_node_ids: set, *,
                     warnings: list | None = None,
                     max_depth: int = core._CASCADE_WALK_DEFAULT_BUDGET
                     ) -> BlockedResult:
    """The ONLY place that decides whether node_id has a cascade-ancestor
    (excluding itself) that currently carries >=1 PENDING marker, for ANY
    cascade_event and ANY root_node — the frontier-blocking check. Returns a
    ``BlockedResult`` (BLOCKED / CLEAR / UNKNOWN_TRUNCATED). The frontier,
    the resolve refusal and the auto-resolve loop all branch on its state;
    none of them walks ancestors for a blocked-decision themselves
    (tests/test_cascade_walk_truncation_2339.py::T9 enforces this). ``pending_node_ids`` is the
    pre-computed set of every node_id in the graph with >=1 pending marker
    (one query, shared across every candidate this call is made for) rather
    than a fresh query per candidate.

    Spec phrases the frontier rule two ways, and this implements the
    TRANSITIVE one: #2013 §3 defines it over the full cascade-ancestor
    closure ("pending markers all of whose cascade-ancestors are
    resolved"), while §10.2's corollary phrases it over direct premises only
    ("ALL pending direct premises resolved"). Do not narrow this to
    direct-premises-only — transitive is the CORRECT reading, not merely the
    cautious one, for the reason below.

    Under Invariant 6 (a marker resolves only while its node is itself on
    the frontier) the two readings pick out the identical set: by
    induction, a resolved direct premise was unblocked at the moment it
    resolved, so every one of ITS ancestors was already resolved too —
    direct-premises-clean implies ancestors-clean. But invariant 6 is a
    DESIGN RULE, not something any code enforces at write time:
    _resolve_own_markers clears every pending marker on node_id alone
    (``UPDATE cascade_markers ... WHERE node_id = ? AND status =
    'pending'``), with no check that node_id's own cascade-ancestors are
    clean first. Nothing in the write path stops a node's marker from
    resolving while an ancestor's marker is still pending.

    So divergence is not confined to a one-time migration — #2324's
    backfilled markers (synthesized from retired metadata rather than
    produced by a live cascade) are one instance of invariant 6 not
    holding, not the category. Ordinary out-of-order resolution through the
    live retract/supersede path produces it too: given a real chain
    R1 -> G -> P1 -> N (derives_from edges, no backfill), retract R1
    (markers land on G, P1, N via the derivation cascade), then supersede
    P1 with a replacement that does not cite G. P1's own marker clears
    (supersede resolves the superseded node's own pending markers
    unconditionally) while G's marker is untouched and stays pending.
    Direct-premises-only would read N as unblocked (its one direct premise,
    P1, is clean) even though G — still upstream of N via P1's edges,
    which supersede does not rewire — is still live. Transitive correctly
    keeps N blocked: it withholds frontier status while ANY upstream marker
    is still pending, rather than trusting a resolved direct premise to
    imply a clean spine above it. (Regression fixture:
    test_transitive_catches_out_of_order_resolution_direct_premises_would_miss
    in tests/test_cascade_frontier.py.)

    **Completeness is required (#2339).** The answer is "is ANY ancestor
    pending", so an ancestor set understated by an exhausted walk budget would
    answer CLEAR where the truth is BLOCKED — a node presented as ready to
    adjudicate when it is not. The walk therefore runs ``strict=True``; on
    ``CascadeWalkTruncated`` the state is UNKNOWN_TRUNCATED (callers withhold
    the node: the safe direction) with the exception's details on
    ``.truncated``. When the caller passed a ``warnings`` list a message
    naming the node is appended for its response; with no ``warnings`` list
    the same message goes to stderr (strict mode raises rather than printing,
    so without this a caller that cannot carry a warning would see nothing).
    """
    try:
        ancestors = _cascade_ancestors(
            conn, node_id, strict=True, max_depth=max_depth
        ) - {node_id}
    except core.CascadeWalkTruncated as exc:
        msg = (
            f"{node_id}: cascade-ancestor walk truncated (budget "
            f"{exc.budget} exhausted after {exc.visited} node(s), "
            f"{exc.remaining_queue} still queued) — treated as BLOCKED, "
            f"not on the frontier, because its pending ancestors cannot be "
            f"ruled out."
        )
        if warnings is not None:
            warnings.append(msg)
        else:
            print(f"[_cascade_blocked] WARNING: {msg}", file=sys.stderr)
        return BlockedResult(UNKNOWN_TRUNCATED, truncated=exc)
    blocking = tuple(sorted(a for a in ancestors if a in pending_node_ids))
    return BlockedResult(BLOCKED if blocking else CLEAR, blocking=blocking)


def _cascade_event_creation_time(conn, cascade_event: str) -> str:
    """The event's own ordering key: earliest created_at among ALL markers
    (any status) sharing cascade_event. cascade_event carries no timestamp
    column of its own. Every marker one retract/supersede call writes shares
    the same ``now`` (see _write_cascade_marker's callers), so this is
    normally just that shared timestamp; MIN() is a defensive choice for
    backfilled events, where #2324's per-node 'recovered' provenance can
    carry genuinely different original timestamps across markers nominally
    sharing one migration-synthesized event id.
    """
    row = conn.execute(
        "SELECT MIN(created_at) AS t FROM cascade_markers WHERE cascade_event = ?",
        (cascade_event,),
    ).fetchone()
    return row["t"] if row and row["t"] else ""


def _root_replacement_decision(conn, root_node: str, root_op: str) -> dict | None:
    """#2613 §5: the cascade ROOT carries no cascade_markers row — markers
    are written for affected DOWNSTREAM nodes, never for the node whose
    retraction/supersession created the cascade — so when the root is
    itself one of node_id's direct premises, _dead_premises' marker-based
    query structurally cannot find it (there is no 'resolved' marker row to
    match). The root's decision lives on its own retraction/supersession
    EVENT instead: §3 change 3 puts `replacement_id` /
    `replacement_absent_because` on a retraction's own edit_history row;
    supersede already records `replaced_by` there. Read it from there
    rather than from a marker row that by construction does not exist —
    "the design's answer falls straight out of event-not-edge" (§5).

    Returns None only if no matching event is found (should not happen for
    a genuine cascade root, but this is a read, not an assumed invariant).
    """
    action = "retracted" if root_op == "retract" else "superseded"
    row = conn.execute(
        "SELECT details, timestamp FROM edit_history "
        "WHERE node_id = ? AND action = ? "
        "ORDER BY id DESC LIMIT 1",
        (root_node, action),
    ).fetchone()
    if not row:
        return None
    details = json.loads(row["details"] or "{}")
    replacement_id = (
        details.get("replacement_id") if root_op == "retract"
        else details.get("replaced_by")
    )
    return {
        "premise_id": root_node,
        "resolution_kind": action,
        "resolution_replacement_id": replacement_id,
        "resolved_at": row["timestamp"],
        "replacement_absent_because": details.get("replacement_absent_because"),
        "from_root_event": True,
    }


def _cascade_dead_premise_detail(conn, node_id: str, cascade_event: str,
                                  root_node: str = "", root_op: str = "") -> list:
    """Detail companion to _dead_premises: which of node_id's direct
    premises genuinely moved (resolved superseded/retracted) under
    cascade_event, plus the resolution_kind / replacement id / resolved_at
    each carries. Reuses _dead_premises for the id set (never re-derives its
    filter) and pulls only the extra columns that function does not return.

    #2613 §5: when root_node is itself one of node_id's direct premises, it
    is genuinely dead but _dead_premises' marker-based query can never find
    it (see _root_replacement_decision's docstring) — folded in here from
    the root's own event, entries sorted together so the caller sees one
    coherent list regardless of source.
    """
    dead_ids = _dead_premises(conn, node_id, cascade_event)
    direct_premises = set(core._direct_premise_ids(conn, node_id))
    root_is_direct_dead = bool(
        root_node and root_node in direct_premises and root_node not in dead_ids
    )
    if not dead_ids and not root_is_direct_dead:
        return []
    detail = []
    if dead_ids:
        placeholders = ",".join("?" for _ in dead_ids)
        rows = conn.execute(
            f"SELECT node_id, resolution_kind, resolution_replacement_id, resolved_at "
            f"FROM cascade_markers WHERE cascade_event = ? AND node_id IN ({placeholders}) "
            f"ORDER BY node_id",
            (cascade_event, *dead_ids),
        ).fetchall()
        detail.extend([
            {
                "premise_id": r["node_id"],
                "resolution_kind": r["resolution_kind"],
                "resolution_replacement_id": r["resolution_replacement_id"],
                "resolved_at": r["resolved_at"],
            }
            for r in rows
        ])
    if root_is_direct_dead:
        root_detail = _root_replacement_decision(conn, root_node, root_op)
        if root_detail:
            detail.append(root_detail)
    detail.sort(key=lambda d: d["premise_id"])
    return detail


def _cascade_frontier_node_summary(conn, node_id: str) -> dict:
    """One frontier node's summary entry: id, type, a truncated claim gist
    (truncation explicitly flagged, never silent), and per-event marker
    detail (root_node / root_op / which direct premises died and how).

    Every PENDING marker on node_id contributes one entry to "events" — a
    multi-event node surfaces ALL of its events here, never collapsed to a
    single value (Invariant 8: default to over-surfacing; see the
    coder-fairy handoff's ambiguous-decision log for why "events" is a list
    rather than the spec's singular "root_op" field).
    """
    node_row = conn.execute(
        "SELECT type, claim FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    claim = (node_row["claim"] or "") if node_row else ""
    node_type = node_row["type"] if node_row else "UNKNOWN"

    truncated = len(claim) > _CASCADE_FRONTIER_CLAIM_GIST_LEN
    claim_gist = (
        claim[:_CASCADE_FRONTIER_CLAIM_GIST_LEN] + "..." if truncated else claim
    )

    direct_premises = set(core._direct_premise_ids(conn, node_id))
    events = []
    for m in core._pending_markers_for_node(conn, node_id):
        cascade_event = m["cascade_event"]
        root_node = m["root_node"]
        root_op = m["root_op"]
        events.append({
            "cascade_event": cascade_event,
            "root_node": root_node,
            "root_op": root_op,
            # Classification label, NOT a block-strength directive — both
            # root_ops hard-block equally (core._cascade_marker_severity's
            # own docstring warns against reading it as authority). Surfaced
            # as a machine-labeled hint per Invariant 8, never unmarked.
            "severity_label_hint": core._cascade_marker_severity(root_op),
            "created_at": m["created_at"],
            "root_is_direct_premise": root_node in direct_premises,
            "immediate_cause": _immediate_cause(conn, node_id, cascade_event),
            "dead_premises": _cascade_dead_premise_detail(
                conn, node_id, cascade_event, root_node=root_node, root_op=root_op
            ),
        })

    events.sort(key=lambda e: (e["created_at"], e["cascade_event"]))
    earliest_created_at = events[0]["created_at"] if events else ""
    earliest_event = events[0]["cascade_event"] if events else ""

    return {
        "id": node_id,
        "type": node_type,
        "claim_gist": claim_gist,
        "claim_gist_truncated": truncated,
        "events": events,
        "_earliest_pending_created_at": earliest_created_at,
        "_earliest_pending_event": earliest_event,
    }


def _cascade_frontier_packet(conn, node_id: str, summary: dict,
                             eligibility: dict = None) -> dict:
    """Full adjudication packet for one frontier node — the K (``limit``)
    nodes this pass admits. Everything the summary carries, plus the full
    (untruncated) claim, confidence, recall_summary, created_at, is_current.
    Invariant 8: show ALL the raw information the agent needs to
    adjudicate, never only the machine's compressed summary-tier take.

    #4421: also ``eligible_shapes`` — the ``eligible`` list of
    ``_cascade_eligible_shapes``, the same function ``engram_cascade_resolve``
    checks — and ``acknowledge_blocked_by`` when non-empty, so the resolver
    has the allowed shapes at hand instead of learning them from a refusal.
    """
    row = conn.execute(
        "SELECT claim, confidence, recall_summary, created_at, is_current, type "
        "FROM nodes WHERE id = ?", (node_id,),
    ).fetchone()
    if eligibility is None:
        eligibility = _cascade_eligible_shapes(conn, node_id)
    packet = {
        "id": node_id,
        "type": row["type"] if row else summary.get("type"),
        "claim": row["claim"] if row else None,
        "confidence": row["confidence"] if row else None,
        "recall_summary": row["recall_summary"] if row else None,
        "created_at": row["created_at"] if row else None,
        "is_current": bool(row["is_current"]) if row else None,
        "events": summary["events"],
        "eligible_shapes": list(eligibility["eligible"]),
    }
    if eligibility["acknowledge_blocked_by"]:
        packet["acknowledge_blocked_by"] = list(eligibility["acknowledge_blocked_by"])
    return packet


def _cascade_or_join(items: list) -> str:
    """'a', 'a or b', 'a, b or c'."""
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " or " + items[-1]


def _cascade_kinds_text(eligible: list) -> str:
    """One node's allowed resolution kinds in words ('retracted or superseded (not acknowledged)'): the ONE wording the
    frontier's next_step sentence and the BLOCKED_STALE derive refusal share."""
    kinds = _cascade_or_join(eligible)
    if "acknowledged" not in eligible:
        kinds += " (not acknowledged)"
    return kinds


def _cascade_next_step_text(frontier_eligibility: list) -> str:
    """The frontier's one instruction sentence (#4421; the wording is the lab's e6 run, which measured it): every
    frontier node, in frontier order, with the resolution kinds the resolver will accept for it. A kind the node may not
    take (acknowledged, downstream of a retract) is named as not allowed, because a model picks from what the sentence
    names. ``frontier_eligibility`` is [(node_id, eligible_list)] and covers EVERY frontier node, not only the packets."""
    if not frontier_eligibility:
        return "Nothing is ready to adjudicate."
    parts = [f"{nid}: {_cascade_kinds_text(eligible)}" for nid, eligible in frontier_eligibility]
    return ("Resolve each frontier node with engram_cascade_resolve. Allowed resolution_kind per node: "
            + "; ".join(parts) + ".")


def _cascade_pending_ancestors(conn, root: str, pending_node_ids: set, walk_warnings: list) -> set:
    """ancestors(root) ∩ pending, self-inclusive (root counts when it is itself pending). A walk cut short by its
    budget falls back to the partial set and says so in ``walk_warnings`` (#2339), never presenting it as complete."""
    try:
        ancestors = _cascade_ancestors(conn, root, strict=True)
    except core.CascadeWalkTruncated as exc:
        # Best effort on the partial set, never presented as complete.
        ancestors = exc.partial
        walk_warnings.append(
            f"{root}: the mode-C ancestor walk was cut short "
            f"(budget {exc.budget} exhausted after {exc.visited} "
            f"node(s), {exc.remaining_queue} unvisited still queued) "
            f"— the pending-ancestor set below is PARTIAL."
        )
    return ancestors & pending_node_ids


def _cascade_pending_union(conn, roots: list, pending_node_ids: set, walk_warnings: list = None) -> set:
    """union over roots of (ancestors(root) ∩ pending), the targets themselves included when pending."""
    out: set = set()
    warnings = walk_warnings if walk_warnings is not None else []
    for r in roots:
        out |= _cascade_pending_ancestors(conn, r, pending_node_ids, warnings)
    return out


def _cascade_pending_ids(conn) -> set:
    return {r["node_id"] for r in conn.execute(
        "SELECT DISTINCT node_id FROM cascade_markers WHERE status = 'pending'").fetchall()}


def _cascade_run_summary(conn, run: dict, pending_node_ids: set):
    """The `unblock_run` value of a reply: None (no run), {"unavailable": reason}, or {targets, started_by,
    remaining_pending} where remaining_pending = len(union(ancestors(t)) ∩ pending) over the run's targets, the targets
    themselves included."""
    if run is None:
        return None
    if "unavailable" in run:
        return {"unavailable": run["unavailable"]}
    return {
        "targets": list(run["targets"]),
        "started_by": run["started_by"],
        "remaining_pending": len(_cascade_pending_union(conn, run["targets"], pending_node_ids)),
    }


def _cascade_frontier_impl(node_id: str = None, limit: int = None, roots: list = None,
                           run: dict = None, run_expired: dict = None) -> str:
    """Impl for engram_cascade_frontier — see the @mcp.tool wrapper's
    docstring in server.py for the full contract. READ-ONLY throughout: no
    write ever happens on this path (no marker mutation, no confidence
    recompute, no recall/utility side effects).

    Mode B (node_id is None): every frontier node in the graph.
    Mode C (node_id given): the frontier restricted to
    ancestors(node_id) ∩ pending — node_id's own pending-marked
    cascade-ancestors (plus node_id itself, when node_id is itself already
    frontier — ancestors(node_id) includes node_id per _cascade_ancestors'
    documented convention). Also returns a labeled blast-radius ESTIMATE.
    Mode C over a SET (``roots``, #4421): candidates = union over the roots of
    (ancestors(r) ∩ pending), each kept when CLEAR against the GLOBAL pending
    set, the same rule as the one-root case; ``pending_ancestor_count`` and
    ``blast_radius_estimate`` are computed over the union. ``roots=[x]`` is
    byte-identical to ``node_id=x`` (one root IS mode C). ``node_id`` and
    ``roots`` together is an error.

    The MARKER-derived fields are a pure function of marker state: no queue,
    no cursor, no persisted frontier state, and identical marker state always
    yields identical output (deterministic ordering, see the sort key below).
    The reply additionally carries ``unblock_run``, the one piece of SESSION
    state, held by the engramd owner and handed in here as ``run`` (None = no
    run, ``{"unavailable": reason}`` = could not find out, else the run's
    targets / started_by); a run changes ``unblock_run`` and nothing else in
    the reply unless the CALLER chose ``roots=targets``. ``run_expired`` is the
    expiry notice of a run that has expired and not yet been replaced or ended, echoed as ``unblock_run_expired`` when present
    (it is STICKY: present on every reply from that session until the agent starts a new run or ends the old one, or 7 days pass).
    """
    if limit is None:
        limit = _CASCADE_FRONTIER_DEFAULT_LIMIT
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        return json.dumps({
            "error": f"limit must be a non-negative integer, got {limit!r}"
        })
    if roots is not None:
        if node_id is not None:
            return json.dumps({"error": "node_id and roots cannot be given together."})
        if (not isinstance(roots, (list, tuple)) or not roots
                or not all(isinstance(r, str) and r for r in roots)):
            return json.dumps({"error": f"roots must be a non-empty list of node ids, got {roots!r}"})
        roots = sorted(set(roots))
        if len(roots) == 1:
            node_id, roots = roots[0], None  # one root IS mode C of that node: byte-identical by construction

    conn = core._get_db()
    try:
        for root_id in ([node_id] if node_id is not None else (roots or [])):
            root_row = conn.execute(
                "SELECT id FROM nodes WHERE id = ?", (root_id,)
            ).fetchone()
            if not root_row:
                return json.dumps({"error": f"Node '{root_id}' not found."})

        pending_node_ids = _cascade_pending_ids(conn)

        # #2339: truncated ancestor walks (a blocked-check withholds its node
        # from the frontier, never offers it; the mode-C candidate walk below
        # falls back to its partial set); collected here and surfaced below
        # as `cascade_walk_truncated`.
        walk_warnings: list = []

        per_root_pending: dict = {}
        if node_id is None and roots is None:
            candidates = set(pending_node_ids)
        elif roots is None:
            candidates = _cascade_pending_ancestors(conn, node_id, pending_node_ids, walk_warnings)
        else:
            for r in roots:
                per_root_pending[r] = _cascade_pending_ancestors(conn, r, pending_node_ids, walk_warnings)
            candidates = set().union(*per_root_pending.values())

        frontier_ids = [
            nid for nid in candidates
            if _cascade_blocked(conn, nid, pending_node_ids,
                                warnings=walk_warnings).state == CLEAR
        ]

        # Ordering (Lei's ruling, settles §9.4 item 3): event-grouped first
        # tier (by the EVENT's own earliest-ever marker timestamp, across
        # every marker sharing that event id, any status), then created_at
        # ascending within a node's own earliest pending event, tie-break on
        # cascade_event id (keeps groups from interleaving under a timestamp
        # tie) then on node id for full determinism. ORDERING IS
        # PRESENTATION-ONLY — nothing in this function reads position as
        # meaning; recomputing this sort from identical marker state always
        # yields identical order.
        summaries = [_cascade_frontier_node_summary(conn, nid) for nid in frontier_ids]
        event_time_cache: dict = {}

        def _event_order_key(ev: str) -> str:
            if ev not in event_time_cache:
                event_time_cache[ev] = _cascade_event_creation_time(conn, ev)
            return event_time_cache[ev]

        summaries.sort(
            key=lambda s: (
                _event_order_key(s["_earliest_pending_event"]),
                s["_earliest_pending_event"],
                s["_earliest_pending_created_at"],
                s["id"],
            )
        )
        for s in summaries:
            del s["_earliest_pending_created_at"]
            del s["_earliest_pending_event"]

        # #4421: eligibility for EVERY frontier node (the instruction sentence covers all of them, past the packet cap).
        eligibility = {s["id"]: _cascade_eligible_shapes(conn, s["id"]) for s in summaries}
        packets = [
            _cascade_frontier_packet(conn, s["id"], s, eligibility[s["id"]])
            for s in summaries[:limit]
        ]

        response: dict = {"unblock_run": _cascade_run_summary(conn, run, pending_node_ids)}
        if run_expired:
            response["unblock_run_expired"] = run_expired
        response["mode"] = "B" if node_id is None and roots is None else "C"
        response["node_id"] = node_id
        if roots is not None:
            response["roots"] = list(roots)
        response["frontier"] = summaries
        response["frontier_count"] = len(summaries)
        response["next_step"] = _cascade_next_step_text(
            [(s["id"], eligibility[s["id"]]["eligible"]) for s in summaries])
        response["total_pending_nodes"] = len(pending_node_ids)
        response["packets"] = packets
        response["packets_returned"] = len(packets)
        response["packets_limit"] = limit

        # Invariant-1 anomaly check (READ-ONLY — flags, never repairs). If
        # `candidates` (self-inclusive: pending_node_ids in mode B,
        # ancestors(node_id) ∩ pending in mode C) is non-empty but the
        # frontier came out empty, no candidate is currently resolvable —
        # a state that should be UNREACHABLE in a well-formed graph
        # (Invariant 1: "no pending marker survives a completed mode-B
        # run" presupposes the frontier always contains a minimal unblocked
        # element while pending markers remain). Silently returning
        # frontier_count: 0 here is indistinguishable from "all clear" to a
        # caller that isn't independently cross-checking total_pending_nodes
        # — exactly the condition that would let a mode-B sweep loop
        # (frontier -> resolve) terminate clean while pending markers are
        # still stuck. Surfaced ONLY on this branch — omitted entirely from
        # the healthy-path response (never emitted as null/false) so its
        # mere presence is the loud signal, consistent with how the mode-C-
        # only fields below are absent rather than null in mode B.
        if not summaries and candidates:
            if node_id is None and roots is None:
                _anomaly_scope = (
                    f"{len(pending_node_ids)} node(s) graph-wide carry a "
                    "pending cascade marker (total_pending_nodes) but "
                    "frontier_count is 0 — nothing is resolvable."
                )
            elif roots is not None:
                _anomaly_scope = (
                    f"{len(candidates)} node(s) in the pending-ancestor set "
                    f"of the roots {roots} (self-inclusive) carry a pending "
                    "cascade marker but frontier_count is 0 — nothing in "
                    "that set is resolvable."
                )
            else:
                _anomaly_scope = (
                    f"{len(candidates)} node(s) in {node_id}'s own "
                    "pending-ancestor set (self-inclusive) carry a pending "
                    "cascade marker but frontier_count is 0 — nothing in "
                    "that set is resolvable."
                )
            response["invariant_1_violation_suspected"] = (
                "ANOMALY SUSPECTED, not confirmed — machine assessment, not "
                "a directive. " + _anomaly_scope + " This state should be "
                "unreachable in a well-formed graph. Most likely cause: a "
                "CYCLE in CASCADE_RELATIONS — the time-ordered-DAG "
                "integrity scan is advisory, not blocking, so a cycle can "
                "exist in a live graph and every node on it blocks every "
                "other, leaving no minimal unblocked element. Also "
                "possible: an out-of-order resolution elsewhere in the "
                "cascade machine. A mode-B sweep (the frontier -> resolve "
                "loop) MUST NOT treat this response as a completed, clean "
                "sweep — Invariant 1 (no pending marker survives a "
                "completed mode-B run) is not satisfied while this field "
                "is present."
            )

        # Truncated-walk signal (#2339). Same shape as the field above:
        # present ONLY when it applies, absent (never null/false) on the
        # healthy path, so its mere presence is the signal.
        if walk_warnings:
            shown = "; ".join(walk_warnings[:3])
            more = (
                f" (+{len(walk_warnings) - 3} more)" if len(walk_warnings) > 3 else ""
            )
            response["cascade_walk_truncated"] = (
                f"{len(walk_warnings)} cascade-ancestor walk(s) ran out of "
                f"budget before reaching every ancestor, so a pending ancestor "
                f"cannot be ruled out: a blocked-check walk withholds its node "
                f"from the frontier, and a mode-C candidate walk falls back to "
                f"a PARTIAL set. Machine assessment, not a directive. "
                f"The frontier above is therefore possibly SHORT, and a mode-B "
                f"sweep MUST NOT treat it as complete. {shown}{more}"
            )

        if node_id is not None or roots is not None:
            # ancestors(node_id) ∩ pending, EXCLUDING node_id itself — "the
            # pending-marked cascade-ancestors of the target" the spec names
            # for the blast estimate (distinct from `candidates` above,
            # which is self-inclusive for frontier-membership purposes).
            # Over a SET of roots (#4421) it is the union of each root's own
            # proper pending ancestors.
            if roots is None:
                ancestors_pending = candidates - {node_id}
            else:
                ancestors_pending = set().union(*(per_root_pending[r] - {r} for r in roots))
            _target_label = node_id if roots is None else f"the roots {roots}"
            events_in_play: set = set()
            for anc in ancestors_pending:
                for m in core._pending_markers_for_node(conn, anc):
                    events_in_play.add(m["cascade_event"])
            blast_ids: set = set()
            if events_in_play:
                placeholders = ",".join("?" for _ in events_in_play)
                rows = conn.execute(
                    f"SELECT DISTINCT node_id FROM cascade_markers "
                    f"WHERE cascade_event IN ({placeholders})",
                    tuple(events_in_play),
                ).fetchall()
                blast_ids = {r["node_id"] for r in rows}
            response["pending_ancestor_count"] = len(ancestors_pending)
            response["blast_radius_estimate"] = len(blast_ids)
            response["blast_radius_estimate_note"] = (
                "ESTIMATE, not a guarantee. blast_radius_estimate = total "
                "distinct nodes ever marked (pending OR resolved) by the "
                f"cascade_event(s) reaching {_target_label}'s pending ancestors — "
                "the larger historical footprint. pending_ancestor_count is "
                "the SMALLER, minimal set that must resolve before node_id "
                "itself clears (full pending_ancestor_count ~= blast_radius_"
                "estimate; the claim you need now unblocks by resolving "
                "pending_ancestor_count nodes, typically << blast_radius_"
                "estimate). Every junction where an agent resolves a "
                "premise as 'acknowledged' (claim unchanged) rather than "
                "superseding/retracting it further changes what the "
                "eventual real footprint turns out to be — resolve, then "
                "re-call this tool rather than trusting either number as "
                "fixed."
            )

        return json.dumps(response)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The unblock run (#4421) — entry points over the owner-held session state
# ---------------------------------------------------------------------------
# A run is a SET of premise ids a session is unblocking (explicit start, or auto-started by a derive refused on marked
# premises). While it is active, `engram_cascade_frontier()` (no node_id) and every `engram_cascade_resolve` reply follow
# the run's view (`roots=targets`), and the run ends itself once nothing under its targets is pending. The state lives in
# the engramd owner (`engramd_owner.UnblockRunStore`); this section is the server-side client of it. The session key is
# resolved HERE, from the server's environment, and the agent never passes it.


def _unblock_view(touch: bool = True):
    """(session, view): the session key (None when none resolves) and the owner's answer for it (see
    `engram_unblock_run.fetch`). Reads `core.DATA_DIR` at call time, so the owner reached is the one for the data dir the
    core is configured with."""
    session = _unblock.session_key()
    return session, _unblock.fetch(core.DATA_DIR, session, touch=touch)


def _unblock_run_arg(view: dict):
    """The `run` argument of `_cascade_frontier_impl` for an owner answer: {"unavailable": reason} when the owner could
    not say (never None: None means 'no run is active'), the run record when one is, else None."""
    if view["unavailable"]:
        return {"unavailable": view["unavailable"]}
    return view["run"]


def _cascade_frontier_session_impl(node_id: str = None, limit: int = None) -> str:
    """The `engram_cascade_frontier` tool body (#4421): `_cascade_frontier_impl` plus this session's run. With a run
    active and no node_id the view is the run's (`roots=targets`); an explicit node_id still means mode C of that node.
    Either way the reply carries `unblock_run` (and, while an expired run has been neither replaced nor ended, the sticky `unblock_run_expired`). Reading the run slides its
    24 h idle expiry."""
    _session, view = _unblock_view(touch=True)
    run = _unblock_run_arg(view)
    roots = None
    if node_id is None and run is not None and "targets" in run:
        roots = list(run["targets"])
    out = _cascade_frontier_impl(node_id=node_id, limit=limit, roots=roots, run=run, run_expired=view["expired"])
    if view["expired"]:
        # The expiry notice is sticky (the owner keeps the expired entry until start/end), so no reply can burn it. A success
        # reply carries it (run_expired); an ERROR reply (bad limit, unknown node id, ...) returns before that point, so it
        # carries it here too: the failing reply itself shows what happened to the run.
        parsed = json.loads(out)
        if "error" in parsed:
            parsed["unblock_run_expired"] = view["expired"]
            out = json.dumps(parsed)
    return out


def _cascade_start_unblock_impl(node_ids=None) -> str:
    """The `engram_cascade_start_unblock` tool body: start a run for exactly this set, replacing any active run of the
    session (the reply names the replaced one, or `replaced: null`). Refuses, creating and replacing nothing: node_ids
    empty or not a list of strings; an id that does not exist; a view that is empty (nothing under these ids is
    pending); no session id; an owner that cannot be reached or whose state file is bad (loud, naming the cause)."""
    if (not isinstance(node_ids, (list, tuple)) or not node_ids
            or not all(isinstance(n, str) and n.strip() for n in node_ids)):
        return json.dumps({"error": f"node_ids must be a non-empty list of node id strings, got {node_ids!r}"})
    ids = sorted({n.strip() for n in node_ids})
    session = _unblock.session_key()
    if session is None:
        return json.dumps({"error": _unblock.no_session_error()})
    conn = core._get_db()
    try:
        for nid in ids:
            if not conn.execute("SELECT 1 FROM nodes WHERE id = ?", (nid,)).fetchone():
                return json.dumps({"error": f"Node '{nid}' not found."})
        pending_ids = _cascade_pending_ids(conn)
        if not _cascade_pending_union(conn, ids, pending_ids):
            return json.dumps({"error": "nothing pending under these nodes; nothing to unblock"})
        started = _unblock.start(core.DATA_DIR, session, ids, "explicit")
        if not started["ok"]:
            error = started["error"] if started.get("written") else f"could not start the unblock run: {started['error']}"
            return json.dumps({"error": error})
        summary = _cascade_run_summary(conn, started["run"], pending_ids)
    finally:
        conn.close()
    out = {
        "status": "started",
        "unblock_run": summary,
        "replaced": started["replaced"],
        "next_step": ("Call engram_cascade_frontier() for the node to resolve first; every engram_cascade_resolve "
                      "reply then says what is next and when the run is complete."),
    }
    if started.get("expired"):
        out["unblock_run_expired"] = started["expired"]  # the start overwrote an expired entry: this reply shows its notice
    return json.dumps(out)


def _cascade_end_unblock_impl() -> str:
    """The `engram_cascade_end_unblock` tool body: end this session's run. The reply names it, or `ended: null` when
    there was none (a run that finished itself, expired, or never existed). No session id resolves -> no run can exist for
    this session, so `ended: null` with a note; an owner that cannot be reached is a loud error."""
    session = _unblock.session_key()
    if session is None:
        return json.dumps({"ended": None, "note": "no session id resolved; no run can exist for this session"})
    ended = _unblock.end(core.DATA_DIR, session)
    if not ended["ok"]:
        error = ended["error"] if ended.get("written") else f"could not end the unblock run: {ended['error']}"
        return json.dumps({"error": error})
    out = {"ended": ended["ended"]}
    if ended.get("expired"):
        out["unblock_run_expired"] = ended["expired"]
    return json.dumps(out)


_UNBLOCK_NO_SESSION_LINE = "no session id; use engram_cascade_frontier(node_id=...)"
_UNBLOCK_TAINTED_LINE = (
    "acknowledged is never eligible downstream of a retract: the path ends with that premise retracted (drop it from "
    "your derivation) or superseded (cite its successor), then retry."
)


def _derive_refusal_targets(conn, block: dict, supporting_ids: list) -> list:
    """The unblock targets of a refused derive, sorted; [] for a refusal that starts no run. A cited premise is a
    target iff it carries >=1 PENDING marker AND is not itself retracted AND is not itself superseded (those keep their
    routes: drop it / cite the successor). Read from the markers on EVERY cited premise, never from the refusal's own
    list (a tainted refusal names only the tainted premises; a mixed derive would otherwise miss the stale ones)."""
    if block.get("status") not in ("blocked_tainted", "blocked_stale"):
        return []
    targets = []
    for sid in dict.fromkeys(supporting_ids):
        row = conn.execute(
            "SELECT status, is_current, superseded_by FROM nodes WHERE id = ?", (sid,)).fetchone()
        if not row or row["status"] == "retracted":
            continue
        if row["is_current"] == 0 and row["superseded_by"] is not None:
            continue
        if core._pending_markers_for_node(conn, sid):
            targets.append(sid)
    return sorted(targets)


def _cascade_unblock_on_derive_refusal(conn, block: dict, supporting_ids: list) -> dict:
    """#4421 C4/C6: a derive refused `blocked_tainted` or `blocked_stale` starts an unblock run (any other refusal starts
    none). The targets are `_derive_refusal_targets`, the lines `_derive_refusal_guidance`."""
    return _derive_refusal_guidance(
        block, _derive_refusal_targets(conn, block, supporting_ids),
        lambda run: _cascade_run_summary(conn, run, _cascade_pending_ids(conn))["remaining_pending"])


def _derive_refusal_guidance(block: dict, targets: list, remaining_pending) -> dict:
    """The unblock step of a refused derive, from its `targets` (none: the refusal is returned unchanged).
    `remaining_pending(run)` gives the pending count of an already active run, or None when it cannot be had. With a run
    already active the refusal neither replaces it nor starts a second one: it names both sets and gives the exact call
    for each choice. Opens no store: the engramd owner's clients call it too.

    Adds lines to the front of `guidance` (run line first, the tainted line second) and, only when a run was started, a
    structured `unblock_run: {targets, started_by}`."""
    status = block.get("status")
    if not targets:
        return block

    lines = []
    started = False
    expired_line = None
    session = _unblock.session_key()
    if session is None:
        lines.append(_UNBLOCK_NO_SESSION_LINE)
    else:
        view = _unblock.fetch(core.DATA_DIR, session, touch=True)
        if view["expired"]:
            # The expiry notice is sticky, and this refusal is about to start a new run, which REPLACES the expired entry:
            # this refusal is the last reply that can show it.
            expired = view["expired"]
            block["unblock_run_expired"] = expired
            expired_line = f"your earlier unblock run for {', '.join(expired['targets'])} expired"
        if view["unavailable"]:
            lines.append(f"unblock run not started: {view['unavailable']}; use engram_cascade_frontier(node_id=...)")
        elif view["run"] is not None:
            active = list(view["run"]["targets"])
            count = remaining_pending(view["run"])
            pending = "pending count unavailable" if count is None else f"{count} pending"
            compact = lambda ids: json.dumps(ids, separators=(",", ":"))  # noqa: E731
            if set(targets) <= set(active):
                # Nothing to choose: the agent retried before finishing the run. Say so, with no menu and no start call.
                lines.append(
                    f"Blocked by marked premises {', '.join(targets)}; they are already in the active unblock run for "
                    f"{', '.join(active)} ({pending}). Finish it: call engram_cascade_frontier() and resolve "
                    "the node it gives, then retry your derivation.")
            else:
                lines.append(
                    f"Blocked by marked premises {', '.join(targets)}. An unblock run is already active for "
                    f"{', '.join(active)} ({pending}). Choose one:\n"
                    "(a) finish that run first: call engram_cascade_frontier() and resolve the node it gives;\n"
                    f"(b) switch to the new premises: call engram_cascade_start_unblock(node_ids={compact(targets)});\n"
                    f"(c) do both together: call engram_cascade_start_unblock(node_ids={compact(sorted(set(active) | set(targets)))}).")
        else:
            res = _unblock.start(core.DATA_DIR, session, targets, "derive_refusal")
            if res["ok"]:
                started = True
                lines.append(f"unblock run started for {', '.join(targets)}")
            else:
                lines.append(res["error"] if res.get("written") else
                             f"unblock run not started: {res['error']}; use engram_cascade_frontier(node_id=...)")
    if expired_line:
        lines.append(expired_line)
    if status == "blocked_tainted":
        lines.append(_UNBLOCK_TAINTED_LINE)
    block["guidance"] = "\n".join(lines) + "\n" + block.get("guidance", "")
    if started:
        block["unblock_run"] = {"targets": targets, "started_by": "derive_refusal"}
    return block


def _cascade_attach_next(response: dict) -> dict:
    """#4421 B: a SUCCESSFUL resolve reply says what is next. `next` is what `_cascade_frontier_impl` returns, evaluated
    after the resolve's commit: with no active run, mode B; with an active run, the run's view (`roots=targets`): one
    function, no copy. `done` is true iff `next["frontier"]` is empty. When done: no run -> `the cascade is closed`; a
    run -> `unblock run for <targets> complete; you can retry your derivation` and the run ends. The resolution is
    already committed, so a failure to compute any of this is reported in `next_error`, never turned into a refusal."""
    view = None
    try:
        session, view = _unblock_view(touch=True)
        run = _unblock_run_arg(view)
        roots = list(run["targets"]) if run is not None and "targets" in run else None
        nxt = json.loads(_cascade_frontier_impl(node_id=None, roots=roots, run=run))
        done = not nxt["frontier"]
        end_failed = None
        if not done:
            text = nxt["next_step"]
        elif roots is not None and nxt["unblock_run"]["remaining_pending"] == 0:
            text = f"unblock run for {', '.join(roots)} complete; you can retry your derivation"
            ended = _unblock.end(core.DATA_DIR, session)
            if not ended["ok"]:
                end_failed = ended["error"]
        elif roots is None and nxt["total_pending_nodes"] == 0:
            text = "Nothing is pending: the cascade is closed."
        else:
            text = ("Nothing is ready to adjudicate, but pending nodes remain: see invariant_1_violation_suspected "
                    "in next. This is not a completed run.")
    except Exception as exc:  # pragma: no cover -- defensive: the write above already committed
        out = dict(response)
        out["next_error"] = f"could not compute what is next ({type(exc).__name__}: {exc}); call engram_cascade_frontier()"
        if view is not None and view.get("expired"):
            out["unblock_run_expired"] = view["expired"]  # sticky notice: still on the owner, and shown here too
        return out
    out = {"unblock_run": nxt["unblock_run"]}
    if view["expired"]:
        out["unblock_run_expired"] = view["expired"]
    out.update(response)
    out["next"] = nxt
    out["done"] = done
    out["next_step"] = text
    if end_failed:
        out["unblock_run_end_failed"] = end_failed
    return out


# ---------------------------------------------------------------------------
# engram_cascade_resolve (engram-alpha#2013 slice 4 — the adjudication verb)
# ---------------------------------------------------------------------------
# The WRITE half of the cascade machine. Slice 3's frontier answers "which
# marked nodes are ready to adjudicate"; this answers "the agent has decided,
# record it".
#
# Four properties the spec fixes, restated here because each one is a place a
# later edit could plausibly go the other way:
#
#  1. PURE-WIRE — never creates a node (Lei's ruling, §10.2). A `superseded`
#     resolution names an ALREADY-EXISTING replacement, created beforehand via
#     its own canonical tool, exactly as engram_supersede requires. Bundling
#     creation into the resolution risks orphans on a mid-way failure.
#  2. PER-NODE, not per-marker (§10.2) — there is deliberately no
#     `cascade_event` parameter. One judgement stamps the same
#     resolution_kind on ALL of the node's pending markers. The per-event
#     rows are retained for audit. What makes this safe rather than an
#     over-resolve is that the frontier packet the agent adjudicates from
#     shows EVERY pending event on the node (slice 3's `events` list), so the
#     single judgement is made with all the deltas in view.
#  3. THE AGENT DECIDES (§4). The machine propagates, orders, computes
#     confidence and enforces eligibility. It never picks a resolution shape
#     — with exactly one exception, the trivial auto-resolution below, which
#     is decided by PROOF (no premise actually moved) rather than judgement.
#  4. CONFIDENCE IS ALWAYS RECOMPUTED, however the marker resolves, and the
#     recompute is TRANSITIVE (§4). Note the machine carries two propagations
#     with OPPOSITE rules: markers do NOT re-cascade on resolution, confidence
#     DOES.

# 'resolved' (#4075) is the fourth kind and is CONTRADICTION-ONLY: the contradiction was
# settled by a side's revision. It is the only kind that writes a status (via _resolve_impl).
_CASCADE_RESOLUTION_KINDS = ("acknowledged", "resolved", "retracted", "superseded")

# root_op -> the resolution_kind that root op amounts to, for a cascade ROOT
# that is also a direct premise of the node being adjudicated. The root never
# carries a marker for its own event (the walker seeds it into `visited`), so
# without this mapping the MODAL case — "the premise I derived from is the
# thing that got retracted" — would read as no affected premises at all.
# This is the 2026-08-26 amendment: the root counts as a premise resolving as
# root_op.
_CASCADE_ROOT_OP_AS_RESOLUTION = {"retract": "retracted", "supersede": "superseded"}


def _cascade_node_type(conn, node_id: str):
    """The node's type, or None when the node does not exist."""
    row = conn.execute("SELECT type FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return row["type"] if row else None


def _cascade_contradiction_sides(conn, ct_id: str) -> list:
    """Every node ``ct_id`` stands against, current or not: the targets of its
    ``contradicts`` edges plus its ``acknowledged_contradicts`` edges (#4075), sorted.
    The original edges are never removed, so a revised side stays listed here."""
    rows = conn.execute(
        "SELECT DISTINCT target_id FROM edges WHERE source_id = ? "
        "AND relation IN ('contradicts', 'acknowledged_contradicts') ORDER BY target_id",
        (ct_id,),
    ).fetchall()
    return [r["target_id"] for r in rows]


def _cascade_affected_sides(conn, ct_id: str) -> list:
    """The contradiction counterpart of ``_cascade_affected_premises`` (#4075): which of
    ``ct_id``'s sides were revised by its OWN pending cascade events, and how.

    A contradiction has no CITATION_SUPPORT_RELATIONS premises, so the read cannot go through
    the premise ids. It goes through the marker instead: a contradiction is only ever marked by
    the parallel contradicts-edge walk, whose marker records the revised side as ``root_node``
    and the revision as ``root_op``. One entry per pending event (never collapsed: several
    events can sit on one contradiction, one retracting a side and another superseding the
    other, and invariant 8 says over-surface rather than pick one). The entry keeps the
    premise-read shape so the refusal payloads need no second vocabulary: ``premise_id`` is
    the revised SIDE, ``via`` is "side", ``still_pending`` is False (a side's revision is a
    fact of the event, not a state awaiting its own marker).
    """
    out = []
    for m in core._pending_markers_for_node(conn, ct_id):
        out.append({
            "premise_id": m["root_node"],
            "cascade_event": m["cascade_event"],
            "via": "side",
            "resolution_kind": _CASCADE_ROOT_OP_AS_RESOLUTION.get(m["root_op"]),
            "still_pending": False,
        })
    out.sort(key=lambda a: (a["cascade_event"], a["premise_id"], a["via"]))
    return out


def _cascade_affected_premises(conn, node_id: str) -> list:
    """Which of node_id's DIRECT premises are affected by node_id's OWN
    pending cascade events, and how each one resolved.

    Returns a list of dicts, one per (premise, event) pair, each carrying
    ``premise_id``, ``cascade_event``, ``via`` ("marker" or "root"),
    ``resolution_kind`` (None while the premise is still pending) and
    ``still_pending``. Deliberately NOT collapsed to one row per premise:
    a premise can be affected by two of the node's events and resolve
    differently under each, and invariant 8 says over-surface rather than
    pick one.

    "Direct premise" is core._direct_premise_ids — derives_from AND
    supported_by. That is broader than CASCADE_RELATIONS (supported_by lost
    its cascade flag in #2252 Stage 1.3, so a supported_by parent is never
    itself marked BY the walk) and it is the right breadth here: this read
    asks which of MY premises moved, not which edges conduct a cascade.

    A CONTRADICTION node (#4075) has no premises: its legs are its SIDES, and the
    revised side is named by each pending marker's own ``root_node`` / ``root_op``.
    That case is answered by ``_cascade_affected_sides`` (same entry shape, ``via``
    = "side"); every other type goes through the premise read below, unchanged.
    """
    if _cascade_node_type(conn, node_id) == "contradiction":
        return _cascade_affected_sides(conn, node_id)
    premises = set(core._direct_premise_ids(conn, node_id))
    if not premises:
        return []

    out = []
    for m in core._pending_markers_for_node(conn, node_id):
        event = m["cascade_event"]
        root_node = m["root_node"]

        placeholders = ",".join("?" for _ in premises)
        rows = conn.execute(
            f"SELECT node_id, status, resolution_kind FROM cascade_markers "
            f"WHERE cascade_event = ? AND node_id IN ({placeholders}) "
            f"ORDER BY node_id",
            (event, *sorted(premises)),
        ).fetchall()
        for r in rows:
            out.append({
                "premise_id": r["node_id"],
                "cascade_event": event,
                "via": "marker",
                "resolution_kind": r["resolution_kind"],
                "still_pending": r["status"] == "pending",
            })

        if root_node in premises:
            out.append({
                "premise_id": root_node,
                "cascade_event": event,
                "via": "root",
                "resolution_kind": _CASCADE_ROOT_OP_AS_RESOLUTION.get(m["root_op"]),
                "still_pending": False,
            })

    out.sort(key=lambda a: (a["cascade_event"], a["premise_id"], a["via"]))
    return out


def _cascade_eligible_shapes(conn, node_id: str, affected: list = None) -> dict:
    """§11's ``eligible(node)`` — which resolution shapes this node may take.

        {retract, supersede}                if any affected direct premise
                                            resolved as 'retracted'
        {retract, supersede, acknowledge}   otherwise

    Acknowledge is the only shape that can be withdrawn, and only retract
    withdraws it, because only retract removes a LEG from the argument: a
    superseded premise still supports the claim (differently), a retracted
    one never supported it at all. The predicate gates the AVAILABILITY of
    the option, never the choice — the agent still judges whether a
    superseded premise's delta touches the claim (§4).

    Returns {"eligible": [...], "acknowledge_blocked_by": [...],
    "affected_premises": [...]} — the blockers are named, not merely
    counted, so a refusal tells the agent WHICH premise closed the option
    (invariant 8: the agent must be able to re-derive the machine's verdict
    from what it was shown).

    Computed here and NEVER persisted; severity has no column (§1). Derived
    fresh at each node's own resolution turn, which is the only time it is
    knowable (§6).

    A CONTRADICTION node (#4075; Lei's ruling: "the sides are the legs") takes the
    same rule over its sides, plus a fourth shape:

        {retract, supersede, resolved}               if any pending event's root op
                                                     is a retract
        {retract, supersede, acknowledge, resolved}  otherwise

    ``resolved`` is eligible on contradictions ONLY (no derivation's list ever carries
    it). Several pending events on one contradiction follow the premise rule: acknowledge
    is withdrawn if ANY event retracted a side, and every retracted side is named in
    ``acknowledge_blocked_by``.
    """
    is_contradiction = _cascade_node_type(conn, node_id) == "contradiction"
    if affected is None:
        affected = _cascade_affected_premises(conn, node_id)
    blockers = sorted({
        a["premise_id"] for a in affected if a["resolution_kind"] == "retracted"
    })
    eligible = ["retracted", "superseded"]
    if not blockers:
        eligible.append("acknowledged")
    if is_contradiction:
        eligible.append("resolved")
    return {
        "eligible": eligible,
        "acknowledge_blocked_by": blockers,
        "affected_premises": affected,
    }


def _cascade_recompute_confidence_transitive(conn, node_id: str) -> dict:
    """Recompute node_id's confidence and then every cascade-descendant's,
    to a fixpoint (§4: "the recompute is itself a propagation, and it must
    be transitive" — one hop is not enough, because a child was computed
    from the OLD value).

    WHY A FIXPOINT AND NOT ONE ORDERED PASS: correctness needs parents
    recomputed before children, and the descendant walk
    (_walk_cascade_downstream) is depth-first, which does not produce a
    topological order on a diamond — a node reachable by both a short and a
    long path can be visited before one of its own parents. Rather than
    build a second ordering primitive, this repeats whole passes until a
    pass changes nothing. Each pass advances the frontier of settled values
    by at least one level of the DAG, so it converges in at most
    depth(subgraph) + 1 passes; the bound below is len(order) + 1, which is
    >= that for any DAG.

    Non-convergence would mean a CYCLE in CASCADE_RELATIONS (the DAG
    integrity scan is advisory, not blocking, so one can exist in a live
    graph). That is reported, loudly and by name, rather than silently
    truncated at the bound — a partial recompute reported as a complete one
    is exactly the shape invariant 8 refuses.
    """
    order = []
    seen = set()

    def _collect(row):
        if row["id"] not in seen:
            seen.add(row["id"])
            order.append(row["id"])

    # The subject node first, but ONLY while it is still current. An
    # 'acknowledged' resolution leaves it current and its recompute is the
    # whole point (§4). A 'retracted' or 'superseded' resolution has already
    # set is_current=0 — a dead node's confidence is a historical record, and
    # rewriting it would edit the audit trail rather than repair the graph.
    # The descendant walk below is seeded from its dependents either way, so
    # skipping it never truncates the propagation.
    subject = conn.execute(
        "SELECT is_current FROM nodes WHERE id = ?", (node_id,)
    ).fetchone()
    if subject and subject["is_current"] == 1:
        seen.add(node_id)
        order.append(node_id)

    # The subject may already be non-live (a retract / supersede root); the
    # helper's first hop reads its edges with live_only=False (#3542, #4727).
    core._walk_cascade_from_root(conn, node_id, on_live_node=_collect)

    changes = []
    skipped = []
    passes = 0
    max_passes = len(order) + 1
    # `converged` is tracked EXPLICITLY rather than inferred from
    # `passes >= max_passes`, because that inference is wrong on the modal
    # path and wrong in the direction that publishes a false claim.
    # Convergence means "a whole pass changed nothing"; hitting the bound
    # means "we stopped counting". They coincide only by accident.
    #
    # Two measured false positives from the inferred version, both ordinary:
    #   * a leaf resolved as retracted/superseded -> `order` is empty, so
    #     max_passes == 1 and the single pass trips `1 >= 1`;
    #   * a leaf acknowledged with a real confidence change -> one node,
    #     max_passes == 2, pass 1 changes it, pass 2 confirms, `2 >= 2`.
    # Both then told the agent the recompute was "PARTIAL, not final" and
    # blamed a CASCADE_RELATIONS cycle that did not exist, while `changed`
    # was in fact complete and correct. (Caught by the round-1 reviewer.)
    converged = False
    while passes < max_passes:
        passes += 1
        changed_this_pass = False
        for nid in order:
            d = core._recompute_node_confidence(conn, nid)
            if d["disposition"] == "recomputed":
                changed_this_pass = True
                changes.append(d)
            elif d["disposition"] == "skipped" and passes == 1:
                skipped.append(d)
        if not changed_this_pass:
            converged = True
            break

    result = {
        "nodes_considered": len(order),
        "changed": [
            {"node_id": c["node_id"], "old": c["old"], "new": c["new"]}
            for c in changes
        ],
        "skipped": skipped,
        "passes": passes,
    }
    if not converged:
        result["convergence_warning"] = (
            f"Confidence recompute did NOT converge within {max_passes} "
            f"passes over {len(order)} node(s). The recorded 'changed' list "
            f"is therefore PARTIAL, not final. This should be unreachable in "
            f"a well-formed graph: the most likely cause is a CYCLE in "
            f"CASCADE_RELATIONS (the time-ordered-DAG integrity scan is "
            f"advisory, not blocking, so a cycle can exist in a live graph). "
            f"Re-running this resolution's recompute is idempotent and safe "
            f"once the cycle is broken."
        )
    return result


class _CascadeCycleError(Exception):
    """Raised by `_cascade_record_acknowledgement_edges` (#2013 §12.7) when
    writing an `acknowledged_derives_from` edge would close a cycle over
    CASCADE_RELATIONS. `_cascade_resolve_impl`'s 'acknowledged' branch
    catches this and turns it into a refusal response — it must never reach
    a caller as a raw exception.
    """

    def __init__(self, node_id: str, replacement_id: str):
        self.node_id = node_id
        self.replacement_id = replacement_id
        super().__init__(
            f"acknowledging {node_id!r} would close a cascade cycle: "
            f"{replacement_id!r} already transitively derives from "
            f"{node_id!r} over CASCADE_RELATIONS."
        )


class _GroundingCycleError(_CascadeCycleError):
    """#3210: the acknowledgement edge would close a cycle through the wider
    GROUNDING family (e.g. via a `cites` or `supported_by` edge) even though
    no path over CASCADE_RELATIONS alone closes it. A subclass of
    `_CascadeCycleError`, so every existing `except _CascadeCycleError` still
    catches it; `_cascade_resolve_impl` branches on the subclass to name the
    repair route, which differs: the closing path contains an edge that
    should not be a premise, and the fix is `engram_retype_edge`, not a
    different resolution kind.
    """

    def __init__(self, node_id: str, replacement_id: str, cycle: "list[str]"):
        self.cycle = list(cycle)
        super().__init__(node_id, replacement_id)
        self.args = (
            f"acknowledging {node_id!r} would close a grounding cycle "
            f"{' -> '.join(self.cycle)} (the closing path runs through a "
            f"non-cascade grounding edge such as cites/supported_by).",
        )


def _cascade_record_acknowledgement_edges(conn, node_id: str,
                                          affected: list, now: str) -> list:
    """§4: an acknowledgement records that the node now ALSO rests on each
    superseding premise — written as `acknowledged_derives_from` (#2013 §12.5),
    never as `derives_from`.

    WHY A DISTINCT RELATION, and it is not taxonomy for its own sake: the
    acknowledging node exists BEFORE the replacement it comes to rest on —
    that is what an acknowledgement IS — so this edge always inverts creation
    order. Filed as `derives_from` it produced one DAG-time violation per
    acknowledgement, measured, because `derives_from` carries
    `temporal_causal: True` (#2357 renamed that flag from dag_check; the
    creation-order semantics are the renamed flag's, NOT the acyclicity
    edge-walk's). `acknowledged_derives_from` carries
    `temporal_causal: False` for exactly that structural reason — and sits in
    the grounding acyclicity family, because it is still not permitted to
    close a cycle — which
    keeps `derives_from`'s creation-order check honest everywhere else.

    WHY IT MUST EXIST AT ALL: an acknowledgement OUTLIVES the repair window.
    Once acknowledged the node stops being marked, so if the replacement is
    itself superseded LATER there is nothing re-reading the old premise and
    nothing for the cascade to walk. The edge is the "record DEPENDENCIES
    eagerly" half of §1 — a dependency is not a cached value, it is what lets
    the cascade SEE. It carries `cascade: True` and participates in confidence
    for the same reason.

    §12.4's ORIGINAL PROOF, AND WHY IT WAS INCOMPLETE: a cycle would need the
    replacement to derive from this node; the node carries a marker only if
    it is downstream of the superseded premise; so the replacement would have
    to be downstream of what it replaces — which `_supersede_impl`'s §12.3
    guardrail refuses. That reasoning is sound for a SINGLE supersede/
    acknowledgement pair, but §12.3 is a POINT-IN-TIME check: it is evaluated
    once, at supersede time, over the edge table as it stood THEN — and every
    acknowledgement written AFTER adds an edge to the very relation the check
    was evaluated over. Two individually-legal supersedes plus two
    acknowledgements can therefore still close a cycle across three nodes,
    measured (#2013 §12.7): confidence recompute stopped being idempotent
    (0.411 -> 0.322 -> 0.254 on identical re-runs of the same fixture).

    §12.7 THEREFORE ADDS A SECOND, WRITE-TIME GUARD, HERE: before writing an
    edge from `node_id` to `replacement`, this function refuses if
    `replacement` already transitively derives from `node_id` — i.e. if THIS
    edge would itself be the one that closes the cycle, regardless of
    whether §12.3 passed when each underlying supersede was considered alone.
    Reuses `_cascade_reaches` (never a second walker). Refusal raises
    `_CascadeCycleError`; `_cascade_resolve_impl` catches it and returns an
    error object, not partial success — no acknowledgement edges from this
    call are left written.

    The replacement is read at USE time from the premise's own resolution
    (invariant 2: a marker caches nothing derivable, and a replacement pointer
    is a cached VALUE that can drift). The OLD premise edge is deliberately
    left in place: it is the true historical provenance of the claim, and
    removing it would rewrite the node's derivation history rather than
    extend it.
    """
    out = []
    for a in affected:
        if a["resolution_kind"] != "superseded":
            continue
        premise_id = a["premise_id"]
        if a["via"] == "marker":
            row = conn.execute(
                "SELECT resolution_replacement_id FROM cascade_markers "
                "WHERE node_id = ? AND cascade_event = ?",
                (premise_id, a["cascade_event"]),
            ).fetchone()
            replacement = row["resolution_replacement_id"] if row else None
        else:
            # The cascade ROOT of a supersede event carries no marker of its
            # own; its replacement is the nodes.superseded_by pointer.
            row = conn.execute(
                "SELECT superseded_by FROM nodes WHERE id = ?", (premise_id,)
            ).fetchone()
            replacement = row["superseded_by"] if row else None
        if not replacement or replacement == node_id:
            continue
        exists = conn.execute(
            "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? "
            "AND relation = 'acknowledged_derives_from'",
            (node_id, replacement),
        ).fetchone()
        if not exists:
            # §12.7 WRITE-TIME GUARD: refuse if writing THIS edge would
            # close a cycle over CASCADE_RELATIONS. §12.3's supersede-time
            # guardrail is a point-in-time check, re-evaluated only when
            # each supersede happens; every acknowledgement grows the very
            # relation it was evaluated over, so a cycle can still close
            # here even though both underlying supersedes were
            # individually legal (measured, #2013 §12.7). Reuses
            # `_cascade_reaches` — do not write a second walker.
            if _cascade_reaches(conn, node_id, replacement):
                raise _CascadeCycleError(node_id, replacement)
            # #3210: the cascade walk above is deliberately cascade-scoped
            # (§12.4's proof; it also serves the supersede/retract guards)
            # and cannot see a loop that closes through a non-cascade
            # grounding edge (`cites`, `supported_by`, ...) -- admitted here,
            # then reported by conformance. So ALSO check the whole grounding
            # family, over CURRENT edges only (#3542: the same
            # `core.dag_edge_set(live_only=True)` the cascade guard and the
            # audit read; nothing is resolved through supersedes). The earlier
            # `resolve=False` argument is gone with the resolve mode itself: an
            # ack edge X -> R, where R replaced X's premise P, used to resolve
            # onto the existing X -> P and could only re-report an old cycle;
            # on raw current edges X -> P is non-current provenance (P is
            # superseded) and the ack edge is judged for what it is.
            # The grounding family contains CASCADE_RELATIONS, so everything
            # the check above refuses is still refused (it runs first).
            g_cycle = core._dag_cycle_path(
                conn, "acknowledged_derives_from", node_id, replacement,
            )
            if g_cycle is not None:
                raise _GroundingCycleError(node_id, replacement, g_cycle)
            conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, created_at) "
                "VALUES (?, ?, 'acknowledged_derives_from', ?)",
                (node_id, replacement, now),
            )
        out.append({"premise_id": premise_id, "replacement_id": replacement})
    return out


def _cascade_record_contradiction_ack_edges(conn, ct_id: str, affected: list,
                                            now: str) -> tuple:
    """#4075: the contradiction counterpart of ``_cascade_record_acknowledgement_edges``.
    Acknowledging a contradiction whose side was SUPERSEDED says the contradiction now holds
    against that side's replacement, so record it eagerly:
    ``ct --acknowledged_contradicts--> <live successor of the superseded side>``.

    WHY IT MUST EXIST: the contradiction's only side edge points at the superseded (non-current)
    node. After an acknowledgement the marker is resolved, so a LATER revision of the replacement
    would reach nothing: ``_affected_contradiction_ids`` walks side edges of the revised node,
    and the replacement has none. The new edge is that missing side edge. The original
    ``contradicts`` edge stays as provenance.

    THE TARGET IS THE LIVE END OF THE CHAIN, never one hop off ``superseded_by``: a side
    superseded twice has a first successor that is itself non-current, and an edge to it would
    strand the contradiction exactly as before. The walk is ``_bears_on_replacement_of`` (the
    mixed supersede / retract-with-replacement chain follower, visited-set guarded and
    hop-capped), the one chain walker in this module, not a second one.

    Returns ``(edges, unlinked)``. A superseded side whose chain has no live end (the
    replacement was itself retracted with none), or whose live end is already a side of this
    contradiction or the contradiction itself, gets no edge and is REPORTED in ``unlinked``
    rather than skipped silently. No cycle guard is needed or run: the relation is in no
    acyclicity family (see its EDGE_CLASSIFICATIONS entry).
    """
    edges, unlinked, seen = [], [], set()
    sides = set(_cascade_contradiction_sides(conn, ct_id))
    for a in affected:
        if a["resolution_kind"] != "superseded":
            continue
        side = a["premise_id"]
        if side in seen:
            continue
        seen.add(side)
        live = _bears_on_replacement_of(conn, side)
        if live is None:
            unlinked.append({
                "side_id": side,
                "reason": "the supersede/retract chain from this side has no live end "
                          "(its replacement was retracted without one), so there is "
                          "nothing to record the contradiction against",
            })
            continue
        if live == ct_id or live in sides:
            unlinked.append({
                "side_id": side,
                "reason": f"the live successor {live} is already a side of this "
                          f"contradiction (or the contradiction itself); no edge needed",
            })
            continue
        exists = conn.execute(
            "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? "
            "AND relation = 'acknowledged_contradicts'",
            (ct_id, live),
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO edges (source_id, target_id, relation, created_at) "
                "VALUES (?, ?, 'acknowledged_contradicts', ?)",
                (ct_id, live, now),
            )
        edges.append({"premise_id": side, "replacement_id": live})
    return edges, unlinked


def _cascade_contradiction_resolver_error(conn, ct_id: str, resolver_id: str):
    """#4075: validate the ``resolving_node_id`` of a ``resolved`` resolution. Returns an
    error string naming WHY, or None when the resolver is acceptable.

    No auto-pick (#229's pure-wire rule): the caller names the node that settles the
    contradiction and the server only checks it. Acceptable means claim-bearing, current, not
    the contradiction itself, and either a CURRENT SIDE of this contradiction (the side that
    stands) or the LIVE successor / replacement of a revised side. The live end is found by
    walking the whole chain (``_bears_on_replacement_of``); a node one hop off
    ``superseded_by`` that is itself non-current is refused, and one that is current but
    further along the chain is the live end and accepted.
    """
    resolver = conn.execute(
        "SELECT id, type, is_current FROM nodes WHERE id = ?", (resolver_id,)
    ).fetchone()
    if not resolver:
        return f"resolving_node_id '{resolver_id}' not found."
    if resolver_id == ct_id:
        return (f"resolving_node_id '{resolver_id}' is the contradiction itself; a "
                f"contradiction cannot resolve itself.")
    if not core._is_claim_bearing(resolver["type"]):
        return (f"resolving_node_id '{resolver_id}' is type '{resolver['type']}', which is not "
                f"claim-bearing. Name the side that stands or the live replacement of the "
                f"revised side.")
    if resolver["is_current"] != 1:
        live = _bears_on_replacement_of(conn, resolver_id)
        hint = (f" Its live successor is '{live}'." if live else "")
        return (f"resolving_node_id '{resolver_id}' is not current (superseded or "
                f"retracted).{hint}")
    sides = _cascade_contradiction_sides(conn, ct_id)
    if resolver_id in sides:
        return None
    successors = {}
    for side in sides:
        row = conn.execute("SELECT is_current FROM nodes WHERE id = ?", (side,)).fetchone()
        if row and row["is_current"] != 1:
            successors[side] = _bears_on_replacement_of(conn, side)
    if resolver_id in successors.values():
        return None
    return (f"resolving_node_id '{resolver_id}' is neither a current side of {ct_id} nor the "
            f"live successor/replacement of one of its revised sides. Sides: {sides}. Live "
            f"successors of revised sides: "
            f"{ {k: v for k, v in sorted(successors.items())} }.")


def _cascade_auto_resolve_trivial(conn, node_id: str, now: str) -> list:
    """§4's trivial-resolution rule, applied downstream of a node that has
    just resolved: a child auto-resolves as 'acknowledged' iff its derived
    DEAD-premise set is thereby empty — i.e. every affected premise resolved
    as 'acknowledged' (nothing actually moved) and none is still pending.

    This is the ONLY shape the machine decides for itself, and it is decided
    by PROOF rather than judgement: if no premise substantively changed,
    there is no delta for an agent to weigh. §10.2: trivial resolutions
    auto-resolve inside the machine and the agent never sees them on the
    frontier — which needs no cooperation from the frontier read, because
    they are already resolved by the time it next runs.

    Recurses: an auto-resolution can make ITS children trivial in turn.

    THE FRONTIER CHECK IS DEFENSIVE, AND I COULD NOT CONSTRUCT A LIVE CASE
    FOR IT — stated plainly because an earlier version of this docstring
    argued it was load-bearing, and that claim was more than the code can
    demonstrate. (The round-1 reviewer caught it as a surviving mutation:
    deleting the check breaks no test.)

    Why it is hard to reach: for the check to matter, every affected direct
    premise must have resolved 'acknowledged' while some further ancestor is
    still pending. But 'acknowledged' is written by exactly two paths —
    _cascade_resolve_impl and this function — and BOTH gate on the frontier
    first. The plain retract/supersede verbs write only 'retracted' /
    'superseded' via _resolve_own_markers, and either of those fails the
    all-acknowledged test one line above regardless. So through current
    write paths the two checks appear to coincide.

    THE REASON I FIRST GAVE FOR KEEPING IT WAS ALSO WRONG — corrected here
    from the round-2 reviewer, who could not falsify the unreachability
    either but found the mechanism that actually establishes it. I had
    appealed to #2324's BACKFILLED markers as a source of out-of-frontier
    -order resolutions. They are not: the backfill writes status='pending'
    unconditionally (engram_core.py's migration-5 block) and never writes a
    resolution at all, so it cannot produce a resolved-out-of-order marker.

    What actually closes the construction is the CITATION guard: engram_derive
    refuses to cite a pending-marked premise, and `use_stale` is retired with
    no effect — so a descendant cannot be created under a pending ancestor,
    which is invariant 4 holding mechanically rather than by convention.

    Kept anyway as one cheap query, on the general ground that invariant 6 is
    a design rule no write path enforces and this is the last gate before an
    automatic resolution the agent never sees. Asserting it is exercised is
    what was wrong, twice; if a future reader can construct the case, pin it.

    #2406 — IDENTITY-LAYER GATE. This function is the one shape the machine
    decides for itself, by proof rather than judgement — but "no delta
    reaches this claim" is a statement about the CLAIM, and for an
    identity-layer node (currently: axiom) the standing rule elsewhere in
    this system (engram-revise, the dream-master cascade-sweep section) is
    that the cascade having touched the node at all is what surfaces to the
    user, not whether the claim moved. So a candidate whose type is in
    `_IDENTITY_LAYER_CLAIM_BEARING_TYPES` is skipped here even when every
    other condition for trivial auto-resolve holds — it is left pending,
    which puts it on the frontier for an agent to adjudicate (and surface)
    explicitly, exactly as an axiom already must once it reaches the
    frontier by any other path. Filed as a gap and fixed same-day: #2401's
    dream-master text stated the surface-to-user rule for axioms reaching
    the frontier without this function honoring it, so an axiom whose
    premises all resolved 'acknowledged' would never have reached the
    frontier to surface at all.
    """
    # Collect the candidate set ONCE (every cascade-descendant of node_id),
    # then sweep it to a fixpoint. A single downward pass would be wrong for
    # the same reason the confidence recompute needs a fixpoint: the walk is
    # depth-first, so on a diamond a node can be examined and rejected as
    # still-blocked BEFORE the sibling path that unblocks it has resolved.
    # A rejected node is never re-examined by a queue-with-visited-set, and
    # the failure is silent — the node simply never auto-resolves and shows
    # up on the frontier for an agent to adjudicate by hand, which reads
    # exactly like a node that was never trivial.
    candidates = []
    seen = {node_id}

    def _collect(row):
        if row["id"] not in seen:
            seen.add(row["id"])
            candidates.append(row["id"])

    # The subject may already be non-live (a retract / supersede root); the
    # helper's first hop reads its edges with live_only=False (#3542, #4727).
    core._walk_cascade_from_root(conn, node_id, on_live_node=_collect)

    auto = []
    resolved_here = set()
    while True:
        pending_rows = conn.execute(
            "SELECT DISTINCT node_id FROM cascade_markers WHERE status = 'pending'"
        ).fetchall()
        pending_node_ids = {r["node_id"] for r in pending_rows}

        progressed = False
        for child in candidates:
            if child in resolved_here:
                continue
            if not core._pending_markers_for_node(conn, child):
                continue
            if _cascade_blocked(conn, child, pending_node_ids).state != CLEAR:
                continue  # BLOCKED, or UNKNOWN_TRUNCATED (never auto-resolved)

            # #2406 — never auto-resolve an identity-layer node's markers;
            # leave it pending so it surfaces on the frontier instead.
            child_type_row = conn.execute(
                "SELECT type FROM nodes WHERE id = ?", (child,)
            ).fetchone()
            if child_type_row and child_type_row["type"] in _IDENTITY_LAYER_CLAIM_BEARING_TYPES:
                continue

            affected = _cascade_affected_premises(conn, child)
            if not affected:
                continue
            if any(a["still_pending"] for a in affected):
                continue
            if any(a["resolution_kind"] != "acknowledged" for a in affected):
                continue

            _resolve_own_markers(conn, child, "acknowledged", now)
            resolved_here.add(child)
            progressed = True
            auto.append({
                "node_id": child,
                "reason": "every affected direct premise resolved as "
                          "'acknowledged' — the derived dead-premise set is "
                          "empty, so no delta reaches this claim",
            })
        if not progressed:
            break
    return auto


def _cascade_resolve_impl(node_id: str = "", resolution_kind: str = "",
                          replacement_id: str = "", note: str = "",
                          error_type: str = "other",
                          replacement_absent_because: str = "",
                          replacement_absent_note: str = "",
                          resolving_node_id: str = "") -> str:
    """Impl for engram_cascade_resolve — see the @mcp.tool wrapper's
    docstring in server.py for the full contract.

    #4075: ``resolution_kind='resolved'`` is the contradiction-only fourth shape. The caller
    names the settling node in ``resolving_node_id`` (validated by
    ``_cascade_contradiction_resolver_error``); the status write is DELEGATED to
    ``_resolve_impl`` (the `resolves` edge, status from the resolver's confidence,
    idempotence, summary invalidation), and only then are the contradiction's pending markers
    stamped ``resolved`` with the resolver as ``resolution_replacement_id``. The delegate opens
    and commits its own connection, exactly as the retract / supersede delegates do, so the
    "validation on its own connection" rule below holds unchanged. If the process dies between
    the delegate's commit and the marker stamp, a retry re-enters here, the delegate answers
    ``no_op`` (the edge exists) and the stamp completes: no second edge, no lost marker.

    Records the agent's adjudication of ONE frontier node: stamps
    ``resolution_kind`` on ALL of that node's pending markers, recomputes
    confidence transitively, and auto-resolves any child the decision
    renders trivial. Never creates a node.

    THE PHASE SPLIT, and its one honest limitation. Validation runs on its
    own connection; the 'retracted' and 'superseded' shapes then delegate to
    _retract_impl / _supersede_impl (each of which opens and commits its own
    connection — they are the ONE shared core for those verbs, per §10.2,
    reached here with cascade_triggering=False); the confidence recompute and
    trivial auto-resolution then run on a third connection. So the whole
    resolution is NOT one transaction. A failure between phases leaves the
    markers resolved and the confidence recompute not yet applied.

    That is a deliberate trade rather than an oversight, and it is bounded in
    a specific way: the recompute is a PURE FUNCTION of graph state and is
    idempotent, so the repair for a half-applied resolution is to run the
    recompute again — nothing is lost and nothing is double-counted. The
    alternative, inlining supersede's and retract's bodies to share one
    transaction, would fork the two verbs' semantics, which §10.2 rules out
    by name ("ONE shared retract core"). A divergent second retract
    implementation is a worse failure than a recoverable stale number.
    """
    if not node_id or not str(node_id).strip():
        return json.dumps({"error": "node_id is required and cannot be empty."})
    node_id = str(node_id).strip()

    if resolution_kind not in _CASCADE_RESOLUTION_KINDS:
        return json.dumps({
            "error": f"Invalid resolution_kind {resolution_kind!r}. Must be one "
                     f"of: {', '.join(sorted(_CASCADE_RESOLUTION_KINDS))}.",
        })

    # replacement_id is REQUIRED for 'superseded', PERMITTED for 'retracted',
    # refused otherwise (#2613 §3 change 2 — this guard used to refuse
    # replacement_id whenever resolution_kind != 'superseded', which made a
    # retraction reached through the frontier unable to name a successor
    # even when one demonstrably exists — the normal case in a sweep, since
    # you write the corrected node first and resolve second). Refusing
    # outright for 'acknowledged' is deliberate: a caller who passes a
    # replacement alongside 'acknowledged' has a different model of what
    # they are doing than the machine does, and silently dropping the
    # argument would leave that disagreement undetected.
    #
    # The two new fields (replacement_absent_because / _note) are threaded
    # through to _retract_impl with NO default that could satisfy the
    # requirement — the anti-pattern named in §3 is `error_type: str =
    # "other"` two lines up in this same signature, already satisfied on
    # this path by a default the caller never sees; do not repeat that
    # shape for the replacement decision. Validation of the decision itself
    # (mutually-exclusive, required-one, enum membership, UNKNOWN-needs-
    # note) is NOT duplicated here — it lives in _retract_impl alone, the
    # one chokepoint §3 names, so there is exactly one place it can drift.
    replacement_id = (replacement_id or "").strip()
    replacement_absent_because = (replacement_absent_because or "").strip()
    replacement_absent_note = (replacement_absent_note or "").strip()
    # #4075: resolving_node_id is the 'resolved' shape's one argument and meaningless for every
    # other shape (same reasoning as the 'acknowledged' + replacement_id refusal below: a caller
    # who passes it has a different model of what they are doing than the machine does).
    resolving_node_id = (str(resolving_node_id) if resolving_node_id else "").strip()
    if resolution_kind == "resolved":
        if replacement_id:
            return json.dumps({
                "error": "replacement_id does not apply to resolution_kind 'resolved'. "
                         "Name the node that settles the contradiction in "
                         "resolving_node_id (a current side, or the live "
                         "successor/replacement of a revised side).",
            })
        if not resolving_node_id:
            return json.dumps({
                "error": "resolving_node_id is required when resolution_kind is "
                         "'resolved'. engram_cascade_resolve is PURE-WIRE — it never "
                         "picks the resolver for you. Name the claim-bearing, current "
                         "node that settles the contradiction: the side that stands, or "
                         "the live successor/replacement of the revised side.",
            })
    elif resolving_node_id:
        return json.dumps({
            "error": f"resolving_node_id is only meaningful when resolution_kind is "
                     f"'resolved' (got {resolution_kind!r}).",
        })
    if resolution_kind == "superseded" and not replacement_id:
        return json.dumps({
            "error": "replacement_id is required when resolution_kind is "
                     "'superseded'. engram_cascade_resolve is PURE-WIRE — it "
                     "never creates a node. Create the replacement first via "
                     "its own canonical tool (engram_derive, "
                     "engram_add_observation, ...), then name it here.",
        })
    if resolution_kind == "acknowledged" and (
        replacement_id or replacement_absent_because or replacement_absent_note
    ):
        return json.dumps({
            "error": f"replacement_id / replacement_absent_because / "
                     f"replacement_absent_note are only meaningful when "
                     f"resolution_kind is 'superseded' or 'retracted' "
                     f"(got {resolution_kind!r}).",
        })
    # #3125: replacement_absent_because / replacement_absent_note are
    # retracted-only (per this function's own docstring in server.py:
    # "only meaningful when resolution_kind is 'retracted'") — a SEPARATE
    # rule from the replacement_id check above, which is meaningful for both
    # 'superseded' and 'retracted'. Do NOT fold this into the acknowledged
    # check above by widening it to `resolution_kind != "retracted"` across
    # all three fields — replacement_id is REQUIRED for 'superseded' (the
    # check a few lines above), so that widening would refuse every
    # legitimate superseded resolve.
    if resolution_kind != "retracted" and (
        replacement_absent_because or replacement_absent_note
    ):
        return json.dumps({
            "error": f"replacement_absent_because / replacement_absent_note "
                     f"are only meaningful when resolution_kind is "
                     f"'retracted' (got {resolution_kind!r}).",
        })

    conn = core._get_db()
    try:
        node = conn.execute(
            "SELECT id, type, is_current FROM nodes WHERE id = ?", (node_id,)
        ).fetchone()
        if not node:
            return json.dumps({"error": f"Node '{node_id}' not found."})
        if node["is_current"] != 1:
            return json.dumps({
                "error": f"Node '{node_id}' is not current (already superseded "
                         f"or retracted) — there is nothing left to adjudicate.",
            })
        if resolution_kind == "resolved" and node["type"] != "contradiction":
            return json.dumps({
                "error": f"'resolved' is a contradiction-only resolution shape: it says the "
                         f"contradiction was settled by one of its sides being revised, and "
                         f"only a contradiction has sides. '{node_id}' is type "
                         f"'{node['type']}'; adjudicate it as retracted, superseded or "
                         f"acknowledged instead.",
            })

        pending = core._pending_markers_for_node(conn, node_id)
        if not pending:
            return json.dumps({
                "error": f"Node '{node_id}' carries no pending cascade markers "
                         f"— nothing to resolve. (Markers never return from "
                         f"'resolved' to 'pending'; invariant 6 has no reopen. "
                         f"A resolution later believed wrong is corrected the "
                         f"way every wrong claim is: supersede it, which fires "
                         f"a new cascade event through the normal path.)",
            })

        # Invariant 6: a marker resolves ONLY while its node is on the
        # frontier. Enforced here, at the write, rather than trusted — see
        # _cascade_blocked's docstring for why "the design rule holds" is not
        # the same as "the code enforces it".
        pending_rows = conn.execute(
            "SELECT DISTINCT node_id FROM cascade_markers WHERE status = 'pending'"
        ).fetchall()
        pending_node_ids = {r["node_id"] for r in pending_rows}
        # The one blocked-decision (#2339): _cascade_blocked says BLOCKED /
        # CLEAR / UNKNOWN_TRUNCATED and, for BLOCKED, who blocks.
        walk_warnings: list = []
        blocked = _cascade_blocked(conn, node_id, pending_node_ids,
                                   warnings=walk_warnings)
        if blocked.state == UNKNOWN_TRUNCATED:
            exc = blocked.truncated
            return json.dumps({
                "error": f"Node '{node_id}' cannot be resolved: the walk over "
                         f"its cascade-ancestors was cut short at its node "
                         f"budget ({exc.budget}), so whether any ancestor "
                         f"still carries a pending marker is UNKNOWN. "
                         f"Refusing, because invariant 6 cannot be checked.",
                "next_call": "none — this is a walk-budget limit "
                             "(_CASCADE_WALK_DEFAULT_BUDGET), not an "
                             "upstream-resolution problem; the frontier "
                             "withholds this node for the same reason. "
                             "Report it as an issue.",
                "cascade_walk_truncated": walk_warnings[0],
            })
        if blocked.state == BLOCKED:
            blocking = list(blocked.blocking)
            return json.dumps({
                "error": f"Node '{node_id}' is NOT on the frontier — "
                         f"{len(blocking)} of its cascade-ancestors still carry "
                         f"pending markers, so its own eligible resolution "
                         f"shapes are not yet knowable (they are a function of "
                         f"how ALL its premises resolve). Resolve upstream "
                         f"first.",
                "blocking_ancestors": blocking,
                "next_call": f"engram_cascade_frontier(node_id={node_id!r}) — "
                             f"returns the minimal pending-ancestor slice that "
                             f"unblocks this node.",
            })

        affected = _cascade_affected_premises(conn, node_id)
        eligibility = _cascade_eligible_shapes(conn, node_id, affected)
        if resolution_kind not in eligibility["eligible"]:
            if node["type"] == "contradiction":
                _why = (f"Acknowledge is available iff NO pending event revised a side "
                        f"by retracting it — a retracted side is a leg removed from the "
                        f"argument, so 'the contradiction stays the same' is not "
                        f"available (blocked by: "
                        f"{eligibility['acknowledge_blocked_by']}).")
            else:
                _why = (f"Acknowledge is available iff NO affected direct premise "
                        f"resolved as retracted — only retract removes a leg from the "
                        f"argument.")
            return json.dumps({
                "error": f"'{resolution_kind}' is not an eligible resolution "
                         f"shape for '{node_id}'. {_why}",
                "eligible": eligibility["eligible"],
                "acknowledge_blocked_by": eligibility["acknowledge_blocked_by"],
                "affected_premises": affected,
            })

        if resolution_kind == "resolved":
            _resolver_err = _cascade_contradiction_resolver_error(
                conn, node_id, resolving_node_id
            )
            if _resolver_err:
                return json.dumps({
                    "error": _resolver_err,
                    "eligible": eligibility["eligible"],
                    "affected_premises": affected,
                })

        if resolution_kind == "superseded":
            repl = conn.execute(
                "SELECT id FROM nodes WHERE id = ?", (replacement_id,)
            ).fetchone()
            if not repl:
                return json.dumps({
                    "error": f"replacement_id '{replacement_id}' not found. "
                             f"Create the replacement before resolving.",
                })

        node_type = node["type"]
        resolved_events = [m["cascade_event"] for m in pending]
    finally:
        conn.close()

    # ---- Phase 2: apply the resolution shape ----------------------------
    delegated = None
    unlinked_sides = []
    if resolution_kind == "acknowledged":
        conn = core._get_db()
        try:
            now = core._now()
            try:
                if node_type == "contradiction":
                    # #4075: a contradiction rests on its sides, not on premises; the
                    # edge goes to the live successor of each superseded side.
                    ack_edges, unlinked_sides = _cascade_record_contradiction_ack_edges(
                        conn, node_id, affected, now
                    )
                else:
                    ack_edges = _cascade_record_acknowledgement_edges(
                        conn, node_id, affected, now
                    )
            except _CascadeCycleError as exc:
                # §12.7: refuse loudly, not partial success — nothing from
                # this call is committed (no ack edges, no marker
                # resolution, no audit entry).
                conn.rollback()
                if isinstance(exc, _GroundingCycleError):
                    return json.dumps({
                        "error": f"Cycle guard: acknowledging {exc.node_id!r} "
                                 f"would write an acknowledged_derives_from "
                                 f"edge to {exc.replacement_id!r}, closing a "
                                 f"cycle through the grounding relations: "
                                 f"{' -> '.join(exc.cycle)}. The closing path "
                                 f"contains an edge that should not be a "
                                 f"premise — typically a mistyped context "
                                 f"edge. Repair: if the path contains a "
                                 f"retypable edge (a loose cites -- not an observation's "
                                 f"link to its evidence -- / supported_by / "
                                 f"derives_from that is not the node's last "
                                 f"cascade premise), retype it with "
                                 f"engram_retype_edge to about, then "
                                 f"acknowledge again. Otherwise (the path "
                                 f"runs only through supersedes, retracts, "
                                 f"subtask_of, predicted_by or "
                                 f"acknowledged_derives_from edges, or "
                                 f"derives_from -> about is refused because "
                                 f"it is the last cascade premise) the path "
                                 f"cannot be repaired through the MCP tools "
                                 f"and needs engram_surgical.",
                        "guard": "acknowledgement_would_close_grounding_cycle",
                        "node_id": exc.node_id,
                        "replacement_id": exc.replacement_id,
                        "relation": "acknowledged_derives_from",
                        "cycle": exc.cycle,
                        "remedy": "if the closing path contains a retypable "
                                  "edge (a loose cites -- not an observation's link "
                                  "to its evidence -- / supported_by / derives_from "
                                  "that is not the node's last cascade "
                                  "premise), retype it with "
                                  "engram_retype_edge to about, then retry "
                                  "the acknowledgement; otherwise the path "
                                  "cannot be repaired through the MCP tools "
                                  "and needs engram_surgical.",
                        "next_call": "engram_retype_edge(source_id=..., "
                                     "target_id=..., relation=..., "
                                     "new_relation='about', reason=...)",
                        "phase": "apply",
                        "markers_unchanged": True,
                    })
                return json.dumps({
                    "error": f"Cycle guard: acknowledging {exc.node_id!r} "
                             f"would write an acknowledged_derives_from edge "
                             f"to {exc.replacement_id!r}, which already "
                             f"transitively derives from {exc.node_id!r} — "
                             f"closing a cycle over CASCADE_RELATIONS. "
                             f"Acknowledgement is not allowed here. Resolve "
                             f"{exc.node_id!r} through engram_cascade_resolve "
                             f"instead, with resolution_kind='superseded' "
                             f"(supplying a replacement_id) or "
                             f"resolution_kind='retracted' — that resolution "
                             f"route's own supersede/retract stays open by "
                             f"design; only acknowledgement is refused here.",
                    "guard": "acknowledgement_would_close_cascade_cycle",
                    "node_id": exc.node_id,
                    "replacement_id": exc.replacement_id,
                    "relation": "acknowledged_derives_from",
                    "remedy": "resolve through engram_cascade_resolve with "
                              "resolution_kind='superseded' (supplying a "
                              "replacement_id) or resolution_kind='retracted' "
                              "— acknowledgement is not allowed here. That "
                              "resolution route's own supersede/retract "
                              "stays open by design.",
                    "next_call": f"engram_cascade_frontier(node_id={exc.node_id!r})",
                    "then": f"engram_cascade_resolve(node_id={exc.node_id!r}, "
                            f"resolution_kind=...)",
                    "phase": "apply",
                    "markers_unchanged": True,
                })
            _resolve_own_markers(conn, node_id, "acknowledged", now)
            core._log_edit(conn, "cascade_acknowledged", node_id, node_type,
                           {"cascade_events": resolved_events,
                            "note": (note or "")[:200]})
            conn.commit()
        finally:
            conn.close()
    elif resolution_kind == "resolved":
        ack_edges = []
        # #4075: the status write is `_resolve_impl`'s (resolves edge, status from the
        # resolver's confidence, idempotence, summary invalidation) — ONE resolve core, not a
        # second one. It opens and commits its own connection; the marker stamp follows on a
        # fresh one. A refusal here changes nothing (it validates before it writes).
        delegated = json.loads(_resolve_impl(
            target_id=node_id, resolving_node_id=resolving_node_id,
        ))
        if "error" in delegated:
            return json.dumps({
                "error": f"resolve core refused this resolution: {delegated['error']}",
                "phase": "apply",
                "markers_unchanged": True,
            })
        conn = core._get_db()
        try:
            now = core._now()
            _resolve_own_markers(conn, node_id, "resolved", now,
                                 replacement_id=resolving_node_id)
            core._log_edit(conn, "cascade_resolved", node_id, node_type,
                           {"cascade_events": resolved_events,
                            "resolved_by": resolving_node_id,
                            "note": (note or "")[:200]})
            conn.commit()
        finally:
            conn.close()
    elif resolution_kind == "superseded":
        ack_edges = []
        # _supersede_impl resolves the node's own pending markers itself
        # (_resolve_own_markers with kind 'superseded' + the replacement),
        # which is exactly this resolution. cascade_triggering=False stops it
        # opening a SECOND event over a provably-covered set.
        delegated = json.loads(_supersede_impl(
            old_node_id=node_id,
            new_node_id=replacement_id,
            supersede_reason=note or f"cascade resolution of {resolved_events}",
            cascade_triggering=False,
        ))
        if "error" in delegated:
            return json.dumps({
                "error": f"supersede core refused this resolution: "
                         f"{delegated['error']}",
                "phase": "apply",
                "markers_unchanged": True,
            })
    else:  # retracted
        ack_edges = []
        delegated = json.loads(_retract_impl(
            node_id=node_id,
            error_type=error_type or "other",
            reason=note or f"cascade resolution of {resolved_events}",
            replacement_id=replacement_id,
            replacement_absent_because=replacement_absent_because,
            replacement_absent_note=replacement_absent_note,
            cascade_triggering=False,
        ))
        if "error" in delegated:
            return json.dumps({
                "error": f"retract core refused this resolution: "
                         f"{delegated['error']}",
                "phase": "apply",
                "markers_unchanged": True,
            })

    # ---- Phase 3: contradictions, confidence recompute, auto-resolution -
    conn = core._get_db()
    try:
        now = core._now()

        # CONTRADICTION CASCADE — runs on the resolution path too, and this
        # is the one thing cascade_triggering must NOT sweep away.
        #
        # §6's covered-set proof licenses suppressing the DERIVATION walk:
        # everything downstream already carries the root event's markers.
        # It does NOT extend to contradictions, and the reason is structural
        # rather than incidental: contradictions are non-claim-bearing, so
        # _walk_cascade_downstream stops before reaching one. They are only
        # ever marked by a query against the OPERATED node's own contradicts
        # edges — so a contradiction attached to a MID-CHAIN node was never
        # marked by the root's cascade, because the root ran that query
        # against its own edges. Nothing covers it. Measured before fixing:
        # with `ob -> d1` and a contradiction on `d1`, retracting `ob` left
        # the contradiction unmarked, and resolving `d1` left it unmarked
        # too — while an ordinary supersede of an unmarked `d1` marks it.
        # A contradiction resolved through the cascade flow would simply
        # never be reviewed. (Round-1 reviewer's blocker 2.)
        #
        # ON A DEDICATED CONTRADICTION-ONLY EVENT, not the node's pre-existing
        # ones. The first version of this fix reused `resolved_events`, on the
        # reasoning that invariant 7 forbids opening a new event. That was
        # wrong, and wrong in the way this PR keeps being wrong: it reported
        # success for a write that silently did not happen.
        #
        # MEASURED (round-2 reviewer, reproduced here): with `ob -> d1`,
        # `ob -> d2` and a contradiction between d1 and d2, retract `ob`, then
        # resolve d1 and then d2. Resolving d1 marks the ct under event E.
        # Resolving d2 writes NOTHING — `UNIQUE(node_id, cascade_event)` plus
        # `INSERT OR IGNORE` make the second write a silent no-op — while the
        # response still listed the ct in `marked_contradictions`. A marker
        # row records ONE (root_node, root_op) pair, so one event id simply
        # cannot carry two different nodes' resolutions of the same
        # contradiction. If the ct's marker had already been adjudicated, d2's
        # revision would never have reached dream-fairy-2 at all; if d2 was
        # retracted, the ct would keep d1's `root_op: supersede` and classify
        # as stale rather than tainted.
        #
        # WHY A FRESH EVENT DOES NOT VIOLATE INVARIANT 7. What invariant 7
        # and §6 protect is the DERIVATION graph: a second event there would
        # mark a provably-covered set and force every downstream node to be
        # adjudicated twice before reaching "fully resolved" (invariant 9).
        # This event marks ONLY contradiction nodes — no claim-bearing node
        # gets a marker from it, so none of that applies. The contradiction
        # cascade was never covered by the covered-set proof in the first
        # place (that is blocker 2's whole finding), so it has no claim on
        # the no-new-event rule either.
        marked_contradictions = []
        contradiction_event = None
        if resolution_kind in ("retracted", "superseded"):
            _root_op = "retract" if resolution_kind == "retracted" else "supersede"
            _cts = [
                ct_id for ct_id in _affected_contradiction_ids(conn, node_id)
                if conn.execute(
                    "SELECT 1 FROM nodes WHERE id = ? AND is_current = 1", (ct_id,)
                ).fetchone()
            ]
            if _cts:
                contradiction_event = _new_cascade_event()
                for ct_id in _cts:
                    _write_cascade_marker(
                        conn, ct_id, contradiction_event, node_id, _root_op, now
                    )
                    # Same audit trail the ordinary retract/supersede paths
                    # write. Round-2 reviewer measured the divergence: the
                    # resolution path left ct edit_history at ['created']
                    # where the ordinary path leaves ['created',
                    # 'stale_flagged'].
                    core._log_edit(
                        conn,
                        "stale_flagged" if _root_op == "supersede" else "tainted",
                        ct_id, "contradiction",
                        {"cascade_via": "contradicts_edge",
                         "via_resolution_of": node_id},
                    )
                    marked_contradictions.append(ct_id)

        recompute = _cascade_recompute_confidence_transitive(conn, node_id)
        auto_resolved = _cascade_auto_resolve_trivial(conn, node_id, now)
        # An auto-resolution changes nothing about a claim (that is what makes
        # it trivial) but the confidence algebra still has to follow the
        # premise's own recomputed value — §4's recompute is unconditional,
        # "however its marker resolves".
        for a in auto_resolved:
            sub = _cascade_recompute_confidence_transitive(conn, a["node_id"])
            recompute["changed"].extend(sub["changed"])
            if "convergence_warning" in sub:
                recompute["convergence_warning"] = sub["convergence_warning"]
        conn.commit()
    finally:
        conn.close()

    response = {
        "node_id": node_id,
        "resolution_kind": resolution_kind,
        "resolved_events": resolved_events,
        "resolved_marker_count": len(resolved_events),
        "affected_premises": affected,
        "eligible_shapes": eligibility["eligible"],
        "confidence_recompute": recompute,
        "auto_resolved_trivial": auto_resolved,
        "marked_contradictions": marked_contradictions,
        "contradiction_cascade_event": contradiction_event,
        "acknowledgement_edges": ack_edges,
        "note": note or None,
        "re_cascade": (
            "SUPPRESSED by design for the DERIVATION cascade — no "
            "claim-bearing node was marked by this resolution, and no "
            "claim-bearing node's adjudication count changed. (A "
            "contradiction-only event IS opened when this node has "
            "contradictions — see contradiction_cascade_event and "
            "marked_contradictions; it marks no claim-bearing node, so the "
            "rule below does not reach it.) Everything downstream of this "
            "node already carries the "
            "original event's pending markers, and invariant 4 forbids a new "
            "descendant appearing while the node was pending, so a second "
            "event would mark a provably-covered set (cascade-machine design: "
            "no re-cascade during resolution). "
            "Confidence propagation is the OPPOSITE case and DID run "
            "transitively — see confidence_recompute."
        ),
    }
    if unlinked_sides:
        # #4075: present ONLY when a superseded side got no acknowledged_contradicts edge,
        # and then it says which and why (absent on the healthy path, like the other
        # warning keys of this response).
        response["acknowledgement_unlinked_sides"] = unlinked_sides
    if resolution_kind == "resolved":
        response["resolving_node_id"] = resolving_node_id
    if delegated is not None:
        response["delegated_to"] = {
            "superseded": "_supersede_impl",
            "resolved": "_resolve_impl",
        }.get(resolution_kind, "_retract_impl")
        response["delegated_result"] = delegated
    return json.dumps(_cascade_attach_next(response))


# ---------------------------------------------------------------------------
# Shared cascade walker (PR-AA — cascade-walker SSoT refactor)
# ---------------------------------------------------------------------------


# Promoted to engram_core (#4727): the walker and the two-step walk from a
# root (core._walk_cascade_from_root) live there so a migration rung can run
# the same walk; the four callers below go through the helper. The old name
# stays bound here for server.py and the tests that import it from this module.
_walk_cascade_downstream = core._walk_cascade_downstream


# ---------------------------------------------------------------------------
# Zero-support detection helper (§2.3)
# ---------------------------------------------------------------------------


def _detect_zero_support(
    conn: sqlite3.Connection, affected_node_id: str,
    tool: str = "engram_retract/engram_supersede",
    warnings_out: "list | None" = None,
) -> "tuple[list[dict], list[dict]]":
    """Find cornerstones/lessons whose live-support state changed due to a
    cascade operation settling (retract or supersede).

    After a retract or supersede settles (affected node is already is_current=0),
    check each cs/ls that had an edge to/from the affected node and recount its
    total live support (via supported_by TARGET or exemplifies SOURCE):
      - count == 0 and not already marked → mark support_lost, log 'support_lost'.
      - count > 0 and currently marked → clear support_lost, log
        'support_lost_cleared' (#2252 Stage 1.1 Part 2).

    This write-time clear is a CONVENIENCE, not the load-bearing discharge —
    it only fires when a retract/supersede happens to touch this cs/ls's
    immediate neighborhood again. The state-based recompute in
    engram_lifecycle._reflect_impl (Stage 1.1 Part 1) is what actually
    guarantees discharge: it re-evaluates every marked node's live-support
    count on every reflect run regardless of whether any event fired here,
    which is also the only way to repair a marker whose setting event
    predates this code (e.g. a marker set before Stage 1.1 existed at all).
    Do not treat this hook as sufficient by itself.

    Edge direction (§3):
      - supported_by: cs/ls ─[supported_by]→ premise. COUNT where TARGET is_current=1.
      - exemplifies:  premise ─[exemplifies]→ cs/ls. COUNT where SOURCE is_current=1.

    Args:
        conn: Open DB connection with write access (caller commits).
        affected_node_id: The node that was retracted or superseded (already is_current=0).
        tool: the calling tool's name, for the #3413 replaced-blob log line.
        warnings_out: when given, the #3413 replaced-blob warning text is
            appended to it (the caller adds it to its response if the tool
            has a warning field).

    Returns:
        Tuple (newly_support_lost, newly_support_restored) — each a list of
        dicts [{id, type, claim}].
    """
    # Step 1: find all cs/ls that may be affected.
    # Case 1: affected node was the TARGET of a supported_by edge (cs/ls → affected).
    case1 = conn.execute(
        """SELECT e.source_id
           FROM edges e
           JOIN nodes n ON n.id = e.source_id
           WHERE e.target_id = ?
             AND e.relation = 'supported_by'
             AND n.type IN ('cornerstone', 'lesson')""",
        (affected_node_id,),
    ).fetchall()

    # Case 2: affected node was the SOURCE of an exemplifies edge (affected → cs/ls).
    case2 = conn.execute(
        """SELECT e.target_id
           FROM edges e
           JOIN nodes n ON n.id = e.target_id
           WHERE e.source_id = ?
             AND e.relation = 'exemplifies'
             AND n.type IN ('cornerstone', 'lesson')""",
        (affected_node_id,),
    ).fetchall()

    affected_cs_ls_ids = set()
    for row in case1:
        affected_cs_ls_ids.add(row["source_id"])
    for row in case2:
        affected_cs_ls_ids.add(row["target_id"])

    if not affected_cs_ls_ids:
        return [], []

    # Step 2: for each affected cs/ls, recount live support.
    newly_support_lost = []
    newly_support_restored = []
    for cs_ls_id in affected_cs_ls_ids:
        cs_ls_node = conn.execute(
            "SELECT id, type, claim, metadata, is_current FROM nodes WHERE id = ?",
            (cs_ls_id,),
        ).fetchone()
        if not cs_ls_node or not cs_ls_node["is_current"]:
            continue  # Only count live cs/ls nodes

        total_live = core._count_live_exemplars(conn, cs_ls_id, cs_ls_node["type"])
        # #3782: the mark/clear rule lives in core._apply_support_state, shared
        # with engram_reflect. The clear here is a write-time CONVENIENCE (see
        # the docstring): this retract/supersede settling happened to touch
        # cs_ls_id's neighborhood again.
        outcome = core._apply_support_state(
            conn, cs_ls_id, cs_ls_node["type"], cs_ls_node["metadata"],
            total_live, trigger=affected_node_id, tool=tool,
            warnings_out=warnings_out)
        entry = {
            "id": cs_ls_id,
            "type": cs_ls_node["type"],
            "claim": cs_ls_node["claim"],
        }
        if outcome == "marked":
            newly_support_lost.append(entry)
        elif outcome == "cleared":
            newly_support_restored.append(entry)

    return newly_support_lost, newly_support_restored


# ---------------------------------------------------------------------------
# E impls
# ---------------------------------------------------------------------------

def _bears_on_hint_entry(question_id, old_id, repl_row) -> dict:
    """One ``bears_on_hints`` entry (#3625). The ``add_edge_call`` is exactly a
    valid ``engram_add_edge`` payload."""
    return {
        "question_id": question_id,
        "from_target": old_id,
        "replacement_id": repl_row["id"],
        "replacement_type": repl_row["type"],
        "add_edge_call": {
            "source_id": question_id,
            "target_id": repl_row["id"],
            "relation": "bears_on",
        },
    }


def _bears_on_replacement_ok(conn, question_id, repl_row) -> bool:
    """True when a hint pointing ``question_id`` at ``repl_row`` is legal: the
    question is not already wired to the replacement and the shared endpoint
    rule would accept the pair. Currency of the question and of the
    replacement is the caller's job."""
    if conn.execute(
        "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? "
        "AND relation = 'bears_on' LIMIT 1",
        (question_id, repl_row["id"]),
    ).fetchone():
        return False
    return core._relation_endpoint_error(
        "bears_on", {"id": question_id, "type": "question"}, repl_row
    ) is None


def _bears_on_replacement_hints(conn, old_id, replacement_id) -> list:
    """The ``bears_on_hints`` for ``old_id`` replaced by ``replacement_id``
    (#3625): one entry per CURRENT question with a ``bears_on`` edge to
    ``old_id`` (ordered by question id) that is not already wired to the
    replacement and for which the replacement is a legal ``bears_on`` target.
    ``[]`` when the replacement is not current. Read-only. Costs ONE indexed
    query when ``old_id`` has no incoming ``bears_on`` edge (supersede and
    retract are hot paths)."""
    qrows = conn.execute(
        "SELECT DISTINCT e.source_id AS id FROM edges e "
        "JOIN nodes q ON q.id = e.source_id "
        "WHERE e.target_id = ? AND e.relation = 'bears_on' "
        "AND q.type = 'question' AND q.is_current = 1 "
        "ORDER BY e.source_id",
        (old_id,),
    ).fetchall()
    if not qrows:
        return []
    repl = conn.execute(
        "SELECT id, type, is_current FROM nodes WHERE id = ?", (replacement_id,)
    ).fetchone()
    if not repl or repl["is_current"] != 1:
        return []
    return [
        _bears_on_hint_entry(q["id"], old_id, repl)
        for q in qrows
        if _bears_on_replacement_ok(conn, q["id"], repl)
    ]


def _bears_on_hint_prompt(hints) -> str:
    """ONE string for a non-empty ``bears_on_hints`` list: names each
    question, the old and the new target, gives the exact
    ``engram_add_edge`` call, and says the old edge stays as provenance."""
    lines = []
    for h in hints:
        lines.append(
            f"- question {h['question_id']} bore on {h['from_target']}, which "
            f"was replaced by {h['replacement_id']} ({h['replacement_type']}). "
            f"If it still bears on the replacement, call engram_add_edge with "
            f"{json.dumps(h['add_edge_call'])}."
        )
    return (
        "A question that bears_on a replaced claim may still bear on its "
        "replacement; you decide, nothing was added for you:\n"
        + "\n".join(lines)
        + "\nThe old edge stays as provenance: it is hidden and does not "
        "count toward the question's importance, and adding the new edge "
        "removes nothing."
    )


def _bears_on_hint_fields(conn, old_id, replacement_id) -> dict:
    """The return keys for a supersede / retract-with-replacement: the
    ``bears_on_hints`` + ``bears_on_hint_prompt`` pair, or ``{}`` when there
    is nothing to hint. Looks ``_bears_on_replacement_hints`` up at call time."""
    hints = _bears_on_replacement_hints(conn, old_id, replacement_id)
    if not hints:
        return {}
    return {
        "bears_on_hints": hints,
        "bears_on_hint_prompt": _bears_on_hint_prompt(hints),
    }


def _bears_on_best_effort(fn, *args) -> dict:
    """Run an ADVISORY bears_on surfacing step that executes after its
    mutation has committed (#3625). On any Exception the step is dropped and
    ``{"bears_on_hint_error": "<ExceptionType>: <message, ~200 chars>"}`` is
    returned instead, so the caller still gets the committed mutation's
    normal success payload (a retry of a committed supersede would fail with
    "not current") and can see that the hint is missing. Never silent: the
    error key is the signal."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001 - advisory, must never fail the call
        return {"bears_on_hint_error": f"{type(e).__name__}: {str(e)[:200]}"}


_BEARS_ON_CHAIN_HOP_CAP = 50


def _bears_on_replacement_of(conn, node_id):
    """The live replacement of a non-current ``node_id`` for the resolve hint
    (#3625), or None. Follows the full mixed chain to its live end: at each
    hop a node was either SUPERSEDED (its ``superseded_by``) or RETRACTED WITH
    a replacement (the source of a ``retracts`` edge into it:
    ``_retract_impl`` writes ``replacement --retracts--> node``). Among
    several ``retracts`` sources a current one wins, then the lowest id, for
    determinism; a dead-end branch falls back to the next. The "a current
    ``retracts`` source wins over a non-current one" preference is UNPINNED by
    tests and structural: it cannot be reached through public verbs
    (retracting an already-superseded node is refused), so only a hand-built
    fixture could fail it. A visited set
    guards cycles and ``_BEARS_ON_CHAIN_HOP_CAP`` bounds the depth. None when
    the chain ends without a live node (retracted without a replacement, or
    no edge at all)."""
    seen = {node_id}

    def walk(cur, depth):
        if depth > _BEARS_ON_CHAIN_HOP_CAP:
            return None
        row = conn.execute(
            "SELECT is_current, superseded_by FROM nodes WHERE id = ?", (cur,)
        ).fetchone()
        if row is None:
            return None
        if cur != node_id and row["is_current"] == 1:
            return cur
        nexts = []
        if row["superseded_by"]:
            nexts.append(row["superseded_by"])
        # live_only=False: this chain-follow starts FROM a retired node, so its
        # `retracts` edges are provenance by construction; a current source is
        # preferred by the ordering below, not required (#3542: the one edge-set
        # function, no hand-built endpoint filter here).
        _srcs = sorted({sid for sid, _t, _r in core.dag_edge_set(
            conn, ("retracts",), live_only=False, target_id=cur)})
        nexts += sorted(
            _srcs,
            key=lambda sid: (
                0 if core._is_live_node(conn, sid) else 1, sid),
        )
        for nxt in nexts:
            if nxt in seen:
                continue
            seen.add(nxt)
            end = walk(nxt, depth + 1)
            if end is not None:
                return end
        return None

    return walk(node_id, 0)


def _bears_on_resolve_fields(conn, question_row, resolution_status=None) -> dict:
    """The `bears_on` surfacing for an engram_resolve return (#3615, #3625).

    When ``question_row`` is a question with >=1 ``bears_on`` edge, returns
    ``bears_on`` (the LIVE DIRECT targets only, as
    ``{"target_id","target_type"}``; a superseded target is never listed, not
    even as its successor), ``bears_on_prompt`` (one string naming each live
    target and asking whether the answer supports or weakens it) and
    ``bears_on_omitted_noncurrent`` (the count of non-current targets that
    produced NO hint: retracted without a replacement, no live successor or
    replacement, replacement already wired to the question, or not a legal
    target; omitted at 0). A non-current target (superseded, or retracted
    WITH a replacement) whose end-of-chain replacement
    (``_bears_on_replacement_of``, following supersede or retract chains)
    passes the hint conditions goes under ``bears_on_hints`` (same entry
    shape as supersede/retract) with a ``bears_on_hint_prompt``; ONE hint per
    (question, replacement): the first target by edge order supplies
    ``from_target`` and later targets sharing that replacement are covered by
    it, not counted as omitted. The agent decides whether to add the edge.
    Callers wrap this in ``_bears_on_best_effort`` (a failure becomes
    ``bears_on_hint_error``, never an exception). Returns ``{}`` when the question has no
    ``bears_on`` edge, so the response shape of every other resolve is
    unchanged. Read-only: it touches no status, edge or confidence.

    ``resolution_status`` is the outcome of THIS resolve (``resolved`` or
    ``partially_resolved``); the prompt wording depends on it. ``None`` (the
    idempotent no_op path) uses the question's stored status.
    """
    if question_row["type"] != "question":
        return {}
    rows = conn.execute(
        "SELECT n.id AS id, n.type AS type, n.is_current AS is_current "
        "FROM edges e JOIN nodes n ON n.id = e.target_id "
        "WHERE e.source_id = ? AND e.relation = 'bears_on' ORDER BY e.id",
        (question_row["id"],),
    ).fetchall()
    if not rows:
        return {}
    if resolution_status is None:
        resolution_status = question_row["status"]
    partial = resolution_status == "partially_resolved"

    live: list = []
    seen: set = set()
    hints: list = []
    hinted: set = set()
    skipped = 0
    for r in rows:
        if r["is_current"] == 1:
            if r["id"] not in seen:
                seen.add(r["id"])
                live.append({"target_id": r["id"], "target_type": r["type"]})
            continue
        # Non-current target (#3625): hint toward the END of its supersede
        # chain when the hint conditions hold; otherwise count it as omitted.
        succ = _bears_on_replacement_of(conn, r["id"])
        trow = (
            conn.execute(
                "SELECT id, type FROM nodes WHERE id = ?", (succ,)
            ).fetchone()
            if succ is not None else None
        )
        if trow is not None and _bears_on_replacement_ok(
            conn, question_row["id"], trow
        ):
            # One hint per (question, replacement): the first target by edge
            # order supplies from_target; a later target sharing the same
            # replacement is covered by that hint (not "omitted").
            if trow["id"] not in hinted:
                hinted.add(trow["id"])
                hints.append(
                    _bears_on_hint_entry(question_row["id"], r["id"], trow))
        else:
            skipped += 1

    out: dict = {"bears_on": live}
    if live:
        ids = ", ".join(t["target_id"] for t in live)
        if partial:
            out["bears_on_prompt"] = (
                f"This question was wired to bear on: {ids}. It is only "
                f"partially resolved so far; does the answer so far support "
                f"or weaken each of them? The picture may change when it is "
                f"fully resolved. Update each with the usual tools "
                f"(engram_derive, engram_contradict, engram_supersede, "
                f"engram_retract) as warranted; engram_resolve itself "
                f"changed none of their confidence."
            )
        else:
            out["bears_on_prompt"] = (
                f"This question was wired to bear on: {ids}. Now that it is "
                f"answered, does the answer support or weaken each of them? "
                f"Update each with the usual tools (engram_derive, "
                f"engram_contradict, engram_supersede, engram_retract) as "
                f"warranted; engram_resolve itself changed none of their "
                f"confidence."
            )
    elif hints:
        out["bears_on_prompt"] = (
            "This question was wired to bear on claims, but none of them is "
            "current any more; see bears_on_hints for the replacement(s) it "
            "may still bear on."
        )
    else:
        out["bears_on_prompt"] = (
            "This question was wired to bear on claims, but none of them is "
            "current any more (each was retracted, or superseded with no "
            "replacement it could be pointed at); nothing to re-assess."
        )
    if hints:
        out["bears_on_hints"] = hints
        out["bears_on_hint_prompt"] = _bears_on_hint_prompt(hints)
    if skipped:
        out["bears_on_omitted_noncurrent"] = skipped
    return out


def _wire_call(target_id: str, resolver_id: str, verdict: dict, target_type: str) -> str:
    """The exact engram_resolve call that would wire `resolver_id` to the target, worded with the verdict the
    resolver it replaces had on that edge (#5562). A value the old edge never stored is shown as a placeholder
    naming the choices, never guessed."""
    payload = {"target_id": target_id, "resolving_node_id": resolver_id}
    if target_type == "question":
        payload["coverage"] = verdict.get("coverage") or "<full or partial>"
    elif target_type == "prediction":
        payload["prediction_outcome"] = verdict.get("outcome") or "<confirmed, partially_confirmed, partially_refuted or refuted>"
    elif target_type == "conjecture":
        payload["prediction_outcome"] = verdict.get("outcome") or "<supported, refuted or inconclusive>"
    return "engram_resolve(" + json.dumps(payload) + ")"


def _turned_and_unknown(conn, results: list, removed_id: str, successor_id: str = "") -> tuple:
    """From the recompute results of a retract or supersede: the entries for a stored verdict or status that was
    TURNED around (`resolution_turned`) and those naming a conjecture or prediction whose latest live resolver has
    no recorded outcome (`resolution_unknown_outcome`). A supersede (successor_id) also gets the successor and the
    call that would wire it."""
    turned, unknown = [], []
    for res in results:
        t = core._resolution_turned(res)
        if t:
            if successor_id:
                t["successor"] = successor_id
                t["wire_call"] = _wire_call(
                    res["id"], successor_id,
                    core._resolver_edge_verdict(conn, res["id"], removed_id), res["type"])
            turned.append(t)
        if res.get("unknown_outcome_resolver"):
            unknown.append({"target_id": res["id"], "resolving_node_id": res["unknown_outcome_resolver"]})
    return turned, unknown


def _unknown_prompt(conn, unknown: list, removed_id: str) -> str:
    """Where a kept status may come from: nothing that is left states one, so the word may be the removed node's."""
    lines = []
    for u in unknown:
        node = conn.execute("SELECT type, status FROM nodes WHERE id = ?", (u["target_id"],)).fetchone()
        lines.append(f"{u['target_id']}: '{node['status']}' (to state it again: "
                     f"{_wire_call(u['target_id'], u['resolving_node_id'], {}, node['type'])})")
    return (f"The latest live resolver that is left has no recorded outcome, so the status is kept and resolved_by "
            f"is empty; that status may be the verdict of {removed_id}, which was just removed. " + "; ".join(lines))


def _turned_prompt(turned: list, removed_id: str, successor_id: str = "") -> str:
    lines = [f"{t['target_id']}: {t['status_before']} -> {t['status_after']}, decided now by "
             f"{t['decided_by']}" for t in turned]
    text = (f"Taking {removed_id} away turned the verdict of: " + "; ".join(lines)
            + ". The rule decided this from the live resolvers that are left. ")
    if successor_id:
        text += (f"If {successor_id} says what {removed_id} said, wire it with the call in each entry "
                 f"(wire_call); nothing was carried to it.")
    return text


def _resolve_impl(
    target_id: str = "",
    resolving_node_id: str = "",
    prediction_outcome: str = "",
    coverage=None,
) -> str:
    """Internal implementation — see engram_resolve MCP tool for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Pure-wire semantics (issue #229, 2026-05-20):
      - Validates target is a resolvable type (question, contradiction,
        prediction, conjecture, goal_tension) and current.
      - Validates resolving_node is claim-bearing (observation, derivation,
        theory, axiom, conjecture) and current.
      - For predictions/conjectures: prediction_outcome required.
      - For questions: coverage ("full" or "partial") required (#1824); a
        missing or other value is refused, nothing written. coverage on another
        kind, and prediction_outcome on a question, contradiction or goal
        tension, are refused too, naming the argument that belongs.
      - Writes the resolves edge resolver -> target with its verdict merged
        into edges.metadata (coverage / outcome, and stated_at, the time of this
        call) without touching any other key; metadata that is not a JSON object
        is refused, nothing written.
      - The target's status and resolved_by are NOT computed here: they come
        from core._recompute_resolution_target, the one rule (#1824, #5562).
        Question: 'resolved' iff a live full-coverage resolver reaches the
        threshold, else 'partially_resolved'; conjecture/prediction: the latest
        live resolver's outcome; contradiction/goal tension: the highest
        confidence. A resolver without a confidence counts as 0.0 there.
      - An edge that already exists is UPDATED when the call states something
        new (a different or missing coverage; a conjecture/prediction whose
        outcome differs, or whose edge does not decide), reply status
        'resolution_updated', no second utility reward; otherwise no_op. A
        no_op still repairs a stored status or pointer that does not follow
        from the live resolvers, and its message says so.
      - The edge, its metadata, the status, the pointer, the history row and
        the utility reward are one transaction.
      - Flags target.needs_tightening=1 when a real status change occurs and
        the target already carries a recall_summary (#1777, #1952 PR3): a
        summary authored while the node was open ("Open: ...") goes stale the
        moment status flips, and nothing previously re-derived it. This is
        the interim/invalidate fix (an on-demand LLM regenerate inside a
        synchronous MCP handler has no precedent in this codebase) — the
        flagged node then surfaces in the batch-summary fairy's
        reviewer-of-outliers cohort so a correct summary gets authored on
        the next sleep cycle. A target with no recall_summary yet
        (recall_summary IS NULL — already summary_missing) is left alone;
        there is nothing stale to flag.

    Why pure-wire (#229 design):
      The old combo create-and-wire made it cheap to wrap prior weak
      resolution chains in new derivations. the chain-dilution contradiction-resolution saga locked through 7
      attempts this way (chain confidence diluting 0.585 → 0.392 → 0.384
      → 0.376 → 0.368 → 0.361) until the recall-summary derivation finally cited the root
      nodes (the strict-text-reading observation + the canonical saga-resolving derivation, both conf 0.95) and produced conf 0.931.
      Forcing callers to compose the resolving derivation explicitly via
      engram_derive makes citing roots the natural pattern.

    Args:
        target_id: The node ID to resolve.
        resolving_node_id: A claim-bearing node that resolves the target.
        prediction_outcome: Required for predictions/conjectures; refused on
            any other kind.
        coverage: "full" or "partial", required for a question (does the
            resolver settle the whole question, or answer a part of it); refused
            on any other kind.

    Returns:
        JSON with the wired edge, target's new status, and the resolving
        node's confidence. When the target is a question with ``bears_on``
        edges (#3615, #3625), also ``bears_on`` (the LIVE DIRECT targets,
        ``target_id`` + ``target_type``; a superseded target is never
        listed), ``bears_on_prompt`` (asks whether the answer supports or
        weakens each; worded as "partially resolved" when this resolve left
        the question partially_resolved), ``bears_on_hints`` +
        ``bears_on_hint_prompt`` (a target superseded, or retracted with a
        replacement, whose live replacement (found by following supersede
        or retract chains) the question may still bear on, one hint per
        replacement, with the exact ``engram_add_edge`` call; the old edge
        stays as provenance), ``bears_on_hint_error`` (present only if
        computing the surfacing failed after the resolve committed; the
        resolve still succeeded) and
        ``bears_on_omitted_noncurrent`` (count of non-current targets that
        produced no hint: retracted without a replacement, no live
        replacement, replacement already wired, or not a legal target;
        absent at 0) — on the idempotent
        ``no_op`` path too. Absent for every other resolve.
    """
    if not target_id or not target_id.strip():
        return json.dumps({"error": "target_id is required and cannot be empty."})
    if not resolving_node_id or not resolving_node_id.strip():
        return json.dumps({"error": "resolving_node_id is required and cannot be empty."})
    if target_id == resolving_node_id:
        return json.dumps({"error": "target_id and resolving_node_id must differ."})

    conn = core._get_db()
    try:
        target = conn.execute(
            "SELECT id, type, claim, status, is_current, recall_summary FROM nodes WHERE id = ?",
            (target_id,),
        ).fetchone()
        if not target:
            return json.dumps({"error": f"Target node '{target_id}' not found."})
        if target["type"] not in RESOLVABLE_TYPES:
            return json.dumps({
                "error": f"Protocol violation: can only resolve questions, contradictions, "
                         f"predictions, conjectures, or goal tensions. "
                         f"Node '{target_id}' is type '{target['type']}'.",
            })
        if target["is_current"] != 1:
            # #919: the docstring always promised this guard ("validates
            # target is a resolvable type AND CURRENT") but it was never
            # implemented — resolving a superseded/retracted target corrupts
            # resolved-state bookkeeping on a node that is no longer the live
            # one. Symmetric with the resolver-side guard below. The error
            # walks the supersede chain so a late-arriving legitimate
            # resolution has a one-step path to the right target.
            successor_id = core._current_successor(conn, target_id)
            if successor_id:
                hint = (
                    f"Its current successor is '{successor_id}' — resolve "
                    f"that node instead."
                )
            else:
                hint = (
                    "It has no current successor (retracted, or the "
                    "supersede chain ends non-current) — there is nothing "
                    "live to resolve."
                )
            return json.dumps({
                "error": f"Target node '{target_id}' is not current "
                         f"(superseded or retracted). {hint}",
            })

        resolver = conn.execute(
            "SELECT id, type, claim, confidence, is_current, status FROM nodes WHERE id = ?",
            (resolving_node_id,),
        ).fetchone()
        if not resolver:
            return json.dumps({"error": f"Resolving node '{resolving_node_id}' not found."})
        if not core._is_claim_bearing(resolver["type"]):
            return json.dumps({
                "error": f"Protocol violation: resolving node must be claim-bearing "
                         f"(observation, derivation, theory, axiom, conjecture). "
                         f"'{resolving_node_id}' is type '{resolver['type']}'. "
                         f"Compose a derivation via engram_derive first, then call "
                         f"engram_resolve to wire it.",
            })
        if resolver["is_current"] != 1:
            return json.dumps({
                "error": f"Resolving node '{resolving_node_id}' is not current "
                         f"(superseded or retracted). Cannot use as a resolution. "
                         f"Use the current canonical replacement instead.",
            })

        ttype = target["type"]
        categorical = ttype in ("prediction", "conjecture")
        if ttype == "prediction":
            if not prediction_outcome:
                return json.dumps({
                    "error": "Predictions require prediction_outcome: "
                             "confirmed, partially_confirmed, partially_refuted, or refuted.",
                })
            if prediction_outcome not in VALID_PREDICTION_OUTCOMES:
                return json.dumps({
                    "error": f"Invalid prediction_outcome '{prediction_outcome}'. "
                             f"Must be one of: {', '.join(sorted(VALID_PREDICTION_OUTCOMES))}",
                })
        if ttype == "conjecture":
            if not prediction_outcome:
                return json.dumps({
                    "error": "Conjectures require prediction_outcome: "
                             "supported, refuted, or inconclusive.",
                })
            if prediction_outcome not in VALID_CONJECTURE_OUTCOMES:
                return json.dumps({
                    "error": f"Invalid conjecture outcome '{prediction_outcome}'. "
                             f"Must be one of: {', '.join(sorted(VALID_CONJECTURE_OUTCOMES))}",
                })
        # #1824: coverage belongs to a question and to nothing else; a value that
        # is silently ignored is the fault this change is about, so a value on
        # the wrong kind is refused, and says which argument the kind takes.
        if ttype == "question":
            if not (isinstance(coverage, str) and coverage in core.COVERAGE_VALUES):
                shown = "missing" if coverage is None else f"{coverage!r}"
                return json.dumps({
                    "error": f"A question needs the argument 'coverage' ({shown} given): 'full' if "
                             f"'{resolving_node_id}' settles the whole question, 'partial' if it "
                             f"answers only a part of it and a rest stays open. Exactly 'full' or "
                             f"'partial' (lower case, a string). Nothing was written.",
                })
            if prediction_outcome:
                return json.dumps({
                    "error": "'prediction_outcome' belongs to a prediction or a conjecture; a question "
                             "takes 'coverage' ('full' or 'partial'). Nothing was written.",
                })
        else:
            if coverage is not None:
                belongs = ("'prediction_outcome'" if categorical else
                           "neither 'coverage' nor 'prediction_outcome' (only target_id and resolving_node_id)")
                return json.dumps({
                    "error": f"'coverage' belongs to a question; a {ttype} takes {belongs}. "
                             f"Nothing was written.",
                })
            if prediction_outcome and not categorical:
                return json.dumps({
                    "error": f"'prediction_outcome' belongs to a prediction or a conjecture; a {ttype} takes "
                             f"neither 'coverage' nor 'prediction_outcome' (only target_id and "
                             f"resolving_node_id). Nothing was written.",
                })

        confidence = resolver["confidence"] if resolver["confidence"] is not None else 1.0
        config = core._config_io.read_config_json(core.CONFIG_PATH)
        threshold = config.get("resolution_confidence_threshold", core.DEFAULT_RESOLUTION_THRESHOLD)
        verdict_key = "coverage" if ttype == "question" else ("outcome" if categorical else None)
        verdict = coverage if ttype == "question" else (prediction_outcome if categorical else None)
        now = core._now()

        existing_edge = conn.execute(
            "SELECT id, created_at, metadata FROM edges WHERE source_id = ? AND target_id = ? "
            "AND relation = 'resolves'",
            (resolving_node_id, target_id),
        ).fetchone()

        # Edge metadata is a JSON text column other writers use: merge into it,
        # never overwrite; text that is not a JSON object is refused, nothing
        # written (checked before any write).
        meta, meta_err = core._edge_metadata_for_write(existing_edge["metadata"] if existing_edge else None)
        if meta_err:
            return json.dumps({
                "error": f"Edge ({resolving_node_id} -> {target_id}, resolves): {meta_err}.",
            })

        before_node = conn.execute(
            "SELECT status, resolved_by FROM nodes WHERE id = ?", (target_id,)).fetchone()
        earlier_disagree = []

        if existing_edge:
            if verdict_key is None:
                same_verdict = True
            elif ttype == "question":
                same_verdict = meta.get("coverage") == verdict  # a missing value is never "the same"
            else:
                stored = core._edge_outcome_and_time(
                    conn, ttype, target_id,
                    {"edge_id": existing_edge["id"], "resolver": resolving_node_id,
                     "created_at": existing_edge["created_at"], "meta": meta})[0]
                decided = core._decide_resolution(
                    conn, {"id": target_id, "type": ttype, "status": before_node["status"]}, threshold)
                # a repeat call is a no-op only when the SAME outcome is stored AND this
                # edge already decides (pointer and status both name it).
                same_verdict = (stored == verdict and decided["resolved_by"] == resolving_node_id
                                and decided["status"] == verdict)
            if same_verdict:
                # Self-heal: the edge says what this call says, so only the node can
                # be wrong. The one rule repairs it whatever is stored there: a
                # pointer that is NULL, names a non-live node (#3586), or names a
                # LIVE one that does not decide (the old code left these, #5562),
                # or a status its resolvers no longer give. It writes nothing when
                # the state is right.
                healed = core._recompute_resolution_target(
                    conn, target_id, threshold,
                    cause=f"resolve_noop_self_heal:{resolving_node_id}")
                repaired = healed["action"] != "unchanged"
                if repaired:
                    conn.commit()
                state_now = conn.execute(
                    "SELECT status FROM nodes WHERE id = ?", (target_id,)).fetchone()
                return json.dumps({
                    "status": "no_op",
                    "message": (
                        f"Edge ({resolving_node_id} → {target_id}, resolves) already exists"
                        + (f" with {verdict_key} '{verdict}'" if verdict_key else "")
                        + f". Target status: {state_now['status']}."
                        + (f" The target's stored state did not follow from its live resolvers and was repaired: "
                           f"{healed['before_status']} (resolved_by: {healed['before_resolved_by'] or 'empty'}) -> "
                           f"{healed['after_status']} (resolved_by: {healed['after_resolved_by'] or 'empty'})."
                           if repaired else "")
                    ),
                    "target_id": target_id,
                    "resolving_node_id": resolving_node_id,
                    "target_status": state_now["status"],
                    # #3615: a retry keeps the bears_on prompt (empty dict when n/a).
                    **_bears_on_best_effort(_bears_on_resolve_fields, conn, target),
                })

        # ---- the write: one transaction (edge, metadata, status, pointer, history, reward)
        try:
            if verdict_key is not None:
                meta[verdict_key] = verdict
                meta["stated_at"] = now
            meta_text = json.dumps(meta) if meta else None
            if existing_edge:
                conn.execute("UPDATE edges SET metadata = ? WHERE id = ?",
                             (meta_text, existing_edge["id"]))
            else:
                conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) "
                    "VALUES (?, ?, 'resolves', ?, ?)",
                    (resolving_node_id, target_id, now, meta_text),
                )
            res = core._recompute_resolution_target(
                conn, target_id, threshold, cause=f"resolve:{resolving_node_id}", log=False)
            after = conn.execute(
                "SELECT status, resolved_by FROM nodes WHERE id = ?", (target_id,)).fetchone()
            resolution_status = after["status"]
            details = {"resolved_by": after["resolved_by"], "resolution_status": resolution_status,
                       "resolving_node_id": resolving_node_id}
            if verdict_key is not None:
                details[verdict_key] = verdict
            if existing_edge:
                details["updated"] = True
            if res["unknown_outcome_resolver"]:
                details["unknown_outcome_resolver"] = res["unknown_outcome_resolver"]
            core._log_edit(conn, "resolved", target_id, ttype, details, strict=True)
            if not existing_edge:
                core._utility_reward(conn, [target_id, resolving_node_id], action="resolve")
            if categorical:
                # Other live resolvers that gave another outcome than this call.
                for e in core._live_resolver_edges(conn, target_id):
                    if e["resolver"] == resolving_node_id:
                        continue
                    other = core._edge_outcome_and_time(conn, ttype, target_id, e)[0]
                    if other is not None and other != verdict:
                        earlier_disagree.append({"resolving_node_id": e["resolver"], "outcome": other})
            conn.commit()
        except Exception as exc:
            if core.in_owner_write():
                raise  # the owner rolls the whole write back
            conn.rollback()
            return json.dumps({
                "error": f"engram_resolve failed ({type(exc).__name__}) and rolled back: no edge, "
                         f"metadata, status, pointer, history row or reward was written.",
            })

        result = {
            "status": "resolution_updated" if existing_edge else "resolution_created",
            "target_id": target_id,
            "target_type": ttype,
            "resolving_node_id": resolving_node_id,
            "resolving_node_type": resolver["type"],
            "confidence": confidence,
            "resolution_status": resolution_status,
        }
        if verdict_key is not None:
            result[verdict_key] = verdict
        if existing_edge:
            result["message"] = (
                f"Edge ({resolving_node_id} → {target_id}, resolves) already existed; its "
                f"{verdict_key} is now '{verdict}' (and its time renewed). Target status: "
                f"{resolution_status}.")
        if res["unknown_outcome_resolver"]:
            result["unknown_outcome_resolver"] = res["unknown_outcome_resolver"]
            result["note"] = (
                f"The latest live resolver of '{target_id}', '{res['unknown_outcome_resolver']}', has no "
                f"recorded outcome, so its status is kept and resolved_by left empty. Call engram_resolve "
                f"with that resolver and a prediction_outcome to state it.")
        if earlier_disagree:
            result["earlier_resolver_disagrees"] = earlier_disagree
            names = ", ".join(f"{d['resolving_node_id']} ({d['outcome']})" for d in earlier_disagree)
            decides = ("and is the latest, so it decides" if after["resolved_by"] == resolving_node_id else
                       f"but a later live resolver, {res['unknown_outcome_resolver']}, has no recorded outcome, so "
                       f"the status is kept ({resolution_status}) and resolved_by is left empty"
                       if res["unknown_outcome_resolver"] else
                       "but another live resolver carries a later time than this call, so that one still "
                       f"decides (status: {resolution_status}, resolved_by: {after['resolved_by']})")
            result["earlier_resolver_disagrees_note"] = (
                f"Another live resolver gave another outcome: {names}; this call says "
                f"'{verdict}' {decides}. If the other resolver is wrong, "
                f"engram_retract or engram_supersede it; if both claims still stand, register the "
                f"conflict with engram_contradict.")
        # Safety: predictions and conjectures cannot reach this branch with
        # resolution_status "partially_resolved" (their status is an outcome
        # word). The discipline_hint is threshold-gate specific.
        if resolution_status == "partially_resolved":
            if ttype == "question":
                result["note"] = (
                    f"No live resolver of '{target_id}' with coverage 'full' reaches the resolution "
                    f"threshold {threshold:.2f}. The question remains partially resolved"
                    + (" (this resolver answers a part of it)" if verdict == "partial" else "")
                    + ". To settle it, compose a derivation via engram_derive that cites "
                    f"high-confidence root nodes and answers the whole question, then call "
                    f"engram_resolve with coverage 'full'.")
            else:
                result["note"] = (
                    f"No current resolver of '{target_id}' reaches the resolution "
                    f"threshold {threshold:.2f}. The {ttype} remains "
                    f"partially resolved. To strengthen, compose a derivation "
                    f"via engram_derive that cites high-confidence root nodes, "
                    f"then call engram_resolve again to wire it.")
            if not (ttype == "question" and verdict == "partial"):
                result["discipline_hint"] = _THRESHOLD_GATE_DISCIPLINE_HINT

        # #3615: name the question's bears_on targets (read-only; absent keys
        # when the target is not a question or has no bears_on edges).
        # Advisory and computed after the commit: a failure here is reported
        # as `bears_on_hint_error`, never raised (a retry would fail).
        result.update(_bears_on_best_effort(
            _bears_on_resolve_fields, conn, target, resolution_status))

        return json.dumps(result)
    finally:
        conn.close()


def _supersede_impl(
    old_node_id: str = "",
    new_node_id: str = "",
    supersede_reason: str = "",
    cascade_triggering: bool = True,
) -> str:
    """Internal implementation — see engram_supersede MCP tool for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Mark `new_node_id` as the successor of `old_node_id`.

    This is a purely relational operation — it does NOT create a new node.
    The caller creates the replacement via the canonical creation tool for
    its type (engram_derive, engram_add_observation, engram_add_axiom,
    engram_add_definition, engram_add_goal, engram_add_conjecture,
    engram_add_cornerstone, …) and then calls this tool with both IDs.

    The canonical creation tools are the single source of truth for each
    node type's confidence math, metadata, edges, and importance anchoring.
    Keeping supersede relational-only means those rules never diverge.

    Supersede no-drop discipline (the supersede-no-drop discipline, 2026-05-20):
      The new node MUST preserve every load-bearing claim of the old node.
      For each load-bearing claim in old, the only legitimate per-claim
      moves are: keep unchanged in new, alter in new (refine / sharpen /
      reframe / correct), or retract-separately via engram_retract on the
      specific part. Drop is forbidden — supersede sets old.is_current=0,
      and the old node disappears from queryable engram, so any unpreserved
      claim is silently lost.

    Atomic claims are unambiguous. Multi-claim nodes require explicit
    per-claim review before supersede.

    cascade_triggering (INTERNAL — not reachable from the MCP surface; the
    engram_supersede payload allowlist does not carry this field, and a test
    pins that): True (default) opens a NEW cascade event and marks
    everything downstream. False suppresses that, for the ONE caller that
    needs it — _cascade_resolve_impl, where this supersede IS the
    resolution of an existing cascade rather than a fresh revision. See the
    comment at the guard itself for why re-cascading there marks a provably
    covered set (#2013 §10.2 / §6 / invariant 7). Suppressing the cascade
    does NOT suppress _resolve_own_markers: the node's own pending markers
    still resolve, which is the whole point of the resolution path.

    Cascade behavior (parallel cascades for derivation and contradiction
    dependents; #2013/#2009 slice 1 — the cascade machine):
      - Derivation cascade: every node reachable via CASCADE_RELATIONS
        edges (engram_core.CASCADE_RELATIONS — today derives_from and
        acknowledged_derives_from; supported_by lost its cascade
        flag in #2252 Stage 1.3) gets a pending cascade_markers row
        (root_node=old_node_id, root_op='supersede'). The walk stops at
        non-claim-bearing nodes, so an NCB dependent gets no marker at
        all. The marker row carries no severity column — severity is
        derived at resolution time from root_op, per the 2026-08-26
        amendment; see engram_core.py's cascade_markers table docstring
        for the schema.
      - Contradiction cascade (issue #229): every contradiction node that
        has old as a contradicting side gets marked with the SAME
        cascade_event too.
        Dream-fairy-2 reviews each stale contradiction and decides whether
        the supersede substantively resolved the contradiction (case 1:
        wire engram_resolve from new_node to ct) or preserved the conflict
        (case 2: new-contradict between new_node + other side, then
        supersede old_ct → new_ct). Per the no-drop discipline, case 3
        (orthogonal supersede) cannot arise — new either kept or altered
        the conflicting claim; dropping is forbidden.

    Workflow:
      1. Draft the corrected/refined claim and create the new node with
         the right creation tool — pass the FULL explicit support list
         for the new node (no inheritance from the old — cite previous
         premises organically if they still apply).
      2. Call engram_supersede(old_id, new_id) to wire the supersede
         relationship: old is marked is_current=0, new.supersedes = old,
         a supersedes edge is inserted, and downstream dependents of old
         are flagged stale.

    recall_summary staleness (#1777, #1952 PR3 — checked, not assumed): unlike
    engram_resolve, supersede needs no recall_summary/needs_tightening
    handling here. old.is_current flips to 0, and every recall/surface/FTS
    path that renders recall_summary already gates on is_current=1 (see
    render_one_node_line, the nodes_fts sync triggers, _embedding_text_for_node
    callers) — a superseded node's stale summary is simply never surfaced
    again. new_node_id is a freshly-created node under its own creation
    tool's write-time recall_summary contract (#1952 PR1), so it already
    carries a current summary (or is correctly flagged summary_missing if its
    author omitted one). Confirmed empirically, not by symmetry with resolve.

    Validation:
      - Both nodes must exist and be is_current=1 (no resurrecting
        superseded/retracted nodes).
      - old.type must equal new.type (cross-type "promotion" is not
        supersede — use engram_retract + create a fresh node instead).
      - new must not have been created before old (DAG invariant); the
        numbers in the ids decide, see core.created_before (#4019).
      - new.supersedes must be NULL (a node can't already be the
        successor of a different supersede chain).
      - old.type cannot be feeling_report (terminal type — file a new
        report or use engram_retract).

    Evidence nodes (ev_XXXX) are supersede-capable in principle but
    usually the wrong tool — if a URL is wrong or a source is bad, use
    engram_retract and cite corrected evidence via a new observation.

    Args:
        old_node_id: The node being superseded.
        new_node_id: The replacement node, already created via its
            type's canonical creation tool.
        supersede_reason: Optional short rationale for WHY this
            revision exists (e.g., "reasoning_type correction:
            inductive_generalization → authority_expert", "narrower
            claim, original was over-generalized"). Lands in the
            supersedes edge's metadata column. The claim diff usually
            speaks for itself; add a reason only when the diff alone
            wouldn't make the motivation obvious.

    Returns:
        JSON with old_node_id, new_node_id, the stale downstream list,
        stale_count, plus stale_contradictions (contradictions cascaded
        via the contradicts-edge walk) and stale_contradiction_count.
    """
    if not old_node_id or not old_node_id.strip():
        return json.dumps({"error": "old_node_id is required and cannot be empty."})
    if not new_node_id or not new_node_id.strip():
        return json.dumps({"error": "new_node_id is required and cannot be empty."})

    conn = core._get_db()
    try:
        old = conn.execute(
            "SELECT id, type, is_current FROM nodes WHERE id = ?",
            (old_node_id,),
        ).fetchone()
        if not old:
            return json.dumps({"error": f"old_node_id '{old_node_id}' not found."})
        if old["is_current"] != 1:
            return json.dumps({
                "error": f"old_node_id '{old_node_id}' is not current "
                         f"(already superseded or retracted). "
                         f"Use engram_history or engram_inspect to see its state.",
            })
        if old["type"] == "feeling_report":
            return json.dumps({
                "error": "Protocol violation: feeling reports cannot be superseded. "
                         "A feeling report is a record of a moment, not a revisable claim. "
                         "If the report was filed in error, use engram_retract. "
                         "If your understanding has shifted, file a NEW feeling report.",
            })

        # #2343 / #2013 invariant 7 (first sentence): "the tool REFUSES a
        # supersede that supplies no resolution." The PLAIN verb reaching a
        # node that already carries a pending cascade marker is exactly that
        # case — the caller is revising a node whose own premises are still
        # under adjudication. Lei's ruling (2026-08-29): refuse, and point at
        # mode C so the WHOLE chain up to this node is adjudicated through
        # engram_cascade_resolve, rather than letting the plain verb clear
        # this node's own marker while the rest of the cascade stays
        # unadjudicated (a bypass wearing invariant 7's clothes). The
        # resolution route reaches this function with cascade_triggering=False
        # and is the ONLY legitimate way to supersede a marked node.
        if cascade_triggering:
            _pending_here = core._pending_markers_for_node(conn, old_node_id)
            if _pending_here:
                _events = sorted({m["cascade_event"] for m in _pending_here})
                return json.dumps({
                    "error": f"Node '{old_node_id}' carries {len(_pending_here)} pending "
                             f"cascade marker(s) ({len(_events)} event(s)) — a plain "
                             f"engram_supersede is refused on a node whose own "
                             f"premises are still under adjudication (cascade-machine "
                             f"invariant 7). Resolve the cascade through the "
                             f"frontier instead: read mode C for this node, "
                             f"adjudicate each frontier entry with "
                             f"engram_cascade_resolve, and when this node is "
                             f"itself on the frontier resolve it as 'superseded' "
                             f"with this replacement.",
                    "pending_events": _events,
                    "next_call": f"engram_cascade_frontier(node_id={old_node_id!r})",
                    "then": f"engram_cascade_resolve(node_id={old_node_id!r}, "
                            f"resolution_kind='superseded', "
                            f"replacement_id={new_node_id!r})",
                })

        new = conn.execute(
            "SELECT id, type, is_current, created_at, supersedes FROM nodes WHERE id = ?",
            (new_node_id,),
        ).fetchone()
        if not new:
            return json.dumps({
                "error": f"new_node_id '{new_node_id}' not found. "
                         f"Create the replacement node via its type's canonical creation "
                         f"tool (engram_derive, engram_add_observation, engram_add_axiom, "
                         f"engram_add_definition, engram_add_goal, engram_add_conjecture, "
                         f"engram_add_cornerstone, …) BEFORE calling engram_supersede.",
            })
        if new["is_current"] != 1:
            return json.dumps({
                "error": f"new_node_id '{new_node_id}' is not current "
                         f"(already superseded or retracted). Cannot use it as a replacement.",
            })
        if new_node_id == old_node_id:
            return json.dumps({"error": "old_node_id and new_node_id must differ."})
        if new["type"] != old["type"]:
            return json.dumps({
                "error": f"Type mismatch: old is '{old['type']}', new is '{new['type']}'. "
                         f"Supersede preserves type — superseding a conjecture with a "
                         f"derivation (or similar cross-type revision) is not supersede. "
                         f"If the correction changes the epistemic category, use "
                         f"engram_retract on the old node and cite the replacement "
                         f"organically in new derivations.",
            })

        # §12.3 GUARDRAIL — the replacement must not be DOWNSTREAM of what it
        # replaces. Superseding a node with something that transitively derives
        # from it is ill-formed on its face: you would be superseding your own
        # transitive premise, and thereby making the replacement stale by the
        # very act that installs it.
        #
        # WHY IT WAS INVISIBLE BEFORE THIS CHECK (measured, #2013 §12.2): the
        # supersede was ACCEPTED, the intervening node got a marker, and the
        # replacement got NONE despite being downstream — it escaped only
        # because the cascade walk below seeds `new_node_id` into `visited`, a
        # guard that exists to stop a BORN-MARKED replacement (invariant 7),
        # an unrelated concern. An ill-formed operation hidden by a mechanism
        # aimed at something else.
        #
        # WHAT THIS CHECK GETS RIGHT, AND WHERE THAT ARGUMENT STOPS. §12.4: the
        # ack edge runs X -> P', so a cycle needs P' -> ... -> X; X carries a
        # marker only if it is downstream of P, so P' deriving from X would put
        # P' downstream of P — exactly what this refuses. That reasoning is
        # sound for a SINGLE supersede/acknowledge pair evaluated in isolation.
        # But this check is a POINT-IN-TIME guard: it runs once, here, at
        # supersede time, over the edge table as it stood THEN. Every
        # acknowledgement written AFTER this call adds an edge to the very
        # relation the argument above was evaluated over, so it does not
        # extend to a SEQUENCE of supersedes and acknowledgements — two
        # individually-legal supersedes plus two acknowledgements can still
        # close a cycle across three nodes (measured, #2013 §12.7). This check
        # alone does not make the ack edge safe; §12.7's write-time guard in
        # `_cascade_record_acknowledgement_edges` (re-checks at the moment
        # each ack edge is actually written, over the graph as it stands then)
        # is what closes the gap this one leaves open.
        if _cascade_reaches(conn, old_node_id, new_node_id):
            return json.dumps({
                "error": f"Cycle guard: '{new_node_id}' transitively derives from "
                         f"'{old_node_id}', so it cannot replace it. Superseding a "
                         f"node with one of its own descendants would make the "
                         f"replacement stale by the act that installs it, and it is "
                         f"the one shape that lets an acknowledgement close a "
                         f"cascade cycle.",
                "guard": "supersede_replacement_is_downstream",
                "old_node_id": old_node_id,
                "new_node_id": new_node_id,
                "guidance": (
                    "The replacement must not rest on the node it replaces. "
                    "Either compose a replacement that does not cite anything "
                    "downstream of the superseded node, or — if the downstream "
                    "claim really is the successor — retract the old node "
                    "WITHOUT naming this node as replacement_id (a retract "
                    "naming the same downstream node is refused by the "
                    "equivalent guard on that path) and let the newer claim "
                    "stand on its own / be cited organically."
                ),
            })
        if new["supersedes"] is not None:
            return json.dumps({
                "error": f"new_node_id '{new_node_id}' already supersedes "
                         f"'{new['supersedes']}'. A node cannot be the successor of "
                         f"more than one supersede chain.",
            })

        old_created = conn.execute(
            "SELECT created_at FROM nodes WHERE id = ?", (old_node_id,)
        ).fetchone()["created_at"]
        if core.created_before(new_node_id, new["created_at"], old_node_id, old_created):
            return json.dumps({
                "error": f"DAG invariant violation: new_node '{new_node_id}' was created "
                         f"before old_node '{old_node_id}' "
                         f"{_order_basis(new_node_id, new['created_at'], old_node_id, old_created)} "
                         f"Supersede requires the replacement "
                         f"to be at least as new as the node it replaces.",
            })

        now = core._now()

        # Wire the supersedes relationship.
        conn.execute(
            "UPDATE nodes SET supersedes = ? WHERE id = ?",
            (old_node_id, new_node_id),
        )
        edge_meta = json.dumps({"reason": supersede_reason}) if supersede_reason else None
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation, created_at, metadata) "
            "VALUES (?, ?, 'supersedes', ?, ?)",
            (new_node_id, old_node_id, now, edge_meta),
        )
        conn.execute(
            "UPDATE nodes SET is_current = 0, superseded_by = ? WHERE id = ?",
            (new_node_id, old_node_id),
        )

        # #3586: the old node's `resolves` edges stay (audit trail: it did
        # resolve the target while valid) but it is no longer a LIVE resolver,
        # so recompute each target it resolved. The edge is NOT carried to the
        # successor: whether the successor answers the target is a judgement
        # (the response surfaces it below).
        resolution_targets = []
        _resolved_edges = conn.execute(
            "SELECT DISTINCT target_id FROM edges "
            "WHERE source_id = ? AND relation = 'resolves'",
            (old_node_id,),
        ).fetchall()
        # Config is read only when there is something to recompute.
        sup_threshold = (
            core._config_io.read_config_json(core.CONFIG_PATH).get(
                "resolution_confidence_threshold", core.DEFAULT_RESOLUTION_THRESHOLD)
            if _resolved_edges else core.DEFAULT_RESOLUTION_THRESHOLD)
        _all_results = []
        for _re in _resolved_edges:
            _res = core._recompute_resolution_target(
                conn, _re["target_id"], sup_threshold,
                cause=f"supersede:{old_node_id}->{new_node_id}")
            _all_results.append(_res)
            if _res["action"] != "unchanged":
                resolution_targets.append(_res)
        sup_turned, sup_unknown = _turned_and_unknown(conn, _all_results, old_node_id, new_node_id)

        # Person-supersede: migrate incoming `about` edges to the new node.
        # When superseding a person node, any observation (or other node)
        # linked about→old_node becomes stranded after old is marked non-current.
        # Option A: old edge stays (audit trail); a live edge is inserted on the
        # current node for each source that doesn't already point at new_node.
        # Scope: `about` is the recall-routing person-edge. (A context_ids
        # reference to a person is written as `about` since #2243 — it used to
        # be a `cites`→person edge, annotation-only and NOT migrated — so it
        # joins this pool and migrates on person supersede.)
        # Gate on old type only — new is guaranteed the same type by the
        # type-equality validation above.
        if old["type"] == "person":
            about_sources = conn.execute(
                "SELECT source_id FROM edges WHERE target_id = ? AND relation = 'about'",
                (old_node_id,),
            ).fetchall()
            for row in about_sources:
                src = row["source_id"]
                already = conn.execute(
                    "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? AND relation = 'about'",
                    (src, new_node_id),
                ).fetchone()
                if not already:
                    conn.execute(
                        "INSERT INTO edges (source_id, target_id, relation, created_at)"
                        " VALUES (?, ?, 'about', ?)",
                        (src, new_node_id, now),
                    )
                    # Provenance: record the migrated edge in the audit trail so a
                    # later about-edge on new_node is explainable (mirrors the
                    # stale-cascade _log_edit calls below).
                    core._log_edit(conn, "about_migrated", new_node_id, new["type"],
                              {"about_source_id": src, "migrated_from": old_node_id})

            # Self-anchor transfer: if the superseded person was the agent's
            # self-anchor (metadata.is_self=1, paired with trust_tier='self'),
            # carry BOTH onto the replacement. Supersede has already flipped
            # old.is_current=0; every self-anchor lookup is `is_self=1 AND
            # is_current=1`, so without this transfer a self-anchor supersede
            # would leave ZERO current self-anchors — silently breaking
            # link_about default-targeting, focus='self' emergence-scan, and
            # tier='self' assignment. The add_person singleton guard blocks
            # setting is_self on the replacement at creation time (the old
            # anchor is still current then), and no metadata-edit tool exists,
            # so supersede is the only correct locus for the carry-over.
            #
            # The old node KEEPS its is_self in metadata as a historical
            # snapshot — consistent with how superseded nodes retain all their
            # other metadata; the singleton guard is is_current-scoped, so the
            # "one current self-anchor" invariant holds regardless.
            old_self = conn.execute(
                "SELECT metadata, trust_tier FROM nodes WHERE id = ?",
                (old_node_id,),
            ).fetchone()
            old_self_meta = core._metadata_dict(old_self["metadata"])
            if old_self_meta.get("is_self"):
                new_row = conn.execute(
                    "SELECT metadata FROM nodes WHERE id = ?", (new_node_id,)
                ).fetchone()
                # #3413: a non-object blob on the NEW node is replaced by the
                # dict written below; logged (the supersede response has no
                # warnings field).
                new_self_meta, _ = core._metadata_dict_for_write(
                    new_row["metadata"], new_node_id, "engram_supersede")
                new_self_meta["is_self"] = True
                conn.execute(
                    "UPDATE nodes SET metadata = ?, trust_tier = ? WHERE id = ?",
                    (json.dumps(new_self_meta), old_self["trust_tier"], new_node_id),
                )
                core._log_edit(conn, "self_anchor_transferred", new_node_id, new["type"],
                          {"transferred_from": old_node_id,
                           "trust_tier": old_self["trust_tier"]})

            # Migrate incoming `supported_by` edges from cornerstones/lessons.
            # The cascade walker already skips cs/ls nodes (§2.0 skip rule), so
            # they are not stale-marked when a premise is superseded. But the edge
            # still points at the now-non-current person, leaving the cs/ls
            # anchored to a superseded node. Add a parallel edge to the new node.
            # Old edges are preserved as audit trail (same as about migration).
            # See #1209 (Aleph's remaining gap — cs/ls supported_by not rerooted).
            cs_ls_sources = conn.execute(
                "SELECT e.source_id FROM edges e "
                "JOIN nodes n ON n.id = e.source_id "
                "WHERE e.target_id = ? AND e.relation = 'supported_by' "
                "AND n.type IN ('cornerstone', 'lesson') AND n.is_current = 1",
                (old_node_id,),
            ).fetchall()
            for row in cs_ls_sources:
                src = row["source_id"]
                already = conn.execute(
                    "SELECT 1 FROM edges "
                    "WHERE source_id = ? AND target_id = ? AND relation = 'supported_by'",
                    (src, new_node_id),
                ).fetchone()
                if not already:
                    conn.execute(
                        "INSERT INTO edges (source_id, target_id, relation, created_at)"
                        " VALUES (?, ?, 'supported_by', ?)",
                        (src, new_node_id, now),
                    )
                    core._log_edit(conn, "supported_by_migrated", new_node_id, new["type"],
                              {"supported_by_source_id": src, "migrated_from": old_node_id})

        # Flag downstream dependents of the old node as stale.
        # Uses shared walker (_walk_cascade_downstream) — PR-AA SSoT refactor.
        # Cascade machine (#2013/#2009 slice 1): one cascade_event per this
        # call, shared by the derivation-cascade write below AND the
        # contradiction-cascade write further down — "one id shared by every
        # marker written by one revision" (#2013 §2).
        # The old node may itself be carrying pending markers from an
        # EARLIER cascade. Superseding it is one of the two resolution
        # routes that exist before the frontier verb ships, so clear them
        # here — otherwise a marked node stays blocked even after it has
        # been properly re-derived (#2324 spec revision).
        resolved_own = _resolve_own_markers(
            conn, old_node_id, "superseded", now, replacement_id=new_node_id
        )

        # #2013 §10.2 / §6 — "No re-cascade during resolution". When this
        # call IS the resolution of an existing cascade (the
        # engram_cascade_resolve path passes cascade_triggering=False), it
        # must NOT open a NEW cascade event. Invariant 7 states this for the
        # supersede side specifically: such a supersede is "a PARTIAL
        # RESOLUTION of the existing event, never a new one". Everything
        # downstream already carries the original event's pending markers,
        # and invariant 4 (no node is cited as a premise while pending)
        # means no new descendant can have appeared since. The categorical
        # line is marked-vs-unmarked, NOT which verb was called — hence the
        # default True, with only the resolution path passing False.
        stale = []
        stale_contradictions = []
        cascade_event = None
        if cascade_triggering:
            cascade_event = _new_cascade_event()
            def _on_live_for_supersede(dep):
                _write_cascade_marker(conn, dep["id"], cascade_event,
                                       old_node_id, "supersede", now)
                stale.append({
                    "id": dep["id"],
                    "type": dep["type"],
                    "claim": dep["claim"],
                    "stale_premise": old_node_id,
                    "replacement": new_node_id,
                })

            # Walk from the superseded node (direct dependents with
            # live_only=False, then the walker; #3542, #4727). The superseded
            # node and its replacement are both seeded so neither is processed.
            core._walk_cascade_from_root(conn, old_node_id,
                                         on_live_node=_on_live_for_supersede,
                                         extra_visited=(new_node_id,))

            # Cascade to contradiction nodes that have old as a contradicting side
            # (issue #229): mark each affected contradiction with the SAME
            # cascade_event so dream-fairy-2 reviews whether the supersede
            # substantively resolved the conflict (case 1: wire engram_resolve
            # from new_node to ct) or preserved it (case 2: new-contradict
            # between new_node + other side, then supersede old contradiction →
            # new contradiction). Per the supersede no-drop discipline (the
            # supersede-no-drop discipline), case 3 (orthogonal supersede)
            # cannot arise — the new node either kept or altered the conflicting
            # claim; dropping is forbidden.
            affected_ct_ids = _affected_contradiction_ids(conn, old_node_id)
            for ct_id in affected_ct_ids:
                ct = conn.execute(
                    "SELECT id, type, claim, status, metadata FROM nodes WHERE id = ? AND is_current = 1",
                    (ct_id,),
                ).fetchone()
                if not ct:
                    continue
                _write_cascade_marker(conn, ct_id, cascade_event,
                                       old_node_id, "supersede", now)
                stale_contradictions.append({
                    "id": ct_id,
                    "type": "contradiction",
                    "claim": ct["claim"],
                    "status": ct["status"],
                    "stale_premise": old_node_id,
                    "replacement": new_node_id,
                })
                core._log_edit(conn, "stale_flagged", ct_id, "contradiction",
                          {"stale_premise": old_node_id, "replacement": new_node_id,
                           "cascade_via": "contradicts_edge"})

        # §2.3 Zero-support detection: after cascade settles, check cs/ls
        # nodes that lost or regained a supporting edge (distinct from
        # stale — audit signal, not cascade). #2252 Stage 1.1 Part 2 adds
        # the restore side; see _detect_zero_support's docstring for why
        # this write-time check is a convenience and not the load-bearing
        # discharge (that's engram_lifecycle._reflect_impl, Part 1).
        support_lost_cs_ls, support_restored_cs_ls = _detect_zero_support(
            conn, old_node_id, tool="engram_supersede")

        core._log_edit(conn, "superseded", old_node_id, old["type"],
                  {"replaced_by": new_node_id, "reason": supersede_reason or None})
        for s in stale:
            core._log_edit(conn, "stale_flagged", s["id"], s["type"],
                      {"stale_premise": old_node_id, "replacement": new_node_id})

        core._utility_reward(conn, [new_node_id], action="supersede")
        conn.commit()

        # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
        # alpha #2574 WS5: site attestation + outcome recording +
        # protection (docs/internal/2574-telemetry-design.md §1/§4/§5) -- new,
        # narrowly-scoped try/except; see engram_derive.py's _derive_impl
        # blocked-path site for the full rationale. This function's own
        # try/finally has no except, so an uncaught raise here would
        # propagate straight out of this MCP tool call, breaching §8.
        _site = "server.engram_supersede"
        try:
            _had_emitter = Emitter.get() is not None
            _uid = emit_if_initialized(
                event_type="engram.tool.engram_call",
                level=1,
                data={
                    "tool_name": "engram_supersede",
                    "target_id": old_node_id,
                    "action_type": "supersede",
                    "result_status": "superseded",
                    "result_node_id": new_node_id,
                },
                site="server.engram_supersede",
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

        result = {
            "status": "superseded",
            "old_node_id": old_node_id,
            "new_node_id": new_node_id,
            "supersede_reason": supersede_reason or None,
            "stale_downstream": stale,
            "stale_count": len(stale),
            "stale_contradictions": stale_contradictions,
            "stale_contradiction_count": len(stale_contradictions),
        }
        if sup_turned:
            result["resolution_turned"] = sup_turned
            result["resolution_turned_prompt"] = _turned_prompt(sup_turned, old_node_id, new_node_id)
        if sup_unknown:
            result["resolution_unknown_outcome"] = sup_unknown
            result["resolution_unknown_prompt"] = _unknown_prompt(conn, sup_unknown, old_node_id)
        if resolution_targets:
            result["resolution_targets"] = resolution_targets
            _tids = ", ".join(t["id"] for t in resolution_targets)
            result["resolution_hint"] = (
                f"Superseding {old_node_id} changed the resolution state of "
                f"{_tids} (the old resolves edge is kept as audit trail; nothing "
                f"was carried to {new_node_id}). Call engram_resolve with "
                f"resolving_node_id={new_node_id} and target_id=<target> only "
                f"if the successor answers it."
            )
        # Surfaced, not merely done: the caller needs to see that this
        # supersede also CLEARED the old node's own pending markers, because
        # that is now the primary way an agent gets a hard-blocked node
        # unblocked (#2324 spec revision). Omitted entirely when empty so
        # the common case reads unchanged.
        if resolved_own:
            result["resolved_own_markers"] = resolved_own
            result["resolved_own_marker_count"] = len(resolved_own)
        if support_lost_cs_ls:
            result["support_lost"] = support_lost_cs_ls
            result["support_lost_count"] = len(support_lost_cs_ls)
        if support_restored_cs_ls:
            result["support_restored"] = support_restored_cs_ls
            result["support_restored_count"] = len(support_restored_cs_ls)
        # #3625: read-only hint that a question's bears_on may still hold
        # toward the replacement. Keys absent when there is nothing to hint.
        result.update(_bears_on_best_effort(
            _bears_on_hint_fields, conn, old_node_id, new_node_id))
        # #5111 — the revision changes what the derived registry is built
        # from; refresh it before returning so the hot path cannot keep
        # serving the superseded node.
        _refresh_principle_triggers_after_revision(result)
        return json.dumps(result)
    finally:
        conn.close()


def _refresh_principle_triggers_after_revision(result: dict) -> None:
    """#5111: refresh the derived tripwire registry after a revision commits.

    The surface hook reads ONLY ``principle_triggers.json`` for the lesson /
    axiom / cornerstone / goal tripwires. That file is derived from edges, so
    flipping ``is_current`` on a node changes it -- but the retract and
    supersede paths never rebuilt it, and the only refresh was an unrelated
    principle-affecting write or a server restart (#1740). Measured live
    2026-12-09: a retracted duplicate lesson kept firing its nudge on the next
    two prompts, while the tool had returned a clean ``{"status": "retracted"}``.

    Rebuilt unconditionally, for the reason #1740 gives at startup: one
    indexed query over edges, milliseconds at our graph sizes, and
    unconditional also self-heals a deleted or corrupted registry.

    Best-effort by contract. The revision has already committed, so a rebuild
    failure must never turn a successful retract into an error; the outcome is
    surfaced under ``cache_rebuild`` so a caller can see that the hot path
    lagged. The body moved to ``core.refresh_principle_triggers_best_effort``
    when #5113 needed the same rule for cornerstone outgrowth; the name stays
    so this module reads as revision-local at its two call sites.
    """
    core.refresh_principle_triggers_best_effort(result)


def _retract_impl(
    node_id: str = "",
    error_type: str = "",
    reason: str = "",
    replacement_id: str = "",
    replacement_absent_because: str = "",
    replacement_absent_note: str = "",
    initiation: str = "",
    initiation_gate: str = "",
    initiation_ref: str = "",
    cascade_triggering: bool = True,
) -> str:
    """Internal implementation — see engram_retract MCP tool for the public
    payload schema. Kept callable with named kwargs for in-server callers.

    Retract a node that contains an error and flag downstream dependents.

    Unlike engram_supersede (epistemic evolution — old claim was valid at the time),
    engram_retract is for ERROR CORRECTION — the node was never valid. The retracted
    node is preserved for audit but marked as an error. All downstream nodes
    (derivations, theories) that depend on the retracted node are flagged as
    tainted so they can be reviewed and corrected.

    Two refusals guard the target node, checked in order: (1) #2396 — a plain
    retract of a NON-CURRENT node (already superseded or retracted) is refused,
    mirroring _supersede_impl's is_current check; retract the current successor
    or record a contradiction/observation against the historical record instead.
    (2) #2343 / #2013 invariant 7 — a plain retract of a CURRENT node that still
    carries a pending cascade marker is refused and pointed at mode C.

    Cascade behavior (#2013/#2009 slice 1 — the cascade machine):
      - Derivation cascade: every node reachable via CASCADE_RELATIONS
        edges (engram_core.CASCADE_RELATIONS — today derives_from and
        acknowledged_derives_from; supported_by lost its cascade
        flag in #2252 Stage 1.3) gets a pending cascade_markers row
        (root_node=the retracted node, root_op='retract'). The walk stops
        at non-claim-bearing nodes, so an NCB dependent gets no marker at
        all. The marker row carries no severity column — severity is
        derived at resolution time from root_op, per the 2026-08-26
        amendment; see engram_core.py's cascade_markers table docstring
        for the schema.
      - Contradiction cascade (issue #229): every contradiction node that
        has the retracted node as a contradicting side gets marked with
        the SAME cascade_event. Dream-fairy-2 reviews tainted contradictions —
        the retracted side was never valid, so the contradiction itself
        may need to be closed (since one of its claims is now invalid)
        or rewired to a corrected replacement observation if one was
        named via replacement_id.
      - Resolution reopening: if the retracted node was a resolution
        (had outgoing resolves edges), each target without another
        valid resolution is set back to status='open'.
      - Prediction basis retraction (issue #2281): if the retracted node
        is an observation_predictive, any prediction paired to it via a
        predicted_by edge (prediction -> observation; #2252 W6 renamed
        this from supported_by, direction unchanged) gets RETRACTED
        (not merely tainted) unless another live observation_predictive
        still supports it — a voided evidential basis means the
        prediction was never validly grounded. Independent of the
        general derivation cascade above, which (post-#2252 Stage 1.3)
        does not reach predictions at all — supported_by's cascade flag
        is False and predictions are non-claim-bearing, so this is the
        only signal a voided prediction gets.

    Error types:
      fabricated_quote — quoted_text not found in evidence source
      wrong_citation — claim doesn't follow from the quote
      wrong_evidence — cited the wrong source
      hallucinated_claim — claim not supported by evidence
      duplicate — same claim already existed (should have used support_existing)
      other — anything else

    cascade_triggering (INTERNAL — not reachable from the MCP surface; the
    engram_retract payload allowlist does not carry this field, and a test
    pins that): True (default) opens a NEW cascade event and marks
    everything downstream. False suppresses that, for the ONE caller that
    needs it — _cascade_resolve_impl, where this retract IS the resolution
    of an existing cascade rather than a fresh error correction. See the
    comment at the guard itself for the covered-set argument (#2013 §10.2 /
    §6). The node's own pending markers still resolve either way.

    Args:
        node_id: The node to retract.
        error_type: One of: fabricated_quote, wrong_citation, wrong_evidence,
            hallucinated_claim, duplicate, other.
        reason: Human-readable explanation of the error.
        replacement_id: The replacement node's id, already created via its
            type's canonical creation tool (engram_add_observation, for
            observations) BEFORE calling engram_retract — a purely relational
            operation, it does NOT create a new node (matches
            _supersede_impl's new_node_id convention). Must name a node that
            exists, is_current=1, differs from node_id, and is not older than
            node_id (the retracts edge it lands on is temporal_causal=True).
            Checked for claim-bearing parity against the retracted node
            (#2613 §7): _is_claim_bearing(replacement) must equal
            _is_claim_bearing(node_id) — a floor, not same-kind; permits
            conjecture->derivation, refuses task->observation.
        replacement_absent_because (str): REQUIRED when replacement_id is
            not supplied (#2613) — the stated reason nothing replaces this
            claim. One of VALID_REPLACEMENT_ABSENT_REASONS
            (NONE_BECAUSE_NO_SUCCESSOR, NONE_BECAUSE_DUPLICATE,
            NONE_BECAUSE_SUPERSEDED_ELSEWHERE, NONE_BECAUSE_UNKNOWN).
            Mutually exclusive with replacement_id — supply exactly one.
        replacement_absent_note (str): free-text note, REQUIRED iff
            replacement_absent_because='NONE_BECAUSE_UNKNOWN' (the escape
            hatch costs a sentence). Recorded on the retraction event in its
            own field — deliberately NOT folded into `reason`, which is
            truncated at [:200] (#2613 §4's "the hazard").
        initiation (str, optional): Who initiated this retraction. One of:
            user_prompted — triggered by explicit user request;
            gate_prompted — triggered by an internal gate (see initiation_gate);
            unprompted — self-initiated without external prompt.
        initiation_gate (str, optional): Which gate triggered the retraction
            (e.g. 'honesty_axiom', 'deference_detector'). Meaningful only
            when initiation='gate_prompted'.
        initiation_ref (str, optional): Session ID at retract-time (auto-
            captured by the server wrapper; not a user-supplied field).
            Allows contingent-verification of the initiation tier while the
            session transcript lives.

    Returns:
        JSON with retraction details, tainted downstream nodes, and optional replacement.

    The retract write is guarded (#4166): it only lands if the node is still
    current, not retracted, and its metadata is byte-identical to what this
    call read; otherwise nothing changes and refusal `changed_concurrently`.
    """
    if not node_id or not node_id.strip():
        return json.dumps({"error": "node_id is required and cannot be empty."})
    if not error_type or not error_type.strip():
        return json.dumps({"error": "error_type is required and cannot be empty."})
    if not reason or not reason.strip():
        return json.dumps({"error": "reason is required and cannot be empty."})

    if error_type not in VALID_ERROR_TYPES:
        return json.dumps({
            "error": f"Invalid error_type '{error_type}'. Must be one of: {', '.join(sorted(VALID_ERROR_TYPES))}"
        })

    if initiation and initiation not in VALID_INITIATION_TYPES:
        return json.dumps({
            "error": f"Invalid initiation '{initiation}'. Must be one of: {', '.join(sorted(VALID_INITIATION_TYPES))}"
        })

    if initiation_gate and initiation != "gate_prompted":
        return json.dumps({
            "error": "initiation_gate is only valid when initiation='gate_prompted'. "
                     f"Got initiation='{initiation or '(unset)'}' with initiation_gate='{initiation_gate}'."
        })

    conn = core._get_db()
    try:
        node = conn.execute(
            "SELECT * FROM nodes WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not node:
            return json.dumps({"error": f"Node '{node_id}' not found."})

        # #2396: mirror _supersede_impl's :2128 refusal — a plain retract of a
        # NON-CURRENT node is refused, UNGATED by cascade_triggering (same as
        # supersede's sibling check). Without this, retracting an already-
        # superseded/retracted node reopens #2343's double-adjudication
        # through a second door and is not idempotent (retract twice -> two
        # markers on every descendant, unbounded). Real-graph incidence of
        # "both superseded and retracted": zero in 8454 nodes. The steelman
        # (retract-after-supersede as a genuine "I later learned it was
        # fabricated" reclassification) is real but has never occurred; wait
        # for a real instance and design against that, rather than building
        # machinery for a case that practice has never produced.
        #
        # This is intentionally NOT gated on cascade_triggering. The only
        # cascade_triggering=False caller is _cascade_resolve_impl, whose
        # targets are frontier nodes; frontier membership requires a pending
        # cascade marker, and every path that writes a cascade_markers row
        # filters is_current = 1 (_walk_cascade_downstream's WHERE clause,
        # the contradiction-cascade fetches, and the #2324 backfill's source
        # query) — so the resolution route never passes a non-current node
        # today. If a future change ever made it do so, refusing would be
        # the correct outcome, not a regression.
        if node["is_current"] != 1:
            _actual_status = "retracted" if node["status"] == "retracted" else "superseded"
            _successor = node["superseded_by"]
            # Named parts for readability (#2396 round 2, refined round 4).
            # _remedy branches on whether a successor exists: with one,
            # retract-the-successor and contradict-the-successor are both
            # actionable (engram_contradict itself refuses a non-current
            # target and redirects to the successor, so pointing there
            # directly matches what the next call will actually accept);
            # with none (a purely-retracted node has no successor),
            # "retract the successor" is not actionable advice and neither
            # is contradiction (engram_contradict refuses unconditionally
            # with no redirect) — offer only the observation remedy.
            _state = f"is not current (already {_actual_status})" + (
                f", superseded by '{_successor}'" if _successor else ""
            )
            _why = (
                f"A plain engram_retract on a non-current node is refused — "
                f"retracting an already-{_actual_status} node would reopen "
                f"descendants that were already adjudicated "
                f"and is not idempotent."
            )
            if _successor:
                _remedy = (
                    f"To fix this: retract the current successor "
                    f"'{_successor}' instead, or, if the point is that this "
                    f"historical record itself was invalid, record a "
                    f"contradiction against its successor '{_successor}' "
                    f"(engram_contradict refuses a non-current target and "
                    f"will redirect you there anyway), or file an "
                    f"observation (engram_add_observation) against the "
                    f"record."
                )
            else:
                _remedy = (
                    f"To fix this: if the point is that this historical "
                    f"record itself was invalid, file an observation "
                    f"(engram_add_observation) against the record — "
                    f"engram_contradict is not an option here, since it "
                    f"refuses any non-current target outright and this "
                    f"node has no successor to redirect to."
                )
            _result = {
                "error": f"Node '{node_id}' {_state}. {_why} {_remedy}",
                "next_call": f"engram_history(node_id={node_id!r})",
            }
            if _successor:
                _result["successor_id"] = _successor
            return json.dumps(_result)

        # #2343 / #2013 invariant 7: same refusal as _supersede_impl — a PLAIN
        # retract of a node that already carries a pending cascade marker is
        # refused and pointed at mode C; the resolution route (cascade_
        # triggering=False, via engram_cascade_resolve) is the only way to
        # retract a marked node. See the sibling comment in _supersede_impl.
        # The `and node["is_current"] == 1` clause that used to guard this
        # check is now unnecessary rather than merely dead (#2395): the
        # refusal immediately above already excludes non-current input, so
        # every node that reaches this line is already known to be current.
        if cascade_triggering:
            _pending_here = core._pending_markers_for_node(conn, node_id)
            if _pending_here:
                _events = sorted({m["cascade_event"] for m in _pending_here})
                return json.dumps({
                    "error": f"Node '{node_id}' carries {len(_pending_here)} pending "
                             f"cascade marker(s) ({len(_events)} event(s)) — a plain "
                             f"engram_retract is refused on a node whose own "
                             f"premises are still under adjudication (cascade-machine "
                             f"invariant 7). Resolve the cascade through the "
                             f"frontier instead: read mode C for this node, "
                             f"adjudicate each frontier entry with "
                             f"engram_cascade_resolve, and when this node is "
                             f"itself on the frontier resolve it as 'retracted'.",
                    "pending_events": _events,
                    "next_call": f"engram_cascade_frontier(node_id={node_id!r})",
                    "then": f"engram_cascade_resolve(node_id={node_id!r}, "
                            f"resolution_kind='retracted', "
                            f"error_type={error_type!r})",
                })

        # #2613: the replacement decision is required-always — every
        # author-initiated retraction must record either the node that
        # replaces the claim, or a stated reason why nothing does. This is
        # the ONE chokepoint (docs/internal/2613-retraction-replacement-contract.md
        # §3): both engram_retract and engram_cascade_resolve's retracted
        # branch delegate here, so enforcing it in this one place gives both
        # paths the obligation by construction. NOT gated on
        # cascade_triggering — the resolution path must satisfy this
        # exactly like the organic path; a default threaded in from the
        # caller (the anti-pattern §3 names, error_type="other") would
        # satisfy the letter while nobody decided anything.
        #
        # Deliberately checked HERE — after the non-current-node refusal and
        # the pending-cascade-marker refusal above, not up front with
        # node_id/error_type/reason — so a caller who names an unretractable
        # node gets THAT specific, actionable refusal (with its successor/
        # frontier guidance) rather than a generic "you forgot a field"
        # message that would be true but useless: no decision they supplied
        # would have made the retraction possible anyway.
        replacement_id = (replacement_id or "").strip()
        replacement_absent_because = (replacement_absent_because or "").strip()
        replacement_absent_note = (replacement_absent_note or "").strip()

        if replacement_id and replacement_absent_because:
            return json.dumps({
                "error": "replacement_id and replacement_absent_because are "
                         "mutually exclusive — supply exactly one: either the "
                         "node that replaces this claim, or the reason nothing "
                         "does."
            })
        if not replacement_id and not replacement_absent_because:
            return json.dumps({
                "error": "A replacement decision is required (#2613): either "
                         "replacement_id (naming the node that replaces this "
                         "claim, already created via its own canonical creation "
                         "tool) or replacement_absent_because (one of: "
                         f"{', '.join(sorted(VALID_REPLACEMENT_ABSENT_REASONS))}) "
                         "explaining why nothing does.",
            })
        if replacement_absent_because and replacement_absent_because not in VALID_REPLACEMENT_ABSENT_REASONS:
            return json.dumps({
                "error": f"Invalid replacement_absent_because '{replacement_absent_because}'. "
                         f"Must be one of: {', '.join(sorted(VALID_REPLACEMENT_ABSENT_REASONS))}"
            })
        if replacement_absent_because == "NONE_BECAUSE_UNKNOWN" and not replacement_absent_note:
            return json.dumps({
                "error": "replacement_absent_because='NONE_BECAUSE_UNKNOWN' "
                         "requires replacement_absent_note explaining what "
                         "could not be determined — the escape hatch is the one "
                         "member that must name itself; the other three do not.",
            })

        # #2612: validate replacement_id up front, before any mutation — a
        # purely relational reference to a node the caller already created,
        # mirroring _supersede_impl's equivalent checks on new_node_id.
        if replacement_id:
            _repl_node = conn.execute(
                "SELECT id, is_current, created_at, type FROM nodes WHERE id = ?",
                (replacement_id,),
            ).fetchone()
            if not _repl_node:
                return json.dumps({
                    "error": f"replacement_id '{replacement_id}' not found. "
                             f"Create the replacement node via its type's canonical "
                             f"creation tool (engram_add_observation, engram_derive, "
                             f"engram_add_axiom, engram_add_definition, engram_add_goal, "
                             f"engram_add_conjecture, engram_add_cornerstone, …) BEFORE "
                             f"calling engram_retract.",
                })
            if _repl_node["is_current"] != 1:
                return json.dumps({
                    "error": f"replacement_id '{replacement_id}' is not current "
                             f"(already superseded or retracted). Cannot use it as a "
                             f"replacement.",
                })
            if replacement_id == node_id:
                return json.dumps({"error": "node_id and replacement_id must differ."})
            # Where the stamps decide: core._now() is datetime.now(timezone.utc).isoformat(),
            # uniformly offset-aware, so plain string comparison is sound — the
            # hazard is a future format change, not the comparison itself.
            if core.created_before(replacement_id, _repl_node["created_at"], node_id, node["created_at"]):
                return json.dumps({
                    "error": f"replacement_id '{replacement_id}' was created before node_id '{node_id}' "
                             f"{_order_basis(replacement_id, _repl_node['created_at'], node_id, node['created_at'])} "
                             f"The 'retracts' relation "
                             f"is temporal_causal — the replacement must be at least as "
                             f"new as the node it replaces.",
                })
            # §12.3 GUARDRAIL, ported from _supersede_impl (see that guard's
            # comment for the full cycle-closing argument) — the replacement
            # must not be DOWNSTREAM of the node being retracted. Naming a
            # pre-existing node as replacement_id (post-#2612) makes this
            # reachable in a way inline-minting never was: an inline-minted
            # node had no derives_from edges yet, so it could never be
            # downstream of anything. A pre-existing node can be.
            if _cascade_reaches(conn, node_id, replacement_id):
                return json.dumps({
                    "error": f"Cycle guard: '{replacement_id}' transitively derives "
                             f"from '{node_id}', so it cannot replace it. Retracting "
                             f"a node with one of its own descendants named as "
                             f"replacement would make the replacement stale by the "
                             f"act that installs it, and it is the one shape that "
                             f"lets an acknowledgement close a cascade cycle.",
                    "guard": "retract_replacement_is_downstream",
                    "node_id": node_id,
                    "replacement_id": replacement_id,
                    "guidance": (
                        "The replacement must not rest on the node it retracts. "
                        "Either name a replacement_id that does not cite anything "
                        "downstream of the retracted node, or — if the downstream "
                        "claim really is the correction — retract this node "
                        "WITHOUT a replacement_id and let the newer claim stand "
                        "on its own / be cited organically."
                    ),
                })

            # #2613 §7: claim-bearing PARITY, not an unconditional predicate
            # and not same-kind — a floor. _supersede_impl already refuses
            # any type mismatch (stricter than parity), so this check is
            # retract-only. Rejects the task->observation case that motivated
            # §7 (a non-claim-bearing node standing in for a claim-bearing
            # one); permits conjecture->derivation, which is the honest shape
            # for a cross-epistemic-category correction (_supersede_impl's
            # own error text routes exactly that case here, to retract).
            _target_cb = core._is_claim_bearing(node["type"])
            _repl_cb = core._is_claim_bearing(_repl_node["type"])
            if _target_cb != _repl_cb:
                return json.dumps({
                    "error": f"replacement_id '{replacement_id}' (type "
                             f"'{_repl_node['type']}', claim-bearing={_repl_cb}) "
                             f"does not match '{node_id}' (type "
                             f"'{node['type']}', claim-bearing={_target_cb}) "
                             f"on claim-bearing parity (#2613 §7). A "
                             f"replacement must be claim-bearing iff the "
                             f"node it replaces is — this is a floor, not a "
                             f"same-kind requirement (a conjecture may be "
                             f"replaced by a derivation).",
                    "guard": "retract_replacement_claim_bearing_parity",
                    "node_id": node_id,
                    "replacement_id": replacement_id,
                })

        now = core._now()

        # Self-anchor guard: retracting a person self-anchor leaves zero current
        # self-anchors — silently breaking link_about default-targeting,
        # focus='self' emergence-scan, and trust_tier='self' assignment.
        # Detect now (before the retract flips is_current=0) so we can warn.
        _retract_node_meta = core._metadata_dict(node["metadata"])
        _self_anchor_retracted = (
            node["type"] == "person"
            and bool(_retract_node_meta.get("is_self"))
        )

        # 1. Mark the node as retracted
        # #3413: a non-object blob is replaced by the dict written below;
        # logged by the helper and added to the response's `warning` field.
        _replaced_blob_warnings: list = []
        retract_meta, _replaced = core._metadata_dict_for_write(
            node["metadata"], node_id, "engram_retract")
        if _replaced:
            _replaced_blob_warnings.append(_replaced)
        retract_meta["retracted"] = True
        retract_meta["error_type"] = error_type
        retract_meta["retraction_reason"] = reason
        retract_meta["retracted_at"] = now
        if initiation:
            retract_meta["initiation"] = initiation
        if initiation_gate:
            retract_meta["initiation_gate"] = initiation_gate
        if initiation_ref:
            retract_meta["initiation_ref"] = initiation_ref

        # #4166: guarded write. The node was read at the top of this call and
        # no write transaction was open then (sqlite3 opens its transaction at
        # the first DML, which is this UPDATE), so another writer could have
        # changed it since. `metadata IS ?` is bound to the RAW column value
        # read, not a re-serialized dict; if the node is no longer exactly what
        # was read (or is no longer live), refuse rather than overwrite.
        _guarded = conn.execute(
            "UPDATE nodes SET status = 'retracted', is_current = 0, metadata = ? "
            "WHERE id = ? AND is_current = 1 AND COALESCE(status, '') != 'retracted' "
            "AND metadata IS ?",
            (json.dumps(retract_meta), node_id, node["metadata"]),
        )
        if _guarded.rowcount != 1:
            return core.changed_concurrently_refusal(conn, "Node", node_id)

        # 1b. If retracted node was a resolution, reopen the resolved target.
        # A resolution creates a 'resolves' edge from the derivation to the
        # target (question, contradiction, prediction, conjecture, goal_tension).
        # Retracting the resolution should revert the target to 'open' so it
        # can be re-resolved with proper provenance.
        reopened_targets = []
        retract_config = core._config_io.read_config_json(core.CONFIG_PATH)
        retract_threshold = retract_config.get("resolution_confidence_threshold", core.DEFAULT_RESOLUTION_THRESHOLD)
        resolution_edges = conn.execute(
            "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'resolves'",
            (node_id,),
        ).fetchall()
        # The retracted node is already is_current = 0 / status 'retracted' (the
        # UPDATE above), so the helper's live-resolver filter excludes it
        # exactly as the old inline `n.id != ?` did. One shared recompute
        # (#3586): reopen when no live resolver remains, else re-point
        # resolved_by (+ threshold status; categorical keeps its status).
        _retract_results = []
        for re in resolution_edges:
            tid = re["target_id"]
            res = core._recompute_resolution_target(
                conn, tid, retract_threshold, cause=f"retract:{node_id}")
            _retract_results.append(res)
            if res["action"] == "reopened":
                reopened_targets.append({
                    "id": tid,
                    "type": res["type"],
                    "claim": res["claim"],
                })

        # Audit trail: log each edge removal before the DELETE so the
        # deletions are visible via engram_history mode=edits.
        # Note: this runs AFTER the reopening loop above — that loop reads the
        # edges to decide which targets to reopen; this deletion uses the same
        # set of edges as its scope but issues them after the reads complete.
        for re in resolution_edges:
            # target_type omitted from data dict — JOIN against nodes at audit-read time
            # if needed; avoids per-edge SELECT during retract cascade.
            core._log_edit(conn, "edge_removed", node_id, node["type"],
                      {"relation": "resolves", "target_id": re["target_id"]})

        # Delete the resolves edges sourced from the retracted node.
        conn.execute(
            "DELETE FROM edges WHERE source_id = ? AND relation = 'resolves'",
            (node_id,),
        )

        # 1c. If the retracted node is an observation_predictive, retract any
        # prediction whose sole live evidential basis it was (issue #2281).
        # A prediction is minted paired to an observation_predictive via a
        # `predicted_by` edge (prediction --predicted_by--> observation,
        # engram_observation.py's decomposition step; #2252 W6 renamed this
        # from `supported_by`, direction unchanged). If that basis is
        # retracted and no OTHER live observation_predictive still supports
        # the same prediction, the prediction was never validly grounded —
        # void ab initio, not merely tainted. `retract` (not `supersede`) is
        # the correct terminal state per the retract/supersede split (the
        # prediction was never valid, it wasn't valid-then-updated); none of
        # the four VALID_PREDICTION_OUTCOMES fit either, since they all
        # answer "did the predicted event happen", a different question from
        # "was the basis ever real".
        #
        # Deliberately independent of the general downstream-cascade walk
        # below (_walk_cascade_downstream): #2252 Stage 1.3 flips
        # `supported_by`'s cascade flag to False (predictions are
        # non-claim-bearing, so cascade reaching one has nothing to
        # re-adjudicate) and, separately, the walker stops at any
        # non-claim-bearing node regardless of the edge's cascade flag. So
        # the general cascade neither taints nor retracts a prediction
        # through this edge — this branch is the only signal a voided
        # prediction gets.
        retracted_predictions = []
        if node["type"] == "observation_predictive":
            # #2252 W6: pairing relation read from the derived constant
            # (core.PREDICTION_PAIRING_RELATIONS), never a hand-listed
            # 'supported_by' literal — the pairing edge was split to
            # `predicted_by` and this query is the regression signal for a
            # missed rename (a prediction whose sole basis was retracted
            # would silently stop getting retracted in turn).
            _pred_pairing_placeholders = ",".join("?" * len(core.PREDICTION_PAIRING_RELATIONS))
            supporting_predictions = conn.execute(
                f"SELECT source_id FROM edges "
                f"WHERE target_id = ? AND relation IN ({_pred_pairing_placeholders}) "
                f"AND source_id IN (SELECT id FROM nodes WHERE type = 'prediction')",
                (node_id, *sorted(core.PREDICTION_PAIRING_RELATIONS)),
            ).fetchall()
            for sp in supporting_predictions:
                pred_id = sp["source_id"]
                # Skip if another live observation_predictive still grounds
                # this same prediction (a prediction can be re-minted onto
                # by multiple predictive observations describing the same
                # predicted_event — engram_observation.py's
                # "linked_to_existing" path). Type-filtered on the target
                # to match the outer supporting_predictions query's own
                # type filter — unreachable by any non-observation_predictive
                # target today (predicted_by edges onto a prediction are
                # only ever minted by that one decomposition path), but the
                # filter keeps the query honest against what the comment
                # claims rather than relying on that invariant holding
                # silently (Borges, PR #2292 colleague review).
                #
                # This is also why engram_supersede cannot orphan a
                # validly-grounded prediction, despite supersede's own
                # supported_by-edge migration being restricted to
                # cornerstones/lessons (see the migration site elsewhere in
                # this module): a supersede's replacement observation mints
                # its OWN predicted_by edge via this same linked_to_existing
                # path, so the prediction always re-acquires a live basis
                # from the replacement rather than depending on the old
                # edge being migrated (verified, Borges, PR #2292 colleague
                # review — a hypothesized false-positive here was built and
                # then disproved empirically).
                # #2252 W6: same derived-constant discipline as the
                # supporting_predictions query above — never a hand-listed
                # 'supported_by' literal.
                other_basis = conn.execute(
                    f"""SELECT 1 FROM edges e JOIN nodes n ON e.target_id = n.id
                       WHERE e.source_id = ? AND e.relation IN ({_pred_pairing_placeholders})
                       AND e.target_id != ? AND n.is_current = 1
                       AND n.type = 'observation_predictive'
                       LIMIT 1""",
                    (pred_id, *sorted(core.PREDICTION_PAIRING_RELATIONS), node_id),
                ).fetchone()
                if other_basis:
                    continue
                pred = conn.execute(
                    "SELECT id, status, metadata, is_current FROM nodes WHERE id = ?",
                    (pred_id,),
                ).fetchone()
                if not pred or not pred["is_current"]:
                    continue  # already retracted/superseded — nothing to do
                # #3413: same replacement rule for the prediction's blob.
                pred_meta, _replaced = core._metadata_dict_for_write(
                    pred["metadata"], pred_id, "engram_retract")
                if _replaced:
                    _replaced_blob_warnings.append(_replaced)
                pred_meta["retracted"] = True
                pred_meta["error_type"] = error_type
                pred_meta["retraction_reason"] = (
                    f"Evidential basis retracted: paired observation_predictive "
                    f"{node_id} was retracted ({error_type}): {reason}"
                )
                pred_meta["retracted_at"] = now
                pred_meta["retracted_via_basis_retraction"] = node_id
                # A prediction can already have resolved (status a
                # RESOLVED_STATUSES value — confirmed/refuted/etc, engram_
                # core.py) before its basis is retracted after the fact.
                # Overwriting status='retracted' displaces that completed
                # falsification measurement from the live surface (it
                # survives in edit_history and the resolves edge stays
                # intact, but isn't visible without digging into the audit
                # log) — record it so it's recoverable from the node itself
                # (Borges, PR #2292 colleague review).
                if pred["status"] and pred["status"] != "open":
                    pred_meta["status_before_retraction"] = pred["status"]
                conn.execute(
                    "UPDATE nodes SET status = 'retracted', is_current = 0, metadata = ? WHERE id = ?",
                    (json.dumps(pred_meta), pred_id),
                )
                # #2613 §9: this is the MACHINE-WRITTEN retraction event the
                # invariant carves out — no author named a decision for this
                # specific node, so it is out of the "every author-initiated
                # retraction records a decision" population (the
                # `cascade_via` key is what a scan filters on to exclude it).
                # It inherits the ROOT's decision for display only, never as
                # its own recorded judgement.
                _pred_event_details = {
                    "error_type": error_type,
                    "reason": f"basis retracted: {node_id}"[:200],
                    "cascade_via": "prediction_basis_retraction",
                }
                if replacement_id:
                    _pred_event_details["inherited_replacement_id"] = replacement_id
                if replacement_absent_because:
                    _pred_event_details["inherited_replacement_absent_because"] = replacement_absent_because
                core._log_edit(conn, "retracted", pred_id, "prediction", _pred_event_details)
                retracted_predictions.append({"id": pred_id, "type": "prediction"})

        # 2. Find all downstream nodes via CASCADE_RELATIONS (the constant in
        #    engram_core is the source of truth for the set — supported_by lost
        #    its cascade flag in #2252 Stage 1.3, so it no longer reaches
        #    anything through this walk).
        # Uses shared walker (_walk_cascade_downstream) — PR-AA SSoT refactor.
        # Cascade machine (#2013/#2009 slice 1): one cascade_event per this
        # call, shared by the derivation-cascade write below AND the
        # contradiction-cascade write further down.
        # Same as supersede's: the node being retracted may itself carry
        # pending markers from an earlier cascade. Retraction is the other
        # resolution route available before the frontier verb (#2324 spec
        # revision) — no replacement, because a retracted node was
        # withdrawn rather than fixed.
        resolved_own = _resolve_own_markers(conn, node_id, "retracted", now)

        # #2013 §10.2 / §6 — "No re-cascade during resolution". When this
        # call IS the resolution of an existing cascade (the
        # engram_cascade_resolve path passes cascade_triggering=False), it
        # must NOT open a NEW cascade event. Everything downstream of this
        # node already carries the original event's pending markers, and
        # invariant 4 (no node is cited as a premise while pending) means it
        # cannot have acquired new descendants while pending — so a second
        # event would mark a provably-covered set, and would additionally
        # force every one of those nodes to be adjudicated twice before it
        # could reach "fully resolved" (invariant 9). An UNMARKED node
        # reached through the normal path still fires a normal cascade,
        # which is why the default is True and only the resolution path
        # passes False.
        #
        # SCOPE (#2343, read this before generalising): the "no new event"
        # rule above is a property of the RESOLUTION PATH only. It is NOT a
        # licence for the plain verb to supersede a MARKED node quietly —
        # the plain verb REFUSES a marked node (guard above; #2013 invariant
        # 7 first sentence, "the tool refuses a supersede that supplies no
        # resolution"). An earlier wording here — "the categorical line is
        # marked-vs-unmarked, NOT which verb was called" — was read by two
        # seats on 2026-08-29 as exactly that licence, and nearly shipped an
        # accept-and-resolve bypass. The line that matters is: marked ⇒ the
        # resolve verb is the only route; unmarked ⇒ plain verb, normal
        # cascade.
        tainted = []
        tainted_contradictions = []
        cascade_event = None
        if cascade_triggering:
            cascade_event = _new_cascade_event()
            def _on_live_for_retract(dep):
                _write_cascade_marker(conn, dep["id"], cascade_event,
                                       node_id, "retract", now)
                tainted.append({
                    "id": dep["id"],
                    "type": dep["type"],
                    "claim": dep["claim"],
                })

            # Walk from the retracted node (direct dependents with
            # live_only=False, then the walker; #3542, #4727).
            core._walk_cascade_from_root(conn, node_id,
                                         on_live_node=_on_live_for_retract)

            # Cascade to contradiction nodes that have the retracted node as a
            # contradicting side (issue #229): mark each affected contradiction
            # with the SAME cascade_event so dream-fairy-2 reviews whether the
            # contradiction itself is still valid (the retracted side was never
            # valid; if the other side stands alone now, the contradiction may
            # itself need supersede / explicit close).
            affected_ct_ids = _affected_contradiction_ids(conn, node_id)
            for ct_id in affected_ct_ids:
                ct = conn.execute(
                    "SELECT id, type, claim, status, metadata FROM nodes WHERE id = ? AND is_current = 1",
                    (ct_id,),
                ).fetchone()
                if not ct:
                    continue
                _write_cascade_marker(conn, ct_id, cascade_event,
                                       node_id, "retract", now)
                tainted_contradictions.append({
                    "id": ct_id,
                    "type": "contradiction",
                    "claim": ct["claim"],
                    "status": ct["status"],
                })
                core._log_edit(conn, "tainted", ct_id, "contradiction",
                          {"tainted_by": node_id, "cascade_via": "contradicts_edge"})

        # §2.3 Zero-support detection: after cascade settles, check cs/ls
        # nodes that lost or regained a supporting edge (distinct from
        # tainted — audit signal, not cascade). #2252 Stage 1.1 Part 2 adds
        # the restore side; see _detect_zero_support's docstring for why
        # this write-time check is a convenience and not the load-bearing
        # discharge (that's engram_lifecycle._reflect_impl, Part 1).
        support_lost_cs_ls, support_restored_cs_ls = _detect_zero_support(
            conn, node_id, tool="engram_retract",
            warnings_out=_replaced_blob_warnings)

        # Log retraction and taint events.
        # #2613 §3 change 3 / §5: the replacement decision is recorded HERE,
        # on the retraction event itself — not only as the (optional)
        # `retracts` edge below. This is what makes §9's invariant
        # ("checkable against the event log") true, and what lets §5's
        # frontier-summary root-read work: a cascade ROOT carries no
        # cascade_markers row (markers are written for affected DOWNSTREAM
        # nodes, never for the node whose retraction created the cascade),
        # so the decision has to live somewhere a node ALWAYS has — the
        # event — for a later reader (or _cascade_dead_premise_detail) to
        # find it when this node is itself a dead premise.
        _retract_event_details = {"error_type": error_type, "reason": reason[:200]}
        if replacement_id:
            _retract_event_details["replacement_id"] = replacement_id
        if replacement_absent_because:
            _retract_event_details["replacement_absent_because"] = replacement_absent_because
        if replacement_absent_note:
            _retract_event_details["replacement_absent_note"] = replacement_absent_note
        core._log_edit(conn, "retracted", node_id, node["type"], _retract_event_details)
        for t in tainted:
            core._log_edit(conn, "tainted", t["id"], t["type"],
                      {"tainted_by": node_id})
        for rt in reopened_targets:
            core._log_edit(conn, "reopened", rt["id"], rt["type"],
                      {"reason": f"resolution {node_id} retracted"})

        # 3. Optionally record the replacement edge — purely relational
        # (#2612: the replacement node itself was already created by the
        # caller via its own canonical creation tool, and validated above).
        # Written on the same connection, in the retraction's own
        # transaction, so "retraction done, replacement edge missing" is not
        # a reachable partial state.
        if replacement_id:
            try:
                conn.execute(
                    "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'retracts', ?)",
                    (replacement_id, node_id, now),
                )
            except sqlite3.IntegrityError as _edge_exc:
                # #2613 §11 / Lei's root-cause rule (2026-09-07): a bare
                # `pass` here let a retraction COMMIT while its own event
                # (just logged above) reports a replacement whose edge was
                # never written — silent partial success, the exact shape
                # this contract exists to eliminate. Fail loud: roll back
                # the WHOLE retraction rather than accept a retraction whose
                # replacement_id names an edge that does not exist. Nothing
                # committed yet (conn.commit() is below this block), so the
                # rollback discards the status update, the event just
                # logged, and everything else in this call — an all-or-
                # nothing retraction, not a partial one.
                conn.rollback()
                return json.dumps({
                    "error": f"Failed to record the 'retracts' edge from "
                             f"'{replacement_id}' to '{node_id}': {_edge_exc}. "
                             f"The retraction was NOT applied — no state "
                             f"changed. (#2613 §11: a retraction that commits "
                             f"while its replacement edge silently fails to "
                             f"write is exactly the defect this refusal "
                             f"prevents.)",
                })

        conn.commit()

        result = {
            "status": "retracted",
            "node_id": node_id,
            "error_type": error_type,
            "reason": reason,
            "tainted_downstream": tainted,
            "tainted_count": len(tainted),
            "tainted_contradictions": tainted_contradictions,
            "tainted_contradiction_count": len(tainted_contradictions),
        }
        # Same as supersede's — see the note there. Retracting a marked node
        # is the other pre-frontier-verb resolution route.
        if resolved_own:
            result["resolved_own_markers"] = resolved_own
            result["resolved_own_marker_count"] = len(resolved_own)
        if initiation:
            result["initiation"] = initiation
        if initiation_gate:
            result["initiation_gate"] = initiation_gate
        if initiation_ref:
            result["initiation_ref"] = initiation_ref
        if support_lost_cs_ls:
            result["support_lost"] = support_lost_cs_ls
            result["support_lost_count"] = len(support_lost_cs_ls)
        if support_restored_cs_ls:
            result["support_restored"] = support_restored_cs_ls
            result["support_restored_count"] = len(support_restored_cs_ls)
        if reopened_targets:
            result["reopened_targets"] = reopened_targets
            result["reopened_count"] = len(reopened_targets)
        _ret_turned, _ret_unknown = _turned_and_unknown(conn, _retract_results, node_id)
        if _ret_turned:
            result["resolution_turned"] = _ret_turned
            result["resolution_turned_prompt"] = _turned_prompt(_ret_turned, node_id)
        if _ret_unknown:
            result["resolution_unknown_outcome"] = _ret_unknown
            result["resolution_unknown_prompt"] = _unknown_prompt(conn, _ret_unknown, node_id)
        if retracted_predictions:
            result["retracted_predictions"] = retracted_predictions
            result["retracted_predictions_count"] = len(retracted_predictions)
        if replacement_id:
            result["replacement_id"] = replacement_id
            # #3625: only WITH a replacement; read-only, keys absent at none.
            result.update(_bears_on_best_effort(
                _bears_on_hint_fields, conn, node_id, replacement_id))
        if _self_anchor_retracted:
            result["warning"] = (
                "Retracted node was the agent's self-anchor (is_self=True). "
                "The graph now has zero current self-anchors. "
                "engram_link_about default-targeting, focus='self' emergence-scan, "
                "and trust_tier='self' assignment are broken until a new person node "
                "is created with is_self=True (or an existing one is promoted)."
            )
        if _replaced_blob_warnings:
            # #3413: the retract response's one warning field is the singular
            # `warning` string (set above only for a self-anchor); extend it
            # rather than inventing a key.
            result["warning"] = "\n".join(
                ([result["warning"]] if result.get("warning") else [])
                + _replaced_blob_warnings
            )

        # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
        # alpha #2574 WS5: see engram_revision.py's _supersede_impl site
        # (above, this file) for the full protection/outcome-recording
        # rationale (identical shape here).
        _site = "server.engram_retract"
        try:
            _had_emitter = Emitter.get() is not None
            _uid = emit_if_initialized(
                event_type="engram.tool.engram_call",
                level=1,
                data={
                    "tool_name": "engram_retract",
                    "target_id": node_id,
                    "action_type": "retract",
                    "result_status": "retracted",
                    "result_node_id": replacement_id or None,
                },
                site="server.engram_retract",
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

        # #5111 — the retract has committed; refresh the derived registry so
        # a retracted principle stops firing immediately rather than at the
        # next unrelated rebuild or server start.
        _refresh_principle_triggers_after_revision(result)
        return json.dumps(result)
    finally:
        conn.close()
