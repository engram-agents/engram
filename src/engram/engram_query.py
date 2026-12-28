"""Family C — query / recall / surface / pattern cluster.

Extracted from server.py in #872 wave 8.

HOUSE RULES (identical to engram_core.py contract):
  - Shared state ONLY via ``import engram_core as core`` + call-time ``core.X``.
  - No ``from engram_core import`` (Rule A of the seam gate).
  - No module-level assignment of any of the 14 MUTABLE_NAMES from engram_core
    (Rule B of the seam gate).
  - Stateless module: no mutable global state beyond constants.
  - No import of server.py (acyclic: family modules must not import server).

Module/tool name collision: the @mcp.tool ``engram_query`` lives in server.py;
importing this module as a bare name would shadow that tool function at delegation
time.  Caller (server.py) uses the alias form::

    import engram_query as _query_mod

See PR #920 decision log for the corrected _pattern_* attribution (moved here
with _query_pattern_impl, not to family H).
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import logging
import math
import os
import re
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import engram_core as core
import engram_restamp
import engram_moment_cursor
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
# C-local constants (inspect view helpers)
# ---------------------------------------------------------------------------

# Type aliases for engram_query — allow shorthands and un-suffixed names that
# agents commonly pass (e.g. "observation" instead of "observation_factual").
_TYPE_ALIASES: dict[str, str] = {
    "observation": "observation_factual",
    "ob": "observation_factual",
}

# Edge relations that carry logical/epistemic weight — shown with full
# recall_summary in the recall view.
_LOGICAL_SUBSTRATE_RELATIONS = frozenset({
    "derives_from",
    "acknowledged_derives_from",  # #2357: cascade-frontier acknowledgement
                     # edge — same dependency tier and provenance weight as
                     # derives_from, classified alongside it.
    "supported_by",
    "predicted_by",  # #2252 W6: prediction pairing edge, split out of
                     # supported_by — same dependency tier, same
                     # logical/epistemic weight, so classified alongside it.
    "supersedes",
    "contradicts",
    "acknowledged_contradicts",  # #4075: a contradiction's side edge to a superseded
                     # side's live successor — same weight as `contradicts`.
    "resolves",
    "retracts",
    "exemplifies",
    "subtask_of",
    "tensions",
})

# Edge relations that supply context/reference only — shown with keywords only
# in the recall view.
_CONTEXTUAL_RELATIONS = frozenset({
    "cites",
    "about",
    "serves",
})

# For recall view: cap per-group size to avoid response bloat when a popular
# node has hundreds of dependents. Applied to each group independently.
_INSPECT_RECALL_GROUP_CAP = 10


# ---------------------------------------------------------------------------
# engram_list — compact-triage display caps
# ---------------------------------------------------------------------------
# Both are DISPLAY-ONLY bounds applied by _list_impl's default compact-triage
# branch; neither validates or rejects anything on write. Public (no leading
# underscore) so tests can import them instead of re-hardcoding the numbers.

# Display truncation for a populated recall_summary in the compact triage
# shape. Independent of the write-path validators — RECALL_SUMMARY_HARD_CAP
# (200, tools/recall_summary_validator.py, batch path only) and
# RECALL_SUMMARY_HARD_REJECT_AT (280, engram_core._validate_recall_fields, node
# creation); its equality with the former is a numeric coincidence, not a
# dependency. So a 201-279-char summary is ordinary and the truncation below is
# a real branch, not defense-in-depth against a hypothetical bypass.
LIST_CLAIM_SUMMARY_DISPLAY_CAP = 200

# Display truncation for the raw `claim` fallback, used only for legacy nodes
# that have no recall_summary yet.
LIST_CLAIM_FALLBACK_DISPLAY_CAP = 130


# ---------------------------------------------------------------------------
# Pattern cluster — corrected attribution from #920 decision log.
# Inventory attributed these to family H; unbounded grep in wave 7 showed all
# 7 _pattern_* functions are consumed exclusively by _query_pattern_impl
# (family C).  They ride wave 8 with their consumer.
# ---------------------------------------------------------------------------

PATTERN_QUERY_PRESETS: dict[str, dict[str, float | int]] = {
    # "balanced" cosine_threshold v4-calibrated 2026-05-09.
    # high_precision / high_recall: ±0.10 symmetric deltas off balanced cosine,
    # set 2026-05-11 by principled-delta rationale rather than full pattern-
    # specific calibration study (see active-work/query-pattern-preset-rationale-
    # 2026-05-11.md for the full argument). v4 study showed useful similarity
    # range is 0.45–0.65 — anything above 0.65 misses real corroborations;
    # anything below 0.45 admits false positives. Symmetric ±0.10 brackets
    # balanced (0.55) at both ends of that empirically-validated range.
    # Pattern-specific telemetry remains the right calibration path long-term
    # per the KnowQL-inspired design; these values are the "what would a careful
    # reader pick given the v4 data and no pattern-specific telemetry yet" answer.
    # Whether to make this dict config-loadable (Tier 2 in issue #76's tier
    # model) vs leave hardcoded (Tier 3) is the open design question — for
    # now the dict stays here, values calibrated against v4 evidence.
    #
    # recent_window_days (#3154) is read ONLY by cornerstone_candidate: the window
    # (in days) over which citations gained count toward its ranking. Same
    # tighter/looser bracketing as the other knobs: 30 / 60 / 120.
    "high_precision": {"cosine_threshold": 0.65, "top_k": 5,  "min_confidence": 0.70,
                       "recent_window_days": 30},
    "balanced":       {"cosine_threshold": 0.55, "top_k": 15, "min_confidence": 0.50,
                       "recent_window_days": 60},
    "high_recall":    {"cosine_threshold": 0.45, "top_k": 30, "min_confidence": 0.00,
                       "recent_window_days": 120},
}


def _pattern_telemetry_log(pattern_name: str, preset: str,
                            args: dict, candidates: list[dict]) -> None:
    """Append one entry per call to enable empirical preset calibration.

    The schema mirrors the KnowQL-inspired design's calibration plan: (pattern_name, args,
    candidate_id, score, agent_action) tuples. agent_action is filled
    later out-of-band when the agent acts on a candidate; this hook only
    captures the surfacing event.

    Best-effort: telemetry failures must never block a pattern call.
    """
    try:
        path = Path(core.DATA_DIR) / "pattern_query_telemetry.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pattern_name": pattern_name,
            "preset": preset,
            "args": args,
            "candidate_count": len(candidates),
            "candidate_ids": [c.get("id") for c in candidates],
            "scores": [c.get("score") for c in candidates],
        }
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


_ACK_TARGETS_SQL = (
    "SELECT target_id FROM edges WHERE source_id = ? "
    "AND relation = 'acknowledged_contradicts' ORDER BY target_id"
)
_NODE_IS_CURRENT_SQL = "SELECT is_current FROM nodes WHERE id = ?"
_ACK_CHAIN_HOP_CAP = 64


def _side_stands_in_by_acknowledgement(conn, ct_id: str, side_id: str) -> bool:
    """True when `ct_id` has an `acknowledged_contradicts` edge to a CURRENT node that revises
    `side_id`: `side_id` is reached from that node down `supersedes` / `retracts` edges
    (`new --supersedes--> old`, `replacement --retracts--> old`), any number of hops. The walk
    reads the chain through `core.dag_edge_set` (provenance-inclusive: the chain IS the
    subject), with a visited set and a hop cap."""
    for (target,) in conn.execute(_ACK_TARGETS_SQL, (ct_id,)).fetchall():
        live = conn.execute(_NODE_IS_CURRENT_SQL, (target,)).fetchone()
        if live is None or live[0] != 1:
            continue
        seen, frontier = {target}, [target]
        for _ in range(_ACK_CHAIN_HOP_CAP):
            nxt = []
            for cur in frontier:
                for _src, old, _rel in core.dag_edge_set(
                    conn, ("supersedes", "retracts"), live_only=False, source_id=cur
                ):
                    if old == side_id:
                        return True
                    if old not in seen:
                        seen.add(old)
                        nxt.append(old)
            if not nxt:
                break
            frontier = nxt
    return False


def _pattern_contradiction_obsolescence_ready(
    conn, preset_params: dict, **_filters
) -> list[dict]:
    """Unsettled (active or partially_resolved) contradictions where one side is retracted/superseded.

    A contradiction with one side already obsolete is resolution-by-
    obsolescence ready: the agent can write a derivation citing the
    obsolescence event as the resolution mechanism. This is mechanical
    (no embeddings) — the ranking is by how unambiguous the obsolescence
    signal is.

    Score: 1.0 if exactly one side is non-current AND the contradiction
    is still unsettled (active/partially_resolved); 0.5 if both sides are non-current (likely
    already moot but the contradiction node wasn't resolved); 0.0 if
    neither side is obsolete (returned only at high_recall).

    Returns: list of {id, claim, side_a, side_b, side_a_status,
    side_b_status, score, suggested_action}.
    """
    threshold = float(preset_params.get("cosine_threshold", 0.50))
    top_k = int(preset_params.get("top_k", 15))

    # Unsettled set (active + partially_resolved), shared with reflect (#3355);
    # NOT the narrower "open" set of core._open_contradiction_ids.
    contradictions = conn.execute(
        "SELECT id, claim, status FROM nodes "
        "WHERE type='contradiction' AND is_current=1 "
        f"AND status IN ({core._unsettled_contradiction_status_sql()}) "
        "ORDER BY id DESC",
        core.UNSETTLED_CONTRADICTION_STATUSES,
    ).fetchall()

    candidates: list[dict] = []
    for ct_id, ct_claim, ct_status in contradictions:
        sides = conn.execute(
            "SELECT target_id FROM edges WHERE source_id=? AND relation='contradicts'",
            (ct_id,),
        ).fetchall()
        if len(sides) != 2:
            continue
        side_a_id, side_b_id = sides[0][0], sides[1][0]
        side_a = conn.execute(
            "SELECT id, claim, is_current, status FROM nodes WHERE id=?",
            (side_a_id,),
        ).fetchone()
        side_b = conn.execute(
            "SELECT id, claim, is_current, status FROM nodes WHERE id=?",
            (side_b_id,),
        ).fetchone()
        if not side_a or not side_b:
            continue

        # #4075: a side superseded (or retracted with a replacement) and then ACKNOWLEDGED has its
        # live successor recorded as `ct --acknowledged_contradicts--> successor`. That successor
        # stands in for the side, so the side is not obsolete for this scan: the contradiction is
        # not "ripe for resolution by obsolescence", it is a live disagreement again.
        a_obsolete = side_a[2] == 0 and not _side_stands_in_by_acknowledgement(conn, ct_id, side_a_id)
        b_obsolete = side_b[2] == 0 and not _side_stands_in_by_acknowledgement(conn, ct_id, side_b_id)
        if a_obsolete and not b_obsolete:
            score = 1.0
            obsolete_side, surviving_side = "a", "b"
        elif b_obsolete and not a_obsolete:
            score = 1.0
            obsolete_side, surviving_side = "b", "a"
        elif a_obsolete and b_obsolete:
            score = 0.5
            obsolete_side, surviving_side = "both", None
        else:
            score = 0.0
            obsolete_side, surviving_side = None, None

        if score < threshold:
            continue

        candidates.append({
            "id": ct_id,
            "claim": (ct_claim[:160] + "...") if ct_claim and len(ct_claim) > 160 else ct_claim,
            "score": score,
            "side_a": {"id": side_a[0], "is_current": bool(side_a[2]), "status": side_a[3]},
            "side_b": {"id": side_b[0], "is_current": bool(side_b[2]), "status": side_b[3]},
            "obsolete_side": obsolete_side,
            "surviving_side": surviving_side,
            "suggested_action": (
                f"Resolve via engram_resolve({ct_id}, claim='Resolution-by-obsolescence: "
                f"side {obsolete_side} is no longer current.', supporting_ids='{side_a[0] if surviving_side == 'a' else side_b[0]}', ...)"
                if surviving_side else
                "Both sides obsolete — write resolution citing both obsolescence events."
            ),
        })

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:top_k]


def _open_question_rows(conn) -> list:
    """(id, claim) of the questions `open_question_answerable` searches from, in its order."""
    # #1860: widened from status='open' alone -- a partially_resolved question
    # already has some evidence landed, making it the MOST likely to have a
    # derivation chain nearby, not less. The prior open-only filter silently
    # admitted a near-empty candidate set on graphs where most live questions
    # sit at partially_resolved, and the fairy reported that as "clean" rather
    # than "out of scope" -- see #1860 for the false-completeness failure mode.
    return conn.execute(
        "SELECT id, claim FROM nodes "
        "WHERE type='question' AND is_current=1 "
        "AND status IN ('open', 'partially_resolved') "
        "ORDER BY id DESC LIMIT 200"
    ).fetchall()


def _pattern_open_question_answerable(
    conn, preset_params: dict, **_filters
) -> list[dict]:
    """Open questions with a derivation chain nearby that may resolve them.

    For each open question, semantic-search for derivations whose claim is
    similar to the question's content. Threshold by cosine_threshold and
    rank by best-match similarity. Only questions that have at least one
    candidate derivation above threshold survive.

    Returns: list of {id, claim, score, candidate_resolution, alternates,
    suggested_action}.
    """
    threshold = float(preset_params.get("cosine_threshold", 0.50))
    top_k = int(preset_params.get("top_k", 15))
    min_conf = float(preset_params.get("min_confidence", 0.0))

    questions = _open_question_rows(conn)

    candidates: list[dict] = []
    for q_id, q_claim in questions:
        if not q_claim:
            continue
        # top_k=5 here is intentionally narrower than DEDUP_TOP_K — this is a
        # per-question inner lookup over up to N questions; we want the few
        # best derivation candidates per question, not the dedup-pool size.
        matches = core._semantic_search(
            conn, q_claim, top_k=5,
            min_similarity=threshold,
            type_filter={"derivation"},
            importance_threshold=0.0,
        )
        # min_confidence is a CB-only predicate (#2252 stage 1.7): ask "is
        # this claim-bearing" before applying the threshold, rather than
        # letting absent-confidence collapse to zero. NCB nodes and CB
        # nodes with a NULL confidence always pass.
        filtered_matches = []
        for m in matches:
            is_cb = core._is_claim_bearing(m.get("type"))
            conf = m.get("confidence")
            if is_cb and conf is not None and conf < min_conf:
                continue  # drop: claim-bearing and genuinely below threshold
            filtered_matches.append(m)
        matches = filtered_matches
        if not matches:
            continue
        best = matches[0]
        candidates.append({
            "id": q_id,
            "claim": (q_claim[:160] + "...") if len(q_claim) > 160 else q_claim,
            "score": best["similarity"],
            "candidate_resolution": {
                "id": best["id"],
                "claim": (best["claim"][:160] + "...") if best["claim"] and len(best["claim"]) > 160 else best["claim"],
                "confidence": best["confidence"],
            },
            # NOTE: alternates/candidate_resolution/suggested_action are discarded by
            # _build_tiered_results; they survive only in _pattern_telemetry_log (see #366).
            "alternates": [
                {"id": m["id"], "similarity": m["similarity"]}
                for m in matches[1:]
            ],
            "suggested_action": (
                f"Inspect {best['id']} and consider engram_resolve({q_id}, "
                f"claim=..., supporting_ids='{best['id']}', ...) if it answers the question."
            ),
        })

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:top_k]


# Category-3 protection-channel floor (forum #275). recall_count / inflation_gap
# is ONE observation port on an N-channel protection system: a node can be kept
# live by a tripwire fire, an auto-load/external-doc citation, or edge-traversal
# reads — none of which move importance_score, so the inflation gap grows
# unbounded and the scan false-alarms forever on protected-but-not-deliberately-
# recalled nodes (forum #275). The fix flags erosion only when a node has NO visible
# protection channel. The edge-degree floor below is calibration-tunable (the
# spec's open question q1); >=2 is the v1 proposal, raise per empirical signal.
_PROTECTION_EDGE_DEGREE_FLOOR = 2


# A node id cited in prose: two lowercase letters, "_", digits, taken whole. It
# may not continue a longer token (a letter or digit, with or without one "_",
# directly before it), so Markdown underscore emphasis still counts. Not
# engram_ids.NODE_ID_RE: its word boundaries miss an id followed by a letter or
# underscore, or wrapped in underscores.
_CITED_NODE_ID = re.compile(r"(?<![A-Za-z0-9])(?<![A-Za-z0-9]_)[a-z]{2}_[0-9]+")


def _skills_root() -> Path:
    """The plugin's skill files: `$CLAUDE_PLUGIN_ROOT/skills` when that is a directory, else `skills/` beside this
    module (the plugin root when installed, `src/engram` in a source checkout). The second holds in the engramd
    owner, whose service environment does not set the variable."""
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
    if plugin_root and (Path(plugin_root) / "skills").is_dir():
        return Path(plugin_root) / "skills"
    return Path(__file__).resolve().parent / "skills"


def _load_protection_surfaces() -> tuple[set[str], set[str]]:
    """Read the auto-load / external-doc protection surfaces ONCE per scan.

    Returns (cited_ids, registry_ids): the node ids cited in the read-time-load
    surfaces (warm-briefing.md, CLAUDE.md, skill files under the plugin bundle's
    skills/), matched as whole ids, and the set of principle ids registered in
    principle_triggers.json. Degrades gracefully — a missing file/dir contributes
    nothing rather than raising, matching principle_coverage's side-effect-free
    contract. Same surfaces engram_stats.principle_coverage consults, kept as a
    standalone read here so Category-3 does not depend on that block running.
    """
    doc_text_parts: list[str] = []
    try:
        wb = core.DATA_DIR / "warm-briefing.md"
        if wb.exists():
            doc_text_parts.append(wb.read_text(errors="replace"))
    except Exception:
        pass
    try:
        # Path is env-overridable (ENGRAM_CLAUDE_MD_PATH) so tests can point at a
        # controlled surface instead of the host's real CLAUDE.md — the read is
        # otherwise non-hermetic. Production default is the real path.
        cm = Path(os.environ.get("ENGRAM_CLAUDE_MD_PATH") or (Path.home() / ".claude" / "CLAUDE.md"))
        if cm.exists():
            doc_text_parts.append(cm.read_text(errors="replace"))
    except Exception:
        pass
    try:
        skills_root = _skills_root()
        if skills_root.is_dir():
            for md in skills_root.rglob("*.md"):
                try:
                    doc_text_parts.append(md.read_text(errors="replace"))
                except Exception:
                    continue
    except Exception:
        pass

    registry_ids: set[str] = set()
    try:
        with open(core.PRINCIPLE_TRIGGERS_PATH, "r") as f:
            _reg = json.load(f)
        # registry values are LISTS of entries (a dual-role trigger gets one
        # entry per principle); tolerate an old-shape single dict too.
        for _raw in _reg.values():
            _entries = _raw if isinstance(_raw, list) else [_raw]
            for _e in _entries:
                _pid = _e.get("principle_id")
                if _pid:
                    registry_ids.add(_pid)
    except (FileNotFoundError, json.JSONDecodeError, AttributeError, TypeError):
        pass

    # Newline join: an id ending one file must not fuse with the next file.
    return set(_CITED_NODE_ID.findall("\n".join(doc_text_parts))), registry_ids


def _visible_protection_channels(
    conn, node_id: str, meta: dict, cited_ids: set[str], registry_ids: set[str]
) -> list[str]:
    """Which protection channels keep this node live, if any (forum #275).

    A node is protected — and so NOT a genuine erosion candidate — if it is
    reachable via any channel other than deliberate recall. Checks run
    cheapest-first and short-circuit: the caller only needs "any channel
    present", so the expensive edge queries are skipped once a cheap channel
    hits. Returns the channels found (possibly one, since we short-circuit) —
    an empty list means no visible protection.

    Channels:
      - situation_pattern: a cognitive-tripwire keyword-match on the node's own
        metadata OR on a lesson it exemplifies. The node->owning-lesson traversal
        is load-bearing: a lesson's tripwire lives on the *lesson*, while an
        exemplar observation scanned separately would look unprotected without
        it — the exact tripwire-protected-lesson miss forum #275 documents.
      - doc_cited: the node id is cited, as a whole id, in an auto-load surface
        (warm-briefing, CLAUDE.md, skill files) or is in the principle_triggers
        registry — read-time load-protected.
      - edge_degree: live in+out edge-degree (to/from non-retracted nodes) at or
        above the floor — traversal-reachable via get_subgraph / derivation chains.
    """
    # Channel 1a — own situation_pattern (free).
    if meta.get("situation_pattern"):
        return ["situation_pattern"]

    # Channel 2 — auto-load / external-doc citation (in-memory, cheap).
    if node_id in registry_ids or node_id in cited_ids:
        return ["doc_cited"]

    # Channel 1b — owning-lesson situation_pattern (node -> lesson via
    # `exemplifies`; source=exemplar, target=lesson). One query, only reached
    # when the cheap channels miss.
    lesson_rows = conn.execute(
        "SELECT n.metadata FROM edges e JOIN nodes n ON n.id = e.target_id "
        "WHERE e.source_id = ? AND e.relation = 'exemplifies' "
        "AND n.is_current = 1 AND n.status != 'retracted'",
        (node_id,),
    ).fetchall()
    for (lmeta_json,) in lesson_rows:
        lmeta = core._metadata_dict(lmeta_json)
        if lmeta.get("situation_pattern"):
            return ["situation_pattern"]

    # Channel 3 — live edge-degree (traversal-reachable). Counts edges in either
    # direction whose OTHER endpoint is a live (non-retracted, current) node.
    degree = conn.execute(
        "SELECT COUNT(*) FROM edges e JOIN nodes n "
        "ON n.id = CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END "
        "WHERE (e.source_id = ? OR e.target_id = ?) "
        "AND n.is_current = 1 AND n.status != 'retracted'",
        (node_id, node_id, node_id),
    ).fetchone()[0]
    if degree >= _PROTECTION_EDGE_DEGREE_FLOOR:
        return ["edge_degree"]

    return []


# Category-3 pool (addresses #5316). Types that can never be a finding, and, per
# type, the statuses that close a node. A status not listed here (NULL included)
# counts as open, so an unknown status is returned rather than hidden.
# Open on purpose: a supported conjecture is a standing claim that can go stale
# like a derivation; an inconclusive one and anything partially_resolved are
# still unsettled. A paused goal is excluded too: its status stays open and the
# pause is metadata.lifecycle_state.
_STALE_EXCLUDED_TYPES = ("cornerstone", "feeling_report", "definition", "axiom")
_STALE_CLOSED_STATUSES: dict[str, tuple[str, ...]] = {
    "task": ("done",),
    "question": ("resolved",),
    "contradiction": ("resolved",),
    "prediction": ("confirmed", "partially_confirmed", "refuted",
                   "partially_refuted"),
    "conjecture": ("refuted",),
    "goal": ("achieved", "abandoned"),
    "goal_tension": ("resolved",),
}


def _pattern_stale_load_bearing(
    conn, preset_params: dict, **_filters
) -> list[dict]:
    """High-importance, low-recall live nodes — re-engagement candidates.

    Heuristic score: inflation_gap = importance_base * decay_base^current_turn
    - importance_score. This measures how far behind the decay curve a node is
    — i.e., how long since it was last recalled. Nodes with a large gap were
    once important (high base) and haven't been re-recalled in many turns.

    Every current node above the importance floor is ranked by gap, except
    the types in _STALE_EXCLUDED_TYPES, nodes closed per
    _STALE_CLOSED_STATUSES and paused goals (metadata.lifecycle_state).

    Type share: no type takes more than ceil(top_k / 3) places while a node of
    another type is waiting. Places the shares leave empty are filled with the
    best remaining candidates of any type.

    Protection-channel floor (forum #275): a high-gap node is only a genuine
    erosion candidate if it has NO visible protection channel
    (_visible_protection_channels). A node kept live by a tripwire, a doc
    citation, or edge-traversal has a large gap for a benign reason — its
    importance_score never inflated because those channels don't count as
    deliberate recall — so flagging it is a false alarm (forum #275). Protected
    nodes take no place, and only nodes about to take one are checked.

    Returns: list of {id, type, claim, score, importance_base, inflation_gap,
    recall_count, suggested_action}, by score descending, then id.
    """
    top_k = int(preset_params.get("top_k", 15))
    share = math.ceil(top_k / 3)
    importance_floor = 0.7  # gates on importance_base (time-invariant)

    mem = core._get_memory_config()
    current_turn = mem.get("current_turn", 0)
    decay_base = mem.get("decay_base", 1.014)

    # Read the protection surfaces once for the whole scan (not per candidate).
    cited_ids, registry_ids = _load_protection_surfaces()

    sql = (
        "SELECT id, type, claim, importance_base, importance_score, recall_count, "
        "metadata, predicted_event "
        "FROM nodes "
        "WHERE is_current=1 "
        f"AND type NOT IN ({','.join('?' * len(_STALE_EXCLUDED_TYPES))}) "
        "AND COALESCE(importance_base, 0) > ? "
    )
    args: list = [*_STALE_EXCLUDED_TYPES, importance_floor]
    for ntype, statuses in _STALE_CLOSED_STATUSES.items():
        # COALESCE: a bare `status IN (...)` is NULL for a NULL status, and
        # NOT NULL would drop the row.
        marks = ",".join("?" * len(statuses))
        sql += f"AND NOT (type = ? AND COALESCE(status, '') IN ({marks})) "
        args += [ntype, *statuses]

    ranked = []
    for row in conn.execute(sql, args).fetchall():
        # engram_deactivate_goal leaves status alone; the pause is in metadata.
        if (row[1] == "goal"
                and core._metadata_dict(row[6]).get("lifecycle_state") == "paused"):
            continue
        imp_base = row[3] or 0.0
        imp_score = row[4] or imp_base  # if never recalled, score equals base
        gap = imp_base * (decay_base ** current_turn) - imp_score
        ranked.append((round(gap, 3), row[0], row))
    ranked.sort(key=lambda r: (-r[0], r[1]))

    def unprotected(row) -> bool:
        meta = core._metadata_dict(row[6])
        return not _visible_protection_channels(
            conn, row[0], meta, cited_ids, registry_ids)

    selected: list = []
    taken: dict[str, int] = {}
    waiting: list = []  # over their type's share; protection not yet checked
    for entry in ranked:
        if len(selected) >= top_k:
            break
        row = entry[2]
        if taken.get(row[1], 0) >= share:
            waiting.append(entry)
        elif unprotected(row):
            selected.append(entry)
            taken[row[1]] = taken.get(row[1], 0) + 1
    for entry in waiting:
        if len(selected) >= top_k:
            break
        if unprotected(entry[2]):
            selected.append(entry)
    selected.sort(key=lambda r: (-r[0], r[1]))

    candidates: list[dict] = []
    for score, nid, row in selected:
        _, ntype, claim, imp_base, _, recalls, _, predicted_event = row
        # A prediction keeps its text in predicted_event (claim is NULL, #2328/#4793).
        claim = _tier1_fallback_text(
            {"type": ntype, "claim": claim, "predicted_event": predicted_event}
        ) or claim
        candidates.append({
            "id": nid,
            "type": ntype,
            "claim": (claim[:160] + "...") if claim and len(claim) > 160 else claim,
            "score": score,
            "importance_base": round(imp_base or 0.0, 3),
            "inflation_gap": score,
            "recall_count": recalls or 0,
            "suggested_action": (
                f"Re-engage with {nid} (engram_inspect) or supersede if outdated. "
                f"High importance_base + large inflation gap suggests load-bearing-but-cold."
            ),
        })

    return candidates


# Outgoing-anchor rule of _pattern_cornerstone_candidate (#3912, #4194, #3806):
# a candidate whose OWN edge, with one of these relations, points at a current
# node of one of these types is already anchored to an identity pattern.
ANCHOR_OUT_RELATIONS = ("about", "serves", "exemplifies", "instantiates")
ANCHOR_TARGET_TYPES = ("cornerstone", "lesson", "axiom")


def _pattern_cornerstone_candidate(
    conn, preset_params: dict, **_filters
) -> list[dict]:
    """Observations/derivations being cited NOW that may warrant cornerstone anchoring.

    Candidate pool is **observations and derivations only** — emergent-practice
    nodes whose load-bearing role has accumulated through use. Axioms, goals,
    and definitions are categorically excluded: they are fundamental *by type*
    (declared at creation), so their high type-anchored importance_base is not
    an emergence signal — nominating them was the #180 false-positive. See
    the engram-* skills / MCP docstrings for the axiom/goal/cornerstone semantic distinctions.

    What is measured (#3154): **citations gained inside a recent window**
    (`recent_window_days` from the preset: 30 / 60 / 120), not lifetime
    citations. The earlier score, importance_base x (1 + lifetime_cites/10),
    was age-biased twice over: importance_base saturates (hundreds of nodes tie
    at the same value, so a `LIMIT` on it kept whatever came first in storage
    order, i.e. the oldest nodes), and with importance_base flat the score
    reduced to lifetime citations, i.e. node age. Measured on a real graph, all
    of the top 15 came from the oldest month and the dream-fairy category-4
    scan returned the same set on every draw. Ranking by recent gain keeps an
    old node **only if it is still being cited**; age itself is not penalised.

    Counts are of DISTINCT, CURRENT citing sources ("claims resting on this
    node now"): one source citing the same target by several relations counts
    once, and a retracted/superseded citer (`is_current=0`) no longer rests on
    anything, so it is not counted (its successor, if any, counts via its own
    edge). `recent` counts a source if any of its qualifying edges falls inside
    the window.

    Gate: `recent >= min_recent_citations` (3). Lifetime citations are no
    longer a gate. There is no pre-cap: eligibility and counts are computed in
    one SQL aggregate over all eligible nodes.
    Order (deterministic): recent DESC, lifetime DESC, created_at DESC, id ASC.
    `score` is the recent count (kept for consumers).

    A node already anchored to an existing identity pattern is excluded
    outright, not merely down-scored, in EITHER direction (#1913, #3912,
    #4194):
      - incoming: any edge whose source is a current cornerstone (e.g. a
        cornerstone's own `supported_by` edge to its supporting evidence),
        whatever the relation;
      - outgoing: the candidate's OWN edge, with relation in
        ANCHOR_OUT_RELATIONS (about / serves / exemplifies / instantiates),
        whose target is a current node of type in ANCHOR_TARGET_TYPES
        (cornerstone / lesson / axiom).
    Such a node is evidence *for* an existing pattern, not itself a candidate
    for a new one, and counting the anchoring edge toward its own citation
    count would double-count the very relationship that disqualifies it.
    An outgoing citation edge (`derives_from` / `cites` / `supported_by`) from
    the candidate to a cornerstone is deliberately NOT an anchor and does not
    exclude: resting on a pattern is not membership in it; only
    ANCHOR_OUT_RELATIONS anchor.

    The recency comparison is done on SQLite `datetime()` of both sides, not on
    raw strings: `edges.created_at` is written as `...ffffff+00:00` in
    production but legacy/hand-written rows carry `Z` or a space separator, and
    a raw text compare against an ISO `T` cutoff misorders those. An
    unparseable timestamp yields NULL, which is never >= cutoff (not recent).

    Returns: list of {id, type, claim, score, importance_base,
    recent_citation_count, citation_count (lifetime), recall_count,
    suggested_action}.
    """
    top_k = int(preset_params.get("top_k", 15))
    min_recent_citations = 3  # below this, not being cited enough NOW to anchor
    window_days = float(preset_params.get("recent_window_days", 60))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()

    # One aggregate, no per-node queries. Counts are COUNT(DISTINCT source) over
    # current citing sources (the `src` join), so multi-relation duplicates and
    # retracted/superseded citers do not inflate them.
    #
    # Anchored exclusion (NOT EXISTS) is deliberately relation-agnostic: ANY
    # incoming edge from a current cornerstone disqualifies the candidate, not
    # just the supported_by/cites/derives_from relations the citation count
    # tallies. "Wired to a cornerstone" is what matters, not by which
    # relation — a future edge type sourced from a cornerstone should
    # disqualify too without needing this list updated in lockstep.
    #
    # The OUTGOING exclusion (#3912, #4194) is deliberately relation-SPECIFIC,
    # unlike the incoming one: an outgoing `tensions` or `cites` edge to a
    # cornerstone is disagreement or citation, not membership, so it must not
    # disqualify. ANCHOR_OUT_RELATIONS are the aboutness and exemplar/instance
    # relations the exemplar and lesson tools write. Lessons and axioms count
    # as targets alongside cornerstones: a node that exemplifies a lesson or
    # instantiates an axiom is evidence for an existing identity pattern, not
    # a candidate for a new one. The target must be current: an edge to a
    # superseded or retracted anchor anchors nothing.
    #
    # #2255 colleague-review fix: the relation set in the JOIN below is a THIRD,
    # deliberately distinct relation set from core.CITATION_SUPPORT_RELATIONS
    # ({derives_from, supported_by}) — do not unify the two. This is
    # cornerstone-candidate SCORING, not the uncited-observation check: it
    # includes 'cites', which CITATION_SUPPORT_RELATIONS excludes on purpose
    # (see that constant's own comment in engram_core.py). Unifying onto
    # CITATION_SUPPORT_RELATIONS would drop 'cites' from the count
    # entirely. Measured on two independent ENGRAM graphs, that removes
    # roughly two-thirds of it (63% and 67%) — so cornerstone-candidate
    # scoring would silently lose most of its citation signal and
    # min_recent_citations would filter a different population. Do not state
    # absolute edge counts here: they are install-specific (every ENGRAM
    # graph has a different edge population) and would be wrong for
    # every other reader — the two-graph agreement in direction is the
    # portable fact, not either graph's number.
    #
    # #2252 W6 design decision: `predicted_by` is DELIBERATELY EXCLUDED
    # from this tuple — do not add it back. Cornerstone candidacy asks
    # whether an observation is LOAD-BEARING: whether other CLAIMS rest
    # on it. Predictions are non-claim-bearing (#2252 Q1 FINAL). A
    # prediction attached to an observation is a tracker, not a
    # dependent claim, so it should never have counted as a load-bearing
    # citation. The pre-split behaviour — where the pairing edge's
    # `supported_by` name made it count here by accident, because it
    # shared a literal with the real citation relations — was the bug;
    # excluding `predicted_by` is the correction, not a regression.
    #
    # Known transient inconsistency, owned by W3: because the W6
    # migration is additive (old `supported_by` pairing edges are never
    # deleted, only paralleled with a new `predicted_by` edge), a
    # migrated pre-W6 prediction's stale `supported_by` edge STILL
    # counts toward its observation's citation counts here, while a
    # newly-minted post-W6 prediction (predicted_by only) does not.
    # This is a known artifact of the additive migration, not an
    # oversight — it resolves when W3 retires the stale `supported_by`
    # pairing edges.
    # Anchor lists are bound as named parameters, never interpolated as literals.
    anchor_params = {
        **{f"anchor_rel{i}": r for i, r in enumerate(ANCHOR_OUT_RELATIONS)},
        **{f"anchor_type{i}": t for i, t in enumerate(ANCHOR_TARGET_TYPES)},
    }
    anchor_rel_ph = ", ".join(f":anchor_rel{i}" for i in range(len(ANCHOR_OUT_RELATIONS)))
    anchor_type_ph = ", ".join(f":anchor_type{i}" for i in range(len(ANCHOR_TARGET_TYPES)))
    rows = conn.execute(
        "SELECT n.id, n.type, n.claim, n.importance_base, n.recall_count, "
        "       COUNT(DISTINCT e.source_id) AS lifetime_cites, "
        "       COUNT(DISTINCT CASE WHEN datetime(e.created_at) >= datetime(:cutoff) "
        "                           THEN e.source_id END) AS recent_cites "
        "FROM nodes n "
        "JOIN edges e ON e.target_id = n.id "
        "     AND e.relation IN ('supported_by', 'cites', 'derives_from') "
        "JOIN nodes src ON src.id = e.source_id AND src.is_current = 1 "
        "WHERE n.is_current=1 "
        "AND (n.type LIKE 'observation%' OR n.type = 'derivation') "
        "AND COALESCE(n.importance_base, 0) > 0.7 "
        "AND NOT EXISTS ("
        "    SELECT 1 FROM edges a JOIN nodes c ON a.source_id = c.id "
        "    WHERE a.target_id = n.id AND c.type='cornerstone' AND c.is_current=1"
        ") "
        "AND NOT EXISTS ("
        "    SELECT 1 FROM edges o JOIN nodes t ON o.target_id = t.id "
        "    WHERE o.source_id = n.id AND t.is_current = 1 "
        f"    AND o.relation IN ({anchor_rel_ph}) "
        f"    AND t.type IN ({anchor_type_ph})"
        ") "
        "GROUP BY n.id "
        "HAVING recent_cites >= :min_recent "
        "ORDER BY recent_cites DESC, lifetime_cites DESC, n.created_at DESC, n.id ASC "
        "LIMIT :top_k",
        {"cutoff": cutoff, "min_recent": min_recent_citations, "top_k": top_k,
         **anchor_params},
    ).fetchall()

    candidates: list[dict] = []
    for nid, ntype, claim, imp_base, recalls, lifetime_cites, recent_cites in rows:
        imp_base = imp_base or 0.0
        candidates.append({
            "id": nid,
            "type": ntype,
            "claim": (claim[:160] + "...") if claim and len(claim) > 160 else claim,
            "score": recent_cites,
            "importance_base": round(imp_base, 3),
            "recent_citation_count": recent_cites,
            "citation_count": lifetime_cites,
            "recall_count": recalls or 0,
            "suggested_action": (
                f"Consider engram_focus or engram_add_cornerstone for {nid} — "
                f"{recent_cites} distinct current citers in the last {window_days:g} days "
                f"({lifetime_cites} lifetime) suggest it's load-bearing now."
            ),
        })
    return candidates


def _pattern_tainted_still_valid(
    conn, preset_params: dict, **_filters
) -> list[dict]:
    """Tainted derivations whose substantive claim may still survive.

    A tainted derivation cited a node that was later retracted. The cascade
    flagged it tainted automatically — but the derivation's substantive
    claim may still hold under a corrected/superseded version of its
    premise. This pattern surfaces high-confidence tainted nodes for the
    agent to inspect and either re-derive cleanly or supersede with fresh
    citation.

    Score: the original confidence — high-confidence tainted derivations
    are most likely to have substance worth preserving.

    Returns: list of {id, type, claim, score, confidence, tainted_by,
    suggested_action}.
    """
    top_k = int(preset_params.get("top_k", 15))
    min_conf = float(preset_params.get("min_confidence", 0.0))

    # Taint lives in cascade_markers, not metadata (#2013/#2009 slice 1 —
    # the cascade machine). Pull every node with at least one pending
    # taint-severity marker: distinct node_id, joined to nodes for the
    # candidate fields.
    rows = conn.execute(
        "SELECT DISTINCT n.id, n.type, n.claim, n.confidence, n.predicted_event FROM nodes n "
        "JOIN cascade_markers cm ON cm.node_id = n.id "
        "WHERE n.is_current = 1 AND cm.status = 'pending' AND cm.root_op = 'retract'"
    ).fetchall()

    candidates: list[dict] = []
    for nid, ntype, claim, conf, predicted_event in rows:
        # A prediction keeps its text in predicted_event (claim is NULL, #2328/#4793).
        claim = _tier1_fallback_text(
            {"type": ntype, "claim": claim, "predicted_event": predicted_event}
        ) or claim
        # min_confidence is a CB-only predicate (#2252 Stage 1.7): ask "is
        # this claim-bearing" before applying the threshold, rather than
        # letting absent-confidence collapse to zero. NCB nodes and CB
        # nodes with a NULL confidence always pass. Carried across the
        # marker migration unchanged — the predicate is about which nodes
        # the threshold *applies to*, which is independent of where the
        # taint is stored.
        if core._is_claim_bearing(ntype) and conf is not None and conf < min_conf:
            continue  # drop: claim-bearing and genuinely below threshold
        conf = conf or 0  # display/score coercion, applied only after the filter decision
        tainted_by, _ = core._classify_pending_markers(conn, nid)
        candidates.append({
            "id": nid,
            "type": ntype,
            "claim": (claim[:160] + "...") if claim and len(claim) > 160 else claim,
            "score": round(conf, 3),
            "confidence": round(conf, 3),
            "tainted_by": tainted_by,
            "suggested_action": (
                f"Inspect {nid} and its tainted_by={tainted_by}: if the substantive "
                f"claim survives the retraction's correction, write a fresh derivation "
                f"and supersede; otherwise leave tainted."
            ),
        })

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:top_k]


def _recent_resolution_rows(conn) -> list:
    """(resolver_id, resolved_id, resolver claim) of the resolutions `recent_resolution_echo` searches from, in
    its order."""
    return conn.execute(
        "SELECT e.source_id, e.target_id, n.claim "
        "FROM edges e JOIN nodes n ON n.id = e.source_id "
        "WHERE e.relation='resolves' AND n.is_current=1 "
        "ORDER BY n.created_at DESC LIMIT 30"
    ).fetchall()


def _pattern_recent_resolution_echo(
    conn, preset_params: dict, **_filters
) -> list[dict]:
    """Recent resolutions whose logic may apply to similar still-open questions.

    Resolutions are derivations linked via 'resolves' edges to a target
    (typically a question). When a resolution lands, similar still-open
    questions may be resolvable by the same logical chain. This pattern
    semantic-searches for those echo candidates.

    Score: cosine similarity between the resolver's claim and each
    candidate question's claim.

    Returns: list of {id, claim, score, echo_resolution, suggested_action}.
    """
    threshold = float(preset_params.get("cosine_threshold", 0.50))
    top_k = int(preset_params.get("top_k", 15))

    recent_resolutions = _recent_resolution_rows(conn)

    candidates: list[dict] = []
    seen_questions: set[str] = set()
    for resolver_id, resolved_id, resolution_claim in recent_resolutions:
        if not resolution_claim:
            continue
        # top_k=5 here is intentionally narrower than DEDUP_TOP_K — per-resolution
        # inner lookup, want the few best question candidates per resolution.
        matches = core._semantic_search(
            conn, resolution_claim, top_k=5,
            min_similarity=threshold,
            type_filter={"question"},
            importance_threshold=0.0,
        )
        for m in matches:
            if m["id"] == resolved_id or m["id"] in seen_questions:
                continue
            row = conn.execute(
                "SELECT status FROM nodes WHERE id=?", (m["id"],)
            ).fetchone()
            # #1860: widened from == "open" -- same rationale as Category 1's
            # filter above _pattern_open_question_answerable: a
            # partially_resolved question already has evidence landed, so a
            # semantically-close recent resolution is a plausible echo for it
            # too, not just for fully-open questions.
            if not row or row[0] not in ("open", "partially_resolved"):
                continue
            seen_questions.add(m["id"])
            candidates.append({
                "id": m["id"],
                "claim": (m["claim"][:160] + "...") if m["claim"] and len(m["claim"]) > 160 else m["claim"],
                "score": m["similarity"],
                "echo_resolution": {
                    "resolver_id": resolver_id,
                    "originally_resolved": resolved_id,
                },
                "suggested_action": (
                    f"Inspect resolver {resolver_id} and consider whether the "
                    f"same logical chain applies: engram_resolve({m['id']}, ...)."
                ),
            })

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates[:top_k]


PATTERN_QUERY_REGISTRY: dict[str, callable] = {
    "contradiction_obsolescence_ready": _pattern_contradiction_obsolescence_ready,
    "open_question_answerable":          _pattern_open_question_answerable,
    "stale_load_bearing":                _pattern_stale_load_bearing,
    "cornerstone_candidate":             _pattern_cornerstone_candidate,
    "tainted_still_valid":               _pattern_tainted_still_valid,
    "recent_resolution_echo":            _pattern_recent_resolution_echo,
}


# #5438: what each pattern that embeds will ask the embedder for, in the body's order. The owner has no model, so it
# names these to its caller (`_pattern_texts`). Each list reads the rows through the helper its body reads them through.


def _texts_open_question_answerable(conn) -> list[str]:
    return [claim for _, claim in _open_question_rows(conn) if claim]


def _texts_recent_resolution_echo(conn) -> list[str]:
    return [claim for _, _, claim in _recent_resolution_rows(conn) if claim]


# #5438: inside the owner the calibration line waits until the owner knows the call is answered (the searches swallow
# the deadline's interrupt, so a body that will be refused can run to its end).
_HELD_TELEMETRY: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar(
    "engram_held_pattern_telemetry", default=None
)


@contextlib.contextmanager
def hold_pattern_telemetry(into: list):
    """Inside this block `_query_pattern_impl` appends the write of its calibration line to `into` instead of doing
    it; the caller runs the writes of a call it answers."""
    token = _HELD_TELEMETRY.set(into)
    try:
        yield
    finally:
        _HELD_TELEMETRY.reset(token)


# ---------------------------------------------------------------------------
# C-local helpers
# ---------------------------------------------------------------------------

def _get_min_queryable_importance(
    conn: sqlite3.Connection,
    tier2_threshold: Optional[float] = None,
) -> float:
    """Lowest importance_score among currently-queryable nodes.

    Used as the normalization anchor for the importance amplifier in the
    composite formula. Adapts to graph state — when the graph grows past
    tier_2_max_nodes, the tier-2 threshold rises and this helper rises
    with it, because the auto-surface (`_search_nodes` with the default
    apply_tier_floor=True) filters candidates by
    `importance_score >= tier2_threshold`. The "queryable" subset is
    bounded below by that filter; using the global graph min as the
    normalization anchor would over-amplify cornerstones once the floor
    moves up.

    #3058: engram_query now returns below-floor nodes too, but the anchor is
    deliberately kept at the floor, so two above-floor nodes keep the same
    relative order (same anchor, same score) for query and surface. Pool
    membership can still differ: below-floor FTS rows take FTS-cap slots,
    and a below-floor node has an importance amplifier smaller than any
    above-floor node but can outrank one on relevance.

    Returns 1.0 (no-op normalization) for an empty or degenerate graph
    rather than dividing by zero. The idx_nodes_importance index makes
    this O(log n).

    Callers that already have tier2_threshold in scope (e.g. _search_nodes)
    should pass it explicitly to avoid a redundant _get_tier_threshold
    round-trip.
    """
    if tier2_threshold is None:
        tier2_threshold = core._get_tier_threshold(conn, 2)
    row = conn.execute(
        "SELECT MIN(importance_score) FROM nodes "
        f"WHERE {core._searchable_where_sql()} AND importance_score > 0 "
        "  AND importance_score >= ?",
        (max(0.0, tier2_threshold),),
    ).fetchone()
    if row is None or row[0] is None or row[0] <= 0:
        return 1.0
    return row[0]


def _refresh_recall(conn: sqlite3.Connection, node_ids: list[str]):
    """Re-stamp recalled nodes with current turn's importance.

    The restamp formula lives in engram_restamp.restamp (shared with the
    prose-mention Stop hook, which passes count_recall=False); deliberate
    recall is the caller that also increments recall_count.
    """
    engram_restamp.restamp(
        conn, node_ids, count_recall=True, memory_config=core._get_memory_config()
    )
    conn.commit()


def _with_edge_metadata(entry: dict, raw) -> dict:
    """Add the edge's stored metadata to a rendered edge entry (#2772).

    Renders the WHOLE `edges.metadata` dict as stored, under the single key
    `edge_metadata` (stored keys are `reason`, `note`, ..., never the tool
    parameter names). The key is absent when the column is NULL, empty,
    invalid JSON or not a JSON object: `core._metadata_dict` reads all of
    those as {}, so nothing raw is ever rendered and nothing raises.
    Additive: no other key of `entry` is touched.
    """
    meta = core._metadata_dict(raw)
    if meta:
        entry["edge_metadata"] = meta
    return entry


def _get_neighbors(conn: sqlite3.Connection, node_id: str) -> list[dict]:
    """Get all edges involving a node, with the connected node's basic info."""
    edges = conn.execute(
        """
        SELECT e.relation, e.source_id, e.target_id, e.metadata AS edge_metadata,
               n.type as neighbor_type, n.claim as neighbor_claim,
               n.confidence as neighbor_confidence, n.is_current as neighbor_is_current,
               n.created_at as neighbor_created_at
        FROM edges e
        LEFT JOIN nodes n ON (
            CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END
        ) = n.id
        WHERE e.source_id = ? OR e.target_id = ?
    """,
        (node_id, node_id, node_id),
    ).fetchall()

    # Snapshot now once so every neighbor's humanized age is rendered against
    # a single clock reading (MECH-2 / the CLOCK-DRIFT-hygiene derivation).
    now = datetime.now(timezone.utc)
    result = []
    for e in edges:
        neighbor_id = e["target_id"] if e["source_id"] == node_id else e["source_id"]
        direction = "outgoing" if e["source_id"] == node_id else "incoming"
        neighbor_created_at = e["neighbor_created_at"]
        result.append(
            _with_edge_metadata(
                {
                    "relation": e["relation"],
                    "direction": direction,
                    "neighbor_id": neighbor_id,
                    "neighbor_type": e["neighbor_type"],
                    "neighbor_claim": e["neighbor_claim"],
                    "neighbor_confidence": e["neighbor_confidence"],
                    "neighbor_created_at": neighbor_created_at,
                    "neighbor_created_ago": core._humanized_ago(neighbor_created_at, now=now),
                },
                e["edge_metadata"],
            )
        )
    return result


def _get_neighbors_enriched(
    conn: sqlite3.Connection,
    node_id: str,
    include_superseded: bool = False,
) -> tuple[list[dict], int]:
    """Fetch 1-hop neighbors with recall_summary + recall_keywords columns.

    Returns (neighbors, filtered_count) where filtered_count is the number of
    non-current neighbors that were suppressed (useful for the
    truncated_superseded_count hint). When include_superseded=True, filtered_count
    is always 0.

    Each neighbor dict has keys:
        id, type, relation, direction, recall_summary, recall_keywords,
        importance_score, recall_count
    (recall_count and importance_score are used for capping downstream groups)
    """
    edges = conn.execute(
        """
        SELECT e.relation, e.source_id, e.target_id, e.metadata AS edge_metadata,
               n.type          AS neighbor_type,
               n.recall_summary   AS neighbor_recall_summary,
               n.recall_keywords  AS neighbor_recall_keywords,
               n.importance_score AS neighbor_importance_score,
               n.recall_count     AS neighbor_recall_count,
               n.is_current       AS neighbor_is_current
        FROM edges e
        LEFT JOIN nodes n ON (
            CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END
        ) = n.id
        WHERE e.source_id = ? OR e.target_id = ?
        """,
        (node_id, node_id, node_id),
    ).fetchall()

    result = []
    filtered_count = 0
    for e in edges:
        neighbor_id = e["target_id"] if e["source_id"] == node_id else e["source_id"]
        # Filter non-current neighbors unless include_superseded=True.
        # A NULL is_current (orphan edge with no matching node row) is treated as
        # current — the LEFT JOIN means the neighbor may be missing from nodes, but
        # we don't silently drop the edge in that case.
        neighbor_is_current = e["neighbor_is_current"]
        if not include_superseded and neighbor_is_current is not None and neighbor_is_current == 0:
            filtered_count += 1
            continue
        direction = "outgoing" if e["source_id"] == node_id else "incoming"
        kw_raw = e["neighbor_recall_keywords"]
        try:
            keywords = json.loads(kw_raw) if kw_raw else []
        except (json.JSONDecodeError, TypeError):
            keywords = []
        result.append(_with_edge_metadata({
            "id": neighbor_id,
            "type": e["neighbor_type"],
            "relation": e["relation"],
            "direction": direction,
            "recall_summary": e["neighbor_recall_summary"],
            "recall_keywords": keywords,
            "importance_score": e["neighbor_importance_score"],
            "recall_count": e["neighbor_recall_count"],
        }, e["edge_metadata"]))
    return result, filtered_count


def _build_inspect_recall_view(
    conn: sqlite3.Connection,
    node: dict,
    node_id: str,
    dream_mode: bool,
    warnings: Optional[dict],
    include_superseded: bool = False,
) -> dict:
    """Build the recall-view response for engram_inspect."""
    neighbors, filtered_superseded_count = _get_neighbors_enriched(
        conn, node_id, include_superseded=include_superseded
    )

    # Partition into logical vs contextual.
    logical: list[dict] = []
    contextual: list[dict] = []
    for nb in neighbors:
        rel = nb["relation"]
        if rel in _LOGICAL_SUBSTRATE_RELATIONS:
            logical.append(nb)
        elif rel in _CONTEXTUAL_RELATIONS:
            contextual.append(nb)
        else:
            # Unknown relation — treat as contextual to avoid silent loss.
            contextual.append(nb)

    # Sort logical neighbors into upstream / downstream / lateral.
    # Upstream: outgoing edges — the inspected node uses/cites/resolves/supersedes
    #   the neighbor (outgoing members of _UPSTREAM_OUTGOING, defined below --
    #   named here rather than re-enumerated, since the prior hand-listed
    #   enumeration went stale the moment predicted_by was added to the set
    #   without this comment being touched, #2252 W6; a specific line-count
    #   claim would only repeat the same mistake under a different name).
    # Downstream: incoming edges — the neighbor uses/cites/resolves/supersedes the
    #   inspected node (incoming versions of the same relations, including incoming
    #   subtask_of children).
    # Lateral: contradicts (both dirs), tensions, exemplifies, retracts
    #   (== _LATERAL_RELATIONS, defined below; verified live to still match,
    #   #2252 W6 -- this one recites members and is accurate today, left
    #   as-is rather than converted for its own sake).
    upstream: list[dict] = []
    downstream: list[dict] = []
    lateral: list[dict] = []

    # #2252 Stage 1.0b: DELIBERATELY LEFT ENUMERATED, not derived from
    # CASCADE_RELATIONS or any EDGE_CLASSIFICATIONS flag. This set is a
    # display-directionality decision (which relations read as "upstream" in
    # engram_inspect) — a deliberate UX choice, not a computable property.
    # A new cascade relation does not thereby deserve to render upstream, so
    # do not "fix" this to derive from `cascade`.
    _UPSTREAM_OUTGOING = frozenset({
        "derives_from", "supported_by", "predicted_by", "supersedes", "resolves", "subtask_of"
        # predicted_by (#2252 W6, blocker 1): the prediction-pairing edge
        # split out of supported_by keeps supported_by's own directionality
        # here — prediction is still the outgoing source, so an outgoing
        # predicted_by edge still reads as upstream (the paired observation
        # is the prediction's evidential basis). Missing this made
        # engram_inspect report the pairing edge under downstream — the
        # exact inversion of the direction this PR's own commit asserts.
    })
    _LATERAL_RELATIONS = frozenset({
        "contradicts", "acknowledged_contradicts", "tensions", "exemplifies", "retracts"
    })

    for nb in logical:
        rel = nb["relation"]
        direction = nb["direction"]
        if rel in _LATERAL_RELATIONS:
            lateral.append(nb)
        elif rel in _UPSTREAM_OUTGOING and direction == "outgoing":
            upstream.append(nb)
        else:
            # incoming version of upstream relations → downstream;
            # also catches incoming retracts etc that aren't lateral.
            downstream.append(nb)

    # Cap each group by importance_score desc (best nodes first), preserving
    # a truncated_count field on the group when it fires.
    def _cap_group(items: list[dict], cap: int) -> tuple[list[dict], int]:
        if len(items) <= cap:
            return items, 0
        sorted_items = sorted(
            items,
            key=lambda x: (x.get("importance_score") or 0.0,
                           x.get("recall_count") or 0),
            reverse=True,
        )
        return sorted_items[:cap], len(items) - cap

    upstream_capped, upstream_remainder = _cap_group(upstream, _INSPECT_RECALL_GROUP_CAP)
    downstream_capped, downstream_remainder = _cap_group(downstream, _INSPECT_RECALL_GROUP_CAP)
    lateral_capped, lateral_remainder = _cap_group(lateral, _INSPECT_RECALL_GROUP_CAP)
    contextual_capped, contextual_remainder = _cap_group(contextual, _INSPECT_RECALL_GROUP_CAP)

    # Build compact neighbor dicts for recall view (strip internal scoring fields).
    def _trim_logical(items: list[dict]) -> list[dict]:
        return [
            _with_edge_metadata(
                {
                    "id": nb["id"],
                    "type": nb["type"],
                    "relation": nb["relation"],
                    "direction": nb["direction"],
                    "recall_summary": nb["recall_summary"],
                    "recall_keywords": nb["recall_keywords"],
                },
                nb.get("edge_metadata"),
            )
            for nb in items
        ]

    def _trim_contextual(items: list[dict]) -> list[dict]:
        return [
            _with_edge_metadata(
                {
                    "id": nb["id"],
                    "type": nb["type"],
                    "relation": nb["relation"],
                    "direction": nb["direction"],
                    "recall_keywords": nb["recall_keywords"],
                },
                nb.get("edge_metadata"),
            )
            for nb in items
        ]

    logical_neighbors: dict = {
        "upstream": _trim_logical(upstream_capped),
        "downstream": _trim_logical(downstream_capped),
        "lateral": _trim_logical(lateral_capped),
    }
    if upstream_remainder:
        logical_neighbors["truncated_upstream_count"] = upstream_remainder
    if downstream_remainder:
        logical_neighbors["truncated_downstream_count"] = downstream_remainder
    if lateral_remainder:
        logical_neighbors["truncated_lateral_count"] = lateral_remainder

    # Strip heavyweight fields from the focus node for recall view.
    _RECALL_OMIT = frozenset({
        "confidence_history", "logical_chain", "metadata",
        "importance_score", "importance_base", "utility_score",
        "recall_turn", "recall_count",
    })
    node_recall = {k: v for k, v in node.items() if k not in _RECALL_OMIT}

    # Promote select metadata fields so provenance is visible at recall time
    # without requiring view="deep". Only added when the field is present.
    # - quote_verified: observation nodes (set by #1204). See #1283.
    # - warrant: derivation nodes carrying the Toulmin bridging principle.
    # - pronouns / relation / special_moment: person nodes (#1940). trust_tier
    #   needs no promotion here — it's a raw `nodes.trust_tier` column, not in
    #   _RECALL_OMIT above, so it already passes through node_recall
    #   unconditionally (confirmed pre-existing; this was the "partly wired"
    #   case the issue itself names).
    # `_metadata_dict` hands back {} for a non-object / invalid blob (#3413),
    # so there is nothing to promote and no dict op can crash.
    _meta = core._metadata_dict(node.get("metadata"))
    if "quote_verified" in _meta:
        node_recall["quote_verified"] = _meta["quote_verified"]
    # support_lost: set when a cited premise was retracted/superseded
    # away (#3402). Promoted only when truthy, so a cleared flag
    # (false) leaves no key.
    if _meta.get("support_lost"):
        node_recall["support_lost"] = True
    # quote_history: written by engram_requote (#4135); a quote was changed in
    # place, so recall must show what it was. Only when non-empty.
    if _meta.get("quote_history"):
        node_recall["quote_history"] = _meta["quote_history"]
    if node.get("type") == "derivation" and "warrant" in _meta and _meta["warrant"]:
        node_recall["warrant"] = _meta["warrant"]
    if node.get("type") == "person":
        if _meta.get("pronouns"):
            node_recall["pronouns"] = _meta["pronouns"]
        _rel = core.person_relation(_meta)
        if _rel:
            node_recall["relation"] = _rel
        _moments = _meta.get("special_moments")
        if isinstance(_moments, list) and _moments:
            _moment_text = _select_and_render_person_moment(conn, node_id)
            if _moment_text:
                node_recall["special_moment"] = _moment_text

    response: dict = {
        "node": node_recall,
        "view": "recall",
        "dream_mode": dream_mode,
        "logical_neighbors": logical_neighbors,
        "contextual_neighbors": _trim_contextual(contextual_capped),
        "neighbor_count": len(neighbors),
        "hint": "Use view=\"deep\" for full node detail + edge inventory; view=\"edges\" for just the connection map.",
    }
    if contextual_remainder:
        response["truncated_contextual_count"] = contextual_remainder
    if filtered_superseded_count:
        response["truncated_superseded_count"] = filtered_superseded_count
    if warnings:
        response["warnings"] = warnings
    return response


def _build_topology_entries(
    conn: sqlite3.Connection,
    node_id: str,
    include_superseded: bool = False,
) -> tuple[dict[str, list[dict]], int, int]:
    """Build the adjacency-map topology entries + edge count for a focal node.

    Used by both view='deep' and view='edges' on engram_inspect to produce the
    `{source_id: [{src, dst, relation}, ...]}` shape.

    Returns (topology, total_included, filtered_superseded_count).
    filtered_superseded_count is the number of non-current neighbor edges that were
    suppressed when include_superseded=False. Orphan edges (neighbor not in nodes
    table) are always included — a missing JOIN row means is_current is NULL, and
    we never silently drop an edge on an orphan.
    """
    edges = conn.execute(
        """
        SELECT e.relation, e.source_id, e.target_id, e.metadata AS edge_metadata,
               n.is_current AS neighbor_is_current
        FROM edges e
        LEFT JOIN nodes n ON (
            CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END
        ) = n.id
        WHERE e.source_id = ? OR e.target_id = ?
        """,
        (node_id, node_id, node_id),
    ).fetchall()

    # Build adjacency map keyed by focus node id.
    # Per-edge entry: {src, dst, relation}.
    edge_entries: list[dict] = []
    total = 0
    filtered_count = 0
    for e in edges:
        neighbor_id = e["target_id"] if e["source_id"] == node_id else e["source_id"]
        neighbor_is_current = e["neighbor_is_current"]
        # Filter non-current neighbors unless include_superseded=True.
        # NULL is_current (orphan edge — neighbor not in nodes table) is always included.
        if not include_superseded and neighbor_is_current is not None and neighbor_is_current == 0:
            filtered_count += 1
            continue
        direction = "outgoing" if e["source_id"] == node_id else "incoming"
        rel = e["relation"]
        if direction == "outgoing":
            src, dst = node_id, neighbor_id
        else:  # incoming
            src, dst = neighbor_id, node_id
        entry: dict = {"src": src, "dst": dst, "relation": rel}
        _with_edge_metadata(entry, e["edge_metadata"])
        edge_entries.append(entry)
        total += 1

    return {node_id: edge_entries}, total, filtered_count


def _build_inspect_deep_view(
    conn: sqlite3.Connection,
    node: dict,
    node_id: str,
    dream_mode: bool,
    warnings: Optional[dict],
    include_superseded: bool = False,
) -> dict:
    """Build the deep-view response for engram_inspect."""
    topology, total, filtered_superseded_count = _build_topology_entries(
        conn, node_id, include_superseded=include_superseded
    )

    response: dict = {
        "node": node,
        "view": "deep",
        "dream_mode": dream_mode,
        "topology": topology,
        "neighbor_count": total,
    }
    if filtered_superseded_count:
        response["truncated_superseded_count"] = filtered_superseded_count
    if warnings:
        response["warnings"] = warnings
    return response


def _build_inspect_edges_view(
    conn: sqlite3.Connection,
    node_id: str,
    node_type: str,
    include_superseded: bool = False,
) -> dict:
    """Build the edges-view response for engram_inspect."""
    topology, total, filtered_superseded_count = _build_topology_entries(
        conn, node_id, include_superseded=include_superseded
    )

    response: dict = {
        "node_id": node_id,
        "node_type": node_type,
        "view": "edges",
        "topology": topology,
        "neighbor_count": total,
    }
    if filtered_superseded_count:
        response["truncated_superseded_count"] = filtered_superseded_count
    return response


def _extract_warnings(
    node_id: Optional[str],
    conn: sqlite3.Connection,
) -> Optional[dict]:
    """Convert node_id's pending cascade markers into a structured
    warnings object for surface-level exposure (MECH-5).

    Migrated off metadata.tainted_by / metadata.stale_by to the
    cascade_markers table (#2013/#2009 slice 1 — the cascade machine).
    Takes node_id rather than a metadata blob now, since the marker table
    is keyed on node_id and no longer reachable from a node's own metadata
    JSON at all.

    Previously these fields were buried inside the raw metadata JSON blob,
    so agents reading a tainted derivation saw the original confidence and
    proceeded as if the node were sound (the diagnosed-pattern derivation diagnosis).

    Returns None when the node is clean — callers should omit the field
    rather than render an empty object.

    Shape:
        {
            "tainted_by": [
                {"retracted_id", "retracted_claim_excerpt",
                 "retracted_at", "retraction_reason_excerpt"},
                ...
            ],
            "stale_by": [
                {"superseded_id", "replaced_by_id", "superseded_at"},
                ...
            ],
        }
    """
    if not node_id:
        return None

    tainted_ids, stale_ids = core._classify_pending_markers(conn, node_id)
    if not tainted_ids and not stale_ids:
        return None

    warnings: dict = {}

    if tainted_ids:
        t_entries = []
        for rid in tainted_ids:
            row = conn.execute(
                "SELECT claim, metadata FROM nodes WHERE id = ?", (rid,)
            ).fetchone()
            if not row:
                t_entries.append({
                    "retracted_id": rid,
                    "retracted_claim_excerpt": None,
                    "retracted_at": None,
                    "retraction_reason_excerpt": None,
                })
                continue
            rmeta = core._metadata_dict(row["metadata"])
            claim = row["claim"] or ""
            reason = rmeta.get("retraction_reason") or ""
            t_entries.append({
                "retracted_id": rid,
                "retracted_claim_excerpt": claim[:core._WARNING_EXCERPT_LEN],
                "retracted_at": rmeta.get("retracted_at"),
                "retraction_reason_excerpt": reason[:core._WARNING_EXCERPT_LEN],
            })
        warnings["tainted_by"] = t_entries

    if stale_ids:
        s_entries = []
        for sid in stale_ids:
            row = conn.execute(
                "SELECT superseded_by FROM nodes WHERE id = ?", (sid,)
            ).fetchone()
            replaced_by = row["superseded_by"] if row else None
            superseded_at = None
            if replaced_by:
                repl_row = conn.execute(
                    "SELECT created_at FROM nodes WHERE id = ?", (replaced_by,)
                ).fetchone()
                if repl_row:
                    superseded_at = repl_row["created_at"]
            s_entries.append({
                "superseded_id": sid,
                "replaced_by_id": replaced_by,
                "superseded_at": superseded_at,
            })
        warnings["stale_by"] = s_entries

    return warnings if warnings else None


def _decode_embedding(raw) -> list[float] | None:
    """Decode a node's embedding field to a list[float], or None if unavailable.

    The embedding column stores JSON-serialised float arrays (set by
    _compute_and_store_embedding).  Handles three cases:
      - str  → JSON-parse to list[float]
      - list → already decoded (e.g. when a caller stored the raw list)
      - None / anything else → return None (cold-start; no diversity penalty)
    """
    if raw is None:
        return None
    if isinstance(raw, list):
        return raw
    if isinstance(raw, (str, bytes)):
        try:
            decoded = json.loads(raw)
            if isinstance(decoded, list):
                return decoded
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def _max_cosine_to_selected(candidate: dict, selected: list[dict]) -> float:
    """Return max cosine similarity between candidate and any already-selected node.

    Uses EmbeddingManager.cosine_similarity (pure Python, no numpy dep).
    Returns 0.0 when either embedding is absent (cold-start: no penalty).

    Public signature preserved for backward compat (re-exported via
    server.py). `_mmr_rerank`'s hot loop does NOT call this — it uses the
    decode/norm-cached fast path below (`_build_mmr_embedding_cache` +
    `_max_cosine_to_selected_cached`) to avoid re-decoding/re-norming the
    same node's embedding on every pairwise comparison (alpha #1674).
    """
    e_c = _decode_embedding(candidate.get("_embedding"))
    if e_c is None:
        return 0.0
    best = 0.0
    for s in selected:
        e_s = _decode_embedding(s.get("_embedding"))
        if e_s is None:
            continue
        sim = core._embedder.cosine_similarity(e_c, e_s)
        if sim > best:
            best = sim
    return best


def _cosine_from_cache(
    vec_a: list[float], norm_a: float, vec_b: list[float], norm_b: float
) -> float:
    """Cosine similarity from precomputed vectors + norms.

    Mirrors core.EmbeddingManager.cosine_similarity's dot-product summation
    (identical generator expression, identical left-to-right order — the
    load-bearing piece for bit-identical output) and its zero-norm guard,
    but consumes norms that were computed once upstream rather than
    recomputing them on every call. Only the redundant norm/decode work is
    eliminated; the arithmetic itself is unchanged (alpha #1674).
    """
    dot = sum(x * y for x, y in zip(vec_a, vec_b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _build_mmr_embedding_cache(
    candidates: list[dict],
) -> dict:
    """Decode + norm every candidate's embedding exactly once, upfront.

    Keyed by each candidate dict's "id" field (the stable identifier all
    MMR candidate dicts carry — see `_node_to_dict` / `_search_nodes`
    callers). Falls back to `id(candidate)` object identity on the rare
    chance a candidate lacks an "id" key, so the cache never crashes even
    if that invariant is ever violated upstream.

    Value per key is `(vec, norm)` when the candidate has a decodable
    embedding, or None (cold-start — matches `_decode_embedding`'s
    None-on-unavailable contract) when it doesn't.
    """
    cache: dict = {}
    for c in candidates:
        key = c.get("id", id(c))
        vec = _decode_embedding(c.get("_embedding"))
        if vec is None:
            cache[key] = None
        else:
            cache[key] = (vec, sum(x * x for x in vec) ** 0.5)
    return cache


def _max_cosine_to_selected_cached(
    candidate: dict, selected: list[dict], cache: dict
) -> float:
    """Fast-path `_max_cosine_to_selected`, consuming a precomputed cache.

    Behaviorally identical to `_max_cosine_to_selected` (same dot-product
    summation order, same zero-norm guard, same 0.0-on-missing-embedding
    return) — only the decode + norm computation is served from `cache`
    (built once per `_mmr_rerank` call by `_build_mmr_embedding_cache`)
    instead of being redone on every pairwise call. Used only by
    `_mmr_rerank`'s O(n²) hot loop (alpha #1674).
    """
    key = candidate.get("id", id(candidate))
    entry = cache.get(key)
    if entry is None:
        return 0.0
    vec_c, norm_c = entry
    best = 0.0
    for s in selected:
        skey = s.get("id", id(s))
        sentry = cache.get(skey)
        if sentry is None:
            continue
        vec_s, norm_s = sentry
        sim = _cosine_from_cache(vec_c, norm_c, vec_s, norm_s)
        if sim > best:
            best = sim
    return best


def _mmr_rerank(
    candidates: list[dict],
    top_k: int,
    mmr_lambda: float,
) -> list[dict]:
    """Maximal Marginal Relevance reranker (Tier 3 of the ranking pipeline).

    Selects up to top_k nodes from candidates, greedily maximising:

        mmr(c) = composite(c) × (1 − (1 − mmr_lambda) × max_sim(c, selected))

    where composite(c) is the pre-computed _composite score and max_sim is
    the highest cosine similarity between c and any already-selected node.

    Input contract:
        Each candidate has "_composite" (float) annotated by the upstream
        composite phase. The caller (_search_nodes) is expected to have
        sorted the input by _composite desc — MMR's first-slot pick relies
        on candidate[0] being the highest-composite. As a safety net, MMR
        re-sorts internally; the upstream sort + internal sort are
        intentionally redundant so neither side has to trust the other's
        invariant silently.
        Each candidate may optionally have "_embedding" (decoded list[float]
        or raw JSON str); when absent, max_sim=0 → no diversity penalty.

    Args:
        candidates: list of node dicts, sorted by _composite desc.
        top_k: desired output size (≤ len(candidates)).
        mmr_lambda: ∈ [0, 1].  1 = pure composite (no diversity); 0 = full
            diversity penalty.

    Returns:
        MMR-ordered list, length ≤ top_k.  The "_embedding" key is preserved
        on each dict so the caller can strip it after the full pipeline.
    """
    if not candidates:
        return []
    remaining = list(candidates)
    # Defensive re-sort: pre-MMR sort by the caller is the documented input
    # contract (see docstring), but the cost of re-sorting is negligible and
    # the redundancy protects against either side's invariant breaking
    # silently.  First slot is highest composite (before diversity matters).
    remaining.sort(key=lambda c: c.get("_composite", 0.0), reverse=True)
    selected: list[dict] = [remaining.pop(0)]
    # Decode + norm each candidate's embedding exactly once, upfront, rather
    # than re-decoding/re-norming on every pairwise comparison inside the
    # O(n²) loop below (alpha #1674). Arithmetic is unchanged — only the
    # redundant recomputation is eliminated — so output stays bit-identical.
    embedding_cache = _build_mmr_embedding_cache(candidates)
    while remaining and len(selected) < top_k:
        best: dict | None = None
        best_score = float("-inf")
        for c in remaining:
            max_sim = _max_cosine_to_selected_cached(c, selected, embedding_cache)
            mmr_score = c.get("_composite", 0.0) * (1.0 - (1.0 - mmr_lambda) * max_sim)
            if mmr_score > best_score:
                best_score = mmr_score
                best = c
        if best is None:
            break
        remaining.remove(best)
        selected.append(best)
    return selected


def _search_nodes(
    conn: sqlite3.Connection,
    query: str,
    types: str = "",
    min_confidence: float = 0.0,
    include_superseded: bool = False,
    top_k: int = 10,
    use_semantic: bool = True,
    embed_query: str | None = None,
    *,
    return_debug: bool = False,
    apply_tier_floor: bool = True,
) -> dict:
    """Pure FTS5 + semantic search.  No side effects (no refresh, no neighbor expansion).

    apply_tier_floor (#3058): True (default, the auto-surface) drops every
    candidate whose importance_score is below the tier-2 floor, in both the
    FTS loop and the semantic call. False (deliberate recall, engram_query)
    searches every current node; results strictly below the floor then carry
    ``below_tier_floor=True`` (no key at all when at/above the floor or when
    the floor is 0). The importance normalisation anchor stays at the floor
    either way, so the relative order of two above-floor nodes does not
    depend on this flag. Pool membership does: below-floor FTS rows take
    FTS-cap slots, and below-floor nodes can outrank above-floor ones on
    relevance.

    Args:
        query: the FTS5 keyword query (also used as semantic query when
            embed_query is None — backward-compat default).
        embed_query: optional separate semantic-search query string. When
            provided, semantic search uses this instead of `query`. Used by
            the auto-surface hook for short prompts that benefit from
            prev-response-tail prepending on the embedding side WITHOUT
            polluting FTS (which stays keyword-matched against `query`).
            See alpha #177.
        return_debug: if True, include a ``debug`` key in the returned dict
            with intermediate ranking signals (keyword extraction, FTS/semantic
            candidate counts, per-result scores). Default False — never bloats
            normal responses. Used by SxS comparison UI and retrieval diagnostics.

    Returns dict with:
        results: list of node dicts (from _node_to_dict) with match_type/similarity added
        keyword_matches: count of FTS hits
        semantic_matches: count of semantic-only hits
        semantic_available: bool; False also when the search was asked for and
            did not run (keyword-only ranking then, #5453)
        debug: (only present when return_debug=True) intermediate ranking signals

    Three-tier ranking pipeline (Lei 2026-05-19 architecture) with special-type
    bypass (Lei 2026-05-19 PM, lone-person-node case):

        TIER 1 — Raw retrieval (FTS + semantic, lossy floors only)
            ── FTS5 keyword search: BM25-ranked, capped at (top_k × TIER1_MULTIPLIER)//2,
               post-filtered for type/superseded/confidence/tier2.
            ── Semantic search: cosine-similarity-ranked, min_similarity =
               FTS_SIM_FLOOR (0.30), overfetch to max(top_k × TIER1_MULTIPLIER, 100).
            ── Merge: FTS hits first, then semantic-only; FTS hits get
               relevance via floor+bump (alpha #207/#208), semantic-only
               keep their cosine similarity.
            Output contract: ≤ top_k × TIER1_MULTIPLIER candidates after merge cap;
            unsorted list with _relevance + optional _embedding annotated.

        SPECIAL-TYPE PARTITION — After Tier 1, split the pool by type:
            ── special_pool: types in SPECIAL_TYPES_BYPASS (person, definition, goal,
               axiom, contradiction, question, conjecture, lesson).
               These skip Tiers 2 + 3 entirely. Filter: similarity >= FTS_SIM_FLOOR.
               Sort by similarity desc. All qualifying nodes surface regardless of
               how many generic results exist.
            ── generic_output: everything else (dominantly observation_factual,
               derivation). Proceeds through Tiers 2 + 3 as usual.

        TIER 2 — Composite ranking applied to generic_output only
            composite = relevance × util_amp × imp_amp
                      = relevance × (1 + UTIL_BETA × utility_score)
                                  × (1 + IMP_BETA × normalized_importance)
            Then SORT + CUT to top_k × TIER2_MULTIPLIER.
            Output contract: top_k × TIER2_MULTIPLIER candidates sorted by _composite desc.

        TIER 3 — MMR diversity rerank applied to generic_output only
            mmr(c) = composite(c) × (1 − (1 − MMR_LAMBDA) × max_sim(c, selected))
            Greedy selection of top_k from the TIER2-sized pool.
            Output contract: top_k candidates, MMR-ordered.

        FINAL MERGE — generic_output (top_k) + special_pool (all qualifying).
            top_k is the GENERIC-result budget; special-type results are
            always-include, so len(results) may exceed top_k.
            Callers needing strict top_k can slice further.
            Dedup by node ID (should not occur in practice since types partition cleanly).

        Post-pipeline strip: remove _composite + _embedding internal keys.

    Boundary contracts are explicit (sort before MMR, MMR documents
    the expectation) — see Lei's "quick_sort on 100 items is cheap,
    failed-assumption is devastating" framing 2026-05-19.
    """
    # Default embed_query to query if not explicitly provided (backward compat).
    effective_embed_query = embed_query if embed_query is not None else query
    type_filter = _parse_type_filter(types)
    tier2_threshold = core._get_tier_threshold(conn, 2)

    # --- Debug signal capture (pre-search) ---
    # Collected here, populated incrementally, assembled at return.
    _dbg_extracted_keywords: list = []
    _dbg_fts_candidate_count: int = 0
    _dbg_semantic_candidate_count: int = 0
    _dbg_fts_cap_value: Optional[int] = None
    # Per-result debug signals keyed by node ID (populated during merge loops).
    _dbg_per_result: dict[str, dict] = {}

    if return_debug:
        # Extract keywords using the same function _sanitize_fts_query calls
        # internally — captures its output without modifying it.
        try:
            from engram_idf import extract_keywords
            _dbg_extracted_keywords = list(extract_keywords(conn, query, min_idf=4.0, top_k=5))
        except Exception:
            _dbg_extracted_keywords = []

    # --- Tier-size derivation (Lei 2026-05-19 architecture discussion) ---
    # Tier 1: large raw pool per source.  Tier 2: composite-shrink target.
    # Tier 3 returns top_k (the caller's requested count).
    pool_size = top_k * core.TIER1_MULTIPLIER            # e.g. 300 for top_k=10
    secondary_pool_size = top_k * core.TIER2_MULTIPLIER  # e.g.  40 for top_k=10

    # ══ TIER 1: Raw retrieval (FTS + semantic) ══════════════════════════
    # Retrieve a large raw pool per source (TIER1_MULTIPLIER × top_k per path).
    # Output: ≤ pool_size candidates with _relevance + optional _embedding;
    # order is interleaved (FTS-first then semantic-only), NOT sorted.

    # --- FTS keyword search ---
    fts_ids: set[str] = set()
    fts_results: list[sqlite3.Row] = []
    fts_query = core._sanitize_fts_query(query, conn)
    fts_cap = max(1, pool_size // 2)  # reservation cap for FTS (half of retrieval pool)
    try:
        if not fts_query:
            raise sqlite3.OperationalError("empty FTS query")
        # LIMIT is pool_size * 3 (= top_k * TIER1_MULTIPLIER * 3) so the
        # SQL fetch always supplies enough rows for fts_cap (= pool_size // 2)
        # to be the binding constraint, regardless of TIER1_MULTIPLIER's
        # value. Previously hardcoded as top_k * 3 — became the binding
        # constraint at the old MMR_POOL_MULTIPLIER ≥ 3.
        fts_rows = conn.execute(
            f"""SELECT n.*, fts.rank
               FROM nodes_fts fts
               JOIN nodes n ON n.rowid = fts.rowid
               WHERE nodes_fts MATCH ?
                 AND {core._not_search_excluded_sql('n')}
               ORDER BY fts.rank
               LIMIT ?""",
            (fts_query, pool_size * 3),
        ).fetchall()

        if return_debug:
            _dbg_fts_candidate_count = len(fts_rows)

        for r in fts_rows:
            if type_filter and r["type"] not in type_filter:
                continue
            # Retracted nodes never surface, regardless of include_superseded flag.
            # Defense-in-depth: trigger removes them from FTS at retraction time,
            # but if any leak through (pre-trigger DBs not yet migrated, the
            # supersede-then-retract path before round-2 fix, or future
            # contamination paths), this catches them.
            if r["status"] == "retracted":
                continue
            if not include_superseded and not r["is_current"]:
                continue
            # min_confidence is a CB-only predicate (#2252 stage 1.7): ask
            # "is this claim-bearing" before applying the threshold, rather
            # than treating NULL confidence as a number. NCB nodes and CB
            # nodes with a NULL confidence always pass.
            is_cb = core._is_claim_bearing(r["type"])
            if is_cb and r["confidence"] is not None and r["confidence"] < min_confidence:
                continue
            if (apply_tier_floor and tier2_threshold > 0
                    and (r["importance_score"] or 0) < tier2_threshold):
                continue
            fts_results.append(r)
            fts_ids.add(r["id"])
            # Cap FTS at half of pool_size so semantic results retain real estate
            # in the merged output. With the new IDF-driven OR-match,
            # _sanitize_fts_query can return 40-100+ hits for a single query;
            # without this cap, FTS would fill every slot and crowd out the
            # high-quality semantic matches that carried the baseline.
            # The composite re-rank at the merge tail still sorts the
            # combined pool, so strong FTS hits can still outrank weak
            # semantic ones — the cap just ensures both paths get a seat.
            if len(fts_results) >= fts_cap:
                break

        if return_debug and len(fts_results) >= fts_cap:
            _dbg_fts_cap_value = fts_cap

    except sqlite3.OperationalError:
        pass  # FTS query syntax error — fall through to semantic

    # --- Semantic search (complement, not replace) ---
    # Uses effective_embed_query (= explicit embed_query if provided, else
    # the same query as FTS). This split lets the auto-surface hook prepend
    # prev-response-tail to the SEMANTIC query for short prompts without
    # polluting FTS keyword matching with arbitrary prior-context tokens.
    semantic_only: list[dict] = []
    # Similarity lookup for FTS-hit nodes — populated below from the semantic
    # search results. Used to apply the floor + multiplicative bump (alpha
    # #207/#208) when merging FTS hits with semantic hits.
    sim_lookup: dict[str, float] = {}
    search_ran = False
    failed_reason: str | None = None
    if use_semantic and core._embedder.is_available():
        # Overfetch semantic so FTS-hit similarities (if above floor) are
        # available for the bump computation. min_similarity=FTS_SIM_FLOOR
        # naturally drops "truly unrelated" candidates so we don't waste rows.
        try:
            sem_results = core._semantic_search(
                conn, effective_embed_query,
                top_k=max(top_k * core.TIER1_MULTIPLIER, 100),
                min_similarity=core.FTS_SIM_FLOOR,
                type_filter=type_filter,
                importance_threshold=tier2_threshold if apply_tier_floor else 0.0,
                include_superseded=include_superseded,
                strict=True,
            )
        except core.SemanticSearchNotRun as exc:
            failed_reason = exc.reason
            sem_results = []
        else:
            search_ran = True
        if return_debug:
            _dbg_semantic_candidate_count = len(sem_results)
        for s in sem_results:
            sim_lookup[s["id"]] = s["similarity"]
            if s["id"] not in fts_ids:
                # Same CB-only predicate as the FTS branch above (#2252 stage 1.7).
                is_cb = core._is_claim_bearing(s["type"])
                if is_cb and s["confidence"] is not None and s["confidence"] < min_confidence:
                    continue
                semantic_only.append(s)

    # --- Merge: FTS first, then semantic-only ---
    # FTS-merge formula (alpha #207/#208 mitigation):
    #   if no semantic available: fall back to old 1 - 1/(1+|bm25|) normalization
    #   else: floor at FTS_SIM_FLOOR, multiplicative bump on sim
    #     final = min(1.0, sim * (1.0 + sqrt(|bm25|) / sqrt(FTS_BUMP_NORMALIZER)))
    #   Floor drops nodes where semantic says "truly unrelated" regardless of
    #   how strong FTS appears (closes the FTS-leak).
    output: list[dict] = []
    seen: set[str] = set()

    for r in fts_results:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        bm25_rank = r["rank"]  # negative float, more-negative = better
        node_sim = sim_lookup.get(r["id"]) if search_ran else None

        if search_ran:
            if node_sim is None or node_sim < core.FTS_SIM_FLOOR:
                # Semantic says off-topic — drop regardless of FTS strength
                continue
            bump = min(1.0, math.sqrt(abs(bm25_rank)) / math.sqrt(core.FTS_BUMP_NORMALIZER))
            relevance_norm = min(1.0, node_sim * (1.0 + bump))
        else:
            # Fallback: old BM25-only normalization (semantic unavailable)
            relevance_norm = 1.0 - 1.0 / (1.0 + abs(bm25_rank))

        node = core._node_to_dict(r)
        # Preserve embedding for MMR cosine computation (stripped after MMR).
        # r is an sqlite3.Row from SELECT n.* which includes the embedding col.
        raw_emb = r["embedding"] if "embedding" in r.keys() else None
        if raw_emb is not None:
            node["_embedding"] = raw_emb
        node["match_type"] = "keyword"
        node["_relevance"] = relevance_norm
        if node_sim is not None:
            node["similarity"] = node_sim
        if return_debug:
            _dbg_per_result[r["id"]] = {
                "id": r["id"],
                # Use the same "keyword" label the result-node API uses
                # (line 2063) so debug consumers can cross-reference cleanly.
                "match_type": "keyword",
                "bm25_raw": bm25_rank,
                "relevance_normalized": relevance_norm,
                "similarity": node_sim,
                "composite_score": None,   # computed below after re-rank
                "utility_score": node.get("utility_score"),
                "importance_score": node.get("importance_score"),
                "importance_base": node.get("importance_base"),
                "confidence": node.get("confidence"),
                "surprise_score": None,    # not stored as a column
                "recall_turn": node.get("recall_turn"),
            }
        output.append(node)

    # Fill remaining retrieval-pool slots with semantic-only hits (up to pool_size total).
    # Large retrieval pool ensures secondary-pool composite shrink has enough candidates.
    remaining = pool_size - len(output)
    for s in semantic_only[:remaining]:
        if s["id"] in seen:
            continue
        seen.add(s["id"])
        full = conn.execute("SELECT * FROM nodes WHERE id = ?", (s["id"],)).fetchone()
        if full:
            node = core._node_to_dict(full)
            # Preserve embedding for MMR cosine computation (stripped after MMR).
            raw_emb = full["embedding"] if "embedding" in full.keys() else None
            if raw_emb is not None:
                node["_embedding"] = raw_emb
            node["match_type"] = "semantic"
            node["similarity"] = s["similarity"]
            node["_relevance"] = s["similarity"]
            if return_debug:
                _dbg_per_result[s["id"]] = {
                    "id": s["id"],
                    "match_type": "semantic",
                    "bm25_raw": None,
                    "relevance_normalized": None,
                    "similarity": s["similarity"],
                    "composite_score": None,   # computed below after re-rank
                    "utility_score": node.get("utility_score"),
                    "importance_score": node.get("importance_score"),
                    "importance_base": node.get("importance_base"),
                    "confidence": node.get("confidence"),
                    "surprise_score": None,    # not stored as a column
                    "recall_turn": node.get("recall_turn"),
                }
            output.append(node)

    # ══ SPECIAL-TYPE PARTITION ══════════════════════════════════════════
    # After Tier 1, split the merged pool into special-type and generic paths.
    # Special types (SPECIAL_TYPES_BYPASS) skip Tiers 2 + 3 entirely: they
    # only need similarity >= FTS_SIM_FLOOR to surface. This ensures sparse
    # anchor-types (person, definition, goal) and status-bearing types
    # (axiom, contradiction, question, conjecture, lesson) are never buried
    # by composite amplifiers on common observation_factual / derivation nodes.
    # Lone-person-node case (2026-05-19 PM): a specific person-node case sim=0.3786 above floor but
    # composite=0.57 loses to goodnight obs composite=0.91.
    #
    # Similarity for a node is in node["similarity"] (set during Tier-1 merge
    # for both FTS-hit and semantic paths). When semantic is unavailable,
    # FTS-only nodes won't have "similarity" set — fall back to treating them
    # as passing the floor (FTS already applied its own relevance gate).
    special_pool: list[dict] = []
    generic_output: list[dict] = []
    for node in output:
        if node.get("type") in core.SPECIAL_TYPES_BYPASS:
            sim = node.get("similarity")
            # When semantic unavailable, sim is None; treat as passing floor.
            if sim is None or sim >= core.FTS_SIM_FLOOR:
                special_pool.append(node)
            # If sim is explicitly below floor, drop (inconsistent but defensive).
        else:
            generic_output.append(node)
    # Sort special_pool by similarity desc (None → 0.0 for sort stability).
    special_pool.sort(key=lambda n: n.get("similarity") or 0.0, reverse=True)
    # Strip _relevance from special nodes (not needed — they bypass composite).
    for node in special_pool:
        node.pop("_relevance", None)

    # Diversity-preserving cap (SPECIAL_POOL_CAP). Reserve top-1 per type that
    # has members in the pool, then fill remaining slots from the rest by
    # similarity desc. Preserves the lone-person-node rescue (the single best person
    # node won't be starved by 9 high-sim definitions) while bounding the
    # pool to a sensible size for surface-channel rendering.
    if len(special_pool) > core.SPECIAL_POOL_CAP:
        seen_types: set[str] = set()
        top_per_type: list[dict] = []
        remainder: list[dict] = []
        for n in special_pool:  # already sim-desc sorted
            ntype = n.get("type", "")
            if ntype not in seen_types:
                seen_types.add(ntype)
                top_per_type.append(n)
            else:
                remainder.append(n)
        # remainder is already sim-desc (preserves the input order from special_pool)
        slots_left = max(0, core.SPECIAL_POOL_CAP - len(top_per_type))
        capped = top_per_type + remainder[:slots_left]
        # Resort the final cohort by similarity desc for consistent output order.
        capped.sort(key=lambda n: n.get("similarity") or 0.0, reverse=True)
        special_pool = capped

    # Tier 2 + 3 operate on generic_output only.
    output = generic_output

    # ══ TIER 2: Composite ranking (multiplicative amplifiers) ═══════════
    # Lei 2026-05-19. Replaces the additive λ-blend with pure multiplicative
    # composition: relevance is the base, utility + importance are amplifiers.
    #   composite = relevance × (1 + UTIL_BETA × utility_score)
    #                         × (1 + IMP_BETA × normalized_importance)
    # Then SORT + CUT to top_k × TIER2_MULTIPLIER (= 40 default).
    # _composite is NOT popped here — Tier 3 MMR pass needs it.
    # _composite + _embedding stripped after Tier 3 completes.
    min_queryable_imp = _get_min_queryable_importance(conn, tier2_threshold=tier2_threshold)
    imp_norm_factor = 1.0 / min_queryable_imp
    for node in output:
        rel = node.pop("_relevance", 0.5) or 0.0
        util = node.get("utility_score", 0) or 0.0
        imp = node.get("importance_score", 0) or 0.0
        util_amp = 1.0 + core.UTIL_BETA * util
        imp_amp = 1.0 + core.IMP_BETA * (imp * imp_norm_factor)
        composite = rel * util_amp * imp_amp
        node["_composite"] = composite
        if return_debug and node.get("id") in _dbg_per_result:
            _dbg_per_result[node["id"]]["composite_score"] = composite
            # NEW debug fields surfacing the amp decomposition for harness diagnostics
            _dbg_per_result[node["id"]]["util_amp"] = util_amp
            _dbg_per_result[node["id"]]["imp_amp"] = imp_amp
            _dbg_per_result[node["id"]]["imp_norm_factor"] = imp_norm_factor
    # Sort by composite desc.  Contract with _mmr_rerank: input is sorted
    # (MMR's first-slot pick assumes candidate[0] is highest-composite).
    # MMR also re-sorts internally as a safety net, but enforcing the sort
    # here makes the boundary explicit and inspectable in debugging.
    output.sort(key=lambda x: x.get("_composite", 0), reverse=True)
    # Secondary-pool shrink: cut to top_k × TIER2_MULTIPLIER best-composite candidates.
    # This is the pool-boundary cut — retrieval pool fetched broadly, secondary pool shrinks
    # before handing off to MMR.  The sort above ensures we keep the top.
    output = output[:secondary_pool_size]

    # ── TIER 3: MMR diversity reranker (alpha #178 area 2) ───────────────
    # Input: secondary_pool_size candidates (top_k × TIER2_MULTIPLIER, composite-sorted).
    # Output: top_k nodes, MMR-ordered for diversity.
    # When MMR_LAMBDA=1 the output is identical to the composite-sorted order.
    # When embedder is disabled (ENGRAM_NO_EMBEDDINGS=1) all nodes have
    # _embedding=None → max_sim=0 everywhere → MMR reduces to composite order.
    output = _mmr_rerank(output, top_k=top_k, mmr_lambda=core.MMR_LAMBDA)

    # Strip internal-only fields before returning to callers.
    # #3458: keep the pre-MMR composite on the row as `composite_score` (the
    # exact value used for ordering) so the surface signals can report it.
    for node in output:
        node["composite_score"] = node.pop("_composite", None)
        node["ranked"] = True  # #3551: went through composite ranking
        node.pop("_embedding", None)
    # Strip _embedding from special_pool too (set during Tier 1). Special-type
    # bypass rows are never composite-ranked -> composite_score is null, never
    # a computed substitute.
    for node in special_pool:
        node.pop("_embedding", None)
        node["composite_score"] = None
        node["ranked"] = False  # #3551: bypass row, null composite is by design

    # ══ FINAL MERGE: generic (top_k) + special-type bypass results ══════
    # top_k is the generic-result budget. Special-type results append after,
    # so len(results) may exceed top_k. Dedup by node ID (types partition
    # cleanly in practice, but the guard is cheap).
    generic_ids = {n["id"] for n in output}
    for node in special_pool:
        if node["id"] not in generic_ids:
            output.append(node)

    # #3058: deliberate recall reaches below-floor nodes; mark them so the
    # caller can tell. Absent (not False) at/above the floor or with no floor.
    if not apply_tier_floor and tier2_threshold > 0:
        for node in output:
            if (node.get("importance_score") or 0) < tier2_threshold:
                node["below_tier_floor"] = True

    # keyword_matches counts post-floor (after the sim<FTS_SIM_FLOOR drop)
    # so callers see the actual contributing FTS pool, not the pre-floor
    # candidate count. Pre-floor count is in `debug.fts_candidate_count`.
    kw_post_floor = sum(1 for n in output if n.get("match_type") == "keyword")
    base_result = {
        "results": output,
        "keyword_matches": kw_post_floor,
        "semantic_matches": len(semantic_only),
        "semantic_available": failed_reason is None and core._embedder.is_available(),
    }

    # #5453: a FAILED search is said in the reply. An empty text (`nothing_to_embed`) or an embedder that is
    # not there is no failure. The key is absent otherwise.
    if failed_reason in ("no_query_vector", "search_failed", "vector_index_unavailable"):
        base_result["semantic_search_failed"] = True
    if failed_reason == "vector_index_unavailable":  # #5297: the owner's search says its own cause
        base_result["semantic_search_note"] = core.SEMANTIC_SEARCH_NO_INDEX_NOTE

    if return_debug:
        # Build per_result list in the same order as output (post-sort).
        per_result_ordered = [
            _dbg_per_result[node["id"]]
            for node in output
            if node.get("id") in _dbg_per_result
        ]
        base_result["debug"] = {
            "extracted_keywords": _dbg_extracted_keywords,
            "fts_query_string": fts_query,
            "fts_candidate_count": _dbg_fts_candidate_count,
            "semantic_candidate_count": _dbg_semantic_candidate_count,
            "fts_cap_applied": _dbg_fts_cap_value,
            # Always emit the actual query passed to the embedder (whether
            # it was the caller's `query` arg or an explicit `embed_query`
            # override for prepending). The flag distinguishes the two cases.
            "embed_query_used": effective_embed_query,
            "embed_query_overridden": embed_query is not None,
            "per_result": per_result_ordered,
            "snapshot_turn": core._get_current_turn(),
        }

    return base_result


# ---------------------------------------------------------------------------
# Person-node special-moment rendering (#1940) — shared by engram_query's
# tiered results (_build_tiered_results) AND engram_inspect's recall view
# (_build_inspect_recall_view). Both run server-side in this same process, so
# this is genuine single-function sharing (not a duplicated port) for those
# two surfaces.
#
# The auto-surface hook (engram-surface-hook.py) is a SEPARATE process (no
# import of this module — see that file's own precedent of duplicating small
# primitives, e.g. _cosine_similarity, rather than importing the heavier
# core/family modules) and therefore cannot call this function directly. It
# runs its own copy of the same cooldown-gate algorithm
# (_select_person_moment_candidate / _person_moment_in_cooldown /
# _record_person_moment_render in engram-surface-hook.py), but reads and
# writes the IDENTICAL on-disk ledger file + reserved bucket key defined
# below, so cooldown state is genuinely shared across all three render
# surfaces even though the code is not. See PR body / handoff for the full
# design-seam writeup: neither engram_query nor engram_inspect receives a
# session_id (confirmed: _QUERY_FIELDS / _INSPECT_FIELDS have no such field,
# and server.py's own comment on the emitter states the MCP server process
# has no single session_id binding) — the DEFAULT_SUPPRESSION_K/M scoped
# per-session ledger the general per-node suppression already uses (see
# docs/internal/recall-triggering-blueprint.md §3-P1) cannot be reused verbatim for
# these two surfaces, so a dedicated non-session-scoped bucket key is used
# instead, deliberately shared across ALL sessions/surfaces rather than
# keyed per-session.
_PERSON_MOMENT_LEDGER_KEY = "__person_moment_cooldown__"
# Cooldown is WALL-CLOCK, not a trailing-entries COUNT (unlike the general
# per-node ledger's k/m model). The general ledger gets an entry appended on
# EVERY prompt regardless of content, so its trailing-k window is naturally
# "the last k prompts" and decays as new prompts arrive. This reserved
# bucket only gets an entry when a moment ACTUALLY fires (sparse, not
# one-per-call) — a suppressed attempt writes nothing, so a count/window
# model would never push a suppressed person's one entry out of the window
# and the suppression would never lift (PERMANENT LOCKOUT — found while
# implementing the hook-side twin of this same function; already documented
# in full in this file's own #1940 commit message and in this module's
# comment block above — see there for the complete writeup, not repeated
# here so the two explanations don't drift apart). A wall-clock check
# decays correctly regardless of event sparsity.
#
# Default duration (#1940 fast-follow, round 3): originally 600s (10 min),
# raised to 3600s (1 hour) per Kepler's explicit design ruling on the
# original spec: "10 minutes is too short — start at 1 hour, configurable.
# At 10 min a working day admits ~60 fires; with 7 entries rotating that
# cycles the whole list eight or nine times a day and the moments become
# wallpaper... Start on the recoverable side and let Lei retune from
# practice." The "configurable" half of that ruling is
# _get_person_moment_cooldown_seconds() below: config.json's
# `person_moment_cooldown.seconds` key overrides this default, same
# sectioned-config read pattern as the hook's own _get_suppression_config /
# _get_echo_guard_config (see engram-surface-hook.py). Still matches the
# hook's twin constant BY VALUE (must stay in sync manually; no shared
# import path across the hook/server process boundary — see the
# module-docstring above). Judgment call, flagged for review.
_PERSON_MOMENT_COOLDOWN_SECONDS = 3600
# Retention bound for this one reserved bucket's growth (independent of the
# general ledger's per-session k-derived retention, since this bucket has no
# k of its own anymore).
_PERSON_MOMENT_LEDGER_RETENTION = 20


def _get_person_moment_cooldown_seconds() -> float:
    """Read the person-moment cooldown duration from config.json's
    `person_moment_cooldown.seconds` key, falling back to
    _PERSON_MOMENT_COOLDOWN_SECONDS (3600) if config.json is absent,
    unreadable, malformed, the section/key is missing, or the value doesn't
    parse as a number.

    Fail-open, matching this module's other advisory-cache reads (e.g.
    _read_person_moment_ledger above) — this is a tuning knob, never
    load-bearing for correctness. Re-reads core.CONFIG_PATH live on every
    call rather than caching, same discipline as core._get_memory_config /
    core._get_embedding_config, so an on-disk edit to config.json takes
    effect on the next call without a server restart.

    Same read pattern (sectioned dict, `.get(section, {}).get(key,
    default)`, defaults on any read/parse failure) as the hook's sibling
    config-read helpers (_get_suppression_config, _get_echo_guard_config,
    _get_auto_surface_config in engram-surface-hook.py) — followed here so
    both processes read a config.json in the same shape, even though the
    hook process cannot import this function directly (see module comment
    above on why the hook/server process boundary duplicates by value).
    """
    try:
        if core.CONFIG_PATH.exists():
            config = core._config_io.read_config_json(core.CONFIG_PATH)
            section = config.get("person_moment_cooldown", {})
            if isinstance(section, dict):
                return float(section.get("seconds", _PERSON_MOMENT_COOLDOWN_SECONDS))
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        pass
    return float(_PERSON_MOMENT_COOLDOWN_SECONDS)


def _person_moment_ledger_path() -> str:
    """Path to the SAME surfaced-recency ledger file the auto-surface hook
    reads/writes (~/.engram/surface-ledger.json, under $ENGRAM_HOME) — read live via
    core.DATA_DIR (not cached) so test sandboxes (_configure_paths) redirect
    this correctly, same discipline as the hook's own dynamic ENGRAM_HOME read.
    """
    return str(core.DATA_DIR / "surface-ledger.json")


def _read_person_moment_ledger() -> dict:
    """Fail-open JSON read — this ledger is an advisory cooldown cache, never
    a source of truth. Mirrors engram-surface-hook.py's _read_surface_ledger.
    """
    try:
        with open(_person_moment_ledger_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError):
        return {}


def _write_person_moment_ledger(ledger: dict) -> None:
    """Best-effort ledger write — any failure is swallowed (fail-open)."""
    try:
        path = _person_moment_ledger_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(ledger, f)
    except Exception:
        pass


def _person_moment_last_fired_at(person_id: str) -> "float | None":
    """Timestamp of person_id's most recent moment-fire event anywhere in
    the (already retention-bounded) reserved bucket, or None if it has never
    fired / the ledger is empty or unreadable (fail-open toward "not in
    cooldown"). Mirrors engram-surface-hook.py's twin function exactly.
    """
    ledger = _read_person_moment_ledger()
    entries = ledger.get(_PERSON_MOMENT_LEDGER_KEY, [])
    if not isinstance(entries, list):
        return None
    marker = f"{person_id}:moment"
    last_ts: "float | None" = None
    for e in entries:  # stored oldest-first (append-only) — keep the LAST match
        if not isinstance(e, dict):
            continue
        ids = e.get("ids")
        if isinstance(ids, list) and marker in ids:
            ts = e.get("ts")
            if isinstance(ts, (int, float)):
                last_ts = ts
    return last_ts


def _person_moment_in_cooldown(
    person_id: str, cooldown_seconds: "float | None" = None,
) -> bool:
    """True iff person_id's moment has fired (from ANY of the three render
    surfaces) within the last cooldown_seconds.

    cooldown_seconds defaults to None, resolved via
    _get_person_moment_cooldown_seconds() (config.json-driven, falling back
    to _PERSON_MOMENT_COOLDOWN_SECONDS) rather than baking a fixed default
    into the function signature — a signature default is evaluated once at
    module-import time and would freeze the value for the process lifetime,
    defeating the whole point of making this configurable. Callers may still
    pass an explicit value (tests do, to force known cooldown windows).

    Boolean gate, not the 3-tier full/others/suppress classification the
    general per-node ledger uses — a single rotating prose sentence has no
    natural "demoted" form (you either show the sentence or you don't), so
    this deliberately does not reuse _classify_suppression's tiering (a
    documented judgment call — see PR body).
    """
    if cooldown_seconds is None:
        cooldown_seconds = _get_person_moment_cooldown_seconds()
    last = _person_moment_last_fired_at(person_id)
    if last is None:
        return False
    return (time.time() - last) < cooldown_seconds


def _record_person_moment_render(person_id: str) -> None:
    """Append a moment-fire event to the shared reserved bucket. Best-effort;
    swallows all failures (advisory cooldown bookkeeping, never blocks a
    render). Bounded retention so this one bucket key doesn't grow unbounded
    across the install's lifetime.
    """
    try:
        ledger = _read_person_moment_ledger()
        entries = ledger.get(_PERSON_MOMENT_LEDGER_KEY, [])
        if not isinstance(entries, list):
            entries = []
        entries.append({"ts": time.time(), "ids": [f"{person_id}:moment"]})
        entries = entries[-_PERSON_MOMENT_LEDGER_RETENTION:]
        ledger[_PERSON_MOMENT_LEDGER_KEY] = entries
        _write_person_moment_ledger(ledger)
    except Exception:
        pass


def _select_and_render_person_moment(
    conn: sqlite3.Connection, node_id: str,
) -> "str | None":
    """Select this person's next rotating special moment and, if the
    cross-surface cooldown gate allows it, render it — committing the cursor
    advance (metadata.special_moment_cursor, DB write) and the cooldown
    record together, so the cursor only moves when the moment is ACTUALLY
    shown (per issue #1940 / Kepler's design comment).

    Re-reads metadata fresh from the DB (the moment list may be stale
    relative to special_moments' own FIFO capacity-rotation in
    _add_special_moment_impl — a DIFFERENT mechanism this function does not
    touch), then advances the cursor with the shared compare-and-set
    engram_moment_cursor.advance_moment_cursor FROM the cursor it read
    (#3856): one SQL statement that touches only that key, so a concurrent
    engram_add_special_moment / engram_update_person edit is not lost and two
    concurrent fires never skip a moment. On `stale` (someone advanced
    first) the moment still renders.

    special_moment_cursor is an ever-incrementing counter, modulo'd against
    the CURRENT list length at selection time rather than stored pre-wrapped,
    so a FIFO pop elsewhere never desyncs an out-of-range stored index.

    No moments, cooldown active, node not found, or a malformed moment entry
    → None (no render attempted, no side effects). Best-effort on the DB
    write (fail-open — a persistence hiccup here must never hide otherwise-
    good content from the caller); the cooldown record still fires even if
    the cursor write failed, since the moment WAS shown to the caller either
    way.
    """
    row = conn.execute("SELECT metadata FROM nodes WHERE id = ?", (node_id,)).fetchone()
    if not row:
        return None
    meta = core._metadata_dict(row["metadata"])
    moments = meta.get("special_moments")
    if not isinstance(moments, list) or not moments:
        return None
    if _person_moment_in_cooldown(node_id):
        return None
    cursor = engram_moment_cursor.read_cursor(meta.get("special_moment_cursor"))
    idx = cursor % len(moments)
    moment = moments[idx]
    if not isinstance(moment, dict):
        return None
    description = moment.get("description")
    if not description:
        return None
    try:
        # #3856: compare-and-set FROM the cursor this moment was selected at; `stale` (someone advanced
        # first) is not an error -- the moment still renders, as before.
        engram_moment_cursor.advance_moment_cursor(conn, node_id, cursor)
        conn.commit()
    except Exception:
        pass  # best-effort cursor persistence; moment still renders below
    _record_person_moment_render(node_id)
    return description


def _tier1_fallback_text(node: dict) -> str:
    """Text a Tier-1 entry falls back to when the node has no recall_summary.

    Prediction nodes keep their text in ``predicted_event`` and have a NULL
    ``claim`` (#2328); every other node uses ``claim``.  Mirrors the
    ``predicted_event or claim`` order used for prediction nodes in
    engram_core.  A real claim still wins for non-prediction nodes.
    """
    if node.get("type") == "prediction":
        return node.get("predicted_event") or node.get("claim") or ""
    return node.get("claim") or ""


def _build_tiered_results(
    results: list[dict],
    summary_top_k: int,
    conn: "sqlite3.Connection | None" = None,
) -> list[dict]:
    """Convert a ranked list of node dicts to the Wave-C tiered return shape.

    Tier 1 (first ``summary_top_k`` entries):
        {"id": "...", "summary": "<recall_summary or truncated claim>"}

    Tier 2 (remaining entries):
        {"id": "...", "keywords": [...]}   if recall_keywords present and non-empty
        {"id": "..."}                       otherwise (bare-ID, intentional)

    Ordering = input ranking order.  No score or position fields.
    Type is carried by the ID prefix (ax_, ob_, dv_, etc.).

    Note: for engram_query_pattern, Tier 2 entries are bare-ID because the
    per-pattern result builders construct dicts from raw SQL without pulling
    recall_keywords.  Future enhancement: update each ``_pattern_*`` function
    to include ``recall_keywords`` for richer Tier 2 rendering on pattern
    queries.

    Person nodes (#1940): pronouns/relation/trust_tier are added to BOTH
    tiers when populated on the input node dict (cheap fields, no tier
    gating — matches the issue's "always, when populated" contract).
    special_moment (prose) is TIER-1-ONLY, mirroring recall_summary's own
    tier gating — Tier 2 stays keyword-lightweight by design, and a 40-100
    word relational moment has no more business in a keyword-only entry than
    a full recall_summary would (a judgment call, not spec-mandated —
    flagged in the PR body). Requires conn (server-side callers only —
    _query_impl passes its own connection; engram_query_pattern's call site
    doesn't pass conn, so person nodes there simply never attempt a moment,
    which is fine since query_pattern candidates aren't person-node search
    results in practice).

    Args:
        results: Ranked list of node dicts (already processed — metadata stripped,
            neighbors added for engram_query; raw pattern dicts for query_pattern).
        summary_top_k: How many top entries get summaries.  0 = all tier-2;
            >= len(results) = all tier-1.  Caller is responsible for clamping
            to valid range before calling.
        conn: optional live DB connection — enables the person special-moment
            selection+render (needs a DB write for the rotation cursor).
            Omitted (None) → person nodes still get pronouns/relation/
            trust_tier, just never a special_moment.
    """
    tiered: list[dict] = []
    for i, node in enumerate(results):
        node_id = node.get("id", "")
        confidence = node.get("confidence")
        is_tier1 = i < summary_top_k

        person_fields: dict = {}
        if node.get("type") == "person":
            if node.get("pronouns"):
                person_fields["pronouns"] = node["pronouns"]
            if node.get("relation"):
                person_fields["relation"] = node["relation"]
            if node.get("trust_tier"):
                person_fields["trust_tier"] = node["trust_tier"]
            if is_tier1 and conn is not None and node_id:
                moment_text = _select_and_render_person_moment(conn, node_id)
                if moment_text:
                    person_fields["special_moment"] = moment_text

        if is_tier1:
            # Tier 1: prefer recall_summary, fall back to truncated claim
            # (or, for a prediction node whose claim is NULL by design, the
            # truncated predicted_event, #2328).
            summary = node.get("recall_summary") or None
            if not summary:
                claim = _tier1_fallback_text(node)
                summary = (claim[:160] + "...") if len(claim) > 160 else claim
            entry = {"id": node_id, "confidence": confidence, "summary": summary}
        else:
            # Tier 2: prefer recall_keywords; bare-ID (+ confidence) if missing/empty.
            kw = node.get("recall_keywords")
            # recall_keywords may arrive as a list (already parsed by _node_to_dict)
            # or as a JSON string if the node came from a pattern impl that does
            # its own dict construction.  Normalise here.
            if isinstance(kw, str):
                try:
                    kw = json.loads(kw)
                except (ValueError, json.JSONDecodeError):
                    kw = None
            if kw:
                entry = {"id": node_id, "confidence": confidence, "keywords": kw}
            else:
                entry = {"id": node_id, "confidence": confidence}
        entry.update(person_fields)
        if node.get("below_tier_floor"):
            entry["below_tier_floor"] = True  # #3058
        tiered.append(entry)
    return tiered


def _conn_total_count(where_clause: str, params: list) -> int:
    """Run COUNT(*) for the given WHERE clause. Helper for _list_impl."""
    conn = core._get_db()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM nodes WHERE {where_clause}", params).fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Impl functions (moved from server.py)
# ---------------------------------------------------------------------------

# #3458 half C — per-candidate ranking signals exposed on the surface response.
# name -> key on the ranked row it is read from. Read-only: a key the row lacks
# is None (never computed here), so the ledger can tell "absent" from a value.
# #3551 adds `ranked` (set in _search_nodes: True = composite-ranked, False =
# special-type bypass row, whose null composite_score is by design); a seventh
# entry in the same dict, so signals_present and the ledger reader pick it up.
_SURFACE_SIGNAL_ROW_KEYS = {
    "similarity": "similarity",
    "importance_score": "importance_score",
    "utility": "utility_score",
    "composite_score": "composite_score",
    "match_type": "match_type",
    "recall_turn": "recall_turn",
    "ranked": "ranked",
}


def _surface_signals(row: dict) -> dict:
    """The #3458 ranking signals (+ #3551 `ranked`) for one row (None when absent)."""
    return {name: row.get(key) for name, key in _SURFACE_SIGNAL_ROW_KEYS.items()}


def _named_persons(conn, query: str) -> "tuple[list[dict], int]":
    """Current person nodes whose name or alias stands in `query` (#5287).

    Returns (cards, overflow): at most core.MAX_NAMED_PERSON_CARDS dicts
    {id, name, pronouns, relation}, ordered by each person's earliest match in
    the query, and the count of the named persons beyond that cap. The
    self-anchor is excluded. An alias counts only if core.person_alias_counts
    says so; the name counts at any length. trust_tier is never read.
    Fail-open: a failure gives ([], 0), never a broken recall.
    """
    try:
        rows = conn.execute(
            "SELECT id, metadata FROM nodes "
            "WHERE type = 'person' AND is_current = 1"
        ).fetchall()
        text_lower = query.lower()
        found = []
        for row in rows:
            meta = core._metadata_dict(row["metadata"])
            if meta.get("is_self"):
                continue
            name = meta.get("name")
            name = name.strip() if isinstance(name, str) else ""
            vocab = [name]
            aliases = meta.get("aliases")
            if isinstance(aliases, list):
                for alias in aliases:
                    if not isinstance(alias, str):
                        continue
                    alias = alias.strip()
                    if core.person_alias_counts(alias):
                        vocab.append(alias)
            positions = [core.person_term_position(t, text_lower) for t in vocab]
            positions = [p for p in positions if p is not None]
            if not positions:
                continue
            pronouns = meta.get("pronouns")
            found.append((min(positions), row["id"], {
                "id": row["id"],
                "name": name or row["id"],
                "pronouns": pronouns if isinstance(pronouns, str) else "",
                "relation": core.person_relation(meta),
            }))
        found.sort(key=lambda item: item[:2])
        cards = [item[2] for item in found[:core.MAX_NAMED_PERSON_CARDS]]
        return cards, len(found) - len(cards)
    except Exception:
        logging.getLogger(__name__).debug(
            "named-person scan failed", exc_info=True)
        return [], 0


def _note_failed_search(reply: dict, search: dict) -> None:
    """Add `semantic_search` to `reply` iff `_search_nodes` reported a failed semantic search (#5453)."""
    if search.get("semantic_search_failed"):
        reply["semantic_search"] = search.get("semantic_search_note", core.SEMANTIC_SEARCH_FAILED_NOTE)


def _surface_impl(
    query: str,
    top_k: int = 10,
    semantic: bool = True,
    embed_query: str | None = None,
    include_query_embedding: bool = False,
) -> str:
    """Impl for engram_surface — callable with named kwargs for in-server callers.

    include_query_embedding: opt-in, default False. When True, adds a
    `query_embedding` field (this call's raw embedding vector) to the
    returned summary — used internally by the surface daemon (see
    engram-surface-daemon.py) to feed the render-hook's prompt-similarity
    habituation decay (#257 rec 1 / extends #1700). False by default because
    the vector is machinery, not agent-facing content — a normal
    engram_surface call (from an agent, not the daemon) has no use for a
    384-float array in its own context, so it's opt-in rather than always
    computed+stripped (mirrors the `return_debug` idiom on _search_nodes).

    The no-results early return carries no `signals_present` key; consumers
    treat an absent key as empty (#3458).
    """
    conn = core._get_db()
    try:
        t0 = time.perf_counter()
        search = _search_nodes(conn, query, top_k=top_k, use_semantic=semantic,
                               embed_query=embed_query)
        _surface_elapsed_ms = int((time.perf_counter() - t0) * 1000)
        results = search["results"]
        # #5287: persons NAMED in the query, independent of the search above.
        named_persons, named_overflow = _named_persons(conn, query)

        if not results:
            no_match: dict = {
                "query": query,
                "match_count": 0,
                "message": "No matching nodes found in the knowledge graph.",
            }
            if named_persons:
                no_match["named_persons"] = named_persons
            if named_overflow:
                no_match["named_persons_overflow"] = named_overflow
            if _surface_elapsed_ms > 500:
                no_match["_surface_latency_ms"] = _surface_elapsed_ms
                no_match["_surface_warning"] = (
                    f"Search phase took {_surface_elapsed_ms}ms (>500ms). "
                    "For faster results, retry with semantic=false (FTS-only). "
                    "Issue #819: p95=4.3s tail is under investigation."
                )
            _note_failed_search(no_match, search)
            return json.dumps(no_match)

        # Query embedding for the render-layer's prompt-similarity decay
        # (#257 rec 1 / extends #1700) — computed only when the daemon asks
        # for it (include_query_embedding=True), not on every ordinary
        # engram_surface call, and only past the zero-match early return
        # above (nothing to compare against on a truly empty result, so
        # there's no reason to pay for an embed call that gets discarded).
        # Re-embedding here (rather than threading a vector out of
        # _search_nodes, which many other callers share) keeps this
        # surface-only — no shared-function signature change. Redundant
        # with the embed _search_nodes already did internally, but cheap:
        # the daemon preloads the model specifically so this stays fast.
        # None (not computed / model unavailable) is a valid, expected value
        # — the hook falls back to today's count-only classification on it.
        query_embedding = None
        if include_query_embedding and core._embedder.is_available():
            try:
                model_name = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)
                effective_embed_query = embed_query if embed_query is not None else query
                query_embedding = core._embedder.embed(effective_embed_query, model_name)
            except (core.VectorNotLent, core.LentVectorError):
                raise  # #5438
            except Exception:
                query_embedding = None

        # Snapshot wall-clock now once so every humanized timestamp in this
        # surface response is rendered against the same reading (MECH-2 of
        # the time-awareness derivation / the CLOCK-DRIFT-hygiene derivation).
        now_utc = datetime.now(timezone.utc)

        # --- Type breakdown ---
        type_counts: dict[str, int] = {}
        for n in results:
            t = n.get("type", "unknown")
            type_counts[t] = type_counts.get(t, 0) + 1

        # --- Special nodes (always worth reviewing) ---
        # Covers all SPECIAL_TYPES_BYPASS types: status-bearing (axiom,
        # contradiction, question, conjecture, lesson) and sparse anchor-types
        # (definition, person, goal). All now bypass composite+MMR in
        # _search_nodes, so they can arrive here even when relevance is low.
        # Display cap: top-3 by retrieval order (symmetric with top_claims).
        # Retrieval cap (SPECIAL_POOL_CAP=10) is separate — this is the display
        # slice only.
        special = []
        for n in results:
            ntype = n.get("type", "")
            if ntype in core.SPECIAL_TYPES_BYPASS:
                entry: dict = {
                    "id": n["id"], "type": ntype,
                    "claim": n.get("claim", ""),
                    "created_at": n.get("created_at"),
                    "created_ago": core._humanized_ago(n.get("created_at"), now=now_utc),
                    "created_minutes_ago": core._created_minutes_ago(n.get("created_at"), now=now_utc),
                    "recall_summary": n.get("recall_summary"),
                    "recall_keywords": json.loads(n.get("recall_keywords") or "null"),
                    "signals": _surface_signals(n),
                }
                if ntype == "question":
                    entry["status"] = n.get("status", "open")
                elif ntype == "conjecture":
                    entry["status"] = n.get("status", "open")
                    entry["confidence"] = n.get("confidence")
                elif ntype == "axiom":
                    entry["confidence"] = n.get("confidence")
                elif ntype == "person":
                    # #1940 — surface the typed relational fields the render
                    # layer never read before this fix. Only populated fields
                    # (never a default/placeholder — see issue body). Cursor +
                    # full moments list are attached raw here (read-only,
                    # unselected) so the auto-surface hook (a separate process
                    # that reads this response over the daemon socket) can do
                    # its own suppression-gated selection + cursor-advance —
                    # see engram-surface-hook.py's _select_person_moment_candidate.
                    _pmeta = core._metadata_dict(n.get("metadata"))
                    if _pmeta.get("pronouns"):
                        entry["pronouns"] = _pmeta["pronouns"]
                    _rel = core.person_relation(_pmeta)
                    if _rel:
                        entry["relation"] = _rel
                    if n.get("trust_tier"):
                        entry["trust_tier"] = n.get("trust_tier")
                    _moments = _pmeta.get("special_moments")
                    if isinstance(_moments, list) and _moments:
                        entry["special_moments"] = _moments
                        entry["special_moment_cursor"] = engram_moment_cursor.read_cursor(_pmeta.get("special_moment_cursor"))
                special.append(entry)
        # #5287: a carded person is not listed twice; dropped BEFORE the
        # slice so another special can take the slot. An entry carrying special
        # moments stays: the hook renders and rotates the moment from it.
        carded_ids = {p["id"] for p in named_persons}
        special = [e for e in special
                   if e["id"] not in carded_ids or e.get("special_moments")][:3]

        # --- Top claims (MMR-ordered, non-special) ---
        # Historically this block re-sorted claim_nodes by raw confidence-desc
        # before slicing [:3], which masked the composite+MMR ranked order
        # produced by _search_nodes (ob_NNNN, alpha #178 area 1).
        # The sort is intentionally removed: _search_nodes already delivers
        # results in composite+MMR order, so claim_nodes[:3] preserves that
        # canonical ranking.  All SPECIAL_TYPES_BYPASS types are excluded here
        # — they are surfaced in special_nodes above.
        claim_nodes = [
            n for n in results
            if n.get("type", "") not in (
                "axiom", "contradiction", "question", "conjecture", "evidence",
                "lesson", "definition", "person", "goal",
            )
            and n.get("confidence") is not None
        ]
        top_claims = [
            {
                "id": n["id"], "type": n["type"],
                "claim": n.get("claim", ""),
                "confidence": n.get("confidence"),
                "created_at": n.get("created_at"),
                "created_ago": core._humanized_ago(n.get("created_at"), now=now_utc),
                "created_minutes_ago": core._created_minutes_ago(n.get("created_at"), now=now_utc),
                "recall_summary": n.get("recall_summary"),
                "recall_keywords": json.loads(n.get("recall_keywords") or "null"),
                "signals": _surface_signals(n),
            }
            for n in claim_nodes[:3]
        ]

        # --- Age signal ---
        mem = core._get_memory_config()
        current_turn = mem.get("current_turn", 0)
        recall_turns = [n.get("recall_turn", 0) for n in results if n.get("recall_turn") is not None]
        old_nodes = [n["id"] for n in results if (n.get("recall_turn") or 0) < max(0, current_turn - 2)]

        # Humanized wall-clock range across the matched set — converts the
        # recall_turn-only age signal (which measures checkpoints, not
        # wall-clock) into a real-time cue, covering T4 (gap-since-last-session)
        # of the time-awareness derivation.
        created_ats = [n.get("created_at") for n in results if n.get("created_at")]
        if created_ats:
            newest_iso = max(created_ats)
            oldest_iso = min(created_ats)
            wall_clock_range = {
                "newest_ago": core._humanized_ago(newest_iso, now=now_utc),
                "oldest_ago": core._humanized_ago(oldest_iso, now=now_utc),
            }
        else:
            wall_clock_range = None

        # --- Stale / tainted counts + structured per-node warnings ---
        # MECH-5: in addition to aggregate counts, surface the full
        # warnings shape per-node so agents can act on specific taints
        # without a follow-up engram_inspect call.
        #
        # Single-source-of-truth (Borges, colleague review on #1604/gh#1621):
        # the aggregate counts and the per-node ⚠ markers must derive from
        # the SAME source (warned_nodes / _extract_warnings), not from an
        # independent raw string-match. The prior raw-match approach
        # ('"stale_by": [' in meta_str) matches even an EMPTY stale_by: []
        # list, while _extract_warnings correctly treats an empty list as
        # "not actually tainted/stale" and omits it — so the two signals
        # could silently disagree (a visible "Warnings: 2 stale" with only
        # one, or zero, ⚠ STALE marker actually shown). Computing the counts
        # from warned_nodes (built below via _extract_warnings) makes that
        # drift structurally impossible.
        warned_nodes: dict[str, dict] = {}
        for n in results:
            w = _extract_warnings(n["id"], conn)
            if w:
                warned_nodes[n["id"]] = w
        stale_count = sum(1 for w in warned_nodes.values() if w.get("stale_by"))
        tainted_count = sum(1 for w in warned_nodes.values() if w.get("tainted_by"))
        # Attach warnings inline on top_claims / special entries so callers
        # can notice without cross-referencing the warned_nodes map.
        for entry in top_claims:
            if entry["id"] in warned_nodes:
                entry["warnings"] = warned_nodes[entry["id"]]
        for entry in special:
            if entry["id"] in warned_nodes:
                entry["warnings"] = warned_nodes[entry["id"]]

        # --- All matched IDs for follow-up ---
        matched_ids = [n["id"] for n in results]

        # --- Per-node metadata for "Others" digest rendering (Lei 2026-05-19 PM) ---
        # Surfaces id + type + recall_keywords for every matched node so the
        # hook can render a faceted "Others:" list with keyword prefixes for
        # the nodes not in top_claims/special_nodes. Keywords-only (no summary)
        # keeps the lossy-by-design noetic-register principle intact: the agent
        # gets a richer index for "which one should I deliberate-recall on"
        # without flooding context with claim content.
        matched_meta = []
        for n in results:
            kw_raw = n.get("recall_keywords")
            try:
                kw = json.loads(kw_raw) if kw_raw else None
            except (json.JSONDecodeError, TypeError):
                kw = None
            meta_entry = {
                "id": n["id"],
                "type": n.get("type"),
                "recall_keywords": kw,
                # Additive, same computation as special_nodes/top_claims
                # above — needed so the same-session-echo guard (#257 rec 2)
                # can evaluate Others/matched_meta-only candidates too, not
                # just the top-3 specials/top_claims. Without this, a node
                # that never ranks into the top 3 of its category (or an
                # `evidence`-type node, which never appears in either
                # section at all) could never be echo-guarded regardless of
                # how recently it was created (colleague-review catch, PR
                # #1779 round 1).
                "created_at": n.get("created_at"),
                "created_minutes_ago": core._created_minutes_ago(n.get("created_at"), now=now_utc),
                "signals": _surface_signals(n),
            }
            # Lightweight boolean taint/staleness signal (MECH-5 follow-up) —
            # reuse the warned_nodes map already built above rather than
            # recomputing. Others is keyword-only/lossy-by-design, so only a
            # boolean pair is attached here (not the full warnings dict);
            # omitted entirely for clean nodes, matching the top_claims /
            # special_nodes convention of omitting "warnings" when absent.
            w = warned_nodes.get(n["id"])
            if w:
                if w.get("tainted_by"):
                    meta_entry["tainted"] = True
                if w.get("stale_by"):
                    meta_entry["stale"] = True
            matched_meta.append(meta_entry)

        summary = {
            "query": query,
            "match_count": len(results),
            "type_counts": type_counts,
            "special_nodes": special,
            "top_claims": top_claims,
            "age": {
                "current_turn": current_turn,
                "recall_turn_range": [min(recall_turns), max(recall_turns)] if recall_turns else None,
                "wall_clock_range": wall_clock_range,
                "not_recalled_recently": old_nodes,
            },
            "issues": {},
            "matched_ids": matched_ids,
            "matched_meta": matched_meta,
            # Signal names non-null on >=1 candidate (#3458): lets a reader
            # tell "absent on this build" from "null for this node".
            "signals_present": [
                name for name in _SURFACE_SIGNAL_ROW_KEYS
                if any(m["signals"][name] is not None for m in matched_meta)
            ],
            "search_methods": {
                "keyword_matches": search["keyword_matches"],
                "semantic_matches": search["semantic_matches"],
                "semantic_available": search["semantic_available"],
            },
            "hint": "Use engram_inspect(node_id) for full detail on a specific node, or engram_get_subgraph(node_id) for full evidence chain.",
        }
        _note_failed_search(summary, search)
        if named_persons:
            summary["named_persons"] = named_persons
        if named_overflow:
            summary["named_persons_overflow"] = named_overflow
        if stale_count:
            summary["issues"]["stale_nodes"] = stale_count
        if tainted_count:
            summary["issues"]["tainted_nodes"] = tainted_count
        if warned_nodes:
            summary["issues"]["warnings_by_id"] = warned_nodes

        # --- Tier A/B comparison (ob_NNNN, the keyword-recognition-signal conjecture) ---
        test_config = mem.get("test")
        if test_config and test_config.get("enabled"):
            test_max = test_config.get("tier2_max_nodes", core.DEFAULT_TIER2_MAX_NODES)
            # Test threshold comes from the SAME function as the real one (with
            # the test cap as a parameter), so the two can never disagree about
            # which population is counted. total_current is the searchable
            # population (evidence excluded) -- the "total_searchable" below.
            total_current = conn.execute(
                f"SELECT COUNT(*) as c FROM nodes WHERE {core._searchable_where_sql()}"
            ).fetchone()["c"]
            test_threshold = core._get_tier_threshold(conn, 2, max_nodes=test_max)

            # Check which base results would be excluded by test config
            tier2_threshold_base = core._get_tier_threshold(conn, 2)
            surviving_ids = set()
            excluded = []
            for n in results:
                imp = n.get("importance_score", 0) or 0
                if imp < test_threshold:
                    excluded.append(n)
                else:
                    surviving_ids.add(n["id"])

            # For each excluded node, check 1-hop reachability from surviving nodes
            excluded_details = []
            for n in excluded:
                neighbors = _get_neighbors(conn, n["id"])
                reachable_via = [
                    nb["neighbor_id"] for nb in neighbors
                    if nb["neighbor_id"] in surviving_ids
                ]
                excluded_details.append({
                    "id": n["id"],
                    "type": n.get("type", ""),
                    "claim": (n.get("claim") or "")[:100],
                    "importance_score": round(n.get("importance_score", 0) or 0, 4),
                    "reachable_via": reachable_via[:3],
                })

            reachable_count = sum(1 for e in excluded_details if e["reachable_via"])
            summary["tier_ab"] = {
                "base": {
                    "tier2_max_nodes": mem.get("tier2_max_nodes", core.DEFAULT_TIER2_MAX_NODES),
                    "threshold": round(tier2_threshold_base, 4),
                    "total_searchable": total_current,
                },
                "test": {
                    "tier2_max_nodes": test_max,
                    "threshold": round(test_threshold, 4),
                    "total_searchable": min(total_current, test_max),
                },
                "results_excluded_by_test": len(excluded_details),
                "excluded_but_reachable": reachable_count,
                "excluded_and_orphaned": len(excluded_details) - reachable_count,
                "excluded_details": excluded_details,
                "interpretation": (
                    f"Of {len(results)} results, {len(excluded_details)} would be excluded "
                    f"by test config (tier2={test_max}). "
                    f"{reachable_count} of those are reachable via 1-hop graph links "
                    f"from surviving results (recallable through thinking chains). "
                    f"{len(excluded_details) - reachable_count} would be truly lost."
                ),
            }

        if _surface_elapsed_ms > 500:
            summary["_surface_latency_ms"] = _surface_elapsed_ms
            summary["_surface_warning"] = (
                f"Search phase took {_surface_elapsed_ms}ms (>500ms). "
                "For faster results, retry with semantic=false (FTS-only). "
                "Issue #819: p95=4.3s tail is under investigation."
            )

        # Added after _strip_agent_facing rather than exempted within it: the
        # strip list is a static denylist applied to every summary regardless
        # of caller, and this field's presence is itself opt-in
        # (include_query_embedding) — adding the key post-strip keeps the
        # strip semantics simple (it still strips this field from anything
        # that reaches it via a path OTHER than this explicit opt-in).
        result_json = core._strip_agent_facing(summary)
        if include_query_embedding:
            result_json["query_embedding"] = query_embedding
        return json.dumps(result_json)
    finally:
        conn.close()


def _inspect_impl(
    node_id: str,
    view: str = "recall",
    dream_mode: bool = False,
    include_superseded: bool = False,
) -> str:
    """Impl for engram_inspect — callable with named kwargs for in-server callers."""
    _VALID_VIEWS = {"recall", "deep", "edges"}
    if view not in _VALID_VIEWS:
        return json.dumps({
            "error": f"Invalid view '{view}'. Must be one of: recall, deep, edges."
        })

    conn = core._get_db()
    try:
        row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if not row:
            return json.dumps({"error": f"Node '{node_id}' not found."})

        # For edges view, skip the heavy node fetch — just need id + type.
        if view == "edges":
            node_type = row["type"]

            # Refresh + reward still fire for edges view (deliberate probe).
            if not dream_mode:
                _refresh_recall(conn, [node_id])
                core._utility_reward(conn, [node_id], action="inspect")
                conn.commit()

            # edges view is pure-topology browsing: the early-return here is intentional —
            # it skips the question-node last_assessed_at bump below (pure-topology calls
            # should not carry assessment side-effects).
            return json.dumps(core._strip_agent_facing(
                _build_inspect_edges_view(conn, node_id, node_type,
                                          include_superseded=include_superseded)
            ))

        # recall + deep: build the full node dict.
        node = core._node_to_dict(row)

        # Parse metadata for structured fields (needed by both recall + deep).
        meta = {}
        if node.get("metadata"):
            try:
                meta = json.loads(node["metadata"])
            except (json.JSONDecodeError, TypeError):
                pass
        node["parsed_metadata"] = meta

        # MECH-2 (the time-awareness derivation): render humanized wall-clock ages alongside the
        # ISO timestamps the schema already stores. Additive — the ISO fields
        # stay, so precision isn't lost. `created_ago` is always rendered;
        # the other two only if the source field is present.
        now_utc = datetime.now(timezone.utc)
        node["created_ago"] = core._humanized_ago(node.get("created_at"), now=now_utc)
        if node.get("focused_at"):
            node["focused_ago"] = core._humanized_ago(node.get("focused_at"), now=now_utc)
        if node.get("last_assessed_at"):
            node["last_assessed_ago"] = core._humanized_ago(node.get("last_assessed_at"), now=now_utc)

        # MECH-5: surface taint / stale as a top-level warning.
        warnings = _extract_warnings(node_id, conn)

        # Refresh recall on the target node ONLY (skip in dream mode)
        if not dream_mode:
            _refresh_recall(conn, [node_id])
            core._utility_reward(conn, [node_id], action="inspect")
            conn.commit()

        # Update assessment timestamp on question nodes (orthogonal to dream_mode)
        if node.get("type") == "question":
            conn.execute(
                "UPDATE nodes SET last_assessed_turn = ?, last_assessed_at = ? WHERE id = ?",
                (core._get_current_turn(), core._now(), node_id),
            )
            conn.commit()

        if view == "recall":
            return json.dumps(core._strip_agent_facing(
                _build_inspect_recall_view(conn, node, node_id, dream_mode, warnings,
                                           include_superseded=include_superseded)
            ))
        else:  # view == "deep"
            return json.dumps(core._strip_agent_facing(
                _build_inspect_deep_view(conn, node, node_id, dream_mode, warnings,
                                          include_superseded=include_superseded)
            ))
    finally:
        conn.close()


def _parse_type_filter(types: str) -> Optional[set]:
    """The ``types`` CSV as a set of canonical node types (aliases resolved), or
    None when empty. The one parse shared by _search_nodes and the engram_query
    note."""
    type_filter = set(t.strip() for t in core._as_csv(types).split(",") if t.strip()) or None
    if type_filter:
        type_filter = {_TYPE_ALIASES.get(t, t) for t in type_filter}
    return type_filter


def _search_excluded_types_note(types: str) -> Optional[str]:
    """A short note when ``types`` names a SEARCH_EXCLUDED_TYPES type, else None.

    All requested types excluded -> the empty result is explained (it is not
    "no matches"); mixed -> the excluded ones are named as ignored. The type
    names come from core.SEARCH_EXCLUDED_TYPES, never a literal.
    """
    type_filter = _parse_type_filter(types)
    if not type_filter:
        return None
    ignored = sorted(type_filter & set(core.SEARCH_EXCLUDED_TYPES))
    if not ignored:
        return None
    names = ", ".join(ignored)
    list_hints = " or ".join(f"engram_list with node_type={t}" for t in ignored)
    if type_filter <= set(core.SEARCH_EXCLUDED_TYPES):
        return (f"{names} is never a search result, so this query matches nothing "
                f"by design; to list it use {list_hints}.")
    return (f"{names} ignored: never a search result; the other requested types "
            f"were searched normally. To list it use {list_hints}.")


def _query_impl(
    query: str,
    types: str = "",
    min_confidence: float = 0.0,
    include_superseded: bool = False,
    top_k: int = 10,
    return_debug: bool = False,
    summary_top_k: int = 3,
    refresh_recall: bool = True,
) -> str:
    """Impl for engram_query — callable with named kwargs for in-server callers."""
    conn = core._get_db()
    try:
        excluded_note = _search_excluded_types_note(types)
        search = _search_nodes(
            conn, query, types=types, min_confidence=min_confidence,
            include_superseded=include_superseded, top_k=top_k,
            return_debug=return_debug,
            apply_tier_floor=False,  # #3058: deliberate recall searches every node
        )

        # Enrich results with neighbors (needed for both debug + tiered paths:
        # debug returns the full enriched dicts; tiered path needs recall_keywords
        # which come from _node_to_dict / _search_nodes, but warnings need conn).
        output = []
        for node in search["results"]:
            # MECH-5: extract warnings BEFORE popping metadata so agents
            # reading query results see taint / stale status.
            w = _extract_warnings(node.get("id"), conn)
            # #1940: extract the typed relational fields BEFORE popping
            # metadata, same ordering discipline as the warnings extraction
            # above. Gated on `not return_debug`: return_debug=True's
            # contract is "preserve full legacy shape verbatim" (eval/harness
            # contract per the docstring below), so no new fields are added
            # to node dicts on that path by THIS extraction — metadata is
            # popped unconditionally either way (see node.pop("metadata", ...)
            # below). Note return_debug=True result rows DO gain two additive
            # fields, `composite_score` (#3458) and `ranked` (#3551), both set in
            # _search_nodes, plus `below_tier_floor` (#3058, only on results
            # strictly below the auto-surface floor);
            # `debug.per_result` is unchanged.
            # trust_tier needs no extraction here — it's already a raw
            # column carried through by _node_to_dict unconditionally.
            if not return_debug and node.get("type") == "person":
                _pmeta = core._metadata_dict(node.get("metadata"))
                if _pmeta.get("pronouns"):
                    node["pronouns"] = _pmeta["pronouns"]
                _rel = core.person_relation(_pmeta)
                if _rel:
                    node["relation"] = _rel
            node.pop("metadata", None)
            node["neighbors"] = _get_neighbors(conn, node["id"])
            if w:
                node["warnings"] = w
            output.append(node)

        # Refresh recall for all accessed nodes. refresh_recall=False is the
        # read-only measurement mode (#3362): ranking above is already done and
        # is unaffected; only the re-stamp write is skipped (mirrors
        # engram_inspect's dream_mode skip).
        if output and refresh_recall:
            accessed_ids = [n["id"] for n in output]
            _refresh_recall(conn, accessed_ids)

        # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
        # Decision context: query length + result count + type filter used.
        # source_class_filter is not a parameter of engram_query (only type
        # filter exists); emitted as None. Noted in phase-3 F1 handoff.
        # alpha #2574 WS5: site attestation + outcome recording +
        # protection (docs/internal/2574-telemetry-design.md §1/§4/§5) -- new,
        # narrowly-scoped try/except; see engram_derive.py's _derive_impl
        # blocked-path site for the full rationale. This function's own
        # try/finally has no except, so an uncaught raise here would
        # propagate straight out of this MCP tool call, breaching §8.
        _site = "server.engram_query"
        try:
            _had_emitter = Emitter.get() is not None
            _uid = emit_if_initialized(
                event_type="engram.tool.engram_call",
                level=1,
                data={
                    "tool_name": "engram_query",
                    "query_text_len": len(query),
                    "result_count": len(output),
                    "type_filter": types or None,
                    "source_class_filter": None,
                    "refresh_recall": bool(refresh_recall),
                },
                site="server.engram_query",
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

        # return_debug=True: preserve full legacy shape verbatim (eval/harness contract).
        if return_debug:
            response_body: dict = {
                "query": query,
                "results": output,
                "count": len(output),
                "search_methods": {
                    "keyword_matches": search["keyword_matches"],
                    "semantic_matches": search["semantic_matches"],
                    "semantic_available": search["semantic_available"],
                },
                "message": (
                    f"Found {len(output)} matching node(s)."
                    if output
                    else "No matching nodes found in the knowledge graph."
                ),
            }
            _note_failed_search(response_body, search)
            if "debug" in search:
                response_body["debug"] = search["debug"]
            if excluded_note:
                response_body["note"] = excluded_note
            if not refresh_recall:
                response_body["refresh_recall"] = False
            return json.dumps(core._strip_agent_facing(response_body))

        # Default path: tiered summary/keywords shape (Wave C recall_summary rollout).
        # Clamp summary_top_k to [0, len(output)] so callers don't have to worry
        # about off-by-one edge cases.
        effective_top_k = max(0, min(summary_top_k, len(output)))
        # The default conn=conn lets a person node in the Tier-1 top-k go
        # through _select_and_render_person_moment, which rotates
        # metadata.special_moment_cursor (UPDATE + commit) and burns the
        # cross-surface cooldown ledger -- a write. refresh_recall=False is
        # the read-only measurement mode, so pass conn=None: person nodes then
        # simply never attempt a moment (same as engram_query_pattern).
        tiered = _build_tiered_results(
            output, effective_top_k,
            conn=conn if refresh_recall else None,
        )
        tiered_body = {
            "results": tiered,
            "query": query,
            "total_matches": len(output),
        }
        _note_failed_search(tiered_body, search)
        if excluded_note:
            tiered_body["note"] = excluded_note
        if not refresh_recall:
            tiered_body["refresh_recall"] = False
        return json.dumps(core._strip_agent_facing(tiered_body))
    finally:
        conn.close()


def _subgraph_impl(
    node_id: str,
    depth: int = 2,
    direction: str = "both",
    view: str = "recall",
    dream_mode: bool = False,
) -> str:
    """Impl for engram_get_subgraph — callable with named kwargs for in-server callers."""
    if view not in ("recall", "edges"):
        if view == "deep":
            return json.dumps({
                "error": (
                    "view='deep' is not supported by engram_get_subgraph. "
                    "Use engram_inspect(node_id, view='deep') for full node content."
                )
            })
        return json.dumps({
            "error": f"Invalid view '{view}'. Valid values: 'recall', 'edges'."
        })

    if direction not in ("up", "down", "both"):
        return json.dumps({
            "error": f"Invalid direction '{direction}'. Valid values: 'up', 'down', 'both'."
        })

    conn = core._get_db()
    try:
        root_row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if not root_row:
            return json.dumps({"error": f"Node '{node_id}' not found."})

        # BFS traversal — track hop_distance per node.
        # visited maps node_id → hop_distance
        visited: dict[str, int] = {}
        edges_out: list[dict] = []

        queue: deque[tuple[str, int]] = deque()
        queue.append((node_id, 0))

        while queue:
            nid, hop = queue.popleft()
            if nid in visited:
                continue
            visited[nid] = hop

            if hop >= depth:
                # At the depth boundary — record the node but don't traverse further
                continue

            # Traverse edges based on direction
            if direction in ("up", "both"):
                # Outgoing edges from this node (toward evidence/sources)
                outgoing = conn.execute(
                    "SELECT * FROM edges WHERE source_id = ?", (nid,)
                ).fetchall()
                for e in outgoing:
                    edges_out.append(dict(e))
                    if e["target_id"] not in visited:
                        queue.append((e["target_id"], hop + 1))

            if direction in ("down", "both"):
                # Incoming edges to this node (toward dependents)
                incoming = conn.execute(
                    "SELECT * FROM edges WHERE target_id = ?", (nid,)
                ).fetchall()
                for e in incoming:
                    edges_out.append(dict(e))
                    if e["source_id"] not in visited:
                        queue.append((e["source_id"], hop + 1))

        # Deduplicate edges (source_id, target_id, relation) and keep only those
        # where BOTH endpoints are in the subgraph (topology truncation rule).
        seen_edge_keys: set[tuple] = set()
        unique_edges: list[dict] = []
        for e in edges_out:
            src, tgt, rel = e["source_id"], e["target_id"], e["relation"]
            key = (src, tgt, rel)
            if key in seen_edge_keys:
                continue
            # Drop boundary edges whose far endpoint is outside the subgraph
            if src not in visited or tgt not in visited:
                continue
            seen_edge_keys.add(key)
            edge_entry: dict = {"source_id": src, "target_id": tgt, "relation": rel}
            _with_edge_metadata(edge_entry, e["metadata"])
            unique_edges.append(edge_entry)

        # Build adjacency-map topology: keyed by source node ID.
        # Each entry: {to, relation, direction (outgoing/incoming relative to key node)}
        topology: dict[str, list[dict]] = {nid: [] for nid in visited}
        for e in unique_edges:
            src, tgt, rel = e["source_id"], e["target_id"], e["relation"]
            entry_out: dict = {"to": tgt, "relation": rel, "direction": "outgoing"}
            entry_in: dict = {"to": src, "relation": rel, "direction": "incoming"}
            if "edge_metadata" in e:
                entry_out["edge_metadata"] = e["edge_metadata"]
                entry_in["edge_metadata"] = e["edge_metadata"]
            topology[src].append(entry_out)
            topology[tgt].append(entry_in)

        # Build content dict for view="recall"
        content: Optional[dict] = None
        if view == "recall":
            content = {}
            for nid, hop in visited.items():
                node_row = conn.execute(
                    "SELECT type, recall_summary, recall_keywords FROM nodes WHERE id = ?",
                    (nid,),
                ).fetchone()
                if not node_row:
                    continue
                entry: dict = {
                    "type": node_row["type"],
                    "hop_distance": hop,
                }
                kw_raw = node_row["recall_keywords"]
                kw = None
                if kw_raw:
                    try:
                        kw = json.loads(kw_raw)
                    except (json.JSONDecodeError, TypeError):
                        kw = None
                if kw is not None:
                    entry["recall_keywords"] = kw
                # recall_summary: root + 1-hop only; suppress at 2+
                if hop <= 1:
                    rs = node_row["recall_summary"]
                    if rs:
                        entry["recall_summary"] = rs
                content[nid] = entry

        # Memory management
        if visited:
            # Utility bump: root only (the agent's explicit USE target)
            core._utility_reward(conn, [node_id], action="subgraph")
            # Recall refresh: all neighbours except root, unless dream_mode
            if not dream_mode:
                neighbor_ids = [nid for nid in visited if nid != node_id]
                if neighbor_ids:
                    _refresh_recall(conn, neighbor_ids)
            conn.commit()

        response: dict = {
            "root": node_id,
            "depth": depth,
            "direction": direction,
            "view": view,
            "dream_mode": dream_mode,
            "topology": topology,
            "node_count": len(visited),
            "edge_count": len(unique_edges),
        }
        if content is not None:
            response["content"] = content

        return json.dumps(core._strip_agent_facing(response))
    finally:
        conn.close()


def _history_impl(
    mode: str = "edits",
    node_id: str = "",
    action: str = "",
    since: str = "",
    limit: int = 50,
) -> str:
    """Impl for engram_history — callable with named kwargs for in-server callers."""
    limit = min(max(limit, 1), 200)
    conn = core._get_db()
    try:
        if mode == "diagnostics":
            query = "SELECT * FROM diagnostic_history"
            params: list = []
            if since:
                query += " WHERE timestamp > ?"
                params.append(since)
            query += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(query, params).fetchall()

            snapshots = []
            for r in rows:
                metrics = json.loads(r["metrics"])
                snapshots.append({
                    "turn": r["turn"],
                    "timestamp": r["timestamp"],
                    "checkpoint_mode": r["checkpoint_mode"],
                    "health_score": metrics.get("health_score"),
                    "total_nodes": metrics.get("structure", {}).get("total_current"),
                    "total_edges": metrics.get("structure", {}).get("total_edges"),
                    "tainted": metrics.get("epistemic", {}).get("tainted_nodes"),
                    "stale": metrics.get("epistemic", {}).get("stale_nodes"),
                    "embedding_pct": metrics.get("memory", {}).get("embedding_coverage", {}).get("coverage_pct"),
                })
            return json.dumps({
                "mode": "diagnostics",
                "count": len(snapshots),
                "snapshots": snapshots,
                "hint": "For full metrics of a specific snapshot, use engram_history with a tighter time filter.",
            })

        # Default: edits mode
        conditions = []
        params = []
        if node_id:
            conditions.append("node_id = ?")
            params.append(node_id)
        if action:
            conditions.append("action = ?")
            params.append(action)
        if since:
            conditions.append("timestamp > ?")
            params.append(since)

        where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        query = f"SELECT * FROM edit_history{where} ORDER BY id DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        entries = []
        for r in rows:
            entries.append({
                "id": r["id"],
                "timestamp": r["timestamp"],
                "turn": r["turn"],
                "action": r["action"],
                "node_id": r["node_id"],
                "node_type": r["node_type"],
                "details": json.loads(r["details"] or "{}"),
            })

        # Total count for context
        count_query = f"SELECT COUNT(*) as c FROM edit_history{where}"
        total = conn.execute(count_query, params[:-1]).fetchone()["c"]

        if node_id:
            core._utility_reward(conn, [node_id], action="history")
            conn.commit()

        return json.dumps({
            "mode": "edits",
            "shown": len(entries),
            "total_matching": total,
            "entries": entries,
        })
    finally:
        conn.close()


def _list_impl(
    node_type: str = "",
    status: str = "",
    sort_by: str = "id",
    sort_order: str = "",
    limit: int = 100,
    filters_json: str = "",
    fields_json: str = "",
    unlimited: bool = False,
    include_superseded: bool = False,
) -> str:
    """Impl for engram_list — callable with named kwargs for in-server callers."""
    from engram_filter import (
        FilterError,
        parse_filters,
        validate_fields,
        contains_field,
        is_metadata_key_field,
        metadata_select_expr,
    )

    structured_mode = bool(filters_json) or bool(fields_json)

    # Parse + validate structured-filter inputs up front so errors are
    # reported before any DB work.
    filter_sql_frag: str = ""
    filter_params: list = []
    projected_fields: list[str] = []
    select_params: list = []  # bound params for projected metadata.<key> expressions

    if filters_json:
        try:
            filters_obj = json.loads(filters_json)
        except json.JSONDecodeError as e:
            return json.dumps({"status": "error", "error": f"filters_json: invalid JSON — {e}"})
        except TypeError:
            return json.dumps({
                "status": "error",
                "error": f"filters_json must be a JSON string, got {type(filters_json).__name__}",
            })
        try:
            filter_sql_frag, filter_params = parse_filters(filters_obj)
        except FilterError as e:
            return json.dumps({"status": "error", "error": str(e)})

        # Conflict check: if filters_json includes a 'type' or 'status' atomic
        # AND the caller also set the legacy kwarg, refuse rather than merge.
        # (Per issue #81 Item 11.) The recursive walk via contains_field is
        # more precise than a textual scan: it inspects condition fields only,
        # avoiding false positives where a value happens to equal "type" or
        # "status" (e.g., {"field": "claim", "op": "contains", "value": "type"}).
        if node_type and contains_field(filters_obj, "type"):
            return json.dumps({
                "status": "error",
                "error": "conflict: 'node_type' kwarg AND a 'type' field in filters_json are both set. Use one or the other."
            })
        if status and contains_field(filters_obj, "status"):
            return json.dumps({
                "status": "error",
                "error": "conflict: 'status' kwarg AND a 'status' field in filters_json are both set. Use one or the other."
            })

    if fields_json:
        try:
            fields_obj = json.loads(fields_json)
        except json.JSONDecodeError as e:
            return json.dumps({"status": "error", "error": f"fields_json: invalid JSON — {e}"})
        except TypeError:
            return json.dumps({
                "status": "error",
                "error": f"fields_json must be a JSON string, got {type(fields_json).__name__}",
            })
        try:
            projected_fields = validate_fields(fields_obj)
        except FilterError as e:
            return json.dumps({"status": "error", "error": str(e)})

    # Build WHERE clause. Default is current-revision only; `include_superseded`
    # opt-in relaxes that predicate so the historical layer becomes visible
    # (text-layer leak audits, e.g., Mao-Cao prototype the text-layer-leak-audit prototype / the text-layer-leak-audit lesson).
    where_parts: list[str] = []
    if not include_superseded:
        where_parts.append("is_current = 1")
    params: list = []
    if node_type:
        if node_type not in core.VALID_NODE_TYPES:
            return json.dumps({
                "status": "error",
                "error": f"Unknown node_type: {node_type!r}. "
                         f"Allowed: {sorted(core.VALID_NODE_TYPES)}",
            })
        where_parts.append("type = ?")
        params.append(node_type)
    if status:
        where_parts.append("status = ?")
        params.append(status)
    if filter_sql_frag:
        where_parts.append(filter_sql_frag)
        params.extend(filter_params)

    # Sentinel: if include_superseded=True AND no other predicates are set,
    # where_parts is empty and `WHERE {where}` would be malformed. The 1=1
    # no-op preserves the existing query-building shape and is harmless.
    if not where_parts:
        where_parts.append("1=1")

    where = " AND ".join(where_parts)

    # Each sort_by key maps to (column, default_direction) rather than a
    # baked-in "column DIRECTION" string, so sort_order can override the
    # direction independently of which column was chosen (issue #3016).
    sort_columns = {
        "id": ("id", "ASC"),
        "created": ("created_at", "DESC"),
        "importance": ("importance_score", "DESC"),
        "recalls": ("recall_count", "DESC"),
        # #3615: the open-question priority signal. The ORDER BY is built
        # specially below (count, then weight, then id ASC), so the column
        # here is only the primary key, `bears_on_count`.
        "bears_on": ("bo_cnt", "DESC"),
    }
    if sort_by and sort_by not in sort_columns:
        return json.dumps({
            "status": "error",
            "error": f"Unknown sort_by: {sort_by!r}. "
                     f"Allowed: {sorted(sort_columns.keys())}",
        })
    column, default_direction = sort_columns.get(sort_by, sort_columns["id"])

    if sort_order and sort_order.lower() not in ("asc", "desc"):
        return json.dumps({
            "status": "error",
            "error": f"Unknown sort_order: {sort_order!r}. "
                     f"Allowed: ['asc', 'desc']",
        })
    resolved_direction = sort_order.upper() if sort_order else default_direction
    order = f"{column} {resolved_direction}"
    if sort_by == "bears_on":
        # #3615: count, then weight (same direction), then id ASC for a stable
        # order. COALESCE: a question with no live bears_on edge has no
        # aggregate row (LEFT JOIN NULL) and counts as 0 / 0.0.
        order = (f"COALESCE(bo_cnt, 0) {resolved_direction}, "
                 f"COALESCE(bo_wt, 0.0) {resolved_direction}, id ASC")

    # Limit semantics (per issue #81 + Lei's state-table refinement):
    #   unlimited=True OR limit=None  → no cap
    #   limit == 0                    → count-only (no rows fetched)
    #   limit > 0                     → cap at that int
    #   limit < 0                     → reject as malformed
    if limit is not None and limit < 0:
        return json.dumps({"status": "error", "error": "limit must be >= 0 or unlimited=True"})

    if unlimited:
        effective_limit = None  # SQL "LIMIT -1" returns all rows; we'll just omit LIMIT
    elif limit == 0:
        effective_limit = 0  # count-only
    elif structured_mode:
        # No hard ceiling in structured-filter mode — caller has the precision
        # they need via filters. The default 100 still applies if they didn't
        # touch limit. Otherwise honor whatever they passed.
        effective_limit = limit
    else:
        # Legacy single-field-mode ceiling of 500.
        effective_limit = max(1, min(limit, 500))

    # Compute total_matched regardless of effective_limit.
    total = _conn_total_count(where, params)

    # Determine columns to fetch.
    if projected_fields:
        # Always include 'id' so callers can correlate even if they didn't
        # ask for it; preserves order otherwise.
        cols_to_fetch = ["id"] + [f for f in projected_fields if f != "id"]
        _sel_parts: list[str] = []
        for c in cols_to_fetch:
            if is_metadata_key_field(c):
                # metadata.<key>: json_extract with a BOUND path; row key stays
                # the requested name because dict(zip(cols_to_fetch, row)) is
                # positional. Absent key / malformed JSON -> NULL (#3402).
                _expr, _p = metadata_select_expr(c)
                _sel_parts.append(_expr)
                select_params.extend(_p)
            else:
                _sel_parts.append(f'"{c}"')
        select_cols = ", ".join(_sel_parts)
    else:
        # Default compact triage shape. recall_summary is fetched alongside
        # claim so the triage entry can surface the curated summary when one
        # has been backfilled (per Wave-D recall_summary rollout).
        cols_to_fetch = [
            "id", "type", "claim", "status", "confidence", "recall_count",
            "importance_score", "created_at", "memory_status", "recall_summary",
        ]
        select_cols = ", ".join(f'"{c}"' for c in cols_to_fetch)

    # #3615: per-question bears_on aggregate (count + summed importance of the
    # CURRENT targets). The grouped-subquery JOIN is used ONLY for
    # sort_by="bears_on" (the ORDER BY needs it, and `limit` must apply after
    # the sort). Every other compact list fetches its page first and then runs
    # one extra query for just the question rows on that page (below), so the
    # default path pays nothing when the page holds no question.
    # Aliased bo_* so no unqualified column in `where`/filters can collide.
    # A retracted/superseded target is excluded: the signal counts live stakes.
    need_bears_on = sort_by == "bears_on"
    from_clause = "nodes"
    if need_bears_on:
        if not projected_fields:
            select_cols += ", COALESCE(bo_cnt, 0), COALESCE(bo_wt, 0.0)"
        from_clause = (
            "nodes LEFT JOIN ("
            "SELECT e.source_id AS bo_src, COUNT(*) AS bo_cnt, "
            "SUM(COALESCE(t.importance_score, 0.0)) AS bo_wt "
            "FROM edges e JOIN nodes t ON t.id = e.target_id "
            "WHERE e.relation = 'bears_on' AND t.is_current = 1 "
            "GROUP BY e.source_id) AS bo ON bo.bo_src = nodes.id"
        )

    if effective_limit == 0:
        rows: list = []
    else:
        conn = core._get_db()
        query = f"SELECT {select_cols} FROM {from_clause} WHERE {where} ORDER BY {order}"
        if effective_limit is not None:
            query += " LIMIT ?"
            rows = conn.execute(query, select_params + params + [effective_limit]).fetchall()
        else:
            rows = conn.execute(query, select_params + params).fetchall()

    entries = []
    if projected_fields:
        # Custom projection: return raw column values keyed by name.
        for row in rows:
            entry = dict(zip(cols_to_fetch, row))
            entries.append(entry)
    else:
        # Default compact triage shape (matches legacy output).
        # The `claim` output key sources from recall_summary when populated
        # (curated dense recognition string; write path accepts up to 279
        # chars, display truncates at LIST_CLAIM_SUMMARY_DISPLAY_CAP with an
        # ellipsis) or falls back to the original claim truncated to
        # LIST_CLAIM_FALLBACK_DISPLAY_CAP chars for legacy nodes that haven't
        # been backfilled yet. Key name unchanged for downstream compat.
        # #3615: when the aggregate was not joined (every sort but
        # "bears_on"), fetch count + live-target weight for just the question
        # rows on this page in ONE query; no question on the page -> no query.
        bo_by_q: dict = {}
        if not need_bears_on:
            q_ids = [r[0] for r in rows if r[1] == "question"]
            if q_ids:
                marks = ",".join("?" * len(q_ids))
                # `+t.is_current` is deliberate: unary plus keeps SQLite from
                # driving this lookup off idx_nodes_current (a scan of every
                # current node, ~230 ms at 20k nodes) instead of the page's
                # own bears_on edges. Pinned by a query-plan test.
                for src, cnt, wt in conn.execute(
                    "SELECT e.source_id, COUNT(*), "
                    "SUM(COALESCE(t.importance_score, 0.0)) "
                    "FROM edges e JOIN nodes t ON t.id = e.target_id "
                    "WHERE e.relation = 'bears_on' AND +t.is_current = 1 "
                    f"AND e.source_id IN ({marks}) GROUP BY e.source_id",
                    q_ids,
                ).fetchall():
                    bo_by_q[src] = (cnt, wt)
        for row in rows:
            (nid, ntype, claim, st, conf, recalls, imp, created, mem_st, rs,
             *bo_cols) = row
            if bo_cols:
                bo_count, bo_weight = bo_cols
            else:
                bo_count, bo_weight = bo_by_q.get(nid, (0, 0.0))
            if rs and len(rs) <= LIST_CLAIM_SUMMARY_DISPLAY_CAP:
                # Display-only bound, independent of the write-path validators
                # (see LIST_CLAIM_SUMMARY_DISPLAY_CAP) — use as-is.
                claim_display = rs
            elif rs:
                # recall_summary longer than the display bound (write path
                # legitimately accepts up to 279 chars) — truncate for
                # display only
                claim_display = rs[:LIST_CLAIM_SUMMARY_DISPLAY_CAP] + "..."
            else:
                # No recall_summary — fall back to truncated claim (legacy behavior)
                claim_display = (
                    (claim[:LIST_CLAIM_FALLBACK_DISPLAY_CAP] + "...")
                    if claim and len(claim) > LIST_CLAIM_FALLBACK_DISPLAY_CAP
                    else (claim or "")
                )
            entry = {
                "id": nid,
                "type": ntype,
                "claim": claim_display,
                "status": st,
                "recall_count": recalls,
                "created": created[:10] if created else None,
            }
            if conf is not None:
                entry["confidence"] = round(conf, 3)
            if ntype == "question":
                # #3615: open-question priority signal (live targets only).
                entry["bears_on_count"] = int(bo_count)
                entry["bears_on_weight"] = round(float(bo_weight), 3)
            entries.append(entry)

    truncated_count = (total - len(entries)) if total > len(entries) else 0

    response = {
        "status": "ok",
        "total_matched": total,
        # total_matching kept as alias for backward compat with any callers
        # that read the legacy field name.
        "total_matching": total,
        "shown": len(entries),
        "truncated": truncated_count,
        "sort_by": sort_by,
        "sort_order": resolved_direction.lower(),
        "mode": "structured" if structured_mode else "single_field",
        "nodes": entries,
    }
    # Legacy single-field mode also reports the resolved filters in the old
    # shape for backward compat with any callers that read that field.
    if not structured_mode:
        response["filters"] = {"type": node_type or "all", "status": status or "all"}
    return json.dumps(core._strip_agent_facing(response))


def _pattern_params(
    preset: str,
    cosine_threshold_override: float = -1.0,
    top_k_override: int = -1,
    min_confidence_override: float = -1.0,
) -> dict:
    """The effective parameters of a pattern call: the preset's, with the overrides that are >= 0."""
    params = dict(PATTERN_QUERY_PRESETS[preset])
    if cosine_threshold_override >= 0:
        params["cosine_threshold"] = cosine_threshold_override
    if top_k_override >= 0:
        params["top_k"] = top_k_override
    if min_confidence_override >= 0:
        params["min_confidence"] = min_confidence_override
    return params


# #5438: the patterns that search by embedding, the ones `_pattern_texts` has a list for. #5297: in the owner these
# need the vector index.
EMBEDDING_PATTERNS = frozenset({"open_question_answerable", "recent_resolution_echo"})


def _pattern_texts(
    conn,
    pattern_name: str,
    preset: str = "balanced",
    cosine_threshold_override: float = -1.0,
    top_k_override: int = -1,
    min_confidence_override: float = -1.0,
    summary_top_k: int = 3,
) -> list[str]:
    """The texts the body of `pattern_name` asks the embedder for. Takes the named arguments of
    `_query_pattern_impl`; no list depends on them but the name. KeyError for a pattern without a list."""
    # Each list is called by name: the telemetry gate follows a call by name, and cannot follow one through a table.
    if pattern_name in EMBEDDING_PATTERNS:
        if pattern_name == "open_question_answerable":
            return _texts_open_question_answerable(conn)
        if pattern_name == "recent_resolution_echo":
            return _texts_recent_resolution_echo(conn)
    raise KeyError(pattern_name)


def _emit_pattern_usage_event(pattern_name: str, preset: str, result_count: int) -> None:
    """The one `engram.tool.engram_call` event and outcome record of an `engram_query_pattern` call. Called by
    `_query_pattern_impl`, or by the server when the body ran in the owner."""
    # --- engram.tool.engram_call event (DESIGN.md §4.2) ---
    # engram_query_pattern has no free-text query; query_text_len is the
    # pattern_name length as a proxy. source_class_filter and type_filter
    # are not parameters of this tool — emitted as None. See phase-3 F1
    # handoff ambiguous-decisions log.
    # alpha #2574 WS5: this site sits with NO surrounding try at all (§0.1)
    # -- a NEW try wraps it (§10), same shape as the batch-summary site in
    # engram_observation.py.
    _site = "server.engram_query_pattern"
    try:
        _had_emitter = Emitter.get() is not None
        _uid = emit_if_initialized(
            event_type="engram.tool.engram_call",
            level=1,
            data={
                "tool_name": "engram_query_pattern",
                "query_text_len": len(pattern_name),
                "result_count": result_count,
                "type_filter": None,
                "source_class_filter": None,
                "pattern_name": pattern_name,
                "preset": preset,
            },
            site="server.engram_query_pattern",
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


def _query_pattern_impl(
    pattern_name: str,
    preset: str = "balanced",
    cosine_threshold_override: float = -1.0,
    top_k_override: int = -1,
    min_confidence_override: float = -1.0,
    summary_top_k: int = 3,
) -> str:
    """Impl for engram_query_pattern — callable with named kwargs for in-server callers."""
    if pattern_name not in PATTERN_QUERY_REGISTRY:
        return json.dumps({
            "error": f"Unknown pattern_name '{pattern_name}'. "
                     f"Registered: {sorted(PATTERN_QUERY_REGISTRY.keys())}.",
        })
    if preset not in PATTERN_QUERY_PRESETS:
        return json.dumps({
            "error": f"Unknown preset '{preset}'. "
                     f"Available: {sorted(PATTERN_QUERY_PRESETS.keys())}.",
        })

    params = _pattern_params(preset, cosine_threshold_override, top_k_override, min_confidence_override)

    conn = core._get_db()
    try:
        impl = PATTERN_QUERY_REGISTRY[pattern_name]
        candidates = impl(conn, params)
    finally:
        conn.close()

    # Telemetry log: internal eval surface — preserved verbatim (the KnowQL-inspired design discipline).
    # The tier transformation applies to the agent-facing return shape only.
    log = functools.partial(_pattern_telemetry_log, pattern_name, preset,
                            {"params_used": params}, candidates)
    held = _HELD_TELEMETRY.get()
    if held is None:
        log()
    else:
        held.append(log)

    # In the owner (vectors lent) the server emits the event: only the server process runs the emitter.
    if not core.vectors_lent():
        _emit_pattern_usage_event(pattern_name, preset, len(candidates))

    # Apply tiered render after pattern-internal ranking is complete.
    # Clamp summary_top_k to [0, len(candidates)].
    effective_top_k = max(0, min(summary_top_k, len(candidates)))
    tiered = _build_tiered_results(candidates, effective_top_k)

    return json.dumps(core._strip_agent_facing({
        "pattern_name": pattern_name,
        "preset": preset,
        "results": tiered,
        "total_matches": len(candidates),
    }))
