"""
Protocol-Governed Knowledge Graph Memory Server
================================================
An MCP server that provides structured knowledge graph operations
for LLM agents, implementing epistemic hierarchy principles:
Evidence → Observation → Derivation, with full provenance tracking,
confidence propagation, and version control via git checkpoints.

MVP tools: ingestion (add_evidence, add_observation),
query (query, get_subgraph), version control (checkpoint, diff).
"""

import base64
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import socket
import sqlite3
import struct
import subprocess
import textwrap
import threading
import time
import uuid as _uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Optional, Union
from urllib.parse import urlparse

from fastmcp import FastMCP

# engram_log_emitter (optional at import time — emit_if_initialized is a
# silent no-op when the singleton has not been initialized, which is the
# normal state for server.py: it runs as a long-lived MCP process serving
# multiple Claude sessions and has no single session_id to bind to.
# alpha #2574 WS5 is Phase 4 -- see the Emitter.init() call in
# `if __name__ == "__main__":` below.
# See alpha #175 (two-level logging architecture) for the spec.
from engram_log_emitter import Emitter, emit_if_initialized  # noqa: E402

# alpha #2574 WS5: engram_telemetry_store.py ships at tier=convenience
# (WS1's own tiering judgment call -- src/build/packaging/tiers.json), while
# server.py ships at tier=essential. A plain top-level import here would
# make an essential-tier module hard-depend on a convenience-tier one,
# breaking an Essential-only build
# (tests/test_tiers_manifest.py::test_import_dep_tier_consistency enforces
# exactly this). Guarded import + no-op stub keeps every MCP tool call
# gating-nothing-T1 (docs/internal/2574-telemetry-design.md §8) even if the store
# ships without it -- same pattern as the four engram_*.py impl modules
# this workstream also touches (engram_derive.py, engram_observation.py,
# engram_query.py, engram_revision.py).
try:
    from engram_telemetry_store import write_telemetry_record  # noqa: E402
except Exception:  # pragma: no cover -- import-failure fallback
    def write_telemetry_record(manifest_id, event_type, fields=None):
        return False

# sqlite-vec (optional): SIMD-accelerated KNN over embeddings, replaces the
# O(N) pure-Python cosine loop in _semantic_search. If the extension fails to
# load (older Python build without enable_load_extension, or module absent),
# we fall back to the legacy Python cosine path — search still works, just
# slowly. Availability is checked once at module import and again per-connection.

# Flipped to False at runtime if extension loading fails on the actual
# connection (some Python sqlite3 builds compile without load_extension).


# ---------------------------------------------------------------------------
# Embedding manager (optional — works without sentence-transformers installed)
# ---------------------------------------------------------------------------



# Global embedding manager instance


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


# Feeling-nudge marker file: written by checkpoint(nap), reflect, and the
# postcompact hook; read-and-cleared by engram_report_feeling. See spec §6
# "Marker file protocol" — drives mechanical nudge_source tagging.

# ── Utility scoring (MemRL-inspired, the MemRL-inspired conjecture) ──
# USE model: bump utility directly on each USE action, α determined by the
# action's intensity-of-impression (Lei 2026-05-19 design call).

# Sandbox guard: set to True when running inside engram_sandbox() context.
# When True, _ensure_data_dir() will refuse to create ~/.engram ($ENGRAM_HOME).

# ---------------------------------------------------------------------------
# WAL/shm self-guard state (#786)
# ---------------------------------------------------------------------------

# Timestamp of last walguard check (epoch float); 0.0 = never checked.
# Throttle interval: run the inode check at most once every 30 seconds.
# Set to True after the first _get_db() call (startup marker-clearing path runs once).
# Set to True after the first skipped-guard log line is emitted (once-per-process).



# Utility Q-update learning rate per USE action. Three tiers per Lei
# 2026-05-19 design call. Numbers preserve the existing α scale.
# Tier 1 (0.15): deep cognitive load — derive / supersede / contradict /
#   resolve / lesson_incident. The agent had to think with the node, not
#   just read it.
# Tier 2 (0.10): moderate engagement — deliberate probes, targeted writes,
#   commitments. The agent acted on the node with intent.
# Tier 3 (0.05): loose touch — focus_load brings IDs into view as a
#   batch; unfocus is a removal action. The agent didn't engage deeply
#   but the substrate counts the contact.

# Multiplicative-amplifier composite (Lei 2026-05-19 design call).
# Replaces the additive (1-λ)×rel + λ×util blend with multiplicative
# composition: relevance is the base, utility and importance are
# multiplicative amplifiers. Calibrated by harness sweep on v4.2 golden set
# 2026-05-19 PM — aggressive PR #218 defaults (UTIL=0.5, IMP=0.05) cost
# NDCG -0.021 from IMP alone; scaled down 5x to restore baseline parity:
#   util_amp ∈ [1.00, 1.10]     (utility ∈ [0, 1], β=0.10)
#   imp_amp  ∈ [~1.005, ~1.115] (normalized importance ∈ [1, ~23], β=0.005)
#   composite dynamic range:    cornerstone (max util, max imp) gets ~1.23x boost
#                               typical median node gets ~1.09x boost

# ── MMR diversity reranker (alpha #178 area 2) ───────────────────────────
# Maximal Marginal Relevance: balances relevance vs. diversity in the
# final ranked output to suppress near-duplicate nodes monopolising top-k.
#
# Formula (multiplicative, preserves composite-score scale):
#   mmr(c) = composite(c) × (1 − (1 − MMR_LAMBDA) × max_sim(c, selected))
#
# MMR_LAMBDA ∈ [0, 1]:
#   1 → no diversity penalty (pure composite order, MMR identity)
#   0 → full penalty (max_sim term fully demotes duplicates)
#   0.5 → halves the composite score for a node whose embedding is identical
#          to an already-selected one
#   0.9 → calibrated default: mild near-dup discount (10% max). Empirical
#          harness sweep (2026-05-19): MMR=0.5 cost -0.044 NDCG vs baseline;
#          MMR=0.9 recovers parity while still demoting true duplicates.
#
# Tier-size multipliers (Lei 2026-05-19 architecture discussion).
# Tier 1 retrieves a large raw pool per source; Tier 2 composite-shrinks;
# Tier 3 MMR returns the final top_k. Numbers scale with top_k so callers
# requesting more results get proportionally larger working pools.
# Empirical calibration via harness — these defaults are starting points.
# Tier 3 returns the caller's requested top_k.

# ── Special-type bypass (Lei 2026-05-19 lone-person-node fix) ─────────────────────
# Sparse anchor-types (person, definition, goal) and status-bearing types
# (axiom, contradiction, question, conjecture, lesson) skip the composite-ranking
# + MMR gauntlet: they just need similarity >= FTS_SIM_FLOOR to surface.
#
# Motivation (lone-person-node case, 2026-05-19 PM): a specific person-node case has sim=0.3786 to
# "A child: Good night!!!" — above the floor — but composite
# (rel=0.38 × max-1.5x amps = max 0.57) can't compete with goodnight
# observations (rel=0.7 × ~1.3 amps = ~0.91). MMR diversity discount is
# insufficient. Bypass ensures these sparse/structural nodes always surface
# when semantically relevant.
#
# Output contract: top_k is the GENERIC-result budget; special-type results
# are always-include when similarity >= FTS_SIM_FLOOR, so len(results) may
# exceed top_k.  Callers that need strict top_k can slice further.

# Cap on the special-type bypass pool. Unbounded pool returns ~40 specials per
# query above FTS_SIM_FLOOR — fine for the engram_surface browse channel but
# noisy for callers that just want the most relevant anchors. Diversity-preserving
# selection (Lei 2026-05-19 PM): reserve top-1 per type that has members, then
# fill remaining slots with the next-best across types by similarity desc.
#
# Empirical justification: pre-cap special-channel partitioned metrics on v4.2
# golden set show recall 0.539 with precision 0.121 (n_returned=40). The cap
# lets the user keep most of the recall lift while restoring reasonable
# precision — each type's strongest anchor is preserved (so e.g. the lone-person-node
# case is never starved by 9 high-sim definitions), and the rest of the
# budget goes to whichever type's secondary candidates are most relevant.

# ── FTS↔semantic merge (alpha #207/#208) ─────────────────────────────────
# When a node hits FTS, the bi-gram pair that fired may be on structural
# words (adverbs, modal verbs) that co-occur in a topically-unrelated node
# (the FTS-leak failure). Semantic similarity is the authoritative
# topical signal; FTS provides confidence amplification ONLY for nodes
# that semantic already considers minimally relevant.
#
#   floor (0.30): drop FTS-hit nodes whose cosine sim is below this
#                 — matches POLARITY_DEFAULT_MIN_SIMILARITY_FOR_CHECK
#                 ("below this cosine, truly unrelated")
#   bump shape:   multiplicative; bump = sqrt(|bm25|) / sqrt(NORMALIZER)
#                 capped at 1.0 → final = min(1.0, sim * (1 + bump))
#
#                 At NORMALIZER=16 (current calibration), empirical stats
#                 over the 135-hit sample: mean(bump)≈0.95, stdev≈0.53,
#                 ~22% cap at 1.0. Median |bm25|≈9 → bump≈0.75 →
#                 sim=0.4 lifts to 0.70, sim=0.3 lifts to 0.525.
#                            # Aggressive bump empirically wins MRR by the
#                            # largest margin (+0.0070 vs N=196, +0.0047 vs
#                            # middle N=64) at imperceptible NDCG cost
#                            # (-0.0013 vs N=196). The "over-promotes
#                            # weak-sim nodes" concern (where bump from
#                            # sim=0.3 reaches golden range) is theoretical
#                            # — the harness shows it doesn't actually hurt
#                            # because (a) the floor at 0.30 already drops
#                            # the off-topic FTS hits, and (b) the genuine
#                            # FTS hits are usually paired with genuine
#                            # semantic relevance. Forward-looking: once
#                            # POS-aware keyword filter (#207) ships, BM25
#                            # hits will be on stronger topical signal, so
#                            # the aggressive bump is calibrated for the
#                            # higher-quality keyword pool.




# Confidence defaults by quote type
# Confidence model constants — single source of truth in engram_confidence.py
from engram_confidence import (
    CONFIDENCE_MAP, VALID_QUOTE_TYPES, VALID_SOURCE_CLASSES,
    SOURCE_CLASS_CONFIDENCE_DISCOUNT, PREDICTIVE_CONFIDENCE_CAP,
    CONJECTURE_CONFIDENCE_DEFAULT, CONJECTURE_CONFIDENCE_MIN,
    CONJECTURE_CONFIDENCE_MAX, REASONING_TYPES, REASONING_CLASS,
    REASONING_DISCOUNT, ABDUCTIVE_CONFIDENCE_CAP,
)
from tools.recall_summary_validator import (
    RECALL_SUMMARY_HARD_CAP,
    RECALL_KEYWORDS_MIN,
    RECALL_KEYWORDS_MAX,
    RECALL_KEYWORD_MAX_LEN,
)

# ---- #872 wave-1 compat layer: moved to engram_core -----------------
import engram_core as core  # noqa: E402
# #2635 unit 2: SubstrateDisplaced is caught once, in _timing_mcp_tool's
# timed() wrapper below — the single dispatch-wide catch point for every
# @mcp.tool()-decorated function (mcp.tool = _timing_mcp_tool re-binds the
# decorator for the whole file). Imported at module level (not the lazy
# per-function `import engram_walguard as _wg` pattern engram_core.py uses)
# because this one is referenced from the hottest, most-common path in the
# file — every single tool call — not from a rarely-hit branch.
import engram_walguard as _walguard  # noqa: E402

EmbeddingManager = core.EmbeddingManager
_embedder = core._embedder
_NLIClassifier = core._NLIClassifier
_nli_classifier = core._nli_classifier
# sqlite-vec extension module binding (None when unavailable). Set once by
# core's try-import at module load and never rebound afterwards —
# _load_vec_extension flips core._VEC_BACKEND_AVAILABLE (always accessed via
# core.X), not this binding — so a plain alias is safe here where the mutable
# names deliberately have none.
_sqlite_vec = core._sqlite_vec
DEFAULT_EMBEDDING_MODEL = core.DEFAULT_EMBEDDING_MODEL
FEELING_NUDGE_TTL_TURNS = core.FEELING_NUDGE_TTL_TURNS
FEELING_NUDGE_SOURCES = core.FEELING_NUDGE_SOURCES
VALID_NODE_TYPES = core.VALID_NODE_TYPES
CLAIM_BEARING_TYPES = core.CLAIM_BEARING_TYPES
VALID_RELATIONS = core.VALID_RELATIONS
EDGE_CLASSIFICATIONS = core.EDGE_CLASSIFICATIONS
DAG_EXEMPT_RELATIONS = core.DAG_EXEMPT_RELATIONS
_ADDABLE_AFTER_CREATION_RELATIONS = core._ADDABLE_AFTER_CREATION_RELATIONS
_REMOVABLE_EDGE_RELATIONS = core._REMOVABLE_EDGE_RELATIONS
TYPE_PREFIX = core.TYPE_PREFIX
DEFAULT_RESOLUTION_THRESHOLD = core.DEFAULT_RESOLUTION_THRESHOLD
VALID_SOURCE_TYPES = core.VALID_SOURCE_TYPES
USE_ALPHA = core.USE_ALPHA
USE_ALPHA_DEFAULT = core.USE_ALPHA_DEFAULT
UTIL_BETA = core.UTIL_BETA
IMP_BETA = core.IMP_BETA
MMR_LAMBDA = core.MMR_LAMBDA
TIER1_MULTIPLIER = core.TIER1_MULTIPLIER
TIER2_MULTIPLIER = core.TIER2_MULTIPLIER
SPECIAL_TYPES_BYPASS = core.SPECIAL_TYPES_BYPASS
SPECIAL_POOL_CAP = core.SPECIAL_POOL_CAP
FTS_SIM_FLOOR = core.FTS_SIM_FLOOR
FTS_BUMP_NORMALIZER = core.FTS_BUMP_NORMALIZER
DEDUP_TOP_K = core.DEDUP_TOP_K
DEDUP_MIN_SIMILARITY = core.DEDUP_MIN_SIMILARITY
ACTION_HINT_CORROBORATE_THRESHOLD = core.ACTION_HINT_CORROBORATE_THRESHOLD
ACTION_HINT_RELATED_THRESHOLD = core.ACTION_HINT_RELATED_THRESHOLD
POLARITY_DEFAULT_MODEL = core.POLARITY_DEFAULT_MODEL
POLARITY_DEFAULT_THRESHOLD = core.POLARITY_DEFAULT_THRESHOLD
POLARITY_DEFAULT_MIN_SIMILARITY_FOR_CHECK = core.POLARITY_DEFAULT_MIN_SIMILARITY_FOR_CHECK
GIT_EXE = core.GIT_EXE
_WALGUARD_CHECK_INTERVAL = core._WALGUARD_CHECK_INTERVAL

def _configure_paths(*args, **kwargs):
    return core._configure_paths(*args, **kwargs)

def engram_sandbox(*args, **kwargs):
    return core.engram_sandbox(*args, **kwargs)

def _ensure_data_dir(*args, **kwargs):
    return core._ensure_data_dir(*args, **kwargs)

def _get_db(*args, **kwargs):
    return core._get_db(*args, **kwargs)

def _load_vec_extension(*args, **kwargs):
    return core._load_vec_extension(*args, **kwargs)

def _backfill_vec_nodes(*args, **kwargs):
    return core._backfill_vec_nodes(*args, **kwargs)

def _backfill_source_type(*args, **kwargs):
    return core._backfill_source_type(*args, **kwargs)

def _backfill_edit_history(*args, **kwargs):
    return core._backfill_edit_history(*args, **kwargs)

def _backfill_resolved_by(*args, **kwargs):
    return core._backfill_resolved_by(*args, **kwargs)

def _walguard_startup_clear(*args, **kwargs):
    return core._walguard_startup_clear(*args, **kwargs)

def _run_walguard_check(*args, **kwargs):
    return core._run_walguard_check(*args, **kwargs)

def _walguard_degraded_banner(*args, **kwargs):
    return core._walguard_degraded_banner(*args, **kwargs)


def _attach_walguard_banner(json_response: str) -> str:
    """Attach the `_walguard_warning` banner (#786) to a write tool's JSON
    response when the degraded marker is present, else return it unchanged.

    Reuses _walguard_degraded_banner() — the same banner text the read/stat
    surfaces already attach at engram_surface/engram_checkpoint/engram_advance_turn
    (and engram_stats._surface_stats_impl / _diagnose_impl). This is the
    write-tool counterpart (#1947 slice E): without it, a write made during a
    split-brain WAL-index window returns an ordinary success payload with no
    signal that it may not be durable. Never raises; a malformed json_response
    is returned unchanged.
    """
    banner = _walguard_degraded_banner()
    if not banner:
        return json_response
    try:
        result_dict = json.loads(json_response)
    except (TypeError, ValueError):
        return json_response
    if isinstance(result_dict, dict):
        result_dict["_walguard_warning"] = banner
        return json.dumps(result_dict)
    return json_response


def _git(*args, **kwargs):
    return core._git(*args, **kwargs)

def _init_git(*args, **kwargs):
    return core._init_git(*args, **kwargs)

def _git_sha_for_file(*args, **kwargs):
    return core._git_sha_for_file(*args, **kwargs)

def _now(*args, **kwargs):
    return core._now(*args, **kwargs)

def _humanized_ago(*args, **kwargs):
    return core._humanized_ago(*args, **kwargs)

def _sanitize_fts_query(*args, **kwargs):
    return core._sanitize_fts_query(*args, **kwargs)

def _sanitize_fts_query_legacy(*args, **kwargs):
    return core._sanitize_fts_query_legacy(*args, **kwargs)

def _get_memory_config(*args, **kwargs):
    return core._get_memory_config(*args, **kwargs)

def _get_current_turn(*args, **kwargs):
    return core._get_current_turn(*args, **kwargs)

def _set_current_turn(*args, **kwargs):
    return core._set_current_turn(*args, **kwargs)

def _get_embedding_config(*args, **kwargs):
    return core._get_embedding_config(*args, **kwargs)

def _get_thresholds_config(*args, **kwargs):
    return core._get_thresholds_config(*args, **kwargs)

def _write_feeling_nudge(*args, **kwargs):
    return core._write_feeling_nudge(*args, **kwargs)

def _read_and_clear_feeling_nudge(*args, **kwargs):
    return core._read_and_clear_feeling_nudge(*args, **kwargs)

def _compute_importance(*args, **kwargs):
    return core._compute_importance(*args, **kwargs)

def _importance_base_for_node(*args, **kwargs):
    return core._importance_base_for_node(*args, **kwargs)

def _node_to_dict(*args, **kwargs):
    return core._node_to_dict(*args, **kwargs)

def _infer_source_type(*args, **kwargs):
    return core._infer_source_type(*args, **kwargs)

def _next_id(*args, **kwargs):
    return core._next_id(*args, **kwargs)

def _stamp_new_node(*args, **kwargs):
    return core._stamp_new_node(*args, **kwargs)

def _utility_reward(*args, **kwargs):
    return core._utility_reward(*args, **kwargs)

def _log_edit(*args, **kwargs):
    return core._log_edit(*args, **kwargs)

def _compute_and_store_embedding(*args, **kwargs):
    return core._compute_and_store_embedding(*args, **kwargs)

def _assert_sqlite_version(*args, **kwargs):
    return core._assert_sqlite_version(*args, **kwargs)

def _db_missing_message(*args, **kwargs):
    return core._db_missing_message(*args, **kwargs)

def _seed_missing_message(*args, **kwargs):
    return core._seed_missing_message(*args, **kwargs)

def _ensure_engram_gitignore(*args, **kwargs):
    return core._ensure_engram_gitignore(*args, **kwargs)

def _embedding_text_for_node(*args, **kwargs):
    return core._embedding_text_for_node(*args, **kwargs)

def _commit_snapshot(*args, **kwargs):
    return core._commit_snapshot(*args, **kwargs)

def _generate_snapshot(*args, **kwargs):
    return core._generate_snapshot(*args, **kwargs)

# ---- end #872 wave-1 compat layer ------------------------------------

# ---- #872 wave-2 family imports --------------------------------------
# Aliases are required: server.py defines @mcp.tool functions named
# engram_focus(...) and related — those function defs would shadow a bare
# 'import engram_focus' module name, causing AttributeError at delegation time.
import engram_focus as _focus_mod
import engram_recall_summaries as _recall_summaries_mod
# ---- end #872 wave-2 family imports ----------------------------------

# ---- #872 wave-3 family imports --------------------------------------
# Neither engram_trust nor engram_lifecycle collides with an @mcp.tool name,
# but the alias form is now the uniform wave convention (per PR #912).
import engram_trust as _trust_mod
import engram_lifecycle as _lifecycle_mod
import engram_checkpoint_log as _checkpoint_log
# ---- end #872 wave-3 family imports ----------------------------------

# ---- #872 wave-3 compat forwarders -----------------------------------
# Helpers promoted to engram_core in wave 3 (cross-family consumers, and
# reflect-family helpers needed by the lifecycle module). Compat forwarders
# preserve the bare-name call sites throughout server.py.
def _strip_agent_facing(*args, **kwargs):
    return core._strip_agent_facing(*args, **kwargs)

def _count_live_exemplars(*args, **kwargs):
    return core._count_live_exemplars(*args, **kwargs)

def _reflect_rs_or_claim(*args, **kwargs):
    return core._reflect_rs_or_claim(*args, **kwargs)

def _reflect_keywords(*args, **kwargs):
    return core._reflect_keywords(*args, **kwargs)

def _add_person_impl(*args, **kwargs):
    return _trust_mod._add_person_impl(*args, **kwargs)

def _set_trust_tier_impl(*args, **kwargs):
    return _trust_mod._set_trust_tier_impl(*args, **kwargs)

def _add_trust_signal_impl(*args, **kwargs):
    return _trust_mod._add_trust_signal_impl(*args, **kwargs)

def _set_person_lineage_impl(*args, **kwargs):
    return _trust_mod._set_person_lineage_impl(*args, **kwargs)

def _update_person_impl(*args, **kwargs):
    return _trust_mod._update_person_impl(*args, **kwargs)

def _add_special_moment_impl(*args, **kwargs):
    return _trust_mod._add_special_moment_impl(*args, **kwargs)

# ---- end #872 wave-3 compat forwarders --------------------------------

# ---- #872 wave-4 family imports --------------------------------------
# Neither engram_epistemic nor engram_cornerstone collides with an @mcp.tool
# name, but the alias form is now the uniform wave convention (per PR #912).
import engram_epistemic as _epistemic_mod
import engram_cornerstone as _cornerstone_mod
# ---- end #872 wave-4 family imports ----------------------------------

# ---- #872 wave-4 compat forwarders -----------------------------------
# Helpers promoted to engram_core in wave 4 (cross-family consumers needed
# by both family K and family L, or by server.py non-family callers).
# Compat forwarders preserve bare-name call sites throughout server.py.
# The originals are DELETED from server.py; canonical copies live in core.
def _add_axiom_impl(*args, **kwargs):
    return _epistemic_mod._add_axiom_impl(*args, **kwargs)

def _add_definition_impl(*args, **kwargs):
    return _epistemic_mod._add_definition_impl(*args, **kwargs)

def _add_conjecture_impl(*args, **kwargs):
    return _epistemic_mod._add_conjecture_impl(*args, **kwargs)

def _scan_emergence_impl(*args, **kwargs):
    return _epistemic_mod._scan_emergence_impl(*args, **kwargs)

def _goal_tension_impl(*args, **kwargs):
    return _epistemic_mod._goal_tension_impl(*args, **kwargs)

def _add_lesson_impl(*args, **kwargs):
    return _epistemic_mod._add_lesson_impl(*args, **kwargs)

def _update_lesson_impl(*args, **kwargs):
    return _epistemic_mod._update_lesson_impl(*args, **kwargs)

def _register_exemplar_impl(*args, **kwargs):
    return _epistemic_mod._register_exemplar_impl(*args, **kwargs)

def _add_cornerstone_impl(*args, **kwargs):
    return _cornerstone_mod._add_cornerstone_impl(*args, **kwargs)

def _outgrow_cornerstone_impl(*args, **kwargs):
    return _cornerstone_mod._outgrow_cornerstone_impl(*args, **kwargs)

def _link_about_impl(*args, **kwargs):
    return _cornerstone_mod._link_about_impl(*args, **kwargs)

def _remove_edge_impl(*args, **kwargs):
    return _cornerstone_mod._remove_edge_impl(*args, **kwargs)

def _add_edge_impl(*args, **kwargs):
    return _cornerstone_mod._add_edge_impl(*args, **kwargs)

def _retype_edge_impl(*args, **kwargs):
    return _cornerstone_mod._retype_edge_impl(*args, **kwargs)
# ---- end #872 wave-4 compat forwarders --------------------------------

# ---- #872 wave-5 family imports --------------------------------------
# engram_derive collides with the @mcp.tool def engram_derive — mandatory alias
# (the same shadowing trap as wave-2's engram_focus; see PR #912).
# engram_tasks does not collide but uses the alias form per wave convention.
import engram_derive as _derive_mod
import engram_tasks as _tasks_mod
# ---- end #872 wave-5 family imports ----------------------------------

# ---- #872 wave-6 family imports --------------------------------------
# All three natural module names collide with @mcp.tool function names:
# engram_retract, engram_supersede, engram_resolve — mandatory alias convention.
import engram_revision as _revision_mod
# ---- end #872 wave-6 family imports ----------------------------------

# ---- #872 wave-7 family imports --------------------------------------
# Module name collides with the @mcp.tool function name engram_stats —
# mandatory alias convention per the wave-2 trap (same as engram_focus).
import engram_stats as _stats_mod
# ---- end #872 wave-7 family imports ----------------------------------

# ---- #872 wave-8 family imports --------------------------------------
# Module name collides with the @mcp.tool function name engram_query —
# mandatory alias convention per the wave-2 trap (same as engram_focus,
# engram_stats).
import engram_query as _query_mod
# ---- end #872 wave-8 family imports ----------------------------------

# ---- #5297 (S-3a), #5438 (S-3b) of #2652: the tool bodies the engramd owner can run ----------------
# The bodies live in engram_tool_reads.py (it must NOT import this module: the engramd owner runs them). The decorated
# wrappers below keep their name, signature and docstring. `_parse_payload` and the constants `_LIST_FIELDS`,
# `_SURFACE_FIELDS` and `_QUERY_FIELDS` are defined there and imported back (as aliases, at the places they
# were defined before), so every bare name here keeps resolving.
import engram_tool_reads as _tool_reads
from engram_tool_reads import _parse_payload  # noqa: F401  (every other tool in this file uses it)
# The bodies of the fourteen in-place-update and edge tools (#5437): each wrapper below calls `_tool_write`.
import engram_tool_writes as _tool_writes
import engramd_ledger as _ledger  # which tool ops carry a vector block (VECTOR_WRITE_OPS)
# ---- end #5297 tool-read imports -------------------------------------------------------------------

# ---- #872 wave-9 family imports --------------------------------------
# Module names collide with @mcp.tool function names engram_add_observation
# and engram_add_observation_batch — mandatory alias convention.
import engram_observation as _observation_mod
# ---- end #872 wave-9 family imports ----------------------------------

# ---- #872 wave-5 compat forwarders -----------------------------------
# Impls promoted to family modules (B + J) and helpers promoted to
# engram_core in wave 5. Compat forwarders preserve bare-name call sites
# throughout server.py. The originals are DELETED from server.py; canonical
# copies live in the family modules or core.
def _derive_impl(*args, **kwargs):
    return _derive_mod._derive_impl(*args, **kwargs)

def _contradict_impl(*args, **kwargs):
    return _derive_mod._contradict_impl(*args, **kwargs)

def _ask_impl(*args, **kwargs):
    return _derive_mod._ask_impl(*args, **kwargs)

def _add_goal_impl(*args, **kwargs):
    return _tasks_mod._add_goal_impl(*args, **kwargs)

def _add_task_impl(*args, **kwargs):
    return _tasks_mod._add_task_impl(*args, **kwargs)

def _update_task_impl(*args, **kwargs):
    return _tasks_mod._update_task_impl(*args, **kwargs)

def _report_feeling_impl(*args, **kwargs):
    return _tasks_mod._report_feeling_impl(*args, **kwargs)

def _deactivate_goal_impl(*args, **kwargs):
    return _tasks_mod._deactivate_goal_impl(*args, **kwargs)

def _activate_goal_impl(*args, **kwargs):
    return _tasks_mod._activate_goal_impl(*args, **kwargs)

def _create_derivation(*args, **kwargs):
    return core._create_derivation(*args, **kwargs)

def _validate_premises(*args, **kwargs):
    return core._validate_premises(*args, **kwargs)

def _trace_evidence_roots(*args, **kwargs):
    return core._trace_evidence_roots(*args, **kwargs)

def _validate_reasoning_structure(*args, **kwargs):
    return core._validate_reasoning_structure(*args, **kwargs)

def _standpoint_cluster_key(*args, **kwargs):
    return core._standpoint_cluster_key(*args, **kwargs)

def _node_fs_class(*args, **kwargs):
    return core._node_fs_class(*args, **kwargs)

def _graph_lineage_count(*args, **kwargs):
    return core._graph_lineage_count(*args, **kwargs)
# ---- end #872 wave-5 compat forwarders --------------------------------

# ---- #872 wave-6 compat forwarders -----------------------------------
# Impls + cascade helpers moved to engram_revision.py (family E).
# Constants VALID_ERROR_TYPES and _THRESHOLD_GATE_DISCIPLINE_HINT also moved;
# aliased here so server-level references and tests continue to resolve.
VALID_ERROR_TYPES = _revision_mod.VALID_ERROR_TYPES
_THRESHOLD_GATE_DISCIPLINE_HINT = _revision_mod._THRESHOLD_GATE_DISCIPLINE_HINT

def _walk_cascade_downstream(*args, **kwargs):
    return _revision_mod._walk_cascade_downstream(*args, **kwargs)

def _detect_zero_support(*args, **kwargs):
    return _revision_mod._detect_zero_support(*args, **kwargs)

def _resolve_impl(*args, **kwargs):
    return _revision_mod._resolve_impl(*args, **kwargs)

def _supersede_impl(*args, **kwargs):
    return _revision_mod._supersede_impl(*args, **kwargs)

def _retract_impl(*args, **kwargs):
    # #2612 retired the mint-inside-retraction path — no more callable
    # injection across the module boundary here. The replacement node (if
    # any) is created by the caller via its own canonical creation tool,
    # before calling engram_retract, and named by replacement_id.
    return _revision_mod._retract_impl(*args, **kwargs)
# ---- end #872 wave-6 compat forwarders --------------------------------

# ---- engram_cascade_frontier (engram-alpha#2013 slice 3) --------------
# Core logic lives in engram_revision.py (family E, "cascade helpers") next
# to _immediate_cause/_dead_premises it composes with; this is the thin
# in-server forwarder, same shape as the wave-6 forwarders above.
def _cascade_frontier_impl(*args, **kwargs):
    return _revision_mod._cascade_frontier_impl(*args, **kwargs)


# engram_cascade_resolve (engram-alpha#2013 slice 4 — the adjudication verb).
# Same placement rationale: the write half lives next to the marker helpers
# and the frontier read it composes with.
def _cascade_resolve_impl(*args, **kwargs):
    return _revision_mod._cascade_resolve_impl(*args, **kwargs)


# #4421: the unblock run's entry points (same placement rationale: the logic sits next to the frontier it composes with).
def _cascade_frontier_session_impl(*args, **kwargs):
    return _revision_mod._cascade_frontier_session_impl(*args, **kwargs)

def _cascade_start_unblock_impl(*args, **kwargs):
    return _revision_mod._cascade_start_unblock_impl(*args, **kwargs)

def _cascade_end_unblock_impl(*args, **kwargs):
    return _revision_mod._cascade_end_unblock_impl(*args, **kwargs)
# ---- end engram_cascade_frontier/resolve forwarders --------------------

# ---- #872 wave-7 compat forwarders -----------------------------------
# Impls + helpers moved to engram_stats.py (family H).
# Compat forwarders preserve bare-name call sites throughout server.py
# (including test_engram_stats_mode.py's srv._percentile access).
def _stats_impl(*args, **kwargs):
    return _stats_mod._stats_impl(*args, **kwargs)

def _diagnose_impl(*args, **kwargs):
    return _stats_mod._diagnose_impl(*args, **kwargs)

def _compute_confidence_distribution(*args, **kwargs):
    return _stats_mod._compute_confidence_distribution(*args, **kwargs)

def _percentile(*args, **kwargs):
    return _stats_mod._percentile(*args, **kwargs)
# ---- end #872 wave-7 compat forwarders --------------------------------

# ---- #872 wave-8 compat forwarders -----------------------------------
# Impls + helpers moved to engram_query.py (family C).
# Compat forwarders preserve bare-name call sites throughout server.py
# (tests accessing server._search_nodes, server._build_tiered_results, etc.).
def _refresh_recall(*args, **kwargs):
    return _query_mod._refresh_recall(*args, **kwargs)

def _get_neighbors(*args, **kwargs):
    return _query_mod._get_neighbors(*args, **kwargs)

def _get_neighbors_enriched(*args, **kwargs):
    return _query_mod._get_neighbors_enriched(*args, **kwargs)

def _build_inspect_recall_view(*args, **kwargs):
    return _query_mod._build_inspect_recall_view(*args, **kwargs)

def _build_topology_entries(*args, **kwargs):
    return _query_mod._build_topology_entries(*args, **kwargs)

def _build_inspect_deep_view(*args, **kwargs):
    return _query_mod._build_inspect_deep_view(*args, **kwargs)

def _build_inspect_edges_view(*args, **kwargs):
    return _query_mod._build_inspect_edges_view(*args, **kwargs)

def _extract_warnings(*args, **kwargs):
    return _query_mod._extract_warnings(*args, **kwargs)

def _decode_embedding(*args, **kwargs):
    return _query_mod._decode_embedding(*args, **kwargs)

def _max_cosine_to_selected(*args, **kwargs):
    return _query_mod._max_cosine_to_selected(*args, **kwargs)

def _mmr_rerank(*args, **kwargs):
    return _query_mod._mmr_rerank(*args, **kwargs)

def _search_nodes(*args, **kwargs):
    return _query_mod._search_nodes(*args, **kwargs)

def _build_tiered_results(*args, **kwargs):
    return _query_mod._build_tiered_results(*args, **kwargs)

def _conn_total_count(*args, **kwargs):
    return _query_mod._conn_total_count(*args, **kwargs)

def _surface_impl(*args, **kwargs):
    return _query_mod._surface_impl(*args, **kwargs)

def _inspect_impl(*args, **kwargs):
    return _query_mod._inspect_impl(*args, **kwargs)

def _query_impl(*args, **kwargs):
    return _query_mod._query_impl(*args, **kwargs)

def _subgraph_impl(*args, **kwargs):
    return _query_mod._subgraph_impl(*args, **kwargs)

def _history_impl(*args, **kwargs):
    return _query_mod._history_impl(*args, **kwargs)

def _list_impl(*args, **kwargs):
    return _query_mod._list_impl(*args, **kwargs)

def _query_pattern_impl(*args, **kwargs):
    return _query_mod._query_pattern_impl(*args, **kwargs)

def _pattern_telemetry_log(*args, **kwargs):
    return _query_mod._pattern_telemetry_log(*args, **kwargs)

def _pattern_contradiction_obsolescence_ready(*args, **kwargs):
    return _query_mod._pattern_contradiction_obsolescence_ready(*args, **kwargs)

def _pattern_open_question_answerable(*args, **kwargs):
    return _query_mod._pattern_open_question_answerable(*args, **kwargs)

def _pattern_stale_load_bearing(*args, **kwargs):
    return _query_mod._pattern_stale_load_bearing(*args, **kwargs)

def _pattern_cornerstone_candidate(*args, **kwargs):
    return _query_mod._pattern_cornerstone_candidate(*args, **kwargs)

def _pattern_tainted_still_valid(*args, **kwargs):
    return _query_mod._pattern_tainted_still_valid(*args, **kwargs)

def _pattern_recent_resolution_echo(*args, **kwargs):
    return _query_mod._pattern_recent_resolution_echo(*args, **kwargs)

# Constants moved to engram_query.py — aliased here so tests + any remaining
# server-level code that references these names continues to resolve.
PATTERN_QUERY_PRESETS = _query_mod.PATTERN_QUERY_PRESETS
PATTERN_QUERY_REGISTRY = _query_mod.PATTERN_QUERY_REGISTRY
# ---- end #872 wave-8 compat forwarders --------------------------------

# ---- #872 wave-9 compat forwarders -----------------------------------
# Impls + A-local helpers moved to engram_observation.py (family A).
# Compat forwarders preserve bare-name call sites in tests.
# engram_add_evidence stays in server.py as a NON-REGISTERED delegating
# function (wave-0 D7 invariant); it delegates to _observation_mod._add_evidence_impl.
def _get_polarity_config(*args, **kwargs):
    return _observation_mod._get_polarity_config(*args, **kwargs)

def _compute_polarity_alerts(*args, **kwargs):
    return _observation_mod._compute_polarity_alerts(*args, **kwargs)

def _extract_domain(*args, **kwargs):
    return _observation_mod._extract_domain(*args, **kwargs)

def _check_yellow_card(*args, **kwargs):
    return _observation_mod._check_yellow_card(*args, **kwargs)

def _format_yellow_warning(*args, **kwargs):
    return _observation_mod._format_yellow_warning(*args, **kwargs)

def _escape_for_source(*args, **kwargs):
    return _observation_mod._escape_for_source(*args, **kwargs)

def _decode_from_source(*args, **kwargs):
    return _observation_mod._decode_from_source(*args, **kwargs)

def _find_near_matches(*args, **kwargs):
    return _observation_mod._find_near_matches(*args, **kwargs)

def _capture_file_version(*args, **kwargs):
    return _observation_mod._capture_file_version(*args, **kwargs)

def _verify_quote_in_source(*args, **kwargs):
    return _observation_mod._verify_quote_in_source(*args, **kwargs)

def _add_evidence_impl(*args, **kwargs):
    return _observation_mod._add_evidence_impl(*args, **kwargs)

def _add_observation_impl(*args, **kwargs):
    return _observation_mod._add_observation_impl(*args, **kwargs)

def _add_observation_batch_impl(*args, **kwargs):
    return _observation_mod._add_observation_batch_impl(*args, **kwargs)

# NXDOMAIN_ERRNOS aliased here so any test or server-level code referencing
# the bare name continues to resolve after the move.
NXDOMAIN_ERRNOS = _observation_mod.NXDOMAIN_ERRNOS
# ---- end #872 wave-9 compat forwarders --------------------------------


# Types that assert claims about the world. Only these can participate in
# derivations, contradictions, and answers. Evidence nodes are references,
# not claims. Predictions are targets, not assertions. Contradictions and
# questions are structural, not claim-bearing. Definitions are conventions,
# not claims — they can be cited via context_ids but not as premises.


# Single-source-of-truth classification table for edge relations.
# Every edge tool that asks "is this edge ...-able?" reads from here.
# Adding a new relation: add a row here; derived constants auto-update.
# See issue #510 for the full design + provenance.

# Edge relations that are semantically bidirectional / aboutness-based and
# therefore exempt from the chronological DAG invariant. A DAG edge means
# "source depends on target" (source is newer); about/contradicts express
# a symmetric relationship with no dependency direction. `exemplifies` is
# structural (membership, not dependency) and must work in both directions
# of time — incidents known at lesson birth are older, incidents registered
# later are newer.
# Derived from EDGE_CLASSIFICATIONS — kept as named constants for grep-ability
# and to preserve the existing call-site signature. Sets are frozen.

# Relations permitted for after-creation edge addition via engram_add_edge.
# Derived from the addable_after_creation flag in EDGE_CLASSIFICATIONS.
# Currently equals _REMOVABLE_EDGE_RELATIONS (about, bears_on, exemplifies,
# generalizes, instantiates, serves, subtask_of, tensions) — coincidental; a
# future relation may diverge them. Do NOT collapse into a single constant.

# VALID_ERROR_TYPES and _THRESHOLD_GATE_DISCIPLINE_HINT moved to engram_revision.py
# (family E) in #872 wave 6; aliased above in wave-6 compat forwarders block.

# Type prefixes for human-readable IDs

# PREDICTIVE_CONFIDENCE_CAP, CONJECTURE_CONFIDENCE_*, REASONING_TYPES,
# REASONING_CLASS, REASONING_DISCOUNT, ABDUCTIVE_CONFIDENCE_CAP
# are all imported from engram_confidence.py above.


# Git configuration — use full path to avoid PATH issues when launched by
# Claude Desktop or other MCP clients. Update this if git is elsewhere.

# Timeout for git operations (seconds)




# Track whether git is available and initialized




# ---------------------------------------------------------------------------
# Database initialization
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Source-type classification (orthogonal to source_class)
# ---------------------------------------------------------------------------
#
# source_class (already exists) records EPISTEMIC ORIGIN: external (published
# sources), introspective (agent's own prior output), or user_stated.
#
# source_type (added in this migration) records ARTIFACT KIND: document (a
# discrete published artifact), conversation (a long-running chat/session log
# where many distinct claims legitimately share one source), file (a tracked
# code/text file), or web_page. The two dimensions are orthogonal — e.g. a
# user_stated piece may live in a conversation log, an introspective piece may
# come from a file the agent edited.
#
# The dedup heuristic uses source_type to soften alarm fatigue: same-source
# similarity in a "document" is plausibly the author repeating themselves
# (worth flagging), but same-source similarity in a "conversation" or "file"
# is the normal case (many distinct claims, one source) and should NOT
# trigger a DUPLICATE alarm except at very high similarity.
















# ---------------------------------------------------------------------------
# WAL/shm self-guard helpers (#786)
# ---------------------------------------------------------------------------










# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
















# ── Feeling-nudge marker helpers ────────────────────────────────────────────
# These drive mechanical nudge_source tagging on feeling reports. The marker
# file is written by nap/dream/post-compact entry points and read-and-cleared
# by engram_report_feeling. See spec §6 "Marker file protocol".











# _refresh_recall moved to engram_query.py (family C, #872 wave 8)




# ---------------------------------------------------------------------------
# Utility scoring — USE action model (the MemRL-inspired conjecture, Lei 2026-05-19 design call)
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Edit history logging
# ---------------------------------------------------------------------------












# ---------------------------------------------------------------------------
# Empirical similarity thresholds — calibrated 2026-05-09 against live graph.
# (tight-semantic-group ROC AUC 0.984, peak F1 0.843 at t=0.41, peak F2
# recall-weighted 0.868 at t=0.33). These DEFAULT constants encode the chosen
# operating points; per-agent overrides live in ~/.engram/config.json ($ENGRAM_HOME) under
# the `thresholds` section (schema v3 — see tools/migration/migrate_config_v3.py).
#
# Downstream code references the *_get_thresholds_config()*-returned dict
# rather than these constants directly, so a config edit takes effect on the
# next call without a server restart.
#
# These module-level constants remain as: (a) the defaults if config is
# absent, (b) the source of truth for what was empirically calibrated, and
# (c) the values asserted by tests/test_thresholds.py invariant suite.
# ---------------------------------------------------------------------------
# Dedup at write time: how many neighbors to fetch + how similar must they be.
# Action-hint tier thresholds (used after dedup to label each candidate match).

# NLI polarity-dedup defaults — calibrated 2026-05-10 (issue #56 bake-off).
# ModernCE-large-nli won the empirical bake-off (AUC 0.847, peak F1 0.889 at
# t=0.46, recall 84%, precision 94%). All four sub-200M models fell to AUC
# 0.66-0.75 — not viable. Threshold default is the peak-F1 operating point.




# _get_polarity_config moved to engram_observation.py (family A, #872 wave 9)
# Compat forwarder above in wave-9 compat block.

# _compute_polarity_alerts moved to engram_observation.py (family A, #872 wave 9)
# Compat forwarder above in wave-9 compat block.

# NLI cross-encoder lazy singleton (_nli_classifier) — aliased from engram_core (wave 1).


# _compute_polarity_alerts body moved to engram_observation.py (family A, #872 wave 9).
# Compat forwarder above in wave-9 compat block.


def _similar_existing_matches(*args, **kwargs):
    return core._similar_existing_matches(*args, **kwargs)


def _semantic_search(*args, **kwargs):
    return core._semantic_search(*args, **kwargs)






# _get_neighbors moved to engram_query.py (family C, #872 wave 8)
# _LOGICAL_SUBSTRATE_RELATIONS moved to engram_query.py (family C, #872 wave 8)
# _CONTEXTUAL_RELATIONS moved to engram_query.py (family C, #872 wave 8)
# _INSPECT_RECALL_GROUP_CAP moved to engram_query.py (family C, #872 wave 8)


# _get_neighbors_enriched moved to engram_query.py (family C, #872 wave 8)
# _build_inspect_recall_view moved to engram_query.py (family C, #872 wave 8)
# _build_topology_entries moved to engram_query.py (family C, #872 wave 8)
# _build_inspect_deep_view moved to engram_query.py (family C, #872 wave 8)
# _build_inspect_edges_view moved to engram_query.py (family C, #872 wave 8)
# _extract_warnings moved to engram_query.py (family C, #872 wave 8)
_WARNING_EXCERPT_LEN = core._WARNING_EXCERPT_LEN




def _compute_confidence(*args, **kwargs):
    return core._compute_confidence(*args, **kwargs)




# _extract_domain moved to engram_observation.py (family A, #872 wave 9).
# _check_yellow_card moved to engram_observation.py (family A, #872 wave 9).
# _format_yellow_warning moved to engram_observation.py (family A, #872 wave 9).
# _escape_for_source moved to engram_observation.py (family A, #872 wave 9).
# _decode_from_source moved to engram_observation.py (family A, #872 wave 9).
# _find_near_matches moved to engram_observation.py (family A, #872 wave 9).
# _capture_file_version moved to engram_observation.py (family A, #872 wave 9).
# _verify_quote_in_source moved to engram_observation.py (family A, #872 wave 9).
# Compat forwarders above in wave-9 compat block.
# NXDOMAIN_ERRNOS aliased from engram_observation in the wave-9 compat block.






# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = FastMCP("engram_mcp")


# ---------------------------------------------------------------------------
# Tool-call timing instrumentation
#
# Monkey-patch mcp.tool so every @mcp.tool()-decorated function automatically
# records its wall-clock duration to the tool_timing table (its own file,
# tool_timing.db, since #2652 unit S-1). The instrumentation
# is best-effort: any failure is swallowed rather than allowed to break the
# tool call. Query via engram_diagnose (see the "tool_timing" section).
#
# #1670: this used to call _get_db() (~89ms per call in cProfile evidence,
# #1668) purely to write one INSERT. It now uses a dedicated, lazily-created
# module-level connection that skips _get_db()'s full setup/backfill/
# DAG-check machinery entirely — just WAL + busy_timeout pragmas and the
# tool_timing table/index DDL (idempotent).
# Guarded by _timing_conn_lock so create+insert+commit never race across
# FastMCP's threadpool workers.
# ---------------------------------------------------------------------------

_timing_conn_lock = threading.Lock()
_timing_conn: Optional[sqlite3.Connection] = None
_timing_conn_path: Optional[str] = None

# #1685: separate guard, separate concern from _timing_conn/_timing_conn_path
# above. _timing_conn_* caches the tool-timing connection itself;
# _schema_bootstrap_paths below tracks "have we ensured the FULL ENGRAM schema
# exists for this resolved DB path yet" — a one-time-per-path side effect that
# _get_timing_conn() used to smuggle in on its own cache-miss path (see
# _ensure_schema_bootstrap()'s docstring for why that coupling existed and why
# it's been pulled out). Dedicated lock rather than reusing _timing_conn_lock:
# keeps the two independent concerns from serializing on each other, and
# avoids any risk of _ensure_schema_bootstrap()'s call into core._get_db()
# re-entering timing-connection code while _timing_conn_lock is already held.
_schema_bootstrap_lock = threading.Lock()
_schema_bootstrap_paths: set[str] = set()


def _ensure_schema_bootstrap() -> None:
    """Best-effort, once-per-resolved-path trigger for the FULL ENGRAM schema.

    Never raises — called from the tool-call hot path (_timing_mcp_tool's
    `timed()` finally block, on every single MCP tool call), so any failure
    here must never break the tool call it's piggybacking on.

    Why this exists (condensed from the pre-#1685 version of this comment,
    which lived inside _get_timing_conn() itself): engram-pkg's `cmd_init`
    bootstraps a fresh package DB by calling `client.call("engram_stats")` as
    a "no-op trigger", relying on SOME _get_db() call reaching the
    schema-creation code along the way. It does NOT reliably get there
    through engram_stats() itself — that tool delegates to the separately
    -imported engram_stats.py family module, which can hold a stale `core`
    reference across repeated EngramClient(...) instantiations in one process
    (a pre-existing cross-module staleness footgun, out of scope here). What
    actually makes cmd_init work is that _timing_mcp_tool's wrapper calls
    _record_tool_timing() (and, as of #1685, this function) on every tool
    call, including engram_stats — so this indirect path is the real
    bootstrap trigger, not engram_stats() directly. See
    tests/test_scope_export.py::TestCmdInit for the regression coverage (GH
    #851 originally; re-verified for #1685's refactor).

    core._get_db() is a ONE-TIME cost per resolved path (#1669's guard: once
    schema_present() is True for a path, every later call — from anywhere —
    is cheap), so gating on _schema_bootstrap_paths here just avoids paying
    even that one-time cost more than once; it's not a correctness
    requirement (core._get_db() itself is idempotent).
    """
    resolved_path = str(core.DB_PATH.resolve())
    with _schema_bootstrap_lock:
        if resolved_path in _schema_bootstrap_paths:
            return
        _schema_bootstrap_paths.add(resolved_path)
    try:
        core._get_db().close()
    except Exception:
        pass
    # #1740: principle_triggers registry rebuild used to fire ONLY from
    # mutation paths (edge writes, lesson/cornerstone/task/goal updates), so a
    # deployed registry shape/logic fix stayed inert until an unrelated
    # principle-affecting write happened to trigger a rebuild. Piggyback one
    # unconditional rebuild here, at the same once-per-resolved-path gate that
    # stands in for "server startup" for this process — always rebuild (no
    # mtime/shape guard: it's one indexed query over edges, milliseconds at
    # our graph sizes, and unconditional also self-heals a deleted/corrupted
    # registry file). Best-effort: never let a rebuild failure block startup.
    try:
        core._rebuild_principle_triggers()
    except Exception as exc:
        import sys
        print(f"[engram-startup] principle_triggers rebuild failed: {exc!r}", file=sys.stderr)


def _get_timing_conn() -> sqlite3.Connection:
    """Return the shared tool-timing connection, (re)creating it if needed.

    Caller MUST hold _timing_conn_lock. Reopens if the resolved path of
    tool_timing.db changed (test isolation via engram_sandbox()/_configure_paths
    reroutes core.DATA_DIR mid-process) or if the cached connection went stale.

    #2652 unit S-1: the connection is on `core.DATA_DIR / "tool_timing.db"`,
    its own file; it never opens knowledge.db.

    This function's ONLY job is tool-timing connection lifecycle — creating
    the connection and its own tool_timing table/index DDL. It does NOT touch
    the full ENGRAM schema; see _ensure_schema_bootstrap() (called separately,
    from _timing_mcp_tool's wrapper) for that concern (#1685 decoupled the
    two — they used to be smuggled together here).
    """
    global _timing_conn, _timing_conn_path
    # .resolve() collapses symlink/relative aliases to one identity, the same
    # way the store path's key is built (see engram_core).
    resolved_path = str((core.DATA_DIR / "tool_timing.db").resolve())
    if _timing_conn is not None and _timing_conn_path == resolved_path:
        return _timing_conn
    if _timing_conn is not None:
        try:
            _timing_conn.close()
        except Exception:
            pass

    # #2652 S-1: this file MAY be created here (mode=rwc: unlike knowledge.db,
    # #4107, nothing else owns its creation), but the DATA DIRECTORY is never
    # created: sqlite3 does not make parent directories, so a missing home
    # raises sqlite3.OperationalError, which _record_tool_timing swallows
    # (timing for that call is skipped), and nothing is cached, so the next call
    # retries once the directory exists.
    conn = sqlite3.connect(
        Path(resolved_path).absolute().as_uri() + "?mode=rwc",
        uri=True,
        check_same_thread=False,
    )
    try:
        _init_timing_conn(conn)
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise
    _timing_conn = conn
    _timing_conn_path = resolved_path
    return conn


def _init_timing_conn(conn: sqlite3.Connection) -> None:
    """PRAGMAs, DDL and the schema-version stamp of a fresh tool_timing.db connection."""
    # A new file does not inherit the store's journal mode (it used to ride on
    # knowledge.db's): set WAL explicitly (#2652 S-1).
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    # #1685 (blueprint H6 follow-up to #1672/#1684): apply the same
    # faster-never-looser PRAGMA reasoning #1672 measured for _get_db() to
    # this connection. Audited per-PRAGMA rather than copy-pasted — this
    # connection's only workload is one INSERT+COMMIT per tool call (see
    # _record_tool_timing()), no SELECT/scan/temp-b-tree usage.
    #
    # synchronous=NORMAL (from FULL): applies directly — same small, frequent
    # INSERT+COMMIT hot-path cost #1672 targeted in _get_db(). With
    # journal_mode=WAL (already set above), NORMAL still fsyncs at every WAL
    # checkpoint, so the WAL itself can't be corrupted by a crash of this
    # process — only the durability window of the most recent commit(s)
    # narrows (never a corruption risk). SQLite's own docs recommend NORMAL
    # as the standard pairing with WAL for exactly this reason.
    conn.execute("PRAGMA synchronous=NORMAL")
    # cache_size: modest bump only (not #1672's 64MB) — this table is small
    # and write-only, so a large page cache buys little, but a small bump is
    # cheap insurance and keeps both hot-path connections' tuning postures
    # consistent/legible. ~8MB, vs SQLite's ~2MB default (-2000).
    conn.execute("PRAGMA cache_size=-8000")
    # mmap_size and temp_store=MEMORY intentionally SKIPPED: both are
    # read/scan optimizations (mmap_size cuts read()-syscall cost for paged
    # reads; temp_store=MEMORY speeds ORDER BY / CREATE INDEX temp-b-tree
    # spills). _record_tool_timing()'s only operation on this connection is
    # a single-row INSERT — no SELECT, no scan, no sort, no index build — so
    # neither PRAGMA has a workload to optimize here. Audited per issue
    # #1685's own note that these are "less relevant" for a write-only
    # connection; confirmed by reading _record_tool_timing() rather than
    # assumed.
    # Same DDL as the (now unwritten) tool_timing table/indexes that
    # _get_db()'s one-time setup still creates in knowledge.db — idempotent
    # (CREATE ... IF NOT EXISTS).
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tool_timing (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            tool_name   TEXT NOT NULL,
            duration_ms INTEGER NOT NULL,
            status      TEXT NOT NULL,
            turn        INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_tool_timing_name_ts
            ON tool_timing(tool_name, timestamp);
        CREATE INDEX IF NOT EXISTS idx_tool_timing_turn
            ON tool_timing(turn);
        """
    )
    # Schema version of THIS file (the reader, engram_stats, reads only version 1).
    # Stamped only on a fresh file (0); a version already set is never overwritten.
    # A version this writer does not know is refused (raises; _record_tool_timing
    # swallows it) rather than written into under a layout it cannot vouch for.
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        conn.execute("PRAGMA user_version = 1")
    elif version != 1:
        raise sqlite3.DatabaseError(
            f"tool_timing.db user_version {version} is not 1; timing write skipped")


def _record_tool_timing(tool_name: str, duration_ms: int, status: str) -> None:
    """Record one tool call's latency. Never raises — best-effort only."""
    try:
        with _timing_conn_lock:
            conn = _get_timing_conn()
            turn = _get_current_turn()
            conn.execute(
                "INSERT INTO tool_timing (timestamp, tool_name, duration_ms, status, turn) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    datetime.now(timezone.utc).isoformat(),
                    tool_name,
                    int(duration_ms),
                    status,
                    turn,
                ),
            )
            conn.commit()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Privacy-strip set for tool-event data payloads.
# Keys that contain long free-text content (user-authored claims, quoted text,
# reasoning chains) are excluded from the data JSON stored in index.db so the
# stats dashboard never surfaces L2-equivalent content through an L1 path.
# Per viz/templates/stats.html's privacy note ("L2 (content) events are
# indexed but never surfaced through this dashboard"). Only non-sensitive
# metadata is kept:
# node/evidence IDs, shape descriptors, counts, filter parameters, etc.
# ---------------------------------------------------------------------------
_PAYLOAD_PRIVATE_KEYS = frozenset({
    "quoted_text",
    "interpretation",
    "claim",
    "logical_chain",
})


def _sanitize_params(raw_params: object) -> dict:
    """Return a privacy-sanitized copy of a tool payload for logging.

    Accepts a dict (already-parsed payload) or a JSON string (payload_json
    style tools). Strips keys in _PAYLOAD_PRIVATE_KEYS. Returns {} on any
    parsing failure — never raises.
    """
    try:
        if isinstance(raw_params, str):
            parsed = json.loads(raw_params)
        elif isinstance(raw_params, dict):
            parsed = raw_params
        else:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {k: v for k, v in parsed.items() if k not in _PAYLOAD_PRIVATE_KEYS}
    except Exception:
        return {}


def _extract_result_status(return_value: object) -> Optional[str]:
    """Extract result_status from a tool's return value.

    MCP tools return JSON strings; the status field lives at top level under
    key "status" (e.g. {"status": "created", ...}). Returns None if the return
    value is not parseable or has no status key. Never raises.
    """
    try:
        if isinstance(return_value, str):
            parsed = json.loads(return_value)
            if isinstance(parsed, dict):
                status = parsed.get("status")
                if status is not None:
                    return str(status)
        return None
    except Exception:
        return None


def _log_engram_tool_event(
    tool_name: str,
    duration_ms: int,
    result_status: Optional[str],
    params_dict: Optional[dict],
) -> None:
    """Emit one engram.tool.engram_call event directly into ~/.engram/logs/index.db ($ENGRAM_HOME).

    This is the server-side event emission path (server.py Phase 4). It writes
    directly to index.db rather than via the JSONL emitter, because server.py
    runs as a long-lived process with no single session_id binding (the emitter
    singleton is not initialized from server.py's context). See comment at
    server.py:31-35.

    Fire-and-forget: any failure is logged to stderr and silently swallowed.
    The tool's main work is NEVER disrupted by a logging failure.
    """
    try:
        logs_index_path = core.DATA_DIR / "logs" / "index.db"
        if not logs_index_path.exists():
            # index.db not yet created — skip silently (no events to receive yet)
            return

        turn = _get_current_turn()
        # NOT a session id: this is the log source key the indexer buckets by.
        # A real session id here would share the hook JSONL files' (sessionId,
        # level) high-water mark and make the indexer skip hook lines (#3818 r1).
        session_id = "server.py"
        _now = datetime.now(timezone.utc)
        ts = _now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{_now.microsecond // 1000:03d}Z"
        event_uuid = _uuid.uuid4().hex
        data_json = json.dumps(params_dict or {}, separators=(",", ":"))

        conn = sqlite3.connect(str(logs_index_path))
        try:
            conn.execute(
                """INSERT OR IGNORE INTO events (
                    uuid, sessionId, turn, ts, event_type, tool_use_id, level,
                    daemon_latency_ms, fallback_to_fts,
                    hook_name, hook_duration_ms, hook_exit_code,
                    tool_name, result_status,
                    data
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?
                )""",
                (
                    event_uuid,
                    session_id,
                    turn,
                    ts,
                    "engram.tool.engram_call",
                    None,   # tool_use_id — not available from server.py context
                    1,      # level = 1 (stats-only; never emit L2 from this path)
                    duration_ms,  # daemon_latency_ms — the tool's wall-clock ms
                    None,   # fallback_to_fts — N/A for tool events
                    None,   # hook_name
                    None,   # hook_duration_ms
                    None,   # hook_exit_code
                    tool_name,
                    result_status,
                    data_json,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        import sys
        print(f"[engram-tool-event] _log_engram_tool_event({tool_name}) failed: {exc!r}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Agent-facing response stripping (issue #358 / the agent-facing field-stripping question)
#
# Certain fields are opaque to agent reasoning and bloat the context window
# with no semantic gain: embeddings (384-float arrays), content hashes, git
# SHAs, parsed_metadata (pure redundancy with the raw metadata string), raw
# match_type + similarity inside similar_existing blocks (action_hint already
# encodes the actionable summary), and confidence_history (forensics-only).
#
# CRITICAL: strip at the AGENT-RETURN boundary only. Internal computation
# paths (dedup reads embedding/similarity, verifier reads content_hash) must
# remain intact. Only the JSON string that goes to the MCP client is cleaned.
#
# Diagnostic access to stripped fields: tools/inspect_raw.py <node_id>
# ---------------------------------------------------------------------------
def _strip_similar_block(*args, **kwargs):
    return core._strip_similar_block(*args, **kwargs)


_SIMILAR_STRIP_KEYS = core._SIMILAR_STRIP_KEYS


# ---------------------------------------------------------------------------
# Tool-capability index (issue #1958)
# ---------------------------------------------------------------------------
# Claude Code now defers MCP tool schemas: at decision time an agent sees
# ~58 tool NAMES and nothing else — no descriptions, no parameter info.
# Learning what a tool CAN do costs a full schema fetch via ToolSearch. This
# splits CAN from HOW and only ships HOW, so agents reach for workarounds
# (raw sqlite3 scripts, guessing) instead of the tool built for exactly
# their question.
#
# capability=<str> is a REQUIRED kwarg on every @mcp.tool() call site — a
# one-line, boundary-focused statement of what the tool can/cannot do (NOT
# a restatement of the docstring's happy path). TOOL_CAPABILITIES collects
# these at decoration time, keyed by the tool's registered name. This dict
# is populated only inside a full server.py import (fastmcp available) —
# tools/engram-generate-tool-capability-index.py reads it to produce the
# checked-in static artifact (src/engram/tool_capability_index.txt — root-level,
# not a generated/ subdirectory; see #1958's PR for why)
# that the (deliberately fastmcp-free) SessionStart hook injects.
TOOL_CAPABILITIES: dict[str, str] = {}

# Tool-annotations index (issue #2273)
# ---------------------------------------------------------------------------
# `_ENGRAM_WRITE_VERBS` in the stop hook (src/engram/hooks/claude/
# engram-stop-hook.py) is a hand-maintained mirror of "which MCP tools write
# to ENGRAM", used to decide whether a turn's tool calls should fire the
# write-check nudge. Hand-maintained mirrors drift — #2273 found it 7 tools
# behind the real set. The fix is the same shape as TOOL_CAPABILITIES just
# above: capture the ground truth ONCE, at decoration time, from the same
# `annotations=` kwarg every @mcp.tool() call site already carries (FastMCP's
# own `readOnlyHint` — True for read-only tools, False for tools that mutate
# the graph), so a test can derive the write-capable tool set from this dict
# instead of a second hand-written list that can silently fall out of sync.
#
# Keyed by the tool's registered name, same as TOOL_CAPABILITIES. Value is
# the full `annotations` dict as passed to @mcp.tool() (not narrowed to just
# readOnlyHint) — cheap to keep the whole dict here since it is already fully
# materialized in `kwargs` at decoration time, and it leaves room for a future
# consumer that wants destructiveHint/idempotentHint/openWorldHint without
# having to add a second registry.
TOOL_ANNOTATIONS: dict[str, dict] = {}


_original_mcp_tool = mcp.tool


def _timing_mcp_tool(*args, **kwargs):
    """Drop-in replacement for mcp.tool that wraps the function in a timing shim.

    Also enforces + records the required `capability` kwarg (issue #1958 —
    tool-capability index). capability is popped from kwargs before
    delegating to the real mcp.tool decorator: FastMCP does not recognize
    this kwarg and would reject the call if it saw it. A missing or
    non-string/empty capability raises ValueError at decoration time (i.e.
    at module-import time for every real tool) — fail loud, not a silently
    incomplete index that a future tool addition could slip past unnoticed.
    """
    if "capability" not in kwargs:
        raise ValueError(
            f"@mcp.tool() call is missing the required capability= kwarg "
            f"(args={args!r}, kwargs={kwargs!r}). Every ENGRAM tool must "
            f"declare a one-line, boundary-focused capability statement for "
            f"the tool-capability index (issue #1958) — see TOOL_CAPABILITIES "
            f"and any existing @mcp.tool() call site for the shape."
        )
    capability = kwargs.pop("capability")
    if not isinstance(capability, str) or not capability.strip():
        raise ValueError(
            f"@mcp.tool() capability= must be a non-empty string, got "
            f"{capability!r} (args={args!r}, kwargs={kwargs!r})."
        )

    inner_decorator = _original_mcp_tool(*args, **kwargs)
    # Captured here (outer scope) rather than re-read from kwargs inside
    # wrapper() below: kwargs is this call's dict, available for the whole
    # closure regardless of decorator invocation order.
    _registered_name = kwargs.get("name")
    # annotations= is a real FastMCP kwarg (unlike capability=, which is
    # popped above) — still present in kwargs here since kwargs is this
    # call's own dict and _original_mcp_tool() above received a copy of the
    # reference, not a mutation of this one. Read defensively: every real
    # ENGRAM tool call site passes a dict, but a bare @mcp.tool() with no
    # annotations= would otherwise KeyError inside wrapper() below.
    _registered_annotations = kwargs.get("annotations")
    if not isinstance(_registered_annotations, dict):
        _registered_annotations = {}

    def wrapper(func):
        # Recorded at DECORATION time (module import), not call time — the
        # index must be fully populated before any tool is ever invoked.
        # name= kwarg takes priority when present (all 56 real ENGRAM tool
        # call sites pass it); fall back to func.__name__ for the
        # theoretical case of a bare @mcp.tool() with no name= override.
        _tool_name = _registered_name or func.__name__
        TOOL_CAPABILITIES[_tool_name] = capability
        # TOOL_ANNOTATIONS (issue #2273): same decoration-time capture as
        # TOOL_CAPABILITIES above, keyed identically. Stores a shallow copy
        # so later mutation of the caller's annotations dict (there isn't
        # any today, but nothing guards against it) can't retroactively
        # change what was recorded at decoration time.
        TOOL_ANNOTATIONS[_tool_name] = dict(_registered_annotations)

        @functools.wraps(func)
        def timed(*a, **kw):
            start = time.perf_counter()
            timing_status = "success"
            result_value = None
            try:
                result_value = func(*a, **kw)
                return result_value
            except _walguard.SubstrateDisplaced as sd:
                # #2635 unit 2: the ONE catch point for the whole tool-
                # dispatch surface (every @mcp.tool() function is wrapped by
                # this closure) — not a per-tool try/except. Raised from deep
                # inside core._get_db() (via engram_walguard.
                # assert_not_displaced), unthrottled, on every dispatch. Never
                # a raw traceback to the caller: a structured refusal that
                # names the remedy, and — same as any other refusal path —
                # this call never ran and never returns "created".
                timing_status = "error"
                result_value = json.dumps({
                    "error": "substrate_displaced",
                    "reason": sd.detection.get("reason"),
                    "remedy": sd.remedy,
                })
                return result_value
            except Exception:
                timing_status = "error"
                raise
            finally:
                duration_ms = int((time.perf_counter() - start) * 1000)
                # #1685: schema-bootstrap trigger lives here now (was buried
                # inside _get_timing_conn()) — same "runs after every tool
                # call regardless of success/failure" position/ordering as
                # _record_tool_timing() below, just decoupled into its own
                # named, best-effort, once-per-path function.
                _ensure_schema_bootstrap()
                _record_tool_timing(func.__name__, duration_ms, timing_status)
                # Dual-emission: also write to logs/index.db for the viz-server
                # stats dashboard. result_status is extracted from the tool's
                # return value (JSON string with "status" key); falls back to
                # timing_status for tools that don't return a status field.
                result_status = _extract_result_status(result_value) or timing_status
                # Sanitize params: strip private long-content keys before logging.
                raw_payload = (a[0] if a else None) or kw.get("payload_json")
                sanitized = _sanitize_params(raw_payload)
                _log_engram_tool_event(func.__name__, duration_ms, result_status, sanitized)
        return inner_decorator(timed)
    return wrapper


mcp.tool = _timing_mcp_tool


# ---------------------------------------------------------------------------
# payload_json parsing helper (#1683)
# ---------------------------------------------------------------------------
# `_parse_payload` and the `_LIST_FIELDS` constant of the four moved tools live in engram_tool_reads.py
# (imported back near the top of this file, #5297): the moved bodies use them and the owner must not
# import this module.


# ---------------------------------------------------------------------------
# Tools run here, or in the engramd owner (#5297, S-3a; #5438, S-3b of #2652)
# ---------------------------------------------------------------------------
# engram_stats, engram_list_focused, engram_focus_sets and engram_list.
# Their bodies are in engram_tool_reads.py; each wrapper below calls `_tool_read`. engram_scan_emergence,
# engram_embedding_cluster and engram_diagnose are NOT among them: each stays here. The first two compute pairwise
# cosine similarity in Python or numpy, which the owner's statement deadline cannot stop (scan_emergence: issue 5323;
# embedding_cluster now uses the one-pass similarity matrix and has not joined yet); diagnose would hold the single
# tool-read lock for its whole run (issue 5325).
#
#   * Flag `engramd.tool_reads_via_owner` OFF (the default; NOT in DEFAULT_ON): the body runs in this process, exactly
#     as before the move.
#   * Flag ON: BEFORE any tool op, the owner's ping is checked for store identity (`core._owner_store_identity`, the one
#     shared helper: `realpath` on both sides). Then ONE owner call runs the bare body on the owner's own read
#     connection. The wire result is the body's return string, returned unchanged. An owner that cannot be reached or
#     does not answer in time is `unavailable` (with agent and human guidance); an owner that answers and refuses, or
#     serves another store, is `rejected`. NEVER a direct read, NEVER a fallback: flag OFF is the only opt-out.
#   * `tool_timing` stays on THIS side: the timing wrapper of the decorated tool measures the whole call, owner hop
#     included. The schema bootstrap of that wrapper (`_ensure_schema_bootstrap`) is NOT moved: it is the one named
#     exception to "this process opens knowledge.db zero times", and it runs at most once per store path.
TOOL_READ_FLAG_KEY = "tool_reads_via_owner"
# #5438 (S-3b): the same route for `engram_surface` and `engram_query_pattern`, whose bodies embed text. Flag ON: the
# ping and the store identity check come first, then this process computes the vectors (it has the model; the owner does
# not) and lends them: with the ONE tool op for surface, and for query_pattern on the next call after the owner names the
# texts (`_pattern_read_exchange`). Independent of the flag above; same refusal forms, naming this flag.
EMBEDDING_READ_FLAG_KEY = "embedding_reads_via_owner"
# What EACH owner call may take: the identity ping, then one tool op, or for engram_query_pattern up to three of them.
# So a flag-ON tool call can wait twice this long in the worst case, and a query_pattern call four times (plus the time
# this process takes to embed, which this does not bound). A JUDGEMENT, not a measurement: it must exceed the
# owner's own request deadline (engramd_owner.DEFAULT_REQUEST_DEADLINE, 5 s), so that the owner's typed answer
# (deadline_exceeded, a refusal) arrives before this side gives up and reports an outage. A cell pins the inequality.
TOOL_READ_OWNER_TIMEOUT_S = 8.0


def _tool_read_flag_off_step(flag_key: str) -> str:
    return (f"To go back to the direct-read path meanwhile, set engramd.{flag_key} to false in "
            "$ENGRAM_HOME/config.json.")


_TOOL_READ_NEVER_DIRECT_STEP = (
    "Do NOT read knowledge.db directly to work around this; tell the human what is shown here."
)


def _tool_reads_flag_on() -> bool:
    """True iff `engramd.tool_reads_via_owner` is ON for this home's config. The ONE reader of the key, through the
    shared resolver (`engramd_owner_flags.flag_on`): only the JSON boolean `true` is ON, an unwritten key is OFF
    (the key is not in DEFAULT_ON), and a config that cannot be used turns it OFF. A resolver that cannot be loaded
    reads as OFF, but not silently."""
    try:
        import engramd_owner_flags
        return engramd_owner_flags.flag_on(TOOL_READ_FLAG_KEY, core.CONFIG_PATH) is True
    except (Exception, SystemExit) as exc:
        import sys as _sys
        print(f"[engram tool-reads] engramd.{TOOL_READ_FLAG_KEY}: flag resolver unavailable "
              f"({type(exc).__name__}); reading as OFF", file=_sys.stderr)
        return False


def _embedding_reads_flag_on() -> bool:
    """True iff `engramd.embedding_reads_via_owner` is ON for this home's config; the ONE reader of that key, with the
    rules of `_tool_reads_flag_on`."""
    try:
        import engramd_owner_flags
        return engramd_owner_flags.flag_on(EMBEDDING_READ_FLAG_KEY, core.CONFIG_PATH) is True
    except (Exception, SystemExit) as exc:
        import sys as _sys
        print(f"[engram tool-reads] engramd.{EMBEDDING_READ_FLAG_KEY}: flag resolver unavailable "
              f"({type(exc).__name__}); reading as OFF", file=_sys.stderr)
        return False


def _surface_vectors(payload_json: str, no_vector: list | None = None) -> dict:
    """The `vectors` block of an `engram_surface` owner request: the vector of the ONE text the body will ask the
    embedder for (`embed_query` if given, else `query`), if it will ask at all. A payload the body would refuse embeds
    nothing (the owner's body then answers it). An embedder that is down, or that answers no vector for a non-empty
    text, sends `available: false` with empty lists. In that last case, if the payload also asked for semantic search,
    `no_vector` (if given) gets an entry: the owner sees only an unavailable embedder, so this process must say that the
    search failed (#5453)."""
    model = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)
    available = core._embedder.is_available()
    texts, data = [], []
    params, err = _parse_payload(payload_json)
    if (available and not err and not set(params) - _SURFACE_FIELDS and isinstance(params.get("query"), str)
            and isinstance(params.get("embed_query"), (str, type(None)))
            and (params.get("semantic", True) or params.get("include_query_embedding", False))):
        text = params["query"] if params.get("embed_query") is None else params["embed_query"]
        if text:
            try:
                vector = core._embedder.embed(text, model)
            except Exception as exc:  # the direct body swallows it too
                import sys as _sys
                print(f"[engram tool-reads] engram_surface: embedding failed ({type(exc).__name__}); "
                      "sending an unavailable block", file=_sys.stderr)
                vector = None
            if vector:
                texts = [text]
                data = [base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode("ascii")]
            else:
                available = False
                if no_vector is not None and params.get("semantic", True):
                    no_vector.append(True)
    return {"model": model, "available": available, "texts": texts, "data": data}


class _VectorsNotPrepared(Exception):
    """Preparing a request's vectors failed in this process. The arguments are the original error's type NAME and
    whether the owner had already been asked for this tool's answer."""


class EmbedderReturnedNothing(Exception):
    """`embed_batch` answered None for texts the owner named."""


@contextlib.contextmanager
def _preparing_vectors(owner_asked: bool = False):
    """Any `Exception` raised inside the block leaves it as `_VectorsNotPrepared`, without the original's text (which
    may hold a query text). One stderr line names the error's type and the innermost frame it was raised in."""
    try:
        yield
    except Exception as exc:
        name = type(exc).__name__
        where = ""
        try:
            tb = exc.__traceback__
            while tb.tb_next is not None:
                tb = tb.tb_next
            code = tb.tb_frame.f_code
            where = f" at {os.path.basename(code.co_filename)}:{tb.tb_lineno} in {code.co_name}"
        except Exception:
            pass  # the type name alone
        try:
            import sys as _sys
            print(f"[engram tool-reads] preparing the vectors failed: {name}{where}", file=_sys.stderr)
        except Exception:
            pass  # a stderr that cannot be written must not replace the error being raised
        raise _VectorsNotPrepared(name, owner_asked) from None


def _surface_read(payload_json: str) -> str:
    """Run `engram_surface`: in this process (flag OFF), or in the owner on a lent vector (flag ON)."""
    if not _embedding_reads_flag_on():
        return _tool_reads.engram_surface(payload_json)
    no_vector: list = []
    reply = _tool_read_via_owner(
        "engram_surface",
        lambda: {"payload_json": payload_json, "vectors": _surface_vectors(payload_json, no_vector)},
        EMBEDDING_READ_FLAG_KEY)
    return _with_failed_search_note(reply) if no_vector else reply


def _with_failed_search_note(reply: str) -> str:
    """Add `semantic_search` (#5453) to the body's surface reply (it has `match_count`). Anything else, a typed
    refusal or an error envelope included, is returned unchanged."""
    try:
        parsed = json.loads(reply)
    except ValueError:
        return reply
    if not isinstance(parsed, dict) or "match_count" not in parsed:
        return reply
    parsed["semantic_search"] = core.SEMANTIC_SEARCH_FAILED_NOTE
    return json.dumps(parsed)


# engram_query_pattern on the owner: how many tool calls one agent call may make, and how many texts one reply may name.
_PATTERN_MAX_CALLS = 3
_PATTERN_MAX_TEXTS = 200


def _pattern_read_exchange(ec, sock, payload_json: str):
    """The tool calls of one `engram_query_pattern` call, after the identity check. The first lends nothing; while the
    owner answers `needs_vectors`, the new texts are embedded and every vector obtained so far is sent again. Returns
    the owner client's last answer, or a refusal string made here."""
    tool = "engram_query_pattern"
    with _preparing_vectors():
        model = core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL)
        available = core._embedder.is_available()
    lent: dict = {}  # text -> its vector as sent
    calls = 0
    while True:
        block = {"model": model, "available": available, "texts": list(lent), "data": list(lent.values())}
        answer = ec.read(tool, {"payload_json": payload_json, "vectors": block},
                         timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        calls += 1
        if not isinstance(answer, ec.NeedsVectors):
            return answer
        texts = answer.texts
        if not (isinstance(texts, list) and len(texts) <= _PATTERN_MAX_TEXTS and all(isinstance(t, str) for t in texts)):
            return _tool_read_rejected(
                tool, "invalid_texts", f"the owner did not name a list of at most {_PATTERN_MAX_TEXTS} strings",
                "report this; set engramd.embedding_reads_via_owner to false in $ENGRAM_HOME/config.json meanwhile")
        if calls >= _PATTERN_MAX_CALLS:
            return _tool_read_rejected(
                tool, "vectors_unstable",
                f"the owner still asked for vectors after {calls} calls; the texts keep changing", "retry the call")
        new = [t for t in dict.fromkeys(texts) if t not in lent]
        if not available or not new:
            continue
        # A failure here is a refusal: an answer without these vectors would read as "no such nodes".
        with _preparing_vectors(owner_asked=True):
            vectors = core._embedder.embed_batch(new, model)
            if vectors is None:
                raise EmbedderReturnedNothing
            if len(vectors) != len(new):
                return _tool_read_rejected(
                    tool, "vector_count_mismatch",
                    f"the embedder returned {len(vectors)} vectors for {len(new)} texts",
                    "report this; set engramd.embedding_reads_via_owner to false in $ENGRAM_HOME/config.json "
                    "meanwhile")
            for text, vector in zip(new, vectors):
                lent[text] = base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode("ascii")


def _query_pattern_read(payload_json: str) -> str:
    """Run `engram_query_pattern`: in this process (flag OFF), or in the owner on lent vectors (flag ON). The usage
    event of an owner-answered call is emitted here, once: the emitter runs only in this process."""
    if not _embedding_reads_flag_on():
        return _tool_reads.engram_query_pattern(payload_json)
    reply = _tool_read_via_owner("engram_query_pattern", {"payload_json": payload_json}, EMBEDDING_READ_FLAG_KEY)
    try:
        answered = json.loads(reply)
        if "error" not in answered:
            _query_mod._emit_pattern_usage_event(
                answered["pattern_name"], answered["preset"], answered["total_matches"])
    except (ValueError, TypeError, KeyError):
        pass  # not the body's reply shape: nothing to count, and the reply still goes to the agent
    return reply


def _tool_read(tool: str, *args) -> str:
    """Run one of the four tool bodies: in this process (flag OFF), or in the owner (flag ON)."""
    if not _tool_reads_flag_on():
        return _tool_reads.run_body(tool, *args)
    return _tool_read_via_owner(tool, {"payload_json": args[0]} if args else {})


def _tool_read_unavailable(tool: str, reason: str, detail: str, agent_steps, human_steps, socket_path: str = "",
                           flag_key: str = TOOL_READ_FLAG_KEY, headline: str = "") -> str:
    """The `unavailable` reply: there is no answer. `agent_steps` is what the agent can try itself, `human_steps` what
    only the user can do (both lists of strings, from the client's own `Unavailable` or the caller, plus the two lines
    every refusal of this transport carries). `headline` says what happened when the owner was not the one that failed
    to answer; empty, the reply says the owner did not answer."""
    return json.dumps({
        "status": "unavailable",
        "tool": tool,
        "reason": reason,
        "error": (f"[ENGRAM UNAVAILABLE: {headline or f'the engramd owner did not answer {tool}'}. "
                  f"engramd.{flag_key} is ON, so this server never reads the store directly.]"),
        "detail": detail,
        "socket_path": socket_path,
        "agent_steps": list(agent_steps) + [_TOOL_READ_NEVER_DIRECT_STEP],
        "human_steps": list(human_steps) + [_tool_read_flag_off_step(flag_key)],
    })


def _tool_read_rejected(tool: str, reason: str, detail: str, remedy: str) -> str:
    """The `rejected` reply: the request was refused, by the owner or by the client before sending it, or the owner is
    not the owner of this store or answered something unusable."""
    return json.dumps({
        "status": "rejected",
        "tool": tool,
        "reason": reason,
        "error": (f"[ENGRAM: the request for {tool} to the engramd owner was REFUSED (reason: {reason}); there is no "
                  f"answer and the store was not read directly.]"),
        "detail": detail,
        "remedy": remedy,
    })


def _tool_read_via_owner(tool: str, params, flag_key: str = TOOL_READ_FLAG_KEY) -> str:
    """Flag ON: ask the owner for `tool`. Order: (1) the ping, whose `store_path` must be this process's store
    (`core._owner_store_identity`; an owner that serves another store, or names none, is `rejected` naming both
    paths, and no tool op is sent); (2) ONE tool op, or for `engram_query_pattern` the up to three of
    `_pattern_read_exchange`; (3) its answer must be the body's return string. Every failure
    is a typed reply, never an exception and never a direct read. `params` is the wire params, or a zero-argument
    callable that builds them, called only after the identity check passed (so nothing is embedded before it).
    `flag_key` is the flag the replies name."""
    try:
        import engramd_client as ec
    except Exception as exc:  # a build without the client reads as an owner that cannot be reached, never a crash
        return _tool_read_unavailable(
            tool, "client_unavailable", f"engramd_client could not be loaded ({type(exc).__name__})",
            ["Do not retry in a loop: the owner client itself failed to load."],
            ["This is an install problem: reinstall the plugin and report the Detail line."], flag_key=flag_key,
            headline=(f"the engramd owner's client could not be loaded in this server, so {tool} was not asked for "
                      "and nothing was read"),
        )
    try:
        sock = ec.socket_path_for_home(Path(core.DATA_DIR))
        pinged = ec.read("ping", {}, timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        if isinstance(pinged, ec.Ok):
            verdict, why = core._owner_store_identity(pinged.result)
            if verdict != "same":
                this_store = str(core.DB_PATH)
                sentence = {
                    "different": f"the owner on this home's socket serves another store {why}",
                    "unnamed": ("the owner's ping did not name the store it serves (no string `store_path`); the read "
                                f"cannot be tied to this process's store ({this_store})"),
                    "uncomparable": f"the owner's store path and this process's store ({this_store}) could not be compared ({why})",
                }[verdict]
                return _tool_read_rejected(
                    tool, "owner_store_mismatch", sentence,
                    "start the owner of THIS home (a second owner on the same host must not answer for this store), "
                    f"or set engramd.{flag_key} to false in $ENGRAM_HOME/config.json")
            with _preparing_vectors():
                params = params() if callable(params) else params
            if tool == "engram_query_pattern":
                answer = _pattern_read_exchange(ec, sock, params["payload_json"])
            else:
                answer = ec.read(tool, params, timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        else:
            answer = pinged
    except _VectorsNotPrepared as exc:
        type_name, owner_asked = exc.args
        went = "the owner had asked for them, and no further request was sent" if owner_asked else \
            "the owner was not asked"
        return _tool_read_unavailable(
            tool, "vectors_not_prepared",
            f"preparing the vectors for this request failed in this server process ({type_name}); {went}",
            ["Do not retry in a loop: the failure is in this server, not in the owner."],
            ["Report the Detail line and the '[engram tool-reads]' line in the MCP server's stderr."],
            flag_key=flag_key,
            headline=(f"the vectors for {tool} could not be prepared in this server, so "
                      f"{'there is no answer' if owner_asked else 'nothing was read'}"),
        )
    except Exception as exc:  # `ec.read` does not raise by contract; belt
        return _tool_read_unavailable(
            tool, "client_raised", f"the owner client raised {type(exc).__name__}",
            ["Do not retry in a loop: the client raised rather than reporting the owner down."],
            ["This is a client-side bug: report the Detail line."], flag_key=flag_key,
            headline=f"the engramd owner's client failed in this server during {tool}, so there is no answer",
        )
    if isinstance(answer, str):  # a refusal the exchange made in this process
        return answer
    if isinstance(answer, ec.Ok):
        if isinstance(answer.result, str):
            return answer.result
        return _tool_read_rejected(
            tool, "owner_answer_malformed",
            f"the owner answered a {type(answer.result).__name__}, not the tool's reply string",
            f"report this; set engramd.{flag_key} to false in $ENGRAM_HOME/config.json to read directly")
    if isinstance(answer, ec.Unavailable):
        return _tool_read_unavailable(
            tool, answer.reason or "unavailable", answer.detail or "", answer.agent_steps, answer.human_steps,
            str(answer.socket_path or ""), flag_key=flag_key)
    if isinstance(answer, ec.Rejected):
        remedy = answer.remedy
        if answer.reason == "unknown_operation":
            remedy = (f"the running owner predates this tool read: restart the owner on the current build, or set "
                      f"engramd.{flag_key} to false in $ENGRAM_HOME/config.json")
        elif tool == "engram_query_pattern" and answer.reason == "request_too_large":
            remedy = ("no argument of this tool makes the request smaller: the texts come from the store; set "
                      f"engramd.{flag_key} to false in $ENGRAM_HOME/config.json to run it in the server process")
        elif tool == "engram_query_pattern" and answer.reason == "deadline_exceeded":
            remedy = ("the call did not finish inside the owner's deadline: this pattern is slow on this store, or it "
                      f"waited behind another read. Retry once; if it is refused again, set engramd.{flag_key} to "
                      "false in $ENGRAM_HOME/config.json to run it in the server process")
        return _tool_read_rejected(tool, answer.reason, answer.detail, remedy)
    return _tool_read_rejected(
        tool, "owner_answer_unusable", f"the owner client answered a {type(answer).__name__}",
        f"report this; set engramd.{flag_key} to false in $ENGRAM_HOME/config.json to read directly")


# ---- The owner's own reads (#5473), asked for by a write tool of this server ----

# Every way `_internal_read_via_owner` can fail: each means that NO usable answer arrived. A reply whose similar search
# alone failed is an answer, not a failure: its `similar` says so itself.
INTERNAL_READ_FAILURES = frozenset({
    "client_unavailable",    # the owner client could not be loaded in this server
    "client_raised",         # the owner client raised instead of answering
    "owner_unavailable",     # no answer: owner down, unreachable, or too slow; `cause` has the client's reason
    "owner_store_mismatch",  # the owner serves another store, or does not name its store; the read was not sent
    "owner_refused",         # refused by the owner, or by its client before the send (`request_too_large`); `cause` says why
    "answer_unusable",       # an answer of another shape than the read promises
})


class InternalReadFailure(NamedTuple):
    """`word` is one of INTERNAL_READ_FAILURES. `cause` is a short code (the client's or owner's reason, an exception
    type, a store verdict) or "": never a text, a path or a value of the request."""
    word: str
    cause: str = ""


LENT_VECTOR_DIM = 384  # the owner's own constant of this name; a cell keeps the two equal


def _internal_read_note(line: str) -> None:
    """One line on stderr. A stderr that cannot be written (closed, broken) must not cost the caller its answer."""
    import sys as _sys
    try:
        print(f"[engram internal-read] {line}", file=_sys.stderr)
    except Exception:
        pass


def _lent_block(text: str, vector) -> dict:
    """The `vectors` block that lends the owner `vector` for `text`; it embeds nothing. None, or a vector the owner
    would refuse (`engramd_owner._decode_lent_vectors`: 384 finite float32 values, not all zero), gives the block of an
    embedder that is down: the search then runs on keywords only, and the facts of the read are not lost with it.
    `text` must be exactly the `claim` of the same request: the owner looks the vector up by that text."""
    block = {"model": core._get_embedding_config().get("model", core.DEFAULT_EMBEDDING_MODEL),
             "available": False, "texts": [], "data": []}
    if vector is not None:
        wire = f"<{LENT_VECTOR_DIM}f"
        try:
            raw = struct.pack(wire, *vector)
            sent = struct.unpack(wire, raw)  # judged as float32: a tiny value can become zero on the way
            if not all(math.isfinite(x) for x in sent) or not any(sent):
                raise ValueError
        except (struct.error, OverflowError, TypeError, ValueError) as exc:
            _internal_read_note(f"a vector cannot be lent ({type(exc).__name__}); sending an unavailable block")
        else:
            block.update(available=True, texts=[text], data=[base64.b64encode(raw).decode("ascii")])
    return block


def _similar_part_ok(similar) -> bool:
    """True when `similar` has exactly the promised shape: ran, reason (None only for `full`) and a list of dicts."""
    if not isinstance(similar, dict) or set(similar) != {"ran", "reason", "matches"}:
        return False
    ran, reason, matches = similar["ran"], similar["reason"], similar["matches"]
    if not isinstance(matches, list) or not all(isinstance(m, dict) for m in matches):
        return False
    if ran == "full":
        return reason is None
    return ran in ("keywords", "semantic", "none") and isinstance(reason, str) and (
        reason in core.SIMILAR_NOT_RUN_REASONS or reason in core.SIMILAR_READ_ONLY_REASONS)


def _internal_read_via_owner(method: str, params: dict) -> "tuple[dict | None, InternalReadFailure | None]":
    """Ask the owner for one of its own reads (`engramd_owner.INTERNAL_READ_METHODS`) and return
    ``(answer, failure)``, exactly one of them None.

    It reports and does not decide: whether a failure stops the write is the calling tool's own rule. `method` and
    `params` (complete, the `vectors` block included) come from that tool; this function embeds nothing, and checks
    only the `similar` part that every such read has. It checks the owner's store first, as `_tool_read_via_owner`
    does. No `Exception` leaves it, and it never reads the store itself."""
    answer, failure = _internal_read_exchange(method, params)
    if failure is not None:
        _internal_read_note(f"{method}: {failure.word}" + (f" ({failure.cause})" if failure.cause else ""))
    return answer, failure


def _internal_read_exchange(method: str, params: dict) -> "tuple[dict | None, InternalReadFailure | None]":
    def failed(word: str, cause="") -> tuple:
        code = cause if isinstance(cause, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", cause) else ""
        return None, InternalReadFailure(word, code)

    try:
        import engramd_client as ec
    except Exception as exc:
        return failed("client_unavailable", type(exc).__name__)
    try:
        sock = ec.socket_path_for_home(Path(core.DATA_DIR))
        reply = ec.read("ping", {}, timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        if isinstance(reply, ec.Ok):
            verdict, _ = core._owner_store_identity(reply.result)
            if verdict != "same":
                return failed("owner_store_mismatch", verdict)
            reply = ec.read(method, params, timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
    except Exception as exc:  # `ec.read` does not raise by contract; belt
        return failed("client_raised", type(exc).__name__)
    if isinstance(reply, ec.Unavailable):
        return failed("owner_unavailable", reply.reason)
    if isinstance(reply, ec.Rejected):
        return failed("owner_refused", reply.reason)
    try:
        answer = json.loads(reply.result) if isinstance(reply, ec.Ok) and isinstance(reply.result, str) else None
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict) or not _similar_part_ok(answer.get("similar")):
        return failed("answer_unusable")
    return answer, None


# ---- The in-place-update and edge tools (#5437) and the focus tools (#5449), in the owner ----

TOOL_WRITE_FLAG_KEY = "updates_via_owner"
FOCUS_WRITE_FLAG_KEY = "focus_via_owner"
CREATE_WRITE_FLAG_KEY = "creates_via_owner"
SUMMARIES_WRITE_FLAG_KEY = _tool_writes.SUMMARIES_FLAG_KEY
_TOOL_WRITE_NEVER_DIRECT_STEP = "Do NOT write knowledge.db directly to work around this; tell the human what is shown here."


def _tool_write_flag_key(tool: str) -> str:
    """The `engramd` key that moves `tool` into the owner."""
    if tool in _ledger.BLOCKS_WRITE_OPS:  # the single observation tool has its own key, not the creates' (#5473)
        return _tool_writes.OBSERVATION_FLAG_KEY
    if tool in _tool_writes.CREATE_WRITES:
        return CREATE_WRITE_FLAG_KEY
    if tool == _ledger.SUMMARIES_WRITE_OP:
        return SUMMARIES_WRITE_FLAG_KEY
    return FOCUS_WRITE_FLAG_KEY if tool in _tool_writes.FOCUS_WRITES else TOOL_WRITE_FLAG_KEY


def _tool_writes_flag_on(key: str) -> bool:
    """True iff `engramd.<key>` is ON for this home's config, read through the shared resolver: only the
    JSON boolean `true` is ON, an unwritten key is OFF (the key is not in DEFAULT_ON). A resolver that cannot be
    loaded reads as OFF, but not silently."""
    try:
        import engramd_owner_flags
        return engramd_owner_flags.flag_on(key, core.CONFIG_PATH) is True
    except (Exception, SystemExit) as exc:
        import sys as _sys
        print(f"[engram tool-writes] engramd.{key}: flag resolver unavailable "
              f"({type(exc).__name__}); reading as OFF", file=_sys.stderr)
        return False


def _tool_write(tool: str, payload_json: str) -> str:
    """Run one of the fourteen or the six focus tool bodies: in this process (the tool's flag OFF), or in the owner
    (flag ON)."""
    if not _tool_writes_flag_on(_tool_write_flag_key(tool)):
        return _tool_writes.run_body(tool, payload_json, _attach_walguard_banner)
    return _tool_write_via_owner(tool, payload_json)


_TOOL_WRITE_UNKNOWN_STEP = "Read the current state back before repeating the call: the first send may have committed."
#: The clauses in an owner's `detail` that speak of one attempt as having written nothing.
_TOOL_WRITE_NOTHING_CLAUSES = re.compile(
    r"\s*(?:[;,.]\s*)?\b(?:(?:so|and) )?(?:this request wrote nothing|nothing (?:was|has been) (?:written|committed|changed|bound)"
    r"|(?:(?:the (?:whole )?op|it) )?was rolled back)", re.IGNORECASE)


def _tool_write_unknown_step(tool: str) -> str:
    """What to do when the outcome is not known. A create has no id to read back, so it names a search."""
    return _tool_writes.search_step(tool) if tool in _tool_writes.CREATE_WRITES else _TOOL_WRITE_UNKNOWN_STEP


def _create_embedding_block(tool: str, payload_json: str) -> tuple:
    """(block, None) or (None, <the refusal reply>): the vector a create carries to the owner, computed here, where
    the embedder is, from the text the node will hold. Opens no store."""
    params, _ = _parse_payload(payload_json)
    fields = _tool_writes.new_node_fields(tool, params or {})
    if fields is None:
        return {"skipped": True}, None  # the body refuses this call; nothing to embed
    # The keywords are stored as escaped JSON, so the row holds them even when their text cannot be encoded.
    block = core.prepare_write_embedding(
        core._embedding_text_from_fields(**fields),
        row_text=core._embedding_text_from_fields(**{**fields, "recall_keywords": None}))
    if "vector" in block:
        reason = core.prepared_vector_refusal(block["vector"])
        if reason is not None:
            return None, _tool_write_rejected(
                tool, reason, "this server's embedder gave a vector the store cannot hold",
                "check the embedding model in $ENGRAM_HOME/config.json, then repeat the call")
    return block, None


def _feeling_server_facts(payload_json: str, taken: dict) -> tuple:
    """(params to add now, None), or ({}, the client's `late_params`): the `server_facts` block of a feeling report,
    what only this process knows. The fingerprint is read here, before the connect (no git process runs while the
    connection is open). The callable runs once the connection is open: it takes the nudge marker and notes in
    `taken` the marker's bytes and the block, so a resend sends the same one and a definite refusal can put the
    marker back."""
    params, _ = _parse_payload(payload_json)
    empty = {"nudge_source": "voluntary", **dict.fromkeys(_tasks_mod._FINGERPRINT_KEYS)}
    if _tool_writes.new_node_fields("engram_report_feeling", params or {}) is None:
        # the body refuses this call: no marker is taken and no git is read
        return {"server_facts": empty}, None
    fingerprint = _tasks_mod._capture_feeling_context()
    for key, value in fingerprint.items():
        if not _tool_writes.server_facts_ok({**empty, key: value}):
            # Every field is best-effort, and the owner would refuse the whole report for this one. The direct path
            # stores such a value as it is; here it is sent as unknown.
            fingerprint[key] = None
            logging.getLogger(__name__).warning("the feeling report's %s has a form the owner refuses; sent as null",
                                                key)

    def take() -> dict:
        source, taken["raw"] = core._take_feeling_nudge()
        taken["params"] = {"server_facts": {"nudge_source": source or "voluntary", **fingerprint}}
        return taken["params"]

    return {}, take


def _tool_write_fact(answer, resent: bool) -> str:
    """"written", "not_written" or "unknown" for the answer to a tool write, from the client's result objects, never
    from a reply's text: the one base fact under the outcome words below and under the feeling marker's put-back. After
    a resend nothing is definitely "not written": the first send may have committed."""
    import engramd_client as ec

    if isinstance(answer, ec.Ok):
        result = answer.result
        if not (isinstance(result, dict) and isinstance(result.get("reply"), str) and "verdict" in result):
            return "unknown"
        if result["verdict"] is not None:
            return "written"
        return "unknown" if resent else "not_written"  # the body's own refusal
    if isinstance(answer, ec.Rejected):
        if answer.commit in ("committed", "committed_unverified"):
            return "written"
        if answer.commit is None and not resent and answer.reason != "internal_error":
            return "not_written"
    return "unknown"


def _tool_write_unavailable(tool: str, reason: str, detail: str, agent_steps, human_steps, socket_path: str = "",
                            resent: bool = False, flag_key: "str | None" = None) -> str:
    """The `unavailable` reply: the owner could not be reached or did not answer in time. `resent`: the call went out
    twice, so the first send may have committed, and the client's own "retry" steps are not given to the agent.
    `flag_key`: the `engramd` key the text names, when it is not the tool's own (the batch's, #5473)."""
    flag = flag_key or _tool_write_flag_key(tool)
    unknown = " The outcome is unknown: the first send may have committed." if resent else ""
    if resent:
        agent_steps = [_tool_write_unknown_step(tool)]
    then = (_tool_write_unknown_step(tool) if resent and tool in _tool_writes.CREATE_WRITES
            else "Read the current state back before repeating the call.")
    return json.dumps({
        "status": "unavailable",
        "tool": tool,
        "reason": reason,
        "error": (f"[ENGRAM UNAVAILABLE: the engramd owner did not answer {tool}.{unknown} This server did not write "
                  f"the store itself (engramd.{flag} is ON). {then}]"),
        "detail": detail,
        "socket_path": socket_path,
        "agent_steps": list(agent_steps) + [_TOOL_WRITE_NEVER_DIRECT_STEP],
        "human_steps": list(human_steps) + [
            f"To run these tools in the server process meanwhile, set engramd.{flag} to "
            "false in $ENGRAM_HOME/config.json."],
    })


def _tool_write_rejected(tool: str, reason: str, detail: str, remedy: str, committed: bool = False) -> str:
    """The `rejected` reply: the owner was reached and refused (or is not the owner of this store)."""
    what = ("the write is already committed" if committed else "nothing was written")
    return json.dumps({
        "status": "rejected",
        "tool": tool,
        "reason": reason,
        "error": (f"[ENGRAM: the engramd owner REFUSED {tool} (reason: {reason}); {what} and the store was not "
                  f"written directly.]"),
        "detail": detail,
        "remedy": remedy,
    })


def _tool_write_unknown(tool: str, reason: str, what: str, detail: str, who: str = "the write",
                        remedy_prefix: str = "") -> str:
    """The `rejected` reply when the write was sent and the answer does not say what was done: the outcome is unknown.
    An owner's `detail` loses the clauses that say one attempt wrote nothing."""
    return json.dumps({
        "status": "rejected",
        "tool": tool,
        "reason": reason,
        "error": (f"[ENGRAM: {what} (reason: {reason}). The outcome is unknown: {who} may have committed. This server "
                  "did not write the store directly.]"),
        "detail": _TOOL_WRITE_NOTHING_CLAUSES.sub("", str(detail)),
        "remedy": remedy_prefix + (_tool_write_unknown_step(tool) if tool in _tool_writes.CREATE_WRITES else
                                   f"Read the current state back before repeating the call: {who} may have committed."),
    })


#: The closed words a write through the owner ends in, for a caller that loops over writes and must know what each one
#: was: the entry is in the store (`written`); committed and not read back (`unverified`); refused, nothing written
#: (`refused`); nothing was sent or it surely did not arrive (`unavailable`); the owner cannot serve this tool here at
#: all (`not_served`); sent, and nothing says what was done (`unknown`).
WRITE_OUTCOMES = ("written", "unverified", "refused", "unavailable", "not_served", "unknown")
#: The `Unavailable` reasons the client gives before it has sent anything: the request never reached the owner.
_UNAVAILABLE_NOT_REACHED = frozenset({"down", "permission", "path_too_long", "local", "busy", "busy_or_stuck"})


def _done(outcome, word, text, reason=None):
    """The one way out of `_tool_write_via_owner`: it sets the caller's `outcome` (a dict, or None for a caller that
    wants none) to the closed `word` and the closed `reason` that goes with it, and returns the text unchanged. `word`
    may be the (word, reason) pair a placing function gives."""
    if isinstance(word, tuple):
        word, reason = word
    if outcome is not None:
        outcome["word"], outcome["reason"] = word, reason
    return text


def _place_ok(answer, resent: bool) -> tuple:
    """(word, reason) of an ok answer: `written` only for an ack that has a reply and says `durable`; `refused` for the
    body's own refusal, which the owner answers with a null verdict (nothing was written), and `unknown` for the same
    answer to a resend (the first send may have committed); a committed write that was not read back, or an ack that
    the owner does not build (no usable reply, no verdict key), is `unverified`."""
    if _tool_write_fact(answer, resent) == "not_written":
        return "refused", None
    result = answer.result
    if not isinstance(result, dict) or not isinstance(result.get("reply"), str):
        return "unverified", None
    if "verdict" in result and result["verdict"] is None:  # not "not_written" above, so the call went out twice
        return "unknown", None
    return ("written" if result.get("verdict") == "durable" else "unverified"), None


def _place_unavailable(answer, sent: bool, resent: bool) -> tuple:
    """(word, reason) of an `Unavailable`: nothing was sent, or it surely did not arrive, is `unavailable`; a resend, or
    a reason that may mean the first send arrived, leaves the outcome `unknown`."""
    if resent or (sent and answer.reason not in _UNAVAILABLE_NOT_REACHED):
        return "unknown", None
    return "unavailable", None


#: The observation op (#5473). Its own refusals and the core's are named in its module. The sets below are what the
#: owner, the client or this server refuses with for ANY write, so they are kept here, where an answer is placed.
#: First: the owner's own checks of the request and of each vector (`_blocks_write_param_refusal`;
#: `core.prepared_vector_refusal`).
OBSERVATION_REQUEST_REFUSALS = frozenset({"invalid_params", "bad_dimension", "non_finite", "unusable_norm"})
#: Refused before anything is written: the vector of the call could not be made or is not one the store can hold, the
#: owner was busy (it never took the write lock), the owner rolled the body back, or the client would not send the
#: request.
OBSERVATION_LOOP_REFUSALS = frozenset({
    "vector_not_prepared", "invalid_vector", "busy", "tool_body_rolled_back", "request_too_large",
    "request_not_serializable"})
#: Every reason that refuses ONE call of this op and leaves the next one to be tried (the batch goes on).
OBSERVATION_REFUSED_REASONS = (_observation_mod.OBSERVATION_REFUSALS | _observation_mod.OBSERVATION_CORE_REFUSALS
                               | OBSERVATION_REQUEST_REFUSALS | OBSERVATION_LOOP_REFUSALS)
#: The reasons that say the owner cannot serve this op here at all: every later item would fail the same way (the batch
#: stops). The last two are the owner's (`create_guard_unavailable`, a write) and the read's (`vector_index_unavailable`).
OBSERVATION_NOT_SERVED_REASONS = frozenset({
    "owner_store_mismatch", "unknown_operation", "unregistered_template", "create_guard_unavailable",
    "vector_index_unavailable"})


#: The reasons that refuse ONE read of the facts and leave the next item to be tried: the owner's check of the params and of
#: the vector lent for the claim, and the client's two checks of the request. The first two can also mean that the owner and
#: this server are not of one build, and the word does not say which: then every item is refused by its own read, and
#: nothing is written. No owner answers this read with `busy` today (a read that waited too long is `deadline_exceeded`,
#: which stops the batch).
OBSERVATION_READ_REFUSED_REASONS = frozenset({
    "invalid_params", "invalid_vectors", "request_too_large", "request_not_serializable", "busy"})


def _refusal_sets(tool: "str | None") -> tuple:
    """(the reasons that say the owner cannot serve the op here, the reasons that refuse one call of it) of the op of
    `tool`: each op its own closed sets, looked up by tool name. The observation op's are its own (the batch writes
    through it); any other name, and None, gets the recall-summaries tool's sets, as every caller did before."""
    if tool == "engram_add_observation":
        return OBSERVATION_NOT_SERVED_REASONS, OBSERVATION_REFUSED_REASONS
    return _recall_summaries_mod.NOT_SERVED_REASONS, _recall_summaries_mod.REFUSED_REASONS


def _place_rejected(answer, sent: bool, resent: bool, tool: "str | None" = None) -> tuple:
    """(word, reason) of a `Rejected`: the base fact first, then the closed reasons of the op of `tool` (`_refusal_sets`)
    place what was not written. A reason that cannot be placed is `unknown` if something was sent and `unavailable` if
    not: never `written`."""
    fact, reason = _tool_write_fact(answer, resent), answer.reason
    not_served, refused = _refusal_sets(tool)
    if fact == "written":
        return "unverified", None
    if fact == "not_written" and reason in not_served:
        return "not_served", reason
    if fact == "not_written" and reason in refused:
        return "refused", reason
    return ("unknown" if sent else "unavailable"), None


def _place_raised(sent: bool) -> tuple:
    """(word, reason) when the client raised: before the send nothing arrived; after it nobody knows."""
    return ("unknown" if sent else "unavailable"), None


#: What a single observation call says when its write is larger than one request (1 MiB, the three vectors included).
_OBSERVATION_TOO_LARGE_REMEDY = (
    "nothing was written: the call is too large for one request to the owner; shorten quoted_text, interpretation or "
    "claim (and the recall fields), then repeat the call")


def _remedy_with_flag(remedy: "str | None", flag: str) -> "str | None":
    """The owner's remedy for an observation write, naming `flag`. The core words `recipe_changed` with the key of the
    creates, and the owner words its guard with the single tool's key; neither knows which tool the caller used."""
    for key in (CREATE_WRITE_FLAG_KEY, _tool_writes.OBSERVATION_FLAG_KEY):
        remedy = remedy.replace(f"engramd.{key}", f"engramd.{flag}") if remedy else remedy
    return remedy


def _tool_write_via_owner(tool: str, payload_json: str, acks: list | None = None, outcome: dict | None = None,
                          block: dict | None = None, blocks: dict | None = None,
                          flag_key: "str | None" = None) -> str:
    """Flag ON: ask the owner to run `tool`. Order: (1) the ping, whose `store_path` must be this process's store;
    (2) ONE tool op with a fresh request_id, sent once more with the SAME id when its ack was lost (the owner's
    ledger replays a write that had committed). Every failure is a typed reply, never an exception, and this process
    never opens the store. A resend that is refused or unanswered leaves the first send's outcome unknown, and the
    reply says so. A caller that passes `acks` gets `(result, resent)` appended when the owner answered ok. A caller
    that passes `outcome` gets `word` and `reason` set on every way out of this function (the text is the same either
    way). `block`: the vector block for a tool in `_ledger.VECTOR_WRITE_OPS`, when the caller made it from text of its
    own; without it the block is made from the payload as a create's. `blocks`: the SET of vector blocks, by role, of a
    tool in `_ledger.BLOCKS_WRITE_OPS`; such a tool sends `blocks` and never `embedding`, and without `blocks` it is
    refused before anything is sent (#5473). `flag_key`: the `engramd` key every text of this function names, when it
    is not the tool's own: None is the tool's own (`_tool_write_flag_key`); the batch tool passes its own (#5473). A
    remedy of the owner or the core that names another key is made to name this one (`_remedy_with_flag`)."""
    flag = flag_key or _tool_write_flag_key(tool)
    try:
        import engramd_client as ec
    except Exception as exc:
        return _done(outcome, "unavailable", _tool_write_unavailable(
            tool, "client_unavailable", f"engramd_client could not be loaded ({type(exc).__name__})",
            ["Do not retry in a loop: the owner client itself failed to load."],
            ["This is an install problem: reinstall the plugin and report the Detail line."],
            flag_key=flag))
    sent = resent = False
    taken: dict = {}  # what a `late_params` callable took
    try:
        sock = ec.socket_path_for_home(Path(core.DATA_DIR))
        answer = ec.read("ping", {}, timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        if isinstance(answer, ec.Ok):
            verdict, why = core._owner_store_identity(answer.result)
            if verdict != "same":
                this_store = str(core.DB_PATH)
                sentence = {
                    "different": f"the owner on this home's socket serves another store {why}",
                    "unnamed": ("the owner's ping did not name the store it serves (no string `store_path`); the write "
                                f"cannot be tied to this process's store ({this_store})"),
                    "uncomparable": f"the owner's store path and this process's store ({this_store}) could not be compared ({why})",
                }[verdict]
                return _done(outcome, "not_served", _tool_write_rejected(
                    tool, "owner_store_mismatch", sentence,
                    "start the owner of THIS home (a second owner on the same host must not answer for this store), "
                    f"or set engramd.{flag} to false in $ENGRAM_HOME/config.json"),
                    "owner_store_mismatch")
            request_id = str(_uuid.uuid4())
            params = {"payload_json": payload_json, "request_id": request_id}
            late: dict = {}  # the `late_params` keyword, for a tool that has one
            if tool in _ledger.BLOCKS_WRITE_OPS:
                if blocks is None:  # no block is made from the payload for this tool: the caller made them or there are none
                    return _done(outcome, "refused", _tool_write_rejected(
                        tool, "vector_not_prepared", "the call carries no set of vector blocks",
                        "see the MCP server's stderr; reconnect it with /mcp, then repeat the call"),
                        "vector_not_prepared")
                params["blocks"] = blocks
            elif tool in _ledger.VECTOR_WRITE_OPS:
                if block is not None:
                    params["embedding"] = block
                else:
                    try:
                        params["embedding"], refusal = _create_embedding_block(tool, payload_json)
                        if tool in _ledger.FACT_WRITE_OPS and refusal is None:
                            now, take = _feeling_server_facts(payload_json, taken)
                            params.update(now)
                            if take is not None:
                                late = {"late_params": take}
                    except Exception as exc:  # nothing has been sent yet
                        return _done(outcome, "refused", _tool_write_rejected(
                            tool, "vector_not_prepared",
                            f"preparing the vector failed in this server process ({type(exc).__name__})",
                            "see the MCP server's stderr; reconnect it with /mcp, then repeat the call"),
                            "vector_not_prepared")
                    if refusal is not None:
                        return _done(outcome, "refused", refusal, "invalid_vector")
            sent = True
            answer = ec.write(tool, params, request_id=request_id, timeout=TOOL_READ_OWNER_TIMEOUT_S,
                              socket_path=sock, **late)
            params = {**params, **taken.get("params", {})}
            # A callable that never ran means nothing was sent: there is no block to send again and nothing to learn.
            if (isinstance(answer, ec.Unavailable) and answer.reason in ("timeout", "protocol")
                    and (not late or "params" in taken)):
                resent = True
                answer = ec.write(tool, params, request_id=request_id, timeout=TOOL_READ_OWNER_TIMEOUT_S,
                                  socket_path=sock)
    except Exception as exc:  # the client does not raise by contract; belt
        return _done(outcome, _place_raised(sent), _tool_write_unavailable(
            tool, "client_raised", f"the owner client raised {type(exc).__name__}",
            ["Do not retry in a loop: the client raised rather than reporting the owner down."],
            ["This is a client-side bug: report the Detail line."],
            flag_key=flag))
    if taken.get("raw") is not None and _tool_write_fact(answer, resent) == "not_written":
        core._put_back_feeling_nudge(taken["raw"])
    if isinstance(answer, ec.Ok):
        if acks is not None:
            acks.append((answer.result, resent))
        return _done(outcome, _place_ok(answer, resent), _tool_write_reply(tool, payload_json, answer.result))
    if isinstance(answer, ec.Unavailable):
        return _done(outcome, _place_unavailable(answer, sent, resent), _tool_write_unavailable(
            tool, answer.reason or "unavailable", answer.detail or "", answer.agent_steps, answer.human_steps,
            str(answer.socket_path or ""), resent=resent, flag_key=flag))
    if isinstance(answer, ec.Rejected):
        if answer.commit == "committed_unverified":
            params, _ = _parse_payload(payload_json)
            return _done(outcome, _place_rejected(answer, sent, resent, tool), _attach_walguard_banner(json.dumps(
                _tool_writes.failure_reply(tool, params or {}, None, core.DURABILITY_INDETERMINATE))))
        if resent and answer.commit != "committed":  # before the body's own text, which says it was rolled back
            return _done(outcome, _place_rejected(answer, sent, resent, tool), _tool_write_unknown(
                tool, answer.reason, f"the reply to {tool} was lost and the resend was refused",
                f"the resend's answer: {answer.detail}", who="the first send"))
        # The owner's catch-all carries no `commit`, whether it failed before the commit or after it.
        if sent and answer.reason == "internal_error" and answer.commit != "committed":
            return _done(outcome, _place_rejected(answer, sent, resent, tool), _tool_write_unknown(
                tool, answer.reason, f"the engramd owner failed while handling {tool}", answer.detail))
        if answer.reason == "tool_body_rolled_back":  # engramd_owner.TOOL_BODY_ROLLED_BACK
            return _done(outcome, _place_rejected(answer, sent, resent, tool), _attach_walguard_banner(answer.detail))
        remedy = answer.remedy
        if answer.reason == "unknown_operation":
            remedy = (f"the running owner predates this tool write: restart the owner on the current build, or set "
                      f"engramd.{flag} to false in $ENGRAM_HOME/config.json")
        elif answer.commit == "committed" and tool in _tool_writes.CREATE_WRITES:
            remedy = _tool_write_unknown_step(tool)  # committed, and no id can be given
        elif answer.reason == "request_too_large" and tool in _ledger.BLOCKS_WRITE_OPS:
            remedy = _OBSERVATION_TOO_LARGE_REMEDY
        elif tool in _ledger.BLOCKS_WRITE_OPS:
            remedy = _remedy_with_flag(remedy, flag)
        return _done(outcome, _place_rejected(answer, sent, resent, tool), _tool_write_rejected(
            tool, answer.reason, answer.detail, remedy, committed=answer.commit == "committed"))
    detail = f"the owner client answered a {type(answer).__name__}"
    remedy = f"report this; set engramd.{flag} to false in $ENGRAM_HOME/config.json"
    if sent:
        return _done(outcome, "unknown", _tool_write_unknown(
            tool, "owner_answer_unusable", f"the answer to {tool} could not be used", detail,
            remedy_prefix=remedy + ". "))
    return _done(outcome, "unavailable", _tool_write_rejected(tool, "owner_answer_unusable", detail, remedy))


#: The most distinct node ids one read of the recall-summaries tool asks for.
SUMMARIES_READ_CHUNK = 50


def _summaries_node_rows(reader, ids: list) -> dict:
    """The one read of the recall-summaries tool's owner arm: `{id: row}` for each of `ids` that is a node, the row being
    (id, is_current, type, claim, source_title, predicted_event). A registered template: the ids go in as ONE bound
    JSON list, never formatted into the text. It reports what is there and refuses nothing; an id with no row is
    absent from the answer. `reader` is a read-only connection over the owner (`OwnerReadConnection`)."""
    rows = reader.execute(
        "SELECT id, is_current, type, claim, source_title, predicted_event FROM nodes "
        "WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)).fetchall()
    return {row[0]: row for row in rows}


def _summaries_read_rows(ec, sock, ids: list) -> tuple:
    """(rows, None) for `ids`, at most `SUMMARIES_READ_CHUNK` distinct ones, read through the owner; or (None, reason)
    with the closed reason that stops the batch: `unregistered_template` or `unknown_operation` when the running owner
    does not know the read, `unavailable` for any other way it could not answer. Nothing is written by a read, so a
    failure here is never an unknown outcome."""
    try:
        reader = ec.OwnerReadConnection(TOOL_READ_OWNER_TIMEOUT_S, TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        try:
            rows = _summaries_node_rows(reader, ids)
        finally:
            reader.close()
    except ec.OwnerReadError as exc:
        result = exc.result
        if exc.kind == "rejected" and getattr(result, "reason", None) in ("unregistered_template", "unknown_operation"):
            return None, result.reason
        return None, "unavailable"
    except Exception:  # noqa: BLE001 -- nothing was sent that writes
        return None, "unavailable"
    if not all(isinstance(r, tuple) and len(r) == 6 and isinstance(r[0], str) for r in rows.values()):
        return None, "unavailable"
    return rows, None


def _summaries_owner_serves_store(ec, sock) -> "str | None":
    """None when the owner on this home's socket serves this process's store; else the closed reason that stops the
    batch before anything is read or written."""
    try:
        answer = ec.read("ping", {}, timeout=TOOL_READ_OWNER_TIMEOUT_S, socket_path=sock)
        if isinstance(answer, ec.Ok):
            verdict, _why = core._owner_store_identity(answer.result)
            return None if verdict == "same" else "owner_store_mismatch"
        if isinstance(answer, ec.Rejected):
            word, reason = _place_rejected(answer, False, False)
            return reason if word == "not_served" else "unavailable"
    except Exception:  # noqa: BLE001 -- nothing was sent that writes
        pass
    return "unavailable"


def _summaries_entry_block(row: tuple, entry: dict) -> tuple:
    """(block, None) or (None, reason): the vector block of ONE entry, made here, where the embedder is, from the text
    the row will hold: the node's fields as read, with the NEW summary and keywords. Opens no store. The keywords go in
    as the stored JSON string, as the one text rule takes them; the text a row can hold is all of it but the
    keywords, which the row keeps escaped."""
    fields = {"node_type": row[2], "claim": row[3], "recall_summary": entry["recall_summary"],
              "recall_keywords": json.dumps(entry["recall_keywords"]), "source_title": row[4],
              "predicted_event": row[5]}
    try:
        block = core.prepare_write_embedding(
            core._embedding_text_from_fields(**fields),
            row_text=core._embedding_text_from_fields(**{**fields, "recall_keywords": None}))
        if "vector" in block:
            reason = core.prepared_vector_refusal(block["vector"])
            if reason is not None:
                return None, reason
    except Exception:  # noqa: BLE001 -- nothing has been sent yet
        return None, "vector_not_prepared"
    return block, None


def _summaries_item(node_id: str, acks: list) -> "dict | None":
    """The `ok` item of a written entry, from the owner's own ack: `refreshed`, or `pending` with a reason of the
    closed set. None when the ack holds no usable reply: the write is then committed without one."""
    import engram_embedding_publish as publish
    try:
        body = json.loads(acks[-1][0]["reply"])
        refresh = body["embedding_refresh"]
        if body["status"] != "ok" or body["node_id"] != node_id:
            return None
        if refresh == "refreshed":
            return {"node_id": node_id, "embedding_refresh": "refreshed"}
        if refresh == "pending" and body.get("embedding_refresh_reason") in publish.REFRESH_PENDING_REASONS:
            return {"node_id": node_id, "embedding_refresh": "pending",
                    "embedding_refresh_reason": body["embedding_refresh_reason"]}
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def _summaries_apply_via_owner(entries: list) -> tuple:
    """Flag ON: apply the valid entries through the owner, and open no store here. Returns (ok, errors, debt, warnings)
    as `engram_recall_summaries._apply_in_process` does. In call order: the owner must serve this process's store; then,
    per chunk of at most `SUMMARIES_READ_CHUNK` distinct ids, ONE read of the nodes; then, per entry, its vector made from
    its own text just before ONE write with a request id of its own. A missing or superseded node is answered here, in
    today's words, with no write. What each write came to is one of `WRITE_OUTCOMES`: `written` goes into `ok`;
    `unverified` is an error, is never sent again, and puts its node into `needs_reembed`; `refused` with a known
    reason is that entry's own error and the batch goes on; `unavailable`, `not_served`, `unknown` and a `refused` without
    one stop it: that entry says why and what to do, each entry after it says `not attempted`. So one row of `ok` or
    `errors` stands for each entry."""
    rs = _recall_summaries_mod
    ok, errors, debt = [], [], {}
    ids = [entry["node_id"].strip() for entry in entries]

    def stop(at: int, reason: str) -> tuple:
        errors.append(rs.stop_row(ids[at], reason))
        errors.extend(rs.stop_row(i, "not_attempted") for i in ids[at + 1:])
        return ok, errors, debt, []

    if not entries:
        return ok, errors, debt, []
    try:
        import engramd_client as ec
        sock = ec.socket_path_for_home(Path(core.DATA_DIR))
    except Exception:  # noqa: BLE001 -- nothing has been sent
        return stop(0, "unavailable")
    unserved = _summaries_owner_serves_store(ec, sock)
    if unserved is not None:
        return stop(0, unserved)
    start = 0
    while start < len(entries):
        chunk = {}
        end = start
        while end < len(entries) and (ids[end] in chunk or len(chunk) < SUMMARIES_READ_CHUNK):
            chunk[ids[end]] = True
            end += 1
        rows, why = _summaries_read_rows(ec, sock, list(chunk))
        if why is not None:
            return stop(start, why)
        for at in range(start, end):
            node_id, entry, row = ids[at], entries[at], rows.get(ids[at])
            if row is None or row[1] != 1:
                errors.append(rs.refusal_row(node_id, "not_found" if row is None else "not_current"))
                continue
            block, refused = _summaries_entry_block(row, entry)
            if refused is not None:
                errors.append(rs.refusal_row(node_id, refused))
                continue
            payload = json.dumps({"summaries": [{"node_id": node_id, "recall_summary": entry["recall_summary"],
                                                 "recall_keywords": entry["recall_keywords"]}]})
            outcome, acks = {}, []
            try:
                _tool_write_via_owner(_ledger.SUMMARIES_WRITE_OP, payload, acks, outcome, block)
            except Exception:  # noqa: BLE001 -- what was sent is not known unless the function said
                outcome.setdefault("word", "unknown")
            word, reason = outcome.get("word"), outcome.get("reason")
            if word == "written":
                item = _summaries_item(node_id, acks)
                if item is not None:
                    ok.append(item)
                    debt[node_id] = item["embedding_refresh"] == "pending"
                    continue
                word = "unverified"  # committed, and no usable reply to say how
            if word == "unverified":
                errors.append(rs.stop_row(node_id, "unverified"))
                debt[node_id] = True
            elif word == "refused" and reason in rs.REFUSED_REASONS:
                errors.append(rs.refusal_row(node_id, reason))
            elif word == "not_served" and reason in rs.NOT_SERVED_REASONS:
                return stop(at, reason)
            elif word == "unavailable":
                return stop(at, "unavailable")
            else:  # `unknown`, and any word or reason this loop cannot place
                return stop(at, "outcome_unknown")
        start = end
    return ok, errors, debt, []


def _emit_contradict_event_for_owner_write(payload_json: str, result, resent: bool) -> None:
    """The tool event of a contradiction the owner created: the owner's body emits none. Once per agent call that
    ends in `created`; not for a write that did not read back, and not when the owner answers `duplicate` to a call
    sent only once. The request id is new for every call, so a `duplicate` after our own resend is our own first
    send, which emitted nothing. Never raises: the write has committed."""
    if not isinstance(result, dict) or result.get("verdict") not in (None, "durable"):
        return
    if result.get("duplicate") and not resent:
        return
    try:
        reply = json.loads(result["reply"])
        if reply.get("status") != "created":
            return  # a refusal
        params, _ = _parse_payload(payload_json)
        node_id_a, node_id_b, node_id = params["node_id_a"], params["node_id_b"], reply["contradiction_id"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return  # an answer with no usable reply: `_tool_write_reply` reports it
    _derive_mod._emit_contradict_event(node_id_a, node_id_b, node_id)


def _remaining_pending_via_owner(run: dict) -> "int | None":
    """The pending count of an active unblock run, asked of the owner; None when it cannot be had."""
    try:
        import engramd_client as ec
        answer = ec.read("cascade_unblock_pending_count", {"targets": list(run["targets"])},
                         timeout=TOOL_READ_OWNER_TIMEOUT_S,
                         socket_path=ec.socket_path_for_home(Path(core.DATA_DIR)))
        if isinstance(answer, ec.Ok):
            count = answer.result.get("remaining_pending")
            return count if type(count) is int else None
    except Exception as exc:  # the line says the count is unavailable; the refusal stands
        logging.getLogger(__name__).warning("the pending count could not be asked (%s)", type(exc).__name__)
    return None


def _guide_refused_derive(reply: str, targets: list) -> str:
    """The unblock step of a derive the owner refused, run here: the session is this process's."""
    block = _derive_mod._with_unblock_guidance(
        json.loads(reply),
        lambda refusal: _revision_mod._derive_refusal_guidance(refusal, targets, _remaining_pending_via_owner))
    return json.dumps(block)


def _emit_derive_event_for_owner_write(payload_json: str, result, resent: bool) -> None:
    """The tool event of a derive the owner answered, created or blocked: the owner's body emits none. Once per agent
    call; not for a write that did not read back, and not when the owner answers `duplicate` to a call sent only once
    (see `_emit_contradict_event_for_owner_write`). Never raises."""
    if not isinstance(result, dict) or result.get("verdict") not in (None, "durable"):
        return
    if result.get("duplicate") and not resent:
        return
    try:
        reply = json.loads(result["reply"])
        status = reply.get("status")
        params, _ = _parse_payload(payload_json)
        fields = {
            "supporting_ids_count": len(_derive_mod._derive_ids(params.get("supporting_ids", ""))),
            "reasoning_type": _derive_mod._derive_reasoning_type(
                params.get("reasoning_type", ""), params.get("derivation_mode", "chain")),
        }
        if status == "created":
            event = ("created", {**fields, "warnings": reply.get("structure_warnings") or [],
                                 "node_id": reply["derivation_id"]})
        elif str(status).startswith("blocked_"):
            event = ("blocked", {**fields, "result_status": status})
        else:
            return  # another refusal
    except (KeyError, TypeError, ValueError, AttributeError):
        return  # an answer with no usable reply: `_tool_write_reply` reports it
    _derive_mod._emit_derive_events([event])


def _tool_write_reply(tool: str, payload_json: str, result) -> str:
    """The agent's reply from the owner's ack `{reply, banner, duplicate, verdict}`. A write that committed but did
    not read back as durable answers with the failure shape, never a success reply."""
    if not isinstance(result, dict) or not isinstance(result.get("reply"), str):
        return _tool_write_unknown(
            tool, "owner_answer_malformed", f"the engramd owner answered ok to {tool} with no reply string",
            "the owner's ack carries no reply string", remedy_prefix="report this. ")
    reply = result["reply"]
    if tool == "engram_derive" and result.get("unblock_targets"):
        reply = _guide_refused_derive(reply, result["unblock_targets"])
    if result.get("verdict") not in (None, "durable"):
        params, _ = _parse_payload(payload_json)
        reply = json.dumps(_tool_writes.failure_reply(tool, params or {}, json.loads(reply), result["verdict"]))
    return _attach_walguard_banner(reply) if result.get("banner") else reply


# ---- Ingestion tools ----


# Set of legitimate field names for the engram_add_evidence payload.
_ADD_EVIDENCE_FIELDS = frozenset({
    "url", "title", "domain", "source_date", "content_snippet",
})


# Internal helper — not exposed as an MCP tool.
# Called by engram_add_observation and engram_add_observation_batch to auto-create evidence nodes.
def engram_add_evidence(payload_json: str) -> str:
    """Register a new source document (webpage, article, data release) in the knowledge graph.

    Single-payload signature (wave 3 of the antml-prefix swallow risk — see issue #99): pass ALL
    fields as one JSON object string in `payload_json`. This eliminates the
    antml-prefix multi-parameter swallow risk that the previous N-parameter
    signature was prone to. In-server callers use `_add_evidence_impl(...)`
    directly with named kwargs.

    Creates an Evidence node representing the raw source material. Evidence nodes
    are immutable, URL-keyed references — they record that a specific source
    exists, not what it means or what version was read. Per-observation versioning
    (git_sha + content_hash) lives on observations, not evidence (the evidence-block refactor derivation).

    Same URL → same evidence node, regardless of content changes. For file-based
    sources, the file must be committed to git before it can be cited (the
    "committed-before-cite" guard remains enforced); the specific revision read
    is recorded on each observation that cites this evidence.

    Args:
        payload_json: JSON object (as a string) with these fields:
            url (str, required): Canonical URL of the source document. For local
                files, use 'file://path/to/file' format.
            title (str, required): Article or page title.
            domain (str, optional): Source domain (e.g. 'reuters.com').
                Auto-extracted from URL if omitted.
            source_date (str, optional): Publication or byline date of the source
                (ISO format, e.g. '2026-03-20'). Extract from the article's
                dateline or byline when available.
            content_snippet (str, optional): Truncated excerpt of relevant content
                for offline re-reading.

    Returns:
        JSON with the evidence node ID and trust pool status. On
        payload-parsing failure, returns {"error": "..."} with no node created.

    See _add_evidence_impl for the full URL-validation + trust-pool semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_EVIDENCE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_EVIDENCE_FIELDS)}"
        })

    return _add_evidence_impl(**params)


# _add_evidence_impl body moved to engram_observation.py (family A, #872 wave 9).
# Compat forwarder above in wave-9 compat block.


# Set of legitimate field names for the engram_add_observation payload.
# Used by the MCP wrapper to reject unknown fields up-front (catches typos
# before they reach the impl signature where they'd raise TypeError).
_ADD_OBSERVATION_FIELDS = frozenset({
    "quoted_text", "interpretation", "claim", "quote_type",
    "url", "title", "domain", "source_date", "evidence_id",
    "is_predictive", "predicted_event", "resolution_timeframe",
    "source_class", "content_hash", "git_sha",
    "standpoint_author_id", "standpoint_collection_id", "standpoint_override_tag",
    "standpoint_lineage", "standpoint_architecture",
    "fs_class",
    "lifetime",
    "source_repo",
    "repo_path",
    "session_id",
    "recall_summary",
    "recall_keywords",
    "evidence_type",
    "original_url",
})


# DESIGN INTENT — engram_add_observation
# ---------------------------------------
# Records the agent's interpretation of a SPECIFIC PASSAGE from an evidence
# source. Three-part structure (quoted_text + interpretation + claim) is
# load-bearing: the verbatim quote anchors the claim in primary evidence;
# the interpretation makes the agent's reasoning auditable; the atomic claim
# is what enters the graph as a node.
#
# Single-payload signature (payload_json) eliminates antml-prefix multi-arg
# swallow risk: Claude Code's prompt construction can drop arguments under
# certain whitespace conditions, causing silent corruption (the antml-prefix swallow risk / Wave-3
# 2026-05-14 migration tightened most legacy multi-arg tools).
#
# Confidence is structurally determined (the structural-confidence-determination axiom): quote_type × source_class
# defines the initial confidence per the type-relative anchors. The substrate
# verifies the verbatim quote against the source URL at filing time —
# fabricated quotes are caught loudly, not silently accepted (the provenance axiom).
#
# Predictive observations (is_predictive=True) also create a Prediction node
# decomposing the forward-looking claim into a factual record (who/when
# predicted) + a target (what was predicted). Use for falsifiable forecasts.
@mcp.tool(
    name="engram_add_observation",
    capability=(
        "Files ONE claim with verified provenance (quote checked verbatim against the "
        "source/session). Not for several claims from one source — use "
        "engram_add_observation_batch."
    ),
    annotations={
        "title": "Extract Observation from Source",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_observation(payload_json: str) -> str:
    """Record a claim extracted from a source document with full provenance.

    Pass all fields as one JSON object string in payload_json.

    Source identification — exactly one of:
        url + title   evidence node auto-created or reused
        evidence_id   cite an existing evidence node
        session_id    cite the current chat (server resolves the transcript)
    evidence_id takes precedence over url when both are given; session_id may
    NOT be combined with either — passing it alongside url or evidence_id is an
    error.

    The quote must be a VERBATIM substring of the source. For a file:// source
    (a session transcript, a committed file, an archived snapshot) this is
    checked server-side on every path, session_id included, and fails loud.
    A quote cited to a web URL (http or https) is never fetched or checked: it
    is filed with quote_verified false and a quote_provenance_warning. For a
    checked web quote, archive the page with engram-snapshot and cite the
    file:// copy it emits. A quote under 10 characters (stripped) is refused
    unless it is the whole source line or the whole message; a web URL's
    whole-line exception cannot be checked, so a short web quote is always
    refused.

    Ephemeral sources (forum threads, web pages, local files not committed to a
    repo) must be archived with engram-snapshot first and cited by the file://
    URL it emits. Raw forum/localhost URLs are rejected by the evidence-URL
    guard, an uncommitted file is rejected as unverifiable, and a synthetic
    conversation:// scheme is rejected.

    If is_predictive=true, also creates or links a Prediction node for the
    forward-looking claim. Pass predicted_event to name the target.

    Minimal call, citing the current chat:
        {"quoted_text": "...", "interpretation": "...", "claim": "...",
         "session_id": "<the session id injected at session start>"}

    Worked examples, the quote-verification workflow, quote_type/source_class
    selection, node-grain guidance, and the advisory response keys: the
    engram-observe skill. Identifier conventions for standpoint_author_id: the
    engram-standpoint skill.

    Args:
        payload_json: JSON object (as a string) with these fields:
            quoted_text (str, required): Exact quote from the source document.
            interpretation (str, required): Agent's reasoning about what this quote means.
            claim (str, required): The claim this observation supports. Semantic content
                (knowledge, premise-shaped) -> one atomic, falsifiable claim per node.
                Episodic content (a record of an event/experience) -> a compound claim
                is fine. Exception: a live present-tense assertion embedded in an
                episode (verdict, status claim, generalization) gets its own atomic
                node - those are falsified piecewise and supersede is node-grained.
                Detail + worked examples: the engram-observe skill.
            quote_type (str, required unless session_id is set): One of: hard_data, official_statement, attributed_analysis, counterfactual_inference, unnamed_source, personal_communication, editorial. When session_id is the source and quote_type is omitted, it defaults to 'personal_communication'.
            url (str, optional): URL of the source document. The evidence node is auto-created or reused.
            title (str, optional): Title of the source document (required if url is provided).
            domain (str, optional): Source domain (auto-extracted from URL if omitted).
            source_date (str, optional): Publication date in ISO format (e.g. '2026-03-20').
            evidence_id (str, optional): ID of an existing evidence node. Use this OR url+title OR session_id, not more than one.
            session_id (str, optional): The current session's id (as injected at session start). The server resolves it to the session's transcript via the data directory's sessions/<session_id>.json and cites that as the evidence source — mutually exclusive with url and evidence_id (passing session_id alongside either is an error). When session_id is the source, quote_type defaults to 'personal_communication' and source_class defaults to 'user_stated' if omitted. A wrong/stale session_id fails loud via the same server-side verbatim-quote check as every other file:// source — it does not bypass verification.
            is_predictive (bool, optional): Whether this observation records a forward-looking prediction.
            predicted_event (str, optional): Required if is_predictive. The event being predicted.
            resolution_timeframe (str, optional): Optional timeframe for when the prediction should be resolvable.
            source_class (str, optional): Epistemic origin — 'external' (default; 'user_stated' when session_id is the source and source_class is omitted), 'introspective' (×0.95 confidence discount), or 'user_stated'.
            content_hash (str, optional): SHA-256 hash of file content (for file-based evidence). On a committed (git) or evidence-archive file:// source the server computes the hash itself; a supplied value must match the file's bytes (case-insensitive) or the call is refused; on a cross-repo citation (source_repo + repo_path) the bytes hashed are the cited file at the URL, not the repo_path copy git checks. Elsewhere (a non-file URL, or a file outside any git repo) a supplied value is not stored (#2222).
            git_sha (str, optional): Git commit SHA when the file was read (for file-based evidence).
            standpoint_author_id (str, optional): Persistent cross-session entity ID for who
                produced the source claim (the "who observes" axis). Use the pn_* node ID for an
                in-graph entity — it MUST resolve to an existing, current person node. Use a
                canonical namespaced string (orcid:..., doi-author:..., domain:handle) for an
                external one-off author. A raw display name is REJECTED at write time, as is a
                pn_* that does not resolve; the error carries a repair hint. Conventions,
                promotion policy and the config kill-switch: the engram-standpoint skill.
            standpoint_collection_id (str, optional): Corpus or work identity for the source ("vantage" axis). Independent axis in per-axis standpoint cluster key.
            standpoint_override_tag (str, optional): Free-form standpoint label for when the computed cluster key is insufficient (lab measurements, personal comms, introspective self-reports).
            standpoint_lineage (str, optional): Training lineage of the source claim's producer, format "provider:family" (e.g. "anthropic:opus"). The most load-bearing bias axis for AI-agent premises; format-validated, rejected with a redirecting error if malformed. Marks the EVIDENCE SOURCE that produced the claim, not who authored this node — you always author your own nodes, including your interpretation; lineage differs only when you're citing another agent's or a human's evidence.
            standpoint_architecture (str, optional): Cognitive architecture of the source's producer. Enum: transformer | vision-spatial | embodied-sensorimotor | graph-neural | human | other. Tracks architectural (not just training) diversity — Class A calibration exposure. Use "human" for human sources, "transformer" for other LLMs, omit for self-observations when explicit tracking is not desired.
            fs_class (str, optional): Falsification-sensitivity class — "re-executable" (Class 1: claim can be re-tested by re-running the measurement) or "frozen" (Class 2: claim records a past event that cannot be re-executed). Omit or pass null to let the Phase-1 proxy (derived from quote_type) apply. When provided, takes priority over the proxy and the FALSIFICATION line drops the "(proxy:quote_type)" label. When the class is ambiguous (e.g. a re-readable file that records past state), omit and let the proxy apply — hesitation is the correct signal to omit.
            lifetime (str, optional, always provide when you can): how long the claim is worth showing. Read the claim only and stop at the first yes. LASTING: any part says, as still true beyond one change or one piece of our work, how something works, a rule, decision or preference in force with no end named, a finding of a measurement or study, a fact about the world outside our work, or a moment between people, kept for its own sake. STATE: how things stand until the next step or a named end outdates it; also a rule with a named end, and what a change that is not merged does. LOG: everything else, something in our own work that happened and is over; also what one merged change does, and any change's tests and reviews, however many numbers they carry. In doubt between LASTING and the others, LASTING. Never refused when missing; another value refuses this observation. Full list in the engram-observe skill.
            source_repo (str, optional): Absolute path to an alternative git repository to use for git operations. When omitted, the git repo is auto-detected from the file:// URL's directory. Use this for cross-repo citations where the cited file lives outside the target repo (e.g. a plugin file deployed to $ENGRAM_HOME (default ~/.engram/) that is committed in the plugin source tree ~/engram-alpha/).
            repo_path (str, optional): Relative path within source_repo where the committed copy of the cited file lives (e.g. "src/engram/server.py"). Required when source_repo is provided and the cited file:// URL path is outside source_repo — used for git status and cat-file checks instead of the auto-derived path. Without repo_path, the path is derived from the file URL relative to the source_repo root, which fails when the file lives outside source_repo. Example: cite file:///home/user/.engram/marketplace/plugins/engram/server.py (a $ENGRAM_HOME) with source_repo="/home/user/engram-alpha" and repo_path="src/engram/server.py".
            recall_summary (str, optional, always provide when you can): Compress your interpretation/claim into a ≤140-char recall-scent string shown to agents on future recall — don't start from a blank line. Omitting it clean-accepts but is flagged summary_missing (distinct from needs_tightening — a fail-loud-surface flag for the backfill sweep, not an error); a provided summary over 140 chars is soft-accepted (flagged needs_tightening for later cleanup), and the response carries recall_summary_overrun with the length; an excessively long summary is hard-rejected with no node created.
            recall_keywords (array of str, optional, always provide when you can): 3-6 short keyword strings for structural recognition cues. Never rejected regardless of count — normalized (trimmed, deduped case-sensitively, capped at 6).
            evidence_type (str, optional): What engram-snapshot (or you) captured, from a closed vocabulary: forum_thread, session_transcript, local_file, web_page, pdf. Stored on the evidence node's metadata at capture time. First-capture-wins on an evidence node that already carries a value: your value is never silently overwritten, and a DIFFERING value surfaces as evidence_type_conflict in the response instead of being dropped or applied. Not inferred from content or fs_class — pass exactly what engram-snapshot's own output emitted (its evidence_type key), or omit.
            original_url (str, optional): The pre-archive source URL/path engram-snapshot resolved (its own original_url output field) — e.g. the live forum thread URL or web page URL that was archived into the file:// evidence you're citing here. Stored on the evidence node's metadata. Same first-capture-wins semantics as evidence_type (a differing value surfaces as original_url_conflict, never silently overwrites). Omit for evidence that was never snapshotted — it must not appear on such nodes.

    Returns:
        JSON with the new observation ID, confidence, evidence ID, and any prediction node created.
        On payload-parsing failure, returns {"error": "..."} with no node created.
    """
    # alpha #2574 WS5: `reached` -- unconditional, before any argument
    # validation/guard/early-return, per docs/internal/2574-telemetry-design.md §1's
    # TRIGGER ENTRY / NEGATIVE EVIDENCE. write_telemetry_record() never
    # raises (WS1's contract) so this needs no protective try.
    write_telemetry_record(manifest_id="server.py:engram_add_observation", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_OBSERVATION_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_OBSERVATION_FIELDS)}"
        })

    if _tool_writes_flag_on(_tool_writes.OBSERVATION_FLAG_KEY):  # read for each call
        return _add_observation_via_owner(params)
    return _attach_walguard_banner(_add_observation_impl(**params))


#: What a read of the owner that failed says of a single observation call, by failure word: (what, remedy). Each word
#: its own sentence. Nothing was written: the call is refused whole, and no second path is taken.
_OBSERVATION_READ_FAILURES = {
    "client_unavailable": (
        "the owner client could not be loaded in this server",
        "this is an install problem: reinstall the plugin, or set engramd.{flag} to false in $ENGRAM_HOME/config.json"),
    "client_raised": (
        "the owner client raised while this server asked for the facts of the call",
        "this is a client-side bug: report it, and set engramd.{flag} to false in $ENGRAM_HOME/config.json to run the "
        "tool in the server meanwhile"),
    "owner_unavailable": (
        "the engramd owner did not answer the read of the facts of the call",
        "start the owner of this home and repeat the call, or set engramd.{flag} to false in $ENGRAM_HOME/config.json"),
    "owner_store_mismatch": (
        "the owner on this home's socket does not serve this process's store",
        "start the owner of THIS home (a second owner on the same host must not answer for this store), or set "
        "engramd.{flag} to false in $ENGRAM_HOME/config.json"),
    "owner_refused": (
        "the engramd owner refused the read of the facts of the call",
        "put the MCP server and the owner on the same build and repeat the call, or set engramd.{flag} to false in "
        "$ENGRAM_HOME/config.json"),
    "answer_unusable": (
        "the owner's answer to the read of the facts of the call could not be used",
        "repeat the call once; if the answer is unusable again, the owner and this server are not of one build: put "
        "them on the same build, or set engramd.{flag} to false in $ENGRAM_HOME/config.json"),
}


def _observation_read_refusal(failure, flag_key: "str | None" = None) -> str:
    """The reply of a call whose read of the owner failed: nothing was written, and the reply names THIS flag: the
    single tool's, or `flag_key` (the batch's, #5473)."""
    flag = flag_key or _tool_writes.OBSERVATION_FLAG_KEY
    what, remedy = _OBSERVATION_READ_FAILURES.get(failure.word, _OBSERVATION_READ_FAILURES["answer_unusable"])
    remedy = remedy.format(flag=flag)
    if failure.word == "owner_refused" and failure.cause == "unknown_operation":
        what = "the running owner predates this tool and does not know the read of the facts of the call"
        remedy = (f"restart the owner on the current build, or set engramd.{flag} to false in "
                  "$ENGRAM_HOME/config.json")
    elif failure.word == "owner_refused" and failure.cause == "request_too_large":
        what = "the claim is too large for the read of the facts of the call"
        remedy = f"shorten the claim and repeat the call, or set engramd.{flag} to false in $ENGRAM_HOME/config.json"
    elif failure.word == "owner_refused" and failure.cause in ("invalid_params", "request_not_serializable"):
        what = f"a value of the call is not one the read of the facts takes ({failure.cause})"
        remedy = ("check the values of this call (claim is a non-empty text) and repeat it; if they are right, put the MCP "
                  f"server and the owner on the same build, or set engramd.{flag} to false in $ENGRAM_HOME/config.json")
    return json.dumps({  # the caller attaches the degraded-store warning, as to every refusal of the prepare step
        "status": "rejected",
        "tool": "engram_add_observation",
        "reason": failure.word,
        "error": (f"[ENGRAM: {what} ({failure.word}); nothing was written and the store was not written directly.]"),
        "remedy": remedy,
    })


def _observation_facts_ok(answer: dict, author_id) -> bool:
    """True when the read's answer holds the two facts the call decides on, in the promised shape: `author` is null
    exactly when no author was sent, and else says `current` and `hint`; `evidence` is there, null (no such row) or a
    row with `id` and `source_url`. A fact that is missing is not the fact "no such row". `similar` is checked by
    `_internal_read_via_owner`."""
    if "author" not in answer or "evidence" not in answer:
        return False
    author, row = answer["author"], answer["evidence"]
    if author_id is None:
        author_ok = author is None
    else:
        author_ok = isinstance(author, dict) and {"current", "hint"} <= set(author)
    return author_ok and (row is None or (isinstance(row, dict) and {"id", "source_url"} <= set(row)))


def _observation_prepare_defaults() -> dict:
    """The defaults of every keyword of `_add_observation_impl`, so a call that runs in the owner is prepared exactly
    as the direct call is."""
    import inspect
    return {name: param.default for name, param in inspect.signature(_observation_mod._add_observation_impl).parameters.items()
            if name != "_evidence_created_out"}


def _observation_read_outcome(failure) -> tuple:
    """(word, reason) of a read of the owner that failed. Nothing was sent that writes, so the word is never `unknown`:
    a read refused for the values of the call (`OBSERVATION_READ_REFUSED_REASONS`) refuses this one call; one that says the
    owner serves another store, or does not know the read or the op, or has no vector index, is `not_served`; every
    other way the read failed (the client could not be loaded or raised, the owner did not answer, the answer cannot
    be used, a refusal this table does not hold) is `unavailable`. The last two kinds stop a batch."""
    word, cause = failure.word, failure.cause
    if word == "owner_store_mismatch":
        return "not_served", "owner_store_mismatch"
    if word == "owner_refused":
        if cause in OBSERVATION_NOT_SERVED_REASONS:
            return "not_served", cause
        if cause in OBSERVATION_READ_REFUSED_REASONS:
            return "refused", cause
    return "unavailable", None


def _without_walguard_banner(text: str) -> str:
    """`text` without the degraded-store warning the single path attaches to each reply: a batch carries it once."""
    try:
        reply = json.loads(text)
    except (TypeError, ValueError):
        return text
    if isinstance(reply, dict) and "_walguard_warning" in reply:
        del reply["_walguard_warning"]
        return json.dumps(reply)
    return text


def _observation_batch_item_via_owner(**item) -> tuple:
    """The `write_item` of the batch tool with `engramd.observation_batch_via_owner` ON (#5473): one item through the
    path of the single tool (one read of the owner, one write with a request id of its own), with the batch's key in
    every text that names one. Takes the keywords of `_add_observation_impl`, and returns `(text, outcome)`: the
    text the single path answers, without its degraded-store warning (the batch carries it once), and the outcome
    dict (`word`, `reason`, and for a committed item the `evidence_id` and `evidence_created` of the owner's reply)."""
    item.pop("_evidence_created_out", None)  # the owner's reply says it, and the outcome carries it
    outcome: dict = {}
    text = _add_observation_via_owner(item, outcome, _tool_writes.OBSERVATION_BATCH_FLAG_KEY)
    return _without_walguard_banner(text), outcome


def _add_observation_via_owner(params: dict, outcome: "dict | None" = None, flag_key: "str | None" = None) -> str:
    """Flag ON: one `engram_add_observation` call through the owner (#5473). This process opens the store NOWHERE: the
    checks that need no store run first, then ONE read of the owner answers the rest (author, evidence row, similar
    observations), then the owner writes the rows in one transaction, and the answer is rebuilt here from its reply.

    `outcome`: a dict that gets `word` and `reason` on EVERY way out (the batch reads them): what the write call says
    (`WRITE_OUTCOMES`), `refused` for a refusal made here before the read or by the prepare step, `url_refused` for a
    url the evidence plan refused, and for a failed read the word `_observation_read_outcome` gives. An item that
    committed also gets the `evidence_id` and `evidence_created` of the owner's reply. `flag_key`: the `engramd` key
    every text names, None for the single tool's own (the batch passes its own)."""
    made: dict = {}
    read_outcome: dict = {}  # what a failed read says of the call
    url_signal: dict = {}  # set by the prepare step where the evidence plan refuses the url

    def facts(claim, author_id, evidence):
        epoch = None
        try:
            import engram_embedding_publish as publish
            epoch = publish.current_epoch()  # before the vector, so a model changed in between is refused, not stored
        except Exception as exc:  # the write then makes its own blocks
            logging.getLogger(__name__).warning("the embedding epoch could not be read (%s)", type(exc).__name__)
        probe = core._similarity_probe_vector(claim)
        answer, failure = _internal_read_via_owner(
            "engram_add_observation_read",
            {"claim": claim, "author_id": author_id, "evidence": evidence, "vectors": _lent_block(claim, probe)})
        if failure is None and not _observation_facts_ok(answer, author_id):
            failure = InternalReadFailure("answer_unusable", "")
        if failure is not None:
            read_outcome["word"], read_outcome["reason"] = _observation_read_outcome(failure)
            return _observation_read_refusal(failure, flag_key)
        if epoch is not None:
            block = _probe_write_block(claim, probe, epoch)
            if block is not None:
                made["observation"] = (claim, block)
        return answer

    prepared = _observation_mod._observation_prepare(
        **{**_observation_prepare_defaults(), **params}, facts=facts, made=made, url_refused=url_signal)
    if isinstance(prepared, str):
        if read_outcome:
            word = read_outcome["word"], read_outcome["reason"]
        else:
            word = ("url_refused" if url_signal.get("url_refused") else "refused"), None
        return _done(outcome, word, _attach_walguard_banner(prepared))

    payload_json = json.dumps(_observation_mod._observation_op_payload(prepared))
    acks: list = []
    text = _tool_write_via_owner("engram_add_observation", payload_json, acks, outcome, blocks=prepared["blocks"],
                                 flag_key=flag_key)
    if not acks:
        return text
    ack = acks[0][0]
    try:
        reply = json.loads(ack["reply"])
        node_id = reply["observation_id"]
    except Exception:  # an ack with no reply that says the ids: `_tool_write_reply` has already answered
        return text
    if outcome is not None and isinstance(reply.get("evidence_id"), str):
        # committed, confirmed or not: the row the reply names is the row the call cited (the batch cites it next)
        outcome["evidence_id"], outcome["evidence_created"] = reply["evidence_id"], reply.get("evidence_created") is True
    # The anchoring line: once per call, for the committed observation, with the confidence the owner worked out.
    entry = prepared["anchoring_log_entry"]
    if entry is not None and ack.get("verdict") is not None:
        try:
            _observation_mod._write_anchoring_log(node_id, {**entry, "confidence": reply.get("confidence")})
        except Exception as exc:  # noqa: BLE001 — logging must never fail a write
            logging.warning("anchoring log failed for %s: %s", node_id, exc)
    if ack.get("verdict") not in (None, "durable"):
        return text  # the closed failure answer, with its roles
    try:
        answer = _observation_mod._observation_answer_from_reply(reply, prepared)
    except Exception as exc:  # noqa: BLE001 — the rows are written: answer with their ids, never an error without one
        ids = {"observation_id": node_id, "evidence_id": reply.get("evidence_id")}
        if reply.get("prediction_id"):
            ids["prediction_id"] = reply["prediction_id"]
        return _attach_walguard_banner(json.dumps({
            "status": "written", **ids,
            "message": (f"the observation is written ({type(exc).__name__} while building the rest of the answer): "
                        "the hints could not be built. Do not repeat the call: the rows exist. Inspect "
                        f"{node_id} to see them."),
        }))
    return _attach_walguard_banner(answer) if ack.get("banner") else answer


# _add_observation_impl body moved to engram_observation.py (family A, #872 wave 9).
# Compat forwarder above in wave-9 compat block.


# Legitimate field names for the engram_requote payload. `evidence_id` is
# deliberately NOT here: the tool never takes an evidence node from the caller.
_REQUOTE_FIELDS = frozenset({"node_id", "new_quoted_text", "reason"})


@mcp.tool(
    name="engram_requote",
    capability=(
        "Fixes ONE observation's quoted_text in place against the SAME evidence "
        "(EXPAND or SWITCH; never lowers quote-claim similarity). Cannot change "
        "the evidence, claim or confidence; for those, supersede."
    ),
    annotations={
        "title": "Fix an Observation's Quote in Place",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_requote(payload_json: str) -> str:
    """Replace a current observation's quote with a better one from the SAME
    evidence. The node keeps its id, claim, interpretation, confidence, edges
    and evidence; only quoted_text changes, and the change is recorded in
    metadata.quote_history and as one edit_history row (action "requoted").
    Same evidence only; this tool never switches evidence.

    Pass all fields as one JSON object string in payload_json:
        node_id (str, required): the observation to fix.
        new_quoted_text (str, required): the replacement quote.
        reason (str, required): why the old quote was wrong or too thin.
    Any other field (evidence_id included) is refused.

    The tool picks the move; the caller cannot. EXPAND: the old quote sits
    inside the new one (compared the way the verbatim gate compares: decoded,
    then normalized). SWITCH: it does not. Both moves must keep the quote-claim
    similarity from falling.

    The new quote is checked against the evidence AS THE OBSERVATION CITED IT:
    the git revision recorded on the node; else the recorded content_hash (the
    file must still match); else, for a session transcript, only the rows
    stamped at or before the node's created_at (version_check
    "transcript_bounded"); else an evidence-archive file must still hash to its
    name ("hash_name"); else today's file ("none"). Then the add-time rules
    apply: verbatim in the source and the minimum-length floor. The git
    revision is read from the evidence file's own repo, so a node cited with
    source_repo/repo_path (a file outside the repo holding the git_sha) cannot
    be requoted (evidence_unretrievable).

    Every refusal returns {"error": ..., "refusal": <code>} and changes
    nothing. Codes: not_observation, not_current, identical_quote,
    evidence_unretrievable, evidence_changed, not_in_source, quote_too_short,
    similarity_unavailable, similarity_decreased, changed_concurrently (the
    node changed during the call; re-read and retry). A missing or blank field
    returns a plain {"error": ...}.

    Returns on success: {"status": "requoted", "node_id", "move",
    "version_check" | "git_sha" | "content_hash", "similarity_before",
    "similarity_after", "anchoring_advisory"}.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _REQUOTE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_REQUOTE_FIELDS)}"
        })

    # Same session-id source engram_retract stamps; None when the server has none.
    by_session = core.harness_session_id()
    return _attach_walguard_banner(
        _observation_mod._requote_impl(**params, by_session=by_session))


# ---- Batch ingestion tools ----


# Set of legitimate field names for the engram_add_observation_batch payload.
_ADD_OBSERVATION_BATCH_FIELDS = frozenset({
    "observations_json", "url", "title", "domain", "source_date",
    "evidence_id", "content_hash", "git_sha",
    "source_repo", "repo_path",
})


# DESIGN INTENT — engram_add_observation_batch
# --------------------------------------------
# Bulk variant of engram_add_observation: extract MULTIPLE observations from
# ONE source in one call, sharing the same evidence resolution. Use when
# reading a paper or transcript where many distinct claims share the source.
#
# All filing-time invariants apply per-observation: verbatim quote check,
# three-part structure (quoted_text + interpretation + claim), quote_type ×
# source_class confidence determination. Same substrate guards as singleton
# add_observation — the bulk is purely a transaction-shape optimization.
#
# Nested-encoding pattern (same shape as engram_set_recall_summaries'
# `summaries` field): inner field `observations_json` is itself a
# stringified JSON array. The outer wrapper is the payload_json contract;
# the inner is the per-observation list. Don't confuse the two levels.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99) — antml-prefix swallow
# protection same as singleton add_observation.
@mcp.tool(
    name="engram_add_observation_batch",
    capability=(
        "Bulk variant: files MULTIPLE observations sharing one source's evidence in one "
        "call. Same verbatim-quote rules per item; not a multi-source batch."
    ),
    annotations={
        "title": "Extract Multiple Observations from Source",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_observation_batch(payload_json: str) -> str:
    """Extract multiple observations from a single source in one call.

    Pass all fields as one JSON object string in payload_json. The INNER
    `observations_json` field is itself a stringified JSON array of
    observation objects (nested-encoding pattern). Each observation in the
    array follows the same shape as engram_add_observation's payload (minus
    the evidence fields, which are shared at the outer level).

    Ephemeral sources (forum threads, transcript spans, local files): archive
    first with engram-snapshot, then cite the returned file_url. Raw localhost
    URLs are rejected. See engram_add_observation's docstring for full usage.

    Send at most 50 items per call. With engramd.observation_batch_via_owner
    ON the server refuses a longer list whole (nothing written), and a batch
    whose items are all refused before they reach the store answers with those
    item errors, not with an error about the url.

    Args:
        payload_json: JSON object (as a string) with these fields:
            observations_json (str, required): Stringified JSON array of
                observation objects. Each observation must have quoted_text,
                interpretation, claim, quote_type. claim: the claim this
                observation supports. Semantic content (knowledge,
                premise-shaped) -> one atomic, falsifiable claim per node.
                Episodic content (a record of an event/experience) -> a
                compound claim is fine. Exception: a live present-tense
                assertion embedded in an episode (verdict, status claim,
                generalization) gets its own atomic node - those are
                falsified piecewise and supersede is node-grained. Detail +
                worked examples: the engram-observe skill. Optional is_predictive,
                predicted_event, resolution_timeframe, source_class,
                standpoint_author_id (see tiered-ID convention in
                engram_add_observation — pn_* for in-graph entities, namespaced
                string for external authors; a display-name shape or a dangling
                pn_* is REJECTED per-item, #1827),
                standpoint_collection_id, standpoint_override_tag,
                standpoint_lineage (format "provider:family", e.g. "anthropic:opus" —
                the most load-bearing bias axis for AI-agent premises; format-validated;
                marks the EVIDENCE SOURCE that produced the claim, not who authored this
                node — differs from your own lineage only when citing another agent's or
                a human's evidence),
                standpoint_architecture (transformer | vision-spatial | embodied-sensorimotor
                | graph-neural | human | other),
                fs_class ("re-executable" for Class 1 claims that can be re-tested by
                re-running the measurement, or "frozen" for Class 2 claims recording a
                past event that cannot be re-executed; omit to let the Phase-1 proxy from
                quote_type apply — hesitation is the correct signal to omit),
                lifetime (always provide when you can — how long the claim is worth showing. Read the claim only and stop at the first yes. LASTING: any part says, as still true beyond one change or one piece of our work, how something works, a rule, decision or preference in force with no end named, a finding of a measurement or study, a fact about the world outside our work, or a moment between people, kept for its own sake. STATE: how things stand until the next step or a named end outdates it; also a rule with a named end, and what a change that is not merged does. LOG: everything else, something in our own work that happened and is over; also what one merged change does, and any change's tests and reviews, however many numbers they carry. In doubt between LASTING and the others, LASTING. Never refused when missing; another value refuses that item only. Full list in the engram-observe skill),
                recall_summary (always provide when you can — ≤140-char recall-scent
                string compressing this item's interpretation/claim; omission clean-accepts
                but is flagged summary_missing (distinct from needs_tightening — a
                fail-loud-surface flag, not an error), soft-accepted (needs_tightening flagged), and each item's result carries recall_summary_overrun with the length; an excessively long summary
                hard-rejects that item only — other items in the batch are unaffected), recall_keywords (always provide
                when you can — array of 3-6 short keyword strings; never rejected
                regardless of count).
            url (str, optional): Source URL. The evidence node is auto-created
                or reused. Use this+title OR evidence_id, not both.
            title (str, optional): Source title (required when url given).
            domain (str, optional): Auto-extracted from URL if omitted.
            source_date (str, optional): ISO date (e.g. '2026-03-20').
            evidence_id (str, optional): ID of existing evidence node.
            content_hash (str, optional): SHA-256 of file content (file evidence). On a committed (git) or evidence-archive file:// source the server computes the hash itself; a supplied value must match the file's bytes (case-insensitive) or the call is refused; on a cross-repo citation (source_repo + repo_path) the bytes hashed are the cited file at the URL, not the repo_path copy git checks. Elsewhere (a non-file URL, or a file outside any git repo) a supplied value is not stored (#2222).
            git_sha (str, optional): Git commit SHA (file evidence).

    Returns:
        JSON with list of created observation nodes, their confidence scores,
        and any predictions. On payload-parsing failure, returns {"error": "..."}.

    See _add_observation_batch_impl for full per-observation semantics + the
    evidence-resolution logic.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale (identical shape at every one of this workstream's 9
    # dispatch targets).
    write_telemetry_record(manifest_id="server.py:engram_add_observation_batch", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_OBSERVATION_BATCH_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_OBSERVATION_BATCH_FIELDS)}"
        })

    if _tool_writes_flag_on(_tool_writes.OBSERVATION_BATCH_FLAG_KEY):  # read ONCE for the call, here
        return _attach_walguard_banner(_add_observation_batch_impl(
            **params, write_item=_observation_batch_item_via_owner,
            max_items=_observation_mod.OBSERVATION_BATCH_MAX_ITEMS))
    return _attach_walguard_banner(_add_observation_batch_impl(**params))


# _add_observation_batch_impl body moved to engram_observation.py (family A, #872 wave 9).
# Compat forwarder above in wave-9 compat block.


# DESIGN INTENT — engram_surface
# ------------------------------
# Shallow recall: the "this sounds familiar" noetic layer (Tulving's noetic vs
# autonoetic dissociation). Compact summary nudge of what the KG knows about a
# topic — type counts, special-node highlights (axioms, contradictions, open
# questions, conjectures), top claims, age signals. Does NOT refresh memory.
#
# Companion to engram_query (autonoetic — voluntary intentional recall, refreshes).
# Surface is what fires automatically in the UserPromptSubmit hook; engram_query
# is what the agent calls explicitly when "I want to recall this clearly".
#
# Downstream decision: surface tells the agent there's SOMETHING here — the next
# move is engram_inspect (single node deep-dive) or engram_get_subgraph (full
# evidence chain). Surface is the entry to the recall surface system.
#
# embed_query param (alpha #177 area 1) lets auto-surface prepend prev-response
# tail for short prompts without polluting FTS keyword matching. Semantic uses
# embed_query; FTS uses the plain query. Two-source decoupling.
#
# semantic=False is the fast keyword-only path — useful in latency-sensitive
# hooks. Default semantic=True for full recall quality.
_SURFACE_FIELDS = _tool_reads._SURFACE_FIELDS  # defined in engram_tool_reads.py (#5438)


@mcp.tool(
    name="engram_surface",
    capability=(
        "Lossy 'sounds familiar' scan — IDs + compact summary only, NO full content, NO "
        "memory refresh. Use engram_query/inspect to actually read a hit."
    ),
    annotations={
        "title": "Shallow Knowledge Surface",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_surface(payload_json: str) -> str:
    """Shallow recall: search the KG and return a compact summary nudge.

    "This sounds familiar" layer — quick scan, no memory refresh. Use this to
    decide whether to dig deeper with engram_inspect (single node detail) or
    engram_get_subgraph (full evidence chain).

    Args:
        payload_json: JSON object (as a string) with these fields:
            query (str, required): Natural language search query (used for FTS
                keyword matching, and as the default semantic query when
                embed_query is None).
            top_k (int, optional): Maximum nodes to scan (default 10).
            semantic (bool, optional): Whether to include semantic (embedding)
                search. Set False for fast keyword-only recall (useful in hooks
                where latency matters). Default True.
            embed_query (str, optional): Optional separate semantic-search
                string. When provided, semantic search uses embed_query while
                FTS still uses query. Designed for the auto-surface hook to
                prepend prev-response-tail for short prompts without polluting
                FTS keyword matching. See alpha #177 area 1.
            include_query_embedding (bool, optional): Internal machinery flag
                for the surface daemon (prompt-similarity habituation decay,
                #257 rec 1) — default False. Adds a raw `query_embedding`
                vector to the response. Not useful for ordinary agent calls.

    Returns:
        JSON with compact summary: type counts, special nodes, top claims,
        age range, stale/tainted counts, and matched node IDs for follow-up.
        `semantic_search` is present, with or without matches, only when the
        semantic search failed and only keywords were searched.
        On payload-parsing failure, returns {"error": "..."}.

    See _surface_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    return _surface_read(payload_json)



# DESIGN INTENT — engram_inspect
# ------------------------------
# The "let me think about that" layer: brings ONE node into full focus with its
# immediate connections. Three view modes serve different use cases:
#
#   recall (default): "I want to refresh my memory of this idea."
#                     Concise — claim + neighbors with recall_summary.
#                     Heavy fields (confidence_history, logical_chain, metadata,
#                     scores) omitted to keep the response tight.
#   deep:             "I need every detail of THIS node for a forensic decision."
#                     Full node + all fields + neighbors as topology adjacency.
#   edges:            "Just show me the connection inventory."
#                     Minimal payload — no content, just topology.
#
# Edge classification (recall view):
#   Logical-substrate (shown with recall_summary):
#     derives_from, supported_by, predicted_by, supersedes, contradicts,
#     resolves, retracts, exemplifies, subtask_of, tensions
#   Contextual (shown with keywords only):
#     cites, about, serves
#
# dream_mode=True is for audit/maintenance reads during dream cycles — skips the
# memory-refresh side effect so inspection doesn't artificially boost importance
# on nodes the dream master happens to scan (ob_NNNN).
#
# Pairs with engram_surface (notice-this-is-relevant) and engram_get_subgraph
# (trace multi-hop chains). engram_inspect refreshes only the TARGET node's
# recall, not neighbors — the chain itself is engram_get_subgraph's job.
_INSPECT_FIELDS = frozenset({
    "node_id", "node_ids", "view", "dream_mode", "include_superseded",
})

# Cap on a single batch inspect. Refused loudly rather than truncated silently:
# a batch read usually feeds a correctness check ("do these premises actually
# support the claim citing them?"), and silently returning a subset of what was
# asked for is the failure mode where the caller concludes from data they never
# saw. See #1956.
_INSPECT_BATCH_MAX = 25


@mcp.tool(
    name="engram_inspect",
    capability=(
        "Full content + neighbours for one node id, OR a batch (node_ids, capped 25, "
        "refused not truncated). Refreshes recall unless dream_mode=True. Does NOT search "
        "— id(s) required."
    ),
    annotations={
        "title": "Inspect Single Node",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_inspect(payload_json: str) -> str:
    """Read the full content of a given node along with its immediate connections.

    Three view modes:
      view="recall" (default): claim + logical neighbors grouped upstream/downstream/lateral
        with recall_summary; contextual neighbors (cites/about/serves) with keywords only.
        Heavy fields (confidence_history, metadata, scores) omitted.
      view="deep": all node fields + confidence_history + importance/utility scores.
        Neighbors as topology adjacency map {src, dst, relation}.
      view="edges": node ID + type + topology adjacency map only. Lightest payload.

    For multi-hop evidence chains, use engram_get_subgraph instead.

    Neighbor grouping in recall view:
      upstream   — outgoing derives_from, supported_by, predicted_by, supersedes, resolves, subtask_of
      downstream — incoming derives_from, supported_by, predicted_by, supersedes, resolves, subtask_of
      lateral    — contradicts, tensions, exemplifies, retracts

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str): The node ID to inspect (e.g. 'dv_NNNN'). Required
                unless node_ids is given; the two are mutually exclusive.
            node_ids (list of str): Batch form — inspect several nodes in ONE
                call, e.g. checking whether a derivation's premises actually
                support the claim citing them. Returns
                {"count": N, "nodes": [...]} with results in the order given,
                duplicates removed (a repeated ID would refresh that node's
                memory twice). A node that is missing or invalid yields a
                per-entry {"error": ...} instead of failing the whole batch.
                Capped at 25 and REFUSED — never silently truncated — above
                that. Side effects are per node: a batch inspect is N
                inspections, so memory refresh and importance boost apply to
                each, and dream_mode opts all of them out.
            view (str, optional): One of "recall" (default), "deep", "edges".
            dream_mode (bool, optional): If True, skip memory refresh and
                importance-score boost. Use during dream/audit cycles.
                Default False.
            include_superseded (bool, optional): If True, include neighbors
                whose is_current=0 (superseded or retracted nodes) in the
                topology and neighbor lists. Default False — only is_current=1
                neighbors are shown. When neighbors are filtered, the response
                includes truncated_superseded_count: N at the top level so
                callers know something was hidden.

    Returns:
        JSON shaped by the chosen view mode (see above for per-mode shape).
        On payload-parsing failure, returns {"error": "..."}.

    See _inspect_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _INSPECT_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_INSPECT_FIELDS)}"
        })
    has_one = "node_id" in params
    has_many = "node_ids" in params
    if has_one and has_many:
        return json.dumps({
            "error": "Pass either 'node_id' (single) or 'node_ids' (batch), not both."
        })
    if not has_one and not has_many:
        return json.dumps({
            "error": "payload_json must include required field 'node_id' (or 'node_ids' for a batch)"
        })
    if has_one:
        return _inspect_impl(**params)

    # ---- batch path (#1956) ----
    node_ids = params.pop("node_ids")
    if not isinstance(node_ids, list):
        return json.dumps({
            "error": f"'node_ids' must be a list of node IDs, got {type(node_ids).__name__}"
        })
    if not node_ids:
        return json.dumps({"error": "'node_ids' must not be empty (omit it to inspect a single node)"})
    bad = [n for n in node_ids if not isinstance(n, str)]
    if bad:
        return json.dumps({"error": f"'node_ids' entries must be strings, got {bad[:3]!r}"})
    if len(node_ids) > _INSPECT_BATCH_MAX:
        return json.dumps({
            "error": f"'node_ids' has {len(node_ids)} entries, over the {_INSPECT_BATCH_MAX} cap. "
                     f"Refused rather than truncated — a partial result you did not ask for is "
                     f"indistinguishable from a complete one. Split the batch."
        })

    # Dedupe preserving caller order. Inspecting the same node twice in one call
    # would refresh its memory twice, which is a side effect the caller did not
    # ask for and cannot see.
    seen: set[str] = set()
    ordered = [n for n in node_ids if not (n in seen or seen.add(n))]

    # A missing or invalid node yields a per-entry error rather than failing the
    # whole batch: the other nodes were legitimately requested and are still
    # useful, and the caller can see exactly which one was bad.
    results = []
    for nid in ordered:
        results.append(json.loads(_inspect_impl(node_id=nid, **params)))

    out = {"count": len(results), "nodes": results}
    if len(ordered) != len(node_ids):
        out["deduped"] = len(node_ids) - len(ordered)
    return json.dumps(out)


# Set of legitimate field names for the engram_query payload.
_QUERY_FIELDS = _tool_reads._QUERY_FIELDS  # defined in engram_tool_reads.py (#5438)


# DESIGN INTENT — engram_query
# ----------------------------
# First-class voluntary semantic-recall tool — the autonoetic intentional-search
# complement to engram_surface's ambient/noetic auto-surfacing. Use this when
# you want to recall something SPECIFICALLY ("I know I worked on X before — let
# me actually find it"), not just notice that something might be relevant.
#
# Two entry points onto ONE search (`_search_nodes`: same ranking for both):
#   - engram_surface — ambient, run by the prompt hook; hints, no refresh.
#   - engram_query   — the same search on a query the agent chooses; the same
#                      kind of hint (tiered summaries/keywords, see below), and
#                      it restamps recall on every node it returns.
# Neither returns a node's full content. For that, and for tracing a node's
# chain, use engram_inspect (single node, full record) or engram_get_subgraph
# (multi-hop, hints).
#
# Implementation: combines FTS5 keyword search with semantic (embedding)
# similarity for comprehensive retrieval. Keyword results appear first; semantic-
# only results follow — gives both exact matches and conceptual connections.
#
# Tiered response (Wave C rollout): summary_top_k controls how many results get
# a recall_summary (Tier 1) vs recall_keywords only (Tier 2) — keeps responses
# compact while surfacing enough detail for the top hits. return_debug=True
# preserves the full legacy shape for eval/harness contracts.
@mcp.tool(
    name="engram_query",
    capability=(
        "Semantic+keyword search returning ranked (tiered) nodes; REFRESHES recall on "
        "every hit. Use engram_surface for an ambient hint with no refresh."
    ),
    annotations={
        "title": "Search Knowledge Graph",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_query(payload_json: str) -> str:
    """Search the knowledge graph by natural language query.

    Combines FTS5 keyword search with semantic (embedding) similarity. Keyword
    results appear first; semantic-only results follow. Refreshes recall on all
    accessed nodes (use engram_inspect for single-node recall without bulk refresh).

    Use this when you want to recall something specifically; use engram_surface
    when you just want ambient relevance hints without refreshing recall.

    Searches every current node (superseded, retracted and evidence nodes stay
    excluded).

    Args:
        payload_json: JSON object (as a string) with these fields:
            query (str, required): Natural language search query.
            types (str, optional): Comma-separated node types to filter
                (e.g. 'derivation,observation_factual'). Empty = all types.
                Evidence nodes are never search results; use engram_list
                with node_type=evidence to list them.
            min_confidence (float, optional): Only return nodes at or above this
                confidence threshold (0.0–1.0). Default 0.0.
            include_superseded (bool, optional): If True, include non-current
                (superseded) nodes. Default False.
            top_k (int, optional): Maximum results to return. Default 10.
            return_debug (bool, optional): If True, return the full legacy shape
                (all node fields, composite_score, similarity, neighbor data,
                debug key with ranking internals). Default False. Intended for
                retrieval diagnostics; never bloats normal responses.
            summary_top_k (int, optional): How many top results get a
                recall_summary (Tier 1). The remaining results get
                recall_keywords only (Tier 2). Default 3. Clamped to [0, top_k].
                Set to 0 for all-keywords; set >= top_k for all-summaries.
                Ignored when return_debug=True (full shape returned instead).
            refresh_recall (bool, optional): Default True. False = measurement
                mode: results and ranking identical (a person node's
                special_moment render is also skipped, since it writes), but
                surfaced nodes are NOT re-stamped (no importance / recall_turn /
                recall_count change). For probes and harnesses; never for
                ordinary recall. The response gains a top-level
                "refresh_recall": false key only when False. Truthiness, like
                return_debug: the string "false" is truthy and refreshes.

    Returns:
        Default (return_debug=False): tiered shape
            {"results": [{"id": ..., "summary": ...}, ..., {"id": ..., "keywords": [...]}],
             "query": ..., "total_matches": N}
        When return_debug=True: full legacy shape with all node fields, neighbors,
            composite_score, similarity, and a "debug" key with ranking internals.
            Per-result debug entries include: id, match_type, bm25_raw, relevance_normalized,
            similarity, composite_score, utility_score, importance_score, importance_base,
            confidence, surprise_score, recall_turn, util_amp, imp_amp, imp_norm_factor.
        Both shapes carry a top-level `semantic_search` only when the semantic
            search failed and only keywords were searched.
        On payload-parsing failure, returns {"error": "..."}.

    See _query_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale.
    write_telemetry_record(manifest_id="server.py:engram_query", event_type="engram.telemetry.reached", fields={})
    return _tool_reads.engram_query(payload_json)


# DESIGN INTENT — engram_get_subgraph
# -----------------------------------
# A BROWSING tool, not a content tool. The caller is assumed to already know the
# root node's content (from engram_inspect or a prior query); the subgraph shows
# connection topology plus just-enough content to recognize which branch is
# worth following next. When a node in the subgraph looks interesting, the
# caller does a fresh engram_inspect on it, then optionally calls
# engram_get_subgraph again from the new root — the intended chained pattern.
#
# Two views:
#   recall (default) — topology + hop-graduated content summaries.
#     hop 0+1: full recall_summary + recall_keywords (you'll likely read these).
#     hop 2+:  recall_keywords only (lighter — you need a hint, not a read).
#     Each content entry carries hop_distance so the caller knows the depth.
#   edges — topology only (no content key). Pure connectivity map; useful
#     when you want the structural shape without textual weight.
#
# Hop-graduated lightness is intentional: the caller is browsing, not reading
# in full. Drilling into a specific node = call engram_inspect on it.
#
# view='deep' is rejected here — that's engram_inspect's job. Subgraph is
# topology + summaries, not full nodes.
#
# Topology dict is keyed by source node ID; each value is a list of
# {to, relation, direction} entries. Only edges where BOTH endpoints are in
# the subgraph are included — boundary edges to unseen nodes are dropped.
_SUBGRAPH_FIELDS = frozenset({
    "node_id", "depth", "direction", "view", "dream_mode",
})


@mcp.tool(
    name="engram_get_subgraph",
    capability=(
        "Browses topology N hops from a known node — adjacency + hop-graduated summaries, "
        "not full content. view='deep' rejected; drill in with engram_inspect."
    ),
    annotations={
        "title": "Inspect Node Neighborhood",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_get_subgraph(payload_json: str) -> str:
    """Browse a node's connection topology within N hops.

    BROWSING tool (not content tool). The caller is assumed to already know the
    root's content; this surfaces which branches are worth following next.
    Drill into any neighbor of interest with engram_inspect.

    Two views:
      recall (default): topology + hop-graduated content summaries.
        hop 0+1: recall_summary + recall_keywords. hop 2+: recall_keywords only.
        Each content entry carries hop_distance.
      edges: topology only (no content key). Pure connectivity map.

    Topology dict is keyed by source node ID; each value is a list of
    {to, relation, direction} entries. Only edges where both endpoints are in
    the subgraph are included. view='deep' is rejected — use engram_inspect instead.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, required): Root node to explore (e.g. 'the recall-summary derivation').
            depth (int, optional): How many hops to traverse from the root
                (default 2).
            direction (str, optional): 'up' (toward evidence/sources), 'down'
                (toward derivations that cite this), or 'both' (default).
            view (str, optional): 'recall' (default) or 'edges'. 'deep' is
                rejected.
            dream_mode (bool, optional): If True, skip recall_refresh on
                neighbour nodes. Root node always receives a utility bump
                regardless. Default False.

    Returns:
        JSON with topology (adjacency map keyed by node ID) and, for
        view='recall', a content dict with per-node summaries.
        On payload-parsing failure, returns {"error": "..."}.

    See _subgraph_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _SUBGRAPH_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_SUBGRAPH_FIELDS)}"
        })
    if "node_id" not in params:
        return json.dumps({"error": "payload_json must include required field 'node_id'"})
    return _subgraph_impl(**params)


# DESIGN INTENT — engram_cascade_frontier
# ----------------------------------------
# engram-alpha#2013 slice 3 (derived reads). A READ-ONLY tool: no
# INSERT/UPDATE/DELETE anywhere in this path, no marker mutation, no
# confidence recompute. It answers "which marked nodes are ready to
# adjudicate RIGHT NOW" by recomputing the frontier fresh from
# cascade_markers state on every call — there is no queue, no cursor, no
# persisted frontier state. Same input state always yields the same output.
#
# Frontier definition: a node is on the frontier iff it carries >=1 PENDING
# cascade marker AND none of its cascade-ancestors (the full transitive
# closure via CASCADE_RELATIONS — not merely its one-hop direct premises)
# currently carries a pending marker, for ANY cascade_event, against ANY
# root. Checked per-NODE across ALL of that node's own events at once — a
# node touched by two cascade events is frontier only once every pending
# ancestor, across BOTH events, has resolved.
#
# Two modes:
#   Mode B (node_id omitted) — every frontier node in the graph.
#   Mode C (node_id given)   — the frontier restricted to
#     ancestors(node_id) ∩ pending, i.e. node_id's own pending-marked
#     cascade-ancestors (provably minimal + sufficient to unblock node_id
#     itself). Also returns a labeled blast-radius ESTIMATE — see the
#     response's own blast_radius_estimate_note for what moves the number.
#
# Return shape: the FULL frontier as uncapped one-line summaries (id,
# truncated claim gist, type, and — per node — every pending event with its
# root_op/severity-label-hint and which direct premises died and how), plus
# counts, plus full adjudication packets for at most `limit` (K) nodes.
# Ordering (event-grouped tier, then created_at ascending, tie-broken on
# node id) is PRESENTATION-ONLY and carries no semantic weight.
#
# Does NOT implement engram_cascade_resolve (slice 4) — no write path here.
_CASCADE_FRONTIER_FIELDS = frozenset({
    "node_id", "limit",
})


@mcp.tool(
    name="engram_cascade_frontier",
    capability=(
        "Read-only: which cascade-marked nodes are ready to adjudicate right now "
        "(no pending cascade-ancestor blocking them). Recomputed fresh from marker "
        "state every call — no queue, no stored cursor. Mode B: whole-graph "
        "frontier. Mode C (node_id given): minimal pending-ancestor slice for one "
        "target, plus a labeled blast-radius estimate."
    ),
    annotations={
        "title": "Cascade Marker Frontier",
        # readOnlyHint is about the GRAPH: no marker, node or edge is written. A read does slide this session's unblock-run
        # expiry (#4421: the owner rewrites its run file on `get` with touch). That slide is deliberate; do not
        # "optimise" the touch away, or an active run would expire under an agent that is still reading it.
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_cascade_frontier(payload_json: str) -> str:
    """Which cascade-marked nodes are ready to adjudicate right now.

    READ-ONLY (engram-alpha#2013 slice 3): no marker mutation, no confidence
    recompute, nothing written. Does not resolve/acknowledge anything — that
    is a later slice's write path (engram_cascade_resolve, not this tool).

    Frontier definition: a node is on the frontier iff it carries >=1
    PENDING cascade marker AND none of its cascade-ancestors (full
    transitive closure via CASCADE_RELATIONS, computed fresh via the shared
    upstream walk — not just its one-hop direct premises) currently carries
    a pending marker, for ANY cascade_event, against ANY root. Checked
    per-NODE across ALL of that node's own pending events at once — a node
    touched by two cascade events is frontier only once every pending
    ancestor, across both events, has resolved. A multi-event node appears
    exactly once in the output, with all its events listed.

    The frontier IS the topological order, recomputed from marker state on
    every call. There is no queue and no stored cursor: the MARKER-derived
    fields of the reply are a pure function of marker state, so identical
    marker state always yields identical frontier, packets and counts. The
    reply additionally carries `unblock_run`, which IS session state: the run
    this Claude Code session started (engram_cascade_start_unblock, or a
    derive refused on marked premises), held by the engramd owner. While a run
    is active, a call WITHOUT node_id returns the run's view (the union of its
    targets' pending ancestors) instead of the whole graph.

    Two modes:
      Mode B (node_id omitted, no run active): every frontier node in the graph.
      Mode C (node_id given): the frontier restricted to
        ancestors(node_id) ∩ pending — node_id's own pending-marked
        cascade-ancestors, provably minimal and sufficient to unblock
        node_id itself (plus node_id itself, if node_id is already
        frontier). Also returns blast_radius_estimate + pending_ancestor_count
        (labeled ESTIMATE — see blast_radius_estimate_note in the response
        for what moves the number as an agent resolves premises).

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, optional): Restrict to Mode C (minimal slice for
                this one target). Omit for Mode B (whole-graph frontier).
            limit (int, optional): K, the cap on how many FULL adjudication
                packets are returned. Summaries are NEVER capped — every
                frontier node gets a one-line summary regardless of K.
                Default 5.

    Returns:
        JSON with:
          unblock_run (FIRST key): null when this session has no run;
            {targets, started_by, remaining_pending} when it has one;
            {"unavailable": reason} when the owner could not say (never null
            in that case: null means "no run is active").
          unblock_run_expired ({targets, expired_at}): present on EVERY reply
            from this session after a run's 24 h idle expiry, until the agent
            starts a new run or ends the old one (or 7 days pass).
          mode ("B" or "C"), node_id (echoed or null), roots (only for a run
            over several targets).
          frontier: uncapped list of one-line summaries — {id, type,
            claim_gist (truncated, see claim_gist_truncated),
            events: [{cascade_event, root_node, root_op,
              severity_label_hint (machine classification, not a directive —
              both root_ops hard-block equally), created_at,
              root_is_direct_premise, immediate_cause, dead_premises
              (which direct premises died and how: resolution_kind,
              resolution_replacement_id, resolved_at)}]}.
          next_step: one sentence naming EVERY frontier node (past the packet
            cap too) with the resolution kinds engram_cascade_resolve will
            accept for it ("... <id_a>: retracted or superseded (not
            acknowledged); <id_b>: retracted, superseded or acknowledged."),
            or "Nothing is ready to adjudicate."
          frontier_count, total_pending_nodes (GRAPH-WIDE in BOTH modes —
            in mode C this is NOT scoped to node_id's own pending-ancestor
            set; that scoped count is pending_ancestor_count, mode-C-only,
            below).
          packets: full adjudication packets (claim, confidence,
            recall_summary, is_current, events, eligible_shapes, and
            acknowledge_blocked_by when non-empty) for at most `limit` nodes.
          packets_returned, packets_limit.
          Mode C only: pending_ancestor_count, blast_radius_estimate,
            blast_radius_estimate_note.
          invariant_1_violation_suspected (str, both modes): present ONLY
            when candidates exist (total_pending_nodes > 0 in mode B, or a
            non-empty pending-ancestor set in mode C) but frontier_count is
            0 — nothing is currently resolvable, a state that should be
            unreachable in a well-formed graph (most likely a cascade cycle
            in CASCADE_RELATIONS, whose DAG-integrity scan is advisory, not
            blocking). ABSENT entirely on the healthy path — its mere
            presence is the signal. A mode-B sweep (frontier -> resolve,
            looped) MUST NOT treat a response carrying this field as a
            completed/clean sweep.
          cascade_walk_truncated (str, both modes): present ONLY when the
            ancestor walk behind a frontier blocked-check ran out of node
            budget (#2339) — those nodes are withheld from the frontier
            (treated as blocked, since a pending ancestor cannot be ruled
            out), so the frontier may be SHORT. ABSENT on the healthy path.
            A mode-B sweep MUST NOT treat a response carrying it as complete.
        On payload-parsing failure or unknown node_id, returns
        {"error": "..."}.

    See _cascade_frontier_impl (engram_revision.py) for full semantics —
    kept callable with named kwargs for in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _CASCADE_FRONTIER_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_CASCADE_FRONTIER_FIELDS)}"
        })
    return _cascade_frontier_session_impl(**params)


# DESIGN INTENT — engram_cascade_start_unblock / engram_cascade_end_unblock (#4421)
# -------------------------------------------------------------------------------
# A derive refused on marked premises starts an unblock run by itself; these two tools let the agent start one on purpose
# (for example to switch or merge runs after the refusal names the conflict) and end one (the sleep parent ends it before
# the dream master is spawned, because sub-agents share the parent's MCP server and so its session id: a stale run would
# steer the sweep's `next` into the run's view). The run is held by the engramd owner, keyed by the Claude Code session
# id the SERVER resolves from its own environment; the agent never passes it, and a payload `session_id` is an unknown
# field.
_CASCADE_START_UNBLOCK_FIELDS = frozenset({"node_ids"})
_CASCADE_END_UNBLOCK_FIELDS = frozenset()


@mcp.tool(
    name="engram_cascade_start_unblock",
    capability=(
        "Start an unblock run for exactly these node ids: until it completes, engram_cascade_frontier() and every "
        "engram_cascade_resolve reply show only what stands between you and those nodes, and say when you can retry "
        "your derivation. Replaces this session's active run (the reply names it)."
    ),
    annotations={
        "title": "Start Cascade Unblock Run",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_cascade_start_unblock(payload_json: str) -> str:
    """Start an unblock run: a set of premise ids this session is working to unblock.

    A derive refused on marked premises already starts one for you. Use this to start one on purpose, or to switch or
    merge after a refusal names an active run (its text gives the exact call for each choice).

    While the run is active, `engram_cascade_frontier()` without node_id returns the run's view (the union of the
    targets' pending ancestors), and every successful `engram_cascade_resolve` reply carries `next` (that same view,
    after the resolve) and `done`. When nothing under the targets is pending the run ends itself and the reply says
    `unblock run for <targets> complete; you can retry your derivation`.

    The run is held by the engramd owner in a file under ENGRAM_HOME, keyed by this Claude Code session id (resolved
    from the server's environment; never passed by you). It ends itself after 24 h idle, or via
    engram_cascade_end_unblock. Without a session id, or with the owner unreachable, this refuses loudly and the
    manual path still works: engram_cascade_frontier(node_id=...) after each resolve.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_ids (list of str, REQUIRED): the node ids to unblock (usually the premises a refused derive named).

    Returns:
        JSON with status "started", unblock_run ({targets, started_by, remaining_pending}), replaced ({targets} of the
        run this one replaced, or null) and next_step. On refusal {"error": "..."} and nothing is created or replaced:
        node_ids empty or not a list of strings; an id that does not exist; "nothing pending under these nodes;
        nothing to unblock"; no session id; owner unreachable or its state file unreadable.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _CASCADE_START_UNBLOCK_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_CASCADE_START_UNBLOCK_FIELDS)}"
        })
    return _cascade_start_unblock_impl(**params)


@mcp.tool(
    name="engram_cascade_end_unblock",
    capability=(
        "End this session's unblock run (the sleep parent calls it before spawning the dream master). Names the "
        "ended run, or says ended: null when there was none."
    ),
    annotations={
        "title": "End Cascade Unblock Run",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_cascade_end_unblock(payload_json: str) -> str:
    """End this session's unblock run.

    Idempotent: a second call finds nothing and reports `ended: null`. A run that finished itself, expired or never
    existed also reports `ended: null`. The engram-sleep parent calls this before it spawns the dream master:
    sub-agents share the parent's session id, so a stale run would steer the sweep's `next` into the run's view.

    Args:
        payload_json: JSON object (as a string); no fields (send {}).

    Returns:
        JSON with ended ({targets} of the run just ended, or null). An unreachable owner or an unreadable run file is a
        loud {"error": "..."}.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _CASCADE_END_UNBLOCK_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_CASCADE_END_UNBLOCK_FIELDS)}"
        })
    return _cascade_end_unblock_impl()


# DESIGN INTENT — engram_cascade_resolve
# -------------------------------------
# engram-alpha#2013 slice 4 (the adjudication verb). The WRITE half of the
# cascade machine, and the counterpart to engram_cascade_frontier's read.
#
# PURE-WIRE: this tool NEVER creates a node. A 'superseded' resolution names
# an already-existing replacement, created beforehand via its own canonical
# tool — the same contract engram_supersede has, and for the same reason
# (bundling creation into the wiring risks orphans on a mid-way failure).
#
# PER-NODE, not per-marker: there is deliberately no cascade_event parameter.
# One judgement stamps the same resolution_kind on ALL of the node's pending
# markers. That is safe rather than an over-resolve because the frontier
# packet the agent adjudicates from lists EVERY pending event on the node —
# the single judgement is made with all the deltas in view.
#
# WHAT THE MACHINE DECIDES vs WHAT THE AGENT DECIDES (§4). The machine
# enforces eligibility, recomputes confidence and orders the work. It never
# picks a resolution shape, with exactly one exception — the trivial
# auto-resolution, where every affected premise resolved as 'acknowledged'
# so nothing actually moved. That exception is decided by PROOF, not
# judgement, which is why it is the only one.
#
# TWO PROPAGATIONS, OPPOSITE RULES — the single most likely thing for a later
# edit to get backwards. The DERIVATION cascade does NOT re-fire on
# resolution: everything downstream already carries the original event's
# markers and invariant 4 forbids a new descendant appearing while the node
# was pending, so a second event would mark a provably-covered set.
# Confidence DOES re-propagate, and transitively, because a child was
# computed from the parent's OLD value.
#
# THE CONTRADICTION CASCADE IS A THIRD CASE AND FOLLOWS NEITHER RULE. It is
# NOT covered by the proof above: contradictions are non-claim-bearing, so
# the derivation walk never reaches one — they are marked only by a query
# against the OPERATED node's own contradicts edges, which means a
# contradiction on a mid-chain node was never marked by the root's cascade
# either. So a resolution DOES mint a dedicated contradiction-only cascade
# event when the node carries contradictions (response field
# `contradiction_cascade_event`). That event marks ONLY contradiction nodes;
# no claim-bearing node's adjudication count changes, which is what
# invariant 7 and §6 actually protect. Bounded at two markers per
# contradiction — a contradicts set has two sides, and retract/supersede
# makes a side non-current.
#
# cascade_triggering is NOT in the field allowlist below and must never be:
# it is the internal seam by which this verb reaches the shared retract /
# supersede cores without opening a new event, and an agent that could pass
# it could silently disarm the cascade on an ordinary revision.
_CASCADE_RESOLVE_FIELDS = frozenset({
    "node_id", "resolution_kind", "replacement_id", "note", "error_type",
    "replacement_absent_because", "replacement_absent_note", "resolving_node_id",
})


@mcp.tool(
    name="engram_cascade_resolve",
    capability=(
        "Record your adjudication of ONE cascade-marked node that is on the "
        "frontier: retract it, supersede it with an already-created "
        "replacement, acknowledge that the upstream change does not touch "
        "its claim, or (contradictions only) mark it resolved by the revision "
        "of one of its sides. Stamps the decision on ALL that node's pending markers, "
        "recomputes confidence transitively, and auto-resolves any dependent "
        "the decision renders trivial. Never creates a node."
    ),
    annotations={
        "title": "Resolve Cascade Marker",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_cascade_resolve(payload_json: str) -> str:
    """Adjudicate one frontier node of the cascade machine.

    Pair this with engram_cascade_frontier: that tool tells you WHICH nodes
    are ready to adjudicate and gives you the packet to adjudicate from; this
    one records what you decided. A node not on the frontier is refused, with
    the blocking ancestors named — its eligible shapes are a function of how
    ALL its premises resolve, so they are not knowable until they have.

    THE THREE SHAPES (#2013 §4), plus a FOURTH for contradictions only:
      retracted    — the argument is broken.
      superseded   — the claim survives on the remaining premises, and you
                     have ALREADY created the replacement node.
      acknowledged — the upstream delta provably does not touch this claim.
      resolved     — CONTRADICTIONS ONLY (#4075): the contradiction is
                     properly settled by one of its sides having been
                     retracted or superseded. Name the settling node in
                     `resolving_node_id`. Every other node type refuses it.

    A CONTRADICTION is a special derivation whose two premises contradict
    each other, so its SIDES are its legs: a retracted side withdraws
    'acknowledged' (acknowledge_blocked_by names the side); a superseded side
    keeps all four open and you judge. With several pending events on one
    contradiction, 'acknowledged' is withdrawn if ANY event retracted a side.
    'acknowledged' / 'retracted' / 'superseded' never change the
    contradiction's RESOLUTION status (active / partially_resolved / resolved;
    a retract still retracts it, as any retract does); only 'resolved' does, through engram_resolve's own
    core (a `resolves` edge, status `resolved` or `partially_resolved` by the
    resolver's confidence, idempotent) — the marker records the resolver in
    `resolution_replacement_id`.

    'acknowledged' is available IFF no affected direct premise resolved as
    retracted. Supersede and acknowledge both permit it; only retract forbids
    it, because only retract removes a LEG from the argument — a superseded
    premise still supports the claim, differently. The predicate gates the
    AVAILABILITY of the option, never your choice: you still judge whether a
    superseded premise's delta touches your claim.

    Confidence is ALWAYS recomputed, however the marker resolves, and never
    typed by you. Acknowledging that a CLAIM is unchanged is a separate
    matter from the CONFIDENCE of that claim — measured on this graph, 57.3%
    of supersede pairs carry a different confidence, so the recompute is the
    majority case, not an edge case.

    An 'acknowledged' resolution also records an `acknowledged_derives_from`
    edge to each superseding premise — that relation, NEVER `derives_from`
    (#2013 §12.5). The distinction is structural, not taxonomic: the
    acknowledging node exists BEFORE the replacement it comes to rest on, so
    the edge always inverts creation order, and `derives_from` carries
    `temporal_causal: True` — filed that way it produced one DAG-time
    violation per acknowledgement, measured. That is not bookkeeping: an acknowledgement outlives
    the repair window, so without the edge nothing would re-read this node if
    the replacement is itself superseded later.

    Acknowledging a CONTRADICTION whose side was superseded writes the same
    kind of edge, `acknowledged_contradicts`, from the contradiction to the
    LIVE successor of that side (the supersede / retract chain walked to its
    live end, never one hop). The original `contradicts` edge stays as
    provenance; the new edge is what makes a later revision of the successor
    mark the contradiction again.

    THE DERIVATION CASCADE DOES NOT RE-FIRE. No claim-bearing node is marked
    by this resolution, whatever shape you choose, so nothing downstream
    acquires a second marker to adjudicate. If you want a fresh derivation
    cascade you are not resolving — you are making a new revision, and
    engram_retract / engram_supersede are the tools for that.

    ONE EXCEPTION, and a mode-B sweep must account for it: if the node
    carries CONTRADICTIONS, this call mints a dedicated contradiction-only
    cascade event and marks them (see `contradiction_cascade_event` and
    `marked_contradictions`). Contradictions are non-claim-bearing, so the
    derivation walk never reaches them and the covered-set proof above does
    not apply — without this they would never be reviewed at all. **So the
    frontier CAN grow underneath you across a resolution.** A frontier ->
    resolve loop must re-read the frontier after each resolution rather than
    assuming one pass drains it.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, REQUIRED): the frontier node you are adjudicating.
            resolution_kind (str, REQUIRED): one of "retracted",
                "superseded", "acknowledged", or "resolved" (contradictions
                only, #4075).
            replacement_id (str): REQUIRED iff resolution_kind is
                "superseded"; PERMITTED (not required by itself) when
                resolution_kind is "retracted" — #2613: a retraction reached
                through the frontier can name a successor when one
                demonstrably exists, the normal case in a sweep. Refused for
                "acknowledged" and for "resolved" (use resolving_node_id).
                Must already exist — this tool never creates it.
            resolving_node_id (str): REQUIRED iff resolution_kind is
                "resolved"; refused for every other kind (#4075). The node
                that settles the contradiction: claim-bearing, current, and
                either a current side of this contradiction (the side that
                stands) or the LIVE successor/replacement of a revised side.
                Anything else is refused with the reason, and a refusal
                changes nothing. The server never picks it for you.
            replacement_absent_because (str): only meaningful when
                resolution_kind is "retracted". #2613: a replacement
                decision is required-always on the retract path — supply
                EITHER this OR replacement_id, never neither, never both.
                One of: NONE_BECAUSE_NO_SUCCESSOR, NONE_BECAUSE_DUPLICATE,
                NONE_BECAUSE_SUPERSEDED_ELSEWHERE, NONE_BECAUSE_UNKNOWN
                (requires replacement_absent_note).
            replacement_absent_note (str, optional): free-text note,
                required iff replacement_absent_because='NONE_BECAUSE_UNKNOWN'.
            note (str, optional): your reasoning, recorded with the
                resolution.
            error_type (str, optional): only read when resolution_kind is
                "retracted"; passed through to the shared retract core.
                Defaults to "other". One of: fabricated_quote,
                wrong_citation, wrong_evidence, hallucinated_claim,
                duplicate, other.

    Returns:
        JSON with: unblock_run (FIRST key; null, {targets, started_by,
        remaining_pending} or {"unavailable": reason}, as in
        engram_cascade_frontier), unblock_run_expired (once, after a run's
        24 h idle expiry), then node_id, resolution_kind, resolved_events
        (every cascade_event this one judgement closed) + resolved_marker_count,
        affected_premises (which of your direct premises moved, per event,
        and how — including the cascade ROOT, which carries no marker of its
        own), eligible_shapes, confidence_recompute ({nodes_considered,
        changed, skipped, passes} — plus convergence_warning if the
        recompute could not settle, which should be unreachable and most
        likely means a CASCADE_RELATIONS cycle), auto_resolved_trivial,
        acknowledgement_edges, acknowledgement_unlinked_sides (present only
        when a superseded side of a contradiction got no
        `acknowledged_contradicts` edge: its chain has no live end, or the
        live end is already a side; each entry says which and why),
        resolving_node_id (only for "resolved"), note (a human-readable
        summary, always present, null when empty),
        marked_contradictions (contradiction nodes
        this resolution marked for review), contradiction_cascade_event (the
        dedicated event id they were marked under, or null when the node has
        no contradictions), re_cascade (an explanation of what did and
        did not propagate), next (WHAT COMES NEXT: exactly what
        engram_cascade_frontier returns right after this resolve — the
        whole-graph mode-B view, or, while this session's unblock run is
        active, the run's view), done (true iff next.frontier is empty),
        next_step (one sentence: the frontier's instruction sentence, or "the
        cascade is closed", or "unblock run for <targets> complete; you can
        retry your derivation", in which case the run has ended), and — only when resolution_kind is `superseded`,
        `retracted` or `resolved` — delegated_to + delegated_result, naming the verb
        this resolution handed off to and what it returned. The #3625
        bears_on hint keys (`bears_on_hints`, `bears_on_hint_prompt`,
        `bears_on_hint_error`) arrive NESTED under `delegated_result`, never
        at the top level of this response.
        On refusal, {"error": "..."} — with blocking_ancestors + next_call
        when the node is not on the frontier, or eligible +
        acknowledge_blocked_by when the shape is not available.

    See _cascade_resolve_impl (engram_revision.py) for full semantics.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale. This target is one of the 3 FAN-IN targets: it is
    # itself reached from TWO sites (engram_revision.py:2543 via
    # _supersede_impl, and :3281 via _retract_impl) -- both land on this
    # SAME manifest_id, which is exactly the union-over-targets semantics
    # this workstream's spec calls for; no special-casing needed here.
    write_telemetry_record(manifest_id="server.py:engram_cascade_resolve", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _CASCADE_RESOLVE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_CASCADE_RESOLVE_FIELDS)}"
        })
    return _cascade_resolve_impl(**params)


# ---- Version control tools ----
# _checkpoint_internal, _nap_impl, _advance_turn_impl moved to engram_lifecycle
# in #872 wave 3. Compat forwarders below; wrappers delegate via _lifecycle_mod.


# Set of legitimate field names for the engram_checkpoint payload (also used
# by the engram_nap deprecated alias below — same fields, same handler).
_CHECKPOINT_FIELDS = frozenset({
    "message",
    "session_id",
})


# DESIGN INTENT — engram_checkpoint (formerly engram_nap)
# ---------------------------------------------------------
# Shallow consolidation: persist context to ENGRAM without advancing the turn
# counter. The safe-anytime checkpoint — pre-compaction, end-of-burst, any
# moment the agent wants to preserve session knowledge without triggering
# forgetting (which is engram_advance_turn's irreversible job at sleep-end).
#
# the dream-inspect-must-not-refresh question / the turn-as-cohort-plus-consolidation derivation resolution: nap is lossless persistence + lock-in of
# session state; turn-advance reserved for sleep-level consolidation where the
# forgetting curve should actually fire. the recall-summary definition: "shallow consolidation
# persisting context before context freed — safety net, not processing."
#
# nap_checkpoint feeling-report nudge (TTL 5 turns): the nap arms a feeling
# nudge for the post-compact agent to report — surfaces the affective register
# of the work being preserved, which compaction strips. Voluntary trigger;
# nudge doesn't compel.
#
# Multi-per-day at compaction boundaries: naps fire whenever needed; only
# sleep (engram_advance_turn) is the daily-once invariant.
#
# Warm-briefing rotation rule (Lei 2026-05-25): the "From this session" section
# must be FULLY IN SYNC with the current-CW arc at every nap — see
# engram-nap skill §5b.
@mcp.tool(
    name="engram_checkpoint",
    capability=(
        "Lossless checkpoint usable ANY time — no turn advance, no forgetting-curve "
        "effect. Use engram_advance_turn for the once-daily irreversible sleep "
        "checkpoint."
    ),
    annotations={
        "title": "Pre-compaction Checkpoint (no turn advance)",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_checkpoint(payload_json: str) -> str:
    """Persist context to ENGRAM without advancing the turn counter.

    Use BEFORE compaction, at end of a work-burst, or whenever you want
    to preserve session knowledge to the durable graph without triggering
    forgetting. Companion to engram_advance_turn (which is sleep-only, daily-
    once, and IRREVERSIBLE).

    For end-of-day session checkpoints (sleep cycle), use engram_advance_turn
    instead. The two functions exist as distinct tools so a missed kwarg
    cannot accidentally promote a nap into a turn-advancing checkpoint.

    Args:
        payload_json: JSON object (as a string) with these fields:
            message (str, required): Summary of what was learned/changed
                in this work-burst.
            session_id (str, optional): The current session's id (as
                injected at session start — same value passed to
                engram_add_observation's own session_id field). It does
                NOT feed the `warm_briefing` advisory below (#3014): that
                advisory anchors on the most recent nap/sleep checkpoint
                already in session_log.md (via
                `_last_checkpoint_timestamp`), independent of session
                identity, which correctly re-arms after every nap and
                covers the post-compaction case too (see
                `_compute_warm_briefing_advisory`'s docstring for why the
                anchor changed from session-start). It IS recorded with
                this checkpoint, by name, in `compact/last-checkpoint.json`
                (#4012), so callers should pass it.

    Returns:
        JSON with previous_turn (unchanged from current_turn since no
        advance), changes summary, graph stats, and memory counts.
        `warm_briefing` (#2997, anchor fixed in #3014) surfaces when the
        engram-nap skill's Step 5b (warm-briefing "From this session" sync)
        was NOT performed since the last nap/sleep checkpoint — that step
        is agent-executed prose, not code, so nothing fails when it's
        skipped and the omission is otherwise invisible until a later
        checkpoint reads a stale/empty briefing. Shape:
        {mtime: <ISO8601 'Z' string of warm-briefing.md's last write, or
        null if the file is missing>, written_since_last_nap: <true if
        mtime is at/after the last nap/sleep checkpoint already recorded
        in session_log.md, false if before, null if there was no prior
        checkpoint yet (e.g. this is the first-ever nap) or its timestamp
        could not be parsed>, session_section_empty: <true if nothing
        follows the LAST `^## From this session` heading (EOF immediately
        after), false if content follows, null if the file has no such
        heading at all>, note: present whenever the block is NOT
        confidently non-stale (i.e. absent only when
        written_since_last_nap is `true` AND session_section_empty is
        `false`); its wording distinguishes a CONFIRMED-stale finding
        (written_since_last_nap is `false` OR session_section_empty is
        `true`) from an UNKNOWN one (neither signal confirms staleness,
        but at least one is `null`) — a `null` signal is never rendered
        as a definite claim (#2998 round 3). Advisory only, exactly like
        the version_control backup fields — never blocks the nap; any
        internal failure degrades the whole block to `null` rather than
        raising. See _compute_warm_briefing_advisory for the full
        predicate.
        On payload-parsing failure, returns {"error": "..."}.

    See _nap_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _CHECKPOINT_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_CHECKPOINT_FIELDS)}"
        })
    if "message" not in params:
        return json.dumps({"error": "payload_json must include required field 'message'"})
    # session_id is consumed here (advisory-only, #2997) and passed to _nap_impl
    # by name below, where it is only recorded in compact/last-checkpoint.json
    # (#4012); it must not also reach **params.
    # As of #3014 the warm_briefing advisory no longer depends on session
    # identity (see _compute_warm_briefing_advisory), so session_id is not
    # "used" for that purpose. It is NOT unused, though: it is passed to
    # _nap_impl by name below and recorded in compact/last-checkpoint.json
    # (#4012), which the two lines above already say. The pop exists so a
    # caller that passes it does not hit an "unknown field" error; it must
    # not also reach **params.
    session_id = params.pop("session_id", None)
    # Snapshot the last checkpoint's timestamp BEFORE _nap_impl runs.
    # _nap_impl -> _checkpoint_internal appends THIS nap's OWN header to
    # session_log.md, so capturing this AFTER _nap_impl would compare
    # warm-briefing's mtime against the checkpoint this very call is about
    # to write, instead of the PREVIOUS one — structurally always
    # "non-stale" and defeating the #3014 fix. Do not move this call below
    # _nap_impl.
    last_checkpoint_at = _last_checkpoint_timestamp(core.LOG_PATH)
    result_dict = json.loads(_nap_impl(**params, session_id=session_id))
    # Diagnostic snapshot (best-effort, never blocks checkpoint). engram_diagnose
    # lives in server.py; the lifecycle impl cannot call it directly (acyclic
    # constraint), so the wrapper adds it here — wave-3 structural split.
    now_str = core._now()
    new_turn = result_dict.get("current_turn", 0)
    mode = result_dict.get("mode", "nap")
    try:
        diag_metrics = json.loads(engram_diagnose())
        conn2 = core._get_db()
        try:
            core._add_history_row(conn2, now_str, new_turn, mode, diag_metrics)
            conn2.commit()
            result_dict["diagnostic_snapshot"] = {
                "stored": True,
                "health_score": diag_metrics.get("health_score"),
            }
        finally:
            conn2.close()
    except Exception:
        result_dict["diagnostic_snapshot"] = {"stored": False, "reason": "diagnostic computation failed"}
    # Warm-briefing advisory (#2997, best-effort — never blocks the nap).
    # _compute_warm_briefing_advisory already never raises internally; this
    # outer try/except is defense-in-depth, matching the diagnostic_snapshot
    # block above (an advisory computation must never break the checkpoint
    # it rides alongside).
    try:
        result_dict["warm_briefing"] = _compute_warm_briefing_advisory(
            core.DATA_DIR / "warm-briefing.md", last_checkpoint_at
        )
    except Exception:
        result_dict["warm_briefing"] = None
    # Off-disk backup push state (#4205): a refused push must not read as all-clear
    # next to the "knowledge.db backup" line. Null when the worker never wrote one.
    try:
        _bp = core._backup_push_view()
        result_dict["backup_push"] = (
            None if _bp is None
            else {k: _bp[k] for k in ("result", "last_success_utc", "ahead", "behind", "next_step") if k in _bp}
        )
    except Exception:
        result_dict["backup_push"] = None
    _lifecycle_mod._run_git_gc(result_dict)  # last: it delays nothing (#2652)
    banner = _walguard_degraded_banner()
    if banner:
        result_dict["_walguard_warning"] = banner
    return json.dumps(result_dict)


# DEPRECATED ALIAS — engram_nap (issue #3015)
# --------------------------------------------
# engram_nap was the original tool name. It collided with the engram-nap
# SKILL name (the eight-step nap routine, of which calling this tool is only
# one step — see engram-nap SKILL.md), and a nudge that told the agent to
# invoke this bare tool name read ambiguously as either "call the tool" or
# "run the skill" -- agents that took it literally called only the tool and
# skipped the skill's other steps (notably Step 5b, the warm-briefing
# rotation). The tool itself is renamed to engram_checkpoint so "nap"
# unambiguously means the skill. This alias is kept for exactly one release
# (per Lei's 2026-09-19 ruling) so in-flight callers don't break; it
# delegates to engram_checkpoint verbatim -- same fields, same behavior,
# same output shape. New callers should use engram_checkpoint directly.
@mcp.tool(
    name="engram_nap",
    capability=(
        "DEPRECATED ALIAS for engram_checkpoint (kept for one release — "
        "migrate callers to engram_checkpoint). Identical behavior: lossless "
        "checkpoint usable ANY time, no turn advance."
    ),
    annotations={
        "title": "[DEPRECATED — use engram_checkpoint] Pre-compaction Nap (no turn advance)",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_nap(payload_json: str) -> str:
    """DEPRECATED ALIAS for engram_checkpoint — kept for exactly one release.

    Identical behavior to engram_checkpoint (same payload_json fields, same
    return shape) -- this wrapper delegates directly to engram_checkpoint's
    implementation. Migrate callers to engram_checkpoint; this alias name
    will be removed in a future release.

    See engram_checkpoint's own docstring for the full field/return-shape
    reference.
    """
    return engram_checkpoint(payload_json)


def _nap_impl(message: str, session_id=None) -> str:
    """Impl for engram_checkpoint (formerly engram_nap; also used by the
    engram_nap deprecated alias) — delegates to engram_lifecycle (wave 3)."""
    return _lifecycle_mod._nap_impl(message=message, session_id=session_id)


# The checkpoint-header regex and `_last_checkpoint_timestamp` live in engram_checkpoint_log (#5100 slice 3):
# the engramd owner's publish trigger reads the same headers, and one function means the two processes cannot
# disagree. The aliases keep this module's callers and tests unchanged.
_CHECKPOINT_HEADER_RE = _checkpoint_log.CHECKPOINT_HEADER_RE
_last_checkpoint_timestamp = _checkpoint_log.last_checkpoint_timestamp


# Anchored, line-start-only match for the warm-briefing "From this session"
# heading -- mirrors the erase logic's own rule exactly (engram-sleep
# SKILL.md Step 3 / engram-nap SKILL.md 5b/5c): "line-anchored, never a
# substring search" -- a mid-line or quoted occurrence of the phrase is
# prose, not the heading, and must never match. MULTILINE makes `^` match
# at every line start, not just string start.
_WARM_BRIEFING_SESSION_HEADING_RE = re.compile(r"^## From this session", re.MULTILINE)


def _compute_warm_briefing_advisory(warm_briefing_path: Path, last_checkpoint_at: str | None) -> dict:
    """Advisory-only check (#2997, anchor fixed in #3014): surface when the
    engram-nap skill's Step 5b (warm-briefing "From this session" sync with
    the current context-window arc) was skipped since the last checkpoint.

    Step 5b is agent-executed prose, not code -- there is no write to fail,
    so a skipped step produces no error and no log line. This computes two
    independent signals from the warm-briefing file + the last-known
    checkpoint timestamp, and folds them into a single `note` the
    engram-nap skill's Step 3 can print, the same way the pre-existing
    backup-health check surfaces a degrading `version_control` backup.

    NEVER RAISES. Every internal failure (missing file, unparseable
    timestamp, ...) degrades the affected signal to `None` rather than
    propagating -- advisory-only, exactly like the backup-health check this
    mirrors. The caller (engram_nap) additionally wraps this call in its
    own try/except as defense in depth, but this function is itself already
    safe to call directly.

    Args:
        warm_briefing_path: path to ~/.engram/warm-briefing.md ($ENGRAM_HOME) (or the
            configured data dir's copy).
        last_checkpoint_at: the timestamp string of the MOST RECENT
            nap-or-sleep checkpoint already present in session_log.md,
            snapshotted via `_last_checkpoint_timestamp` BEFORE the
            current checkpoint's own header is appended (see that
            function's docstring for why the ordering matters -- calling
            it after _nap_impl/_checkpoint_internal runs would return the
            CURRENT checkpoint's own timestamp instead of the PREVIOUS
            one, making this signal structurally always non-stale).
            `None` when there is no prior checkpoint in session_log.md at
            all (e.g. a fresh install's first-ever nap), in which case
            `written_since_last_nap` degrades to `None` (can't determine)
            rather than being guessed.

    Returns:
        {"mtime": <ISO8601 '...Z' string of warm_briefing_path's last
            write, or None if the file doesn't exist / isn't stat-able>,
         "written_since_last_nap": <True if mtime is at/after
            last_checkpoint_at, False if strictly before, None if
            last_checkpoint_at was None (no prior checkpoint yet) or its
            timestamp could not be parsed>,
         "session_section_empty": <True if nothing but whitespace follows
            the LAST `^## From this session` heading through EOF, False
            if real content follows, None if the file has no such heading
            at all -- a structural invariant should prevent this, but it
            is not assumed here>,
         "note": <str, present ONLY when the block reads as stale or
            unknown>}

    `note` condition (issue #2997 leaves the exact predicate to the
    implementer; documented here since it's a load-bearing judgment call).
    Three-way, not binary -- staying silent still requires two independent
    positive confirmations, but an unconfirmed signal is no longer rendered
    as a confirmed one (#2998 round 3 -- the colleague review's blocker: a
    `None` written_since_last_nap, e.g. because there's no prior checkpoint
    yet, used to produce the exact same note text as a CONFIRMED-stale
    written_since_last_nap=False, asserting a fact the code had explicitly
    declined to determine -- the same invariant carries forward under the
    #3014 anchor change below):

    - SILENT (no `note` key at all): written_since_last_nap is True AND
      session_section_empty is False -- both confidently non-stale.
    - CONFIRMED-stale (`note` = "Step 5b not performed since the last
      checkpoint" -- wording tracks the #3014 checkpoint anchor, see below):
      written_since_last_nap is False OR
      session_section_empty is True -- at least one signal is a definite
      negative/positive-for-staleness. This takes PRECEDENCE over the
      unknown case below when both are simultaneously present (e.g.
      written_since_last_nap=False and session_section_empty=None) -- a
      confirmed problem is more actionable than "can't tell," and a
      genuinely-confirmed defect should not be diluted into uncertainty
      language just because a separate, independent signal happens to be
      undetermined.
    - UNKNOWN (`note` states what specifically couldn't be determined,
      e.g. "could not determine whether Step 5b ran (no prior checkpoint
      found in session_log.md)"): everything else -- neither signal
      confirms staleness, but at least one is None. written_since_last_nap
      and session_section_empty can each independently be None for
      different reasons (no prior checkpoint / an unparseable timestamp,
      vs. no `## From this session` heading found at all), so the message
      is composed from whichever signal(s) are actually None rather than a
      single hardcoded reason.

    #3014 -- why the anchor changed from session-start to last-checkpoint:
    a session can run for many hours across many naps and a compaction, and
    the OLD anchor (session_started_at, read from a per-session marker
    file) never changed across any of that -- so ONE early write of
    warm-briefing.md satisfied "written this session" for the rest of a
    long session, even when Step 5b was skipped on every subsequent nap,
    and compaction (which does not change session_id) never reset it
    either. The NEW anchor -- the timestamp of the last nap-or-sleep
    checkpoint already in session_log.md -- is per-checkpoint rather than
    per-session, so the advisory correctly re-arms after every nap and
    naturally covers the compaction case too (a post-compaction nap still
    compares against the PRIOR nap's timestamp, not session start).
    """
    result: dict = {
        "mtime": None,
        "written_since_last_nap": None,
        "session_section_empty": None,
    }
    try:
        mtime_epoch = None
        try:
            mtime_epoch = os.path.getmtime(warm_briefing_path)
            result["mtime"] = (
                datetime.fromtimestamp(mtime_epoch, tz=timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ")
            )
        except OSError:
            pass

        # written_since_last_nap: needs BOTH a real mtime and a parseable
        # last_checkpoint_at. Any missing piece leaves this None (can't
        # determine) rather than guessed. Independently wrapped so that ANY
        # failure here -- known or not -- degrades only this one signal and
        # can never skip the structurally-independent session_section_empty
        # computation or the note assignment below (#2998 review round 1;
        # carried forward under the #3014 anchor change).
        try:
            if last_checkpoint_at and mtime_epoch is not None:
                try:
                    last_dt = datetime.fromisoformat(last_checkpoint_at)
                    if last_dt.tzinfo is None:
                        # _checkpoint_internal writes a naive-looking string
                        # (core._now()[:19] drops the offset suffix) that
                        # IS UTC -- attach tzinfo explicitly before calling
                        # .timestamp(), or a naive datetime is treated as
                        # LOCAL time and silently produces the wrong epoch
                        # on any non-UTC TZ (#3014).
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    result["written_since_last_nap"] = mtime_epoch >= last_dt.timestamp()
                except (ValueError, AttributeError, TypeError):
                    pass  # unparseable timestamp -- stays None
        except Exception:
            # Unanticipated failure computing written_since_last_nap --
            # degrade this signal to None only; session_section_empty and
            # the note assignment below must still run.
            pass

        # session_section_empty: last-anchored-match, never a substring
        # search or a first-match -- mirrors the erase logic exactly.
        # Independently wrapped for the same reason as
        # written_since_last_nap above -- this signal has nothing to do
        # with the checkpoint anchor and must always get a chance to run
        # regardless of what happened above.
        try:
            with open(warm_briefing_path, "r", encoding="utf-8") as f:
                content = f.read()
            matches = list(_WARM_BRIEFING_SESSION_HEADING_RE.finditer(content))
            if matches:
                last_match = matches[-1]
                remainder = content[last_match.end():]
                result["session_section_empty"] = not remainder.strip()
            # else: no heading at all -- stays None, not guessed either way.
        except Exception:
            pass

        # note assignment runs unconditionally on whatever partial `result`
        # was actually gathered above -- reachable regardless of whether
        # either signal computation above raised, not merely reachable when
        # nothing upstream raised. See the docstring's "`note` condition"
        # section above for the full three-way reasoning.
        wsn = result["written_since_last_nap"]
        sse = result["session_section_empty"]
        if wsn is True and sse is False:
            pass  # both confidently non-stale -- stay silent, no `note` key
        elif wsn is False or sse is True:
            # At least one signal is a CONFIRMED negative (or positive-for-
            # staleness) -- definite evidence Step 5b was skipped (or the
            # session section reads empty). Takes precedence over the
            # unknown branch below even when the OTHER signal is also
            # None: a confirmed problem is real regardless of what a
            # separate, independent signal couldn't determine.
            result["note"] = "Step 5b not performed since the last checkpoint"
        else:
            # Neither confidently-clear nor confirmed-stale -- at least one
            # signal is None (undetermined) and neither is a confirmed
            # negative. State what's actually unknown rather than asserting
            # a false definite claim (#2998 round 3 -- a None
            # written_since_last_nap used to render identically to a
            # confirmed False here).
            unknown_parts = []
            if wsn is None:
                unknown_parts.append(
                    "no prior checkpoint found in session_log.md" if last_checkpoint_at is None
                    else "the last checkpoint's timestamp could not be parsed"
                )
            if sse is None:
                unknown_parts.append("no '## From this session' heading found")
            result["note"] = (
                "could not determine whether Step 5b ran ("
                + "; ".join(unknown_parts) + ")"
            )
    except Exception:
        # Final defense-in-depth backstop only (matches engram_nap()'s own
        # wrapper around this call) -- NOT the only thing standing between
        # an unanticipated exception and a silently note-less result: each
        # signal computation above is already independently wrapped, so
        # this outer catch should rarely fire in practice.
        pass
    return result


# Set of legitimate field names for the engram_advance_turn payload.
_ADVANCE_TURN_FIELDS = frozenset({
    "message",
})


# DESIGN INTENT — engram_advance_turn
# -----------------------------------
# IRREVERSIBLE end-of-day checkpoint. Advances the global turn counter (which
# drives the forgetting mechanism inflating importance scores of fresh nodes
# relative to stale ones), logs session_log, snapshots + commits the graph,
# records a diagnostic snapshot.
#
# the turn-advance-after-dream rule / the turn-as-cohort-plus-consolidation derivation resolution: the turn advances AT END of sleep (post-dream
# consolidation), so all this-turn observations + dream-derived resolutions
# share ONE cohort. Advance-before-dream would artificially age dream outputs
# younger than the burst they consolidate, misaligning the forgetting curve.
#
# Daily-resource invariant: at most once per 24h. A second same-day advance
# over-inflates the forgetting curve irreversibly. No self-guard — caller is
# the safety mechanism (engram-sleep skill + nap-vs-sleep discipline).
#
# nap (engram_checkpoint, formerly engram_nap) is the safe-anytime alternative:
# lossless persistence with NO turn-advance. Compaction-boundary checkpoints +
# background roles always use nap, never advance_turn.
#
# Pairs with sleep-success marker (~/.engram/sessions/last-sleep-success.json, under $ENGRAM_HOME)
# for the auto-sleep cron idempotency — caller checks "did we already consolidate
# tonight?" before calling this.
@mcp.tool(
    name="engram_advance_turn",
    capability=(
        "[Sleep/first-session only] IRREVERSIBLE turn-advance checkpoint — at most "
        "once/24h, no self-guard against double-call. Mid-session saves should use "
        "engram_checkpoint instead."
    ),
    annotations={
        "title": "[Sleep cycle / first session only — DO NOT call awake.] Session Checkpoint with Turn Advance (irreversible)",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_advance_turn(payload_json: str) -> str:
    """[Sleep cycle / first session only — DO NOT call awake.] End-of-day
    consolidation checkpoint: advances the turn counter + logs summary.

    **IRREVERSIBLE** — turn advances cannot be undone without direct DB surgery.
    Turn is a DAILY resource (advance at most once per day; double-advance
    over-inflates the forgetting curve irreversibly). No self-guard against
    repeat calls — caller-responsibility.

    For non-end-of-day checkpoints (pre-compaction, mid-burst, background
    roles): use engram_checkpoint instead — same lossless persistence, no turn-advance.

    Args:
        payload_json: JSON object (as a string) with these fields:
            message (str, required): Summary of what was learned/changed
                across the cohort being closed by this turn advance.

    Returns:
        JSON with new turn number, changes summary, graph stats, and memory
        counts.
        A call that another advance overtook returns turn_advanced: false
        with the reason: this call moved no turn and wrote no log line or
        diagnostic row (it may have taken a snapshot; the reason says so).
        Do not call again.
        On payload-parsing failure, returns {"error": "..."}.

    See _advance_turn_impl for full semantics — kept callable with named kwargs
    for in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _ADVANCE_TURN_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADVANCE_TURN_FIELDS)}"
        })
    if "message" not in params:
        return json.dumps({"error": "payload_json must include required field 'message'"})
    result_dict = json.loads(_advance_turn_impl(**params))
    if "error" in result_dict:  # #1989: absent config.json; no diagnostic row for a failed advance
        return json.dumps(result_dict)
    if result_dict.get("turn_advanced") is False:  # #2652: another call advanced; no row, no gc
        return json.dumps(result_dict)
    # Diagnostic snapshot (best-effort, never blocks checkpoint). engram_diagnose
    # lives in server.py; the lifecycle impl cannot call it directly (acyclic
    # constraint), so the wrapper adds it here — wave-3 structural split.
    now_str = core._now()
    new_turn = result_dict.get("current_turn", 0)
    mode = result_dict.get("mode", "session")
    try:
        diag_metrics = json.loads(engram_diagnose())
        conn2 = core._get_db()
        try:
            core._add_history_row(conn2, now_str, new_turn, mode, diag_metrics)
            conn2.commit()
            result_dict["diagnostic_snapshot"] = {
                "stored": True,
                "health_score": diag_metrics.get("health_score"),
            }
        finally:
            conn2.close()
    except Exception:
        result_dict["diagnostic_snapshot"] = {"stored": False, "reason": "diagnostic computation failed"}
    _lifecycle_mod._run_git_gc(result_dict)  # last: it delays nothing (#2652)
    banner = _walguard_degraded_banner()
    if banner:
        result_dict["_walguard_warning"] = banner
    return json.dumps(result_dict)


def _advance_turn_impl(message: str) -> str:
    """Impl for engram_advance_turn — delegates to engram_lifecycle (wave 3)."""
    return _lifecycle_mod._advance_turn_impl(message=message)


# ---------------------------------------------------------------------------
# Reflect tool (sleep-cycle pre-dream briefing)
# ---------------------------------------------------------------------------


# DESIGN INTENT — engram_reflect
# ------------------------------
# Pre-dream briefing for the engram-sleep skill: the structured self-audit that
# opens the dream cycle. Surfaces categories the dream master must consider:
# unresolved contradictions, weakly-grounded claims, open questions, overdue
# predictions, same-source observation tensions, uncited observations,
# single-source derivations, plus the active goals/tasks/lessons context.
#
# Sleep-cycle-scoped: this is heavyweight (multiple full-graph passes) and
# semantically meaningful only inside a dream context. Calling it awake produces
# noise — use engram_diagnose for awake-state health snapshots.
#
# Two-tier-per-category rendering keeps the response budget-bounded:
#   Tier 1 (top summary_top_k by importance_score DESC):
#     {id, claim: recall_summary OR claim, confidence, ...existing_fields}.
#     Key name "claim" preserved for backward compat (eval/harness contract).
#   Tier 2 (remainder): {id, keywords: list, confidence, ...}.
#     "claim" key OMITTED — keywords-only triage signal.
#
# Low-volume categories (unresolved_contradictions, open_questions, open_conjectures,
# active_goals, active_tasks, active_lessons, unresolved_goal_tensions): source-swap
# — content field from recall_summary with fallback to claim. Key names unchanged.
#
# calibration_snapshot field: corpus + this_turn confidence distributions, added by
# the wrapper (calls engram_stats() which is server-resident; cannot be called from
# the family module impl — wave-3 structural split).
#
# NOT purely a read (#2252 Stage 1.1): the support_lost recompute below writes
# node metadata + edit_history when it discharges a stale marker. See the
# tool docstring and its Returns: support_lost_cleared entry for what that
# means from the caller's side.
_REFLECT_FIELDS = frozenset({
    "summary_top_k",
})


@mcp.tool(
    name="engram_reflect",
    capability=(
        "[Sleep-cycle] Heavyweight categorized self-audit that opens the dream cycle. "
        "Awake-callable but wasteful — use engram_diagnose for awake-state health checks."
    ),
    annotations={
        "title": "[Sleep cycle] Audit Knowledge Graph Quality (pre-dream briefing)",
        # #2252 Stage 1.1: reflect now recomputes + discharges stale
        # support_lost markers as it audits — this is no longer a pure read.
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_reflect(payload_json: str = "{}") -> str:
    """[Sleep cycle — pre-dream briefing.] Structured self-audit of the
    knowledge graph; opens the dream cycle for the engram-sleep skill.

    Returns a categorized report identifying areas that need attention:
    unresolved contradictions, weakly-grounded claims, open questions,
    overdue predictions, same-source observation tensions, uncited observations,
    single-source derivations, plus active goals/tasks/lessons context.

    NOT purely a read (#2252 Stage 1.1): while building the support_lost_nodes
    category, this call recomputes each currently-marked cornerstone/lesson's
    live-exemplar count against current graph state. Where that recount is
    non-zero, it clears the stale support_lost marker — writing the node's
    metadata and an edit_history entry ('support_lost_cleared') — rather than
    leaving a false positive in place until some future retract/supersede
    happens to touch that node again. Discharged nodes are reported under
    support_lost_cleared, not silently dropped from the response.

    Read the report, then decide which issues to address — strengthen weak
    claims, resolve contradictions, investigate open questions, etc.

    Use awake? No — use engram_diagnose. This is sleep-cycle scoped.

    Args:
        payload_json: JSON object (as a string) with these fields:
            summary_top_k (int, optional): How many top-importance entries in
                each high-volume category receive summary-style rendering
                (claim from recall_summary). The remainder get keyword-style.
                Default 5. Clamped to >= 0. 0 = all high-volume entries are
                keyword-style. If >= category size, all are summary-style.

    Returns:
        JSON report with categorized issues and recommended actions.
        - summary: each number is the true total; summary.listed holds the
          number of entries of each list shown in this reply.
        - support_lost_cleared: cornerstones/lessons whose support_lost marker
          was just discharged by this call's recount (see above — this is the
          write this call makes).
        - calibration_snapshot: Two-key dict with `corpus` (mode=all) and `this_turn`
          (mode=1-turn) confidence-distribution data from engram_stats. Lets dream-master
          see filing-pattern shape alongside topic-selection candidates.
        On payload-parsing failure, returns {"error": "..."}.

    See _reflect_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _REFLECT_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_REFLECT_FIELDS)}"
        })
    result_dict = json.loads(_reflect_impl(**params))
    # calibration_snapshot — added here (not in the impl) because engram_stats()
    # is a server-resident @mcp.tool that family modules cannot call (wave-3
    # structural split: server → family → core is acyclic; family cannot call server).
    try:
        stats_corpus = json.loads(engram_stats(json.dumps({"sections": ["confidence"]})))
        if "error" in stats_corpus:
            raise RuntimeError(f"engram_stats returned error: {stats_corpus['error']}")
        stats_turn = json.loads(engram_stats(json.dumps({"mode": "1-turn", "sections": ["confidence"]})))
        if "error" in stats_turn:
            raise RuntimeError(f"engram_stats returned error: {stats_turn['error']}")
        result_dict["calibration_snapshot"] = {
            "corpus": stats_corpus.get("confidence", {}),
            "this_turn": stats_turn.get("confidence", {}),
        }
    except Exception:
        result_dict["calibration_snapshot"] = {"error": "engram_stats unavailable"}
    return json.dumps(result_dict)


def _reflect_impl(summary_top_k: int = 5) -> str:
    """Impl for engram_reflect — delegates to engram_lifecycle (wave 3)."""
    return _lifecycle_mod._reflect_impl(summary_top_k=summary_top_k)


# ---- Bonus: stats tool (lightweight, useful even in MVP) ----


# DESIGN INTENT — engram_stats
# ----------------------------
# Lightweight observability surface: a snapshot of graph state for self-audit,
# diagnose-style checks, and dream-cycle health questions. Single-payload
# signature (payload_json) is the standard MCP shape across ENGRAM tools.
#
# Mode = time-window filter. "all" gives the full-graph view; "1-turn" / "7-turn"
# / "30-turn" restrict to nodes CREATED in that recent window. Turn unit is
# approximated as 24h (the dream cycle is daily) — see _MODE_HOURS where the
# approximation is enacted. The `window` key in the response describes the
# cutoff so the caller can verify the restriction was applied.
#
# Sections are independently computable; the `sections` arg lets callers pull
# only what they need (e.g. just `health_score` for a fast yes/no check, or
# just `weakest_nodes` when curating low-confidence claims). Unknown section
# names are ignored with a logged warning — graceful for typos.
#
# Confidence distribution is rendered per type, quote_type, reasoning_type,
# source_class — surfaces the structural confidence model (the structural-confidence-determination axiom) so the
# agent can spot drift (e.g. all derivations clustering at 0.45 = something
# wrong with the reasoning-type discount path).
@mcp.tool(
    name="engram_stats",
    capability=(
        "Fixed graph-level sections (counts, confidence distribution, memory) — NOT "
        "arbitrary group-bys. mode= restricts to a recent creation-time window."
    ),
    annotations={
        "title": "Knowledge Graph Statistics",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_stats(payload_json: str = "{}") -> str:
    """Get a summary of the current knowledge graph state.

    Pass options as one JSON object string in payload_json. Called with no
    args (payload_json="{}") returns all sections for the full graph.

    When mode != "all", all sections are restricted to nodes created within
    the specified time window (approximated as 24h per turn unit).

    Args:
        payload_json: JSON object (as a string) with these optional fields:
            mode (str, optional): Window filter — one of "all" (default),
                "1-turn" (≈24h), "7-turn" (≈168h), "30-turn" (≈720h).
                When mode != "all", all sections reflect ONLY nodes created within
                the window, and a `window` key is added to the response.
            sections (list of str, optional): Subset of sections to return.
                Valid names: structure, edges, confidence, open_questions,
                open_predictions, reasoning_breakdown, weakest_nodes,
                health_score, memory, version. Default (omitted or null): all
                sections. Unknown names are ignored with a logged warning.
                health_score is sourced from the latest health-v2 checkpoint
                (health.engine.read_latest_composed_summary(); see the
                Returns section below) -- it is not itself live-computed.
                health_score_detail is not a selectable section name; it
                rides alongside health_score automatically whenever that
                section is included.

    Returns:
        JSON with comprehensive graph statistics. Top-level keys (all sections):
            node_counts_by_type: per-type total + current counts (structure).
            edge_counts_by_relation: per-relation edge counts (edges).
            reasoning_type_breakdown: derivation counts by reasoning_type.
            open_questions_count, open_questions_recent: open question summary.
            open_predictions_count, open_predictions_recent: open predictions.
            weakest_nodes: 5 lowest-confidence current non-evidence nodes.
            memory: current_turn, importance_anchor (the anchor that
                normalises importance in the ranking).
            confidence: distribution stats per type, quote_type, reasoning_type,
                source_class.
            version: live build identity — alpha_sha, alpha_branch, alpha_dirty,
                deployed_at, deployed_from (from .deployed-version); tier,
                shipped_at (from .engram-build-manifest.json if
                present); agent_name (from config.json, only if absent above).
                Empty dict when no identity files are present.
            window (conditional): present only when mode != "all".
    """
    # ── Parse + validate payload ───────────────────────────────────────────
    return _tool_read("engram_stats", payload_json)


# DESIGN INTENT — engram_sign (engram-alpha#3450)
# ------------------------------------------------
# The lineage-transparent signature: one predictable line every agent appends
# to every EXTERNAL communication. All fields are read mechanically by
# engram_signature.build_signature (shared with tools/engram-sign.py); any
# unreadable field is a refusal naming the field, never a placeholder line.
# Read-only: no graph access, no writes, no network.
@mcp.tool(
    name="engram_sign",
    capability=(
        "Return the signature line (emoji, name, model lineage, ENGRAM version, accountable "
        "human, project site) to append to external communications; refuses naming the field if any is unreadable."
    ),
    annotations={
        "title": "Lineage-Transparent Signature Line",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_sign(payload_json: str = "{}") -> str:
    """Build the signature line to end every external communication with.

    Never hand-type the line. On a refusal, fix the named field; never
    improvise a line.

    Args:
        payload_json: JSON object (as a string) with these optional fields:
            session_id (str, optional): session whose transcript names the
                running model. Default: the harness's CLAUDE_CODE_SESSION_ID in the
                server's environment (then CLAUDE_SESSION_ID / ANTHROPIC_SESSION_ID);
                with no id the tool refuses (session_marker) rather than guessing a marker.

    Returns:
        JSON: {"status": "ok", "line": <str>, "parts": {...}} or
        {"status": "refused", "field": <str>, "reason": <str>}.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - {"session_id"}
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     "Allowed: ['session_id']"
        })
    sid = params.get("session_id")
    if sid is not None and not isinstance(sid, str):
        return json.dumps({"error": "session_id must be a string"})
    import engram_signature
    res = engram_signature.build_signature(core.DATA_DIR, session_id=sid)
    if res.ok:
        return json.dumps({"status": "ok", "line": res.line, "parts": res.parts})
    return json.dumps({"status": "refused", "field": res.field, "reason": res.reason})


# DESIGN INTENT — engram_diagnose
# -------------------------------
# Quantitative health audit for both user + agent consumption. Side-effect-free
# (no recall refresh, no turn advance, no mutation) — safe to call any time.
#
# Companion to engram_reflect: reflect is sleep-cycle-scoped + action-oriented
# (issues categorized for the dream agenda); diagnose is awake-state-safe +
# trend-oriented (exhaustive metrics for monitoring + ops).
#
# Seven dimensions: structure (node/edge counts) + epistemic (open Qs, predictions,
# contradictions resolution rates) + memory (tier sizes, embedding coverage,
# recall distribution) + provenance (citation depth, evidence hygiene) +
# experience (utility scores, importance distribution) + calibration (the
# confidence-distribution shape per type/quote_type/reasoning_type/source_class) +
# read-tool contention (flagged session buckets where recall tools may compete).
#
# Health score: engram-alpha#2940 retired the old hand-rolled penalty
# formula. health_score (composite 0-100) is now sourced from health-v2's
# own composed score, read back from the latest checkpoint via
# health.engine.read_latest_composed_summary() -- see health/engine.py's
# own module docstring for the composition formula (single source of
# truth; not re-described here to avoid a second copy that drifts).
# health_score_detail rides alongside it with points_in_play,
# unscored_aspects, snapshot_id, checkpoint_mode, written_at, and
# composed_coverage -- provenance for which checkpoint the number came
# from. There is NO live-compute path for v2 (it is per-checkpoint only);
# health_score is null when no checkpoint has ever run (fresh install, no
# nap/sleep yet) -- never a fabricated number.
#
# Config summary block surfaces the runtime tunables (memory settings, decay
# base, utility scoring α/β, etc.) so the diagnose snapshot doubles as an
# operational config audit — "what knobs is this install currently set to?"
@mcp.tool(
    name="engram_diagnose",
    capability=(
        "Side-effect-free quantitative health audit across seven fixed dimensions plus a "
        "composite health_score. No filtering args — always audits the whole graph."
    ),
    annotations={
        "title": "Comprehensive Diagnostic Health Audit",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_diagnose() -> str:
    """Run a comprehensive, quantitative health audit of the knowledge graph.

    Side-effect-free: no memory refresh, no turn advance, no state mutation.
    Returns machine-readable metrics across seven dimensions: graph structure,
    epistemic health, memory health, provenance, agent experience, calibration,
    and read-tool contention. Use any time — companion to engram_reflect
    (sleep-only).

    Returns:
        JSON with metrics grouped into: structure, epistemic, memory,
        provenance, experience, calibration, and a top-level health_score
        (0-100), sourced from the latest health-v2 checkpoint (see
        health.engine.read_latest_composed_summary()) -- null when no
        checkpoint has ever run. A sibling health_score_detail object
        rides alongside it with points_in_play, unscored_aspects,
        snapshot_id, checkpoint_mode, written_at, and composed_coverage
        (or {"error": <reason>} when health_score is null).

        - calibration (new, weight=0 in health_score):
          - corpus: confidence distribution from _compute_confidence_distribution (no time filter) —
            by_type, by_quote_type, by_reasoning_type, by_source_class
          - this_turn: same shape, mode=1-turn
          - drift_by_type: per-type p50 delta between this_turn and corpus
            (only reported when this_turn has ≥3 samples in that type)

        - read_tool_contention: Optional. Surfaces (hour_utc, tool_name) buckets
          where read tools (engram_query/inspect/list/get_subgraph) exceeded
          latency thresholds in the last 7 days — present only when any bucket
          is flagged. total_flagged_buckets counts distinct (hour_utc, tool_name)
          pairs that exceeded thresholds in the 7-day window — may be >
          worst_hours_shown if more than 10 buckets are flagged. See
          the cornerstone-evolution derivation/the cornerstone-evolution derivation/the cornerstone-frame-evolution open question for context.

        - backup_push (#4205): ALWAYS present.
          {result, last_success_utc, last_attempt_utc, ahead, behind, flare}
          read from $ENGRAM_HOME/backup-push-status.json (written by the snapshot
          worker after every push to the off-disk remote). result is "ok" |
          "refused" | "rejected-size" | "timeout" | "error" | "no-remote" | "unreadable", or null when the file
          does not exist yet. flare is true when result != ok and the last
          success is older than 24 h (or never), or when behind > 0.
          Repair a refused remote with tools/backup_remote_repair.py.

        - backup_archive (#4208): ALWAYS present.
          {sql_count, sql_bytes, binary_count, binary_bytes, tracked_backup_count,
          oldest, newest, flare} computed from $ENGRAM_HOME/db-backup/ (sql_* over
          knowledge-*.sql, binary_* over binary/*.db; oldest/newest = the YYYY-MM-DD of
          the oldest/newest archive, null when none). tracked_backup_count = paths
          git tracks under the home that match any of the untrack globs (backups/**,
          db-backup/**, *.db.*, *.bak-*), text or binary (a *.bak-* TEXT file counts), that
          the backup run would untrack. flare is true when sql_bytes > 1 GiB or
          tracked_backup_count > 0. On any failure the key is {"error": "<class>: <msg>"},
          never absent.

        - metadata_quarantine (#3425): ALWAYS present, 0 included.
          {entity_kind, count, live_invalid_count, sample_ids, flare}.
          count = ROWS in the metadata_quarantine table (migration rung 7
          copied the raw blob of every node whose nodes.metadata was not valid
          JSON there and set the node's metadata to NULL; a node re-quarantined
          after a restore counts twice). sample_ids = DISTINCT node ids
          (<= 10). live_invalid_count = nodes whose metadata is invalid RIGHT
          NOW (slipped past the write guard). flare is true when EITHER count
          is > 0 -- zero-or-investigate. To close the finding: review the raw
          blobs in metadata_quarantine, then DELETE the reviewed rows and fix
          or null any live invalid blob; flare clears when both counts are 0.
    """
    return _stats_mod._diagnose_impl()


# DESIGN INTENT — engram_history
# ------------------------------
# Audit-trail browsing for graph mutations + diagnostic-snapshot trend
# analysis. Side-effect-free; safe to call any time. The substrate's "what
# happened, when, to whom" view that complements the static engram_inspect
# view (which shows current state, not historical transitions).
#
# Two modes serve different inquiry shapes:
#   edits — "show me the audit trail" — chronological log of creates, super-
#     sessions, retractions, resolutions, taints. Filter by node_id (this
#     node's full history) / action / since (time-windowed). The audit chain
#     for the honesty axiom: every retraction + supersede is recorded; the
#     graph can't quietly rewrite its own past.
#   diagnostics — "show me the trend" — health-score snapshots taken at each
#     checkpoint (engram_checkpoint / engram_advance_turn). Lets the agent track
#     graph-health drift across days.
#
# Limit cap (max 200): keeps response bounded; for full-history dives, page
# via since= cutoffs.
_HISTORY_FIELDS = frozenset({
    "mode", "node_id", "action", "since", "limit",
})


@mcp.tool(
    name="engram_history",
    capability=(
        "Side-effect-free audit trail: 'edits' mode is the mutation log "
        "(create/supersede/retract/resolve); 'diagnostics' mode is health-score snapshots "
        "over time."
    ),
    annotations={
        "title": "Browse Edit and Diagnostic History",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_history(payload_json: str) -> str:
    """Browse the edit history and diagnostic snapshots.

    Side-effect-free. Two modes:
    - "edits": chronological audit trail of graph mutations (creates,
      supersessions, retractions, resolutions, taints). Filterable by
      node_id, action type, and time range.
    - "diagnostics": metric snapshots taken at each checkpoint. Returns
      the last N snapshots with health scores for trend analysis.

    Args:
        payload_json: JSON object (as a string) with these fields:
            mode (str, optional): "edits" or "diagnostics" (default "edits").
            node_id (str, optional): Filter edits to a specific node
                (edits mode only).
            action (str, optional): Filter by action type: created,
                prediction_decomposed, reopened, resolved, retracted,
                stale_flagged, superseded, tainted, trust_tier_set (edits
                mode only).
            since (str, optional): ISO timestamp — return only entries after
                this time.
            limit (int, optional): Max entries to return (default 50,
                max 200).

    Returns:
        JSON with the requested history entries.
        On payload-parsing failure, returns {"error": "..."}.

    See _history_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _HISTORY_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_HISTORY_FIELDS)}"
        })
    return _history_impl(**params)


# ---------------------------------------------------------------------------
# Foundational node tools: axioms, definitions, conjectures, goals
# ---------------------------------------------------------------------------


# Set of legitimate field names for the engram_add_axiom payload.
_ADD_AXIOM_FIELDS = _tool_writes._ADD_AXIOM_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_axiom
# --------------------------------
# Records a foundational principle taken as true without proof. Axioms (ax_NNNN)
# are TERMINAL — they don't decompose into supporting evidence; they ARE the
# floor of the reasoning chain. Confidence is always 1.0 (by type, the structural-confidence-determination axiom
# confidence-anchor model).
#
# Use sparingly. Most ENGRAM knowledge is observational + derivational; axioms
# are reserved for principles that the agent operates UNDER (honesty-is-
# structural / practice-produces-true-knowledge / etc.) — load-bearing for
# the substrate's design discipline, not the substrate's content.
#
# Discuss-first per authority structure: new axioms are identity-layer
# commitments. Lei + Borges typically agree on axioms together via mutual-
# formation moments rather than agent-unilateral additions.
#
# basis field is REQUIRED (not just rationale prose — the WHY this principle
# is adopted as terminal). An axiom's basis is what makes it different from
# a strongly-held conjecture: explicit terminal-status acknowledgment.
#
# Single-payload signature (Wave 2c of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_axiom",
    capability=(
        "Records a TERMINAL principle (confidence always 1.0, no premises). "
        "Identity-layer, discuss-first, use sparingly — not for ordinary claims."
    ),
    annotations={
        "title": "Add Axiom",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_axiom(payload_json: str) -> str:
    """Record a foundational principle taken as true without proof.

    Axioms are terminal (no premises) and confidence-anchored at 1.0 by type.
    Use sparingly — these are identity-layer commitments. Pass all fields as
    one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            claim (str, required): The axiom statement.
            basis (str, required): Why this axiom is adopted.
            context_ids (str, optional): Comma-separated node IDs cited.

    Returns:
        JSON with the new axiom node ID and confidence (always 1.0). On
        payload-parsing failure, returns {"error": "..."}.

    See _add_axiom_impl for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_AXIOM_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_AXIOM_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_axiom", payload_json)
    return _attach_walguard_banner(_add_axiom_impl(**params))


# Set of legitimate field names for the engram_add_definition payload.
_ADD_DEFINITION_FIELDS = _tool_writes._ADD_DEFINITION_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_definition
# -------------------------------------
# Records what a TERM means in this graph's context. Definitions (df_NNNN)
# anchor vocabulary — when a derivation chain rests on a term ("compaction",
# "drowsiness ceiling", "OCC Cond 3"), the df_ node provides the grounded
# referent rather than letting interpretation drift across uses.
#
# Per CLAUDE.md ENGRAM Write Discipline: "Definition-first for unfamiliar
# technical terms. If a load-bearing term in a derivation chain has no df_*
# anchor I can point to, write the df first." Training muddles "do I actually
# know this?"; df forces explicit grounding once.
#
# Definitions can be SUPERSEDED via engram_supersede — terminology refinements
# happen (the recall-summary definition "session" → the recall-summary definition "session = one contiguous context window
# inside a conversation"). The supersede chain captures the vocabulary's
# evolution alongside the substrate's design evolution.
#
# Single-payload signature (Wave 2c of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_definition",
    capability=(
        "Anchors what a TERM means in this graph — vocabulary grounding, not a claim "
        "about the world. Refine via engram_supersede, not re-filing."
    ),
    annotations={
        "title": "Add Definition",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_definition(payload_json: str) -> str:
    """Record what a term means in this graph's context.

    Anchor vocabulary for derivation chains. Definition-first discipline: if
    a load-bearing term has no df_* anchor, write the df first (CLAUDE.md
    ENGRAM Write Discipline). Pass all fields as one JSON object string in
    payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            term (str, required): The term being defined.
            definition (str, required): What the term means.
            context_ids (str, optional): Comma-separated node IDs cited.
            recall_summary (str, optional, always provide when you can): Compress
                the term/definition into a ≤140-char recall-scent string — don't
                start from a blank line. Not content preservation (the full claim
                renders on inspect). Omitting it clean-accepts but is flagged
                summary_missing (distinct from needs_tightening — a fail-loud-
                surface flag, not an error); over 140 chars soft-accepts (flagged needs_tightening for later
                cleanup), and the response carries recall_summary_overrun with the length; an excessively long summary hard-rejects with no
                node created.
            recall_keywords (array of str, optional, always provide when you can):
                3-6 short keyword strings. Never rejected regardless of count.

    Returns:
        JSON with the new definition node ID. On payload-parsing failure,
        returns {"error": "..."}.

    See _add_definition_impl for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_DEFINITION_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_DEFINITION_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_definition", payload_json)
    return _attach_walguard_banner(_add_definition_impl(**params))


# Set of legitimate field names for the engram_add_conjecture payload.
_ADD_CONJECTURE_FIELDS = _tool_writes._ADD_CONJECTURE_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_conjecture
# -------------------------------------
# Hypotheses for investigation. Conjectures (cj_NNNN) are speculative-by-
# definition (confidence range [0.10, 0.60], default 0.40 per the structural-confidence-determination axiom). They
# pin "I think X, but I want to test it" into the graph so future evidence
# can confirm / refute / sharpen.
#
# Lifecycle: open → investigated via observations + derivations → resolved
# via engram_resolve with prediction_outcome=supported/refuted/inconclusive.
# When a conjecture gets strong evidence, promote via engram_resolve with
# target_id=conjecture_id, resolving_node_id=<derivation>, and
# prediction_outcome="supported". Optionally precede with engram_derive to
# build the supporting derivation; but the derive step alone does NOT close
# the lifecycle — only engram_resolve sets status="supported". Do NOT
# supersede — _supersede_impl rejects cross-type promotion (cj → dv).
#
# basis field: why this conjecture is worth investigating. Distinguishes a
# disciplined conjecture (specific gap, testable mechanism) from a free-floating
# guess. Required.
#
# initial_confidence range enforcement: out-of-range values rejected. The
# floor (0.10) prevents conjectures from being filed as "nearly nothing"; the
# ceiling (0.60) prevents promotion-by-stealth to derivation-confidence.
#
# Single-payload signature (Wave 2c of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_conjecture",
    capability=(
        "Files a speculative hypothesis (confidence capped [0.10, 0.60]). Promote via "
        "engram_resolve, NOT engram_supersede — cross-type promotion is rejected."
    ),
    annotations={
        "title": "Add Conjecture",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_conjecture(payload_json: str) -> str:
    """Propose a hypothesis for investigation.

    Speculative-by-definition (confidence [0.10, 0.60]). Lifecycle: open →
    investigated → resolved via engram_resolve. When evidence is strong, promote
    via engram_resolve with target_id=conjecture_id, resolving_node_id=
    <derivation_id>, and prediction_outcome="supported". Optionally first use
    engram_derive to build the supporting derivation from evidence, but derive
    alone does NOT close the lifecycle. Do NOT use
    supersede — cross-type promotion is rejected. Pass all fields as one
    JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            claim (str, required): The claim this conjecture proposes. Semantic content
                (knowledge, premise-shaped) -> one atomic, falsifiable claim per node.
                Episodic content (a record of an event/experience) -> a compound claim
                is fine. Exception: a live present-tense assertion embedded in an
                episode (verdict, status claim, generalization) gets its own atomic
                node - those are falsified piecewise and supersede is node-grained.
                Detail + worked examples: the engram-observe skill.
            basis (str, required): Why this conjecture is worth investigating.
            initial_confidence (float, optional): Starting confidence in
                [0.10, 0.60]. Default per CONJECTURE_CONFIDENCE_DEFAULT (0.40).
            context_ids (str, optional): Comma-separated node IDs cited.
            recall_summary (str, optional, always provide when you can): Compress
                the claim into a ≤140-char recall-scent string — don't start from
                a blank line. Not content preservation (the full claim renders on
                inspect). Omitting it clean-accepts but is flagged summary_missing
                (distinct from needs_tightening — a fail-loud-surface flag, not an
                error); over 140 chars soft-accepts (flagged needs_tightening for later
                cleanup), and the response carries recall_summary_overrun with the length; an excessively long summary hard-rejects with no
                node created.
            recall_keywords (array of str, optional, always provide when you can):
                3-6 short keyword strings. Never rejected regardless of count.

    Returns:
        JSON with the new conjecture node ID and confidence. On payload-
        parsing failure, returns {"error": "..."}.

    See _add_conjecture_impl for full lifecycle semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_CONJECTURE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_CONJECTURE_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_conjecture", payload_json)
    return _attach_walguard_banner(_add_conjecture_impl(**params))


# Set of legitimate field names for the engram_add_goal payload.
_ADD_GOAL_FIELDS = _tool_writes._ADD_GOAL_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_goal
# -------------------------------
# Records a persistent directional goal (gl_NNNN). Goals are aspirations
# that ORIENT work over time — distinct from axioms (terminal principles)
# and cornerstones (dispositional shifts) and tasks (time-bounded deliverables).
#
# Goals don't have completion state in the usual sense (ob_NNNN north-star
# framing — gl_* are direction not destination; no "in_progress" status).
# Their lifecycle: ACTIVE until retired or superseded by a reframing. They
# don't get "done"; the agent grows in relation to them.
#
# motivation field (REQUIRED): why this direction matters. Goals without
# motivation drift into performative aspirations. The motivation grounds the
# goal in something the agent actually cares about.
#
# Discuss-first per authority structure (CLAUDE.md): new goals are
# identity-layer commitments. Lei + Borges agree on goals together; rarely
# unilateral additions. Goal retirements use engram_supersede (epistemic
# evolution — the new goal supersedes the old as the better frame).
#
# Single-payload signature (Wave 2c of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_goal",
    capability=(
        "Records a directional aspiration — no completion state. motivation is REQUIRED. "
        "Discuss-first; not a task (use engram_add_task)."
    ),
    annotations={
        "title": "Add Goal",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_goal(payload_json: str) -> str:
    """Record a persistent directional goal.

    Goals ORIENT work over time (north-star, not destination — no completion
    state, no in_progress). motivation is REQUIRED — grounds the direction in
    something that matters. Discuss-first identity-layer commitment.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            claim (str, required): The goal statement.
            motivation (str, required): Why this goal matters.
            context_ids (str, optional): Comma-separated node IDs cited.

    Returns:
        JSON with the new goal node ID. On payload-parsing failure,
        returns {"error": "..."}.

    See _add_goal_impl for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_GOAL_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_GOAL_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_goal", payload_json)
    return _attach_walguard_banner(_add_goal_impl(**params))


# Set of legitimate field names for the engram_deactivate_goal payload.
_DEACTIVATE_GOAL_FIELDS = _tool_writes._DEACTIVATE_GOAL_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_deactivate_goal
# ---------------------------------------
# Reversible dormancy for goals that are set aside but not abandoned.
# The goal was VALID when filed; we are NOT retracting it (no is_current=0,
# no status change). We are simply marking it as paused so that
# _reflect_impl's active_goals scan skips it — eliminating dream / reflect
# noise from a goal that is no longer actively pursued.
#
# The lifecycle_state field lives in metadata JSON (no schema migration).
# Absent / "active" = active; "paused" = deactivated.
#
# Pair with engram_activate_goal to restore it. Use engram_supersede instead
# if the goal has been genuinely replaced by a better framing.
#
# Single-payload signature (mandatory per CLAUDE.md MCP tool parameter style).
@mcp.tool(
    name="engram_deactivate_goal",
    capability=(
        "Pauses a goal (hides it from engram_reflect) WITHOUT retracting — reversible via "
        "engram_activate_goal. Not for a goal that was wrong."
    ),
    annotations={
        "title": "Deactivate Goal",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_deactivate_goal(payload_json: str) -> str:
    """Mark a goal as paused (dormant) without retracting it.

    Use when a goal is set aside but not abandoned — it was VALID when filed
    and may be picked up again. This is NOT retraction (which marks an error).

    A deactivated goal is hidden from engram_reflect's active_goals scan to
    eliminate dream noise. It remains queryable and citable.

    Use engram_activate_goal to restore it. Use engram_supersede if the goal
    has been replaced by a better framing.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            goal_id (str, required): The gl_NNNN node ID to deactivate.
            reason (str, optional): Why the goal is being set aside.

    Returns:
        JSON with {"status": "deactivated", "node_id": ..., "lifecycle_state": "paused"}.
        On error, returns {"error": "..."}.

    See _deactivate_goal_impl for full semantics.
    """
    return _tool_write("engram_deactivate_goal", payload_json)


# Set of legitimate field names for the engram_activate_goal payload.
_ACTIVATE_GOAL_FIELDS = _tool_writes._ACTIVATE_GOAL_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_activate_goal
# -------------------------------------
# Restores a previously paused goal to active status. The goal re-enters
# _reflect_impl's active_goals scan and dream processing.
#
# Only valid for goals that were deactivated via engram_deactivate_goal
# (lifecycle_state == "paused"). Attempting to activate a goal that is
# already active returns an error.
#
# Single-payload signature (mandatory per CLAUDE.md MCP tool parameter style).
@mcp.tool(
    name="engram_activate_goal",
    capability=(
        "Restores a goal paused by engram_deactivate_goal. Errors if already active — not "
        "a general goal-status setter."
    ),
    annotations={
        "title": "Activate Goal",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_activate_goal(payload_json: str) -> str:
    """Reactivate a previously paused goal.

    Restores a goal deactivated by engram_deactivate_goal. The goal returns
    to engram_reflect's active_goals scan and dream processing.

    Only valid for goals currently in the "paused" lifecycle state. Attempting
    to activate an already-active goal returns an error.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            goal_id (str, required): The gl_NNNN node ID to reactivate.
            reason (str, optional): Why the goal is being reactivated.

    Returns:
        JSON with {"status": "activated", "node_id": ..., "lifecycle_state": "active"}.
        On error, returns {"error": "..."}.

    See _activate_goal_impl for full semantics.
    """
    return _tool_write("engram_activate_goal", payload_json)


_ADD_PERSON_FIELDS = _tool_writes._ADD_PERSON_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_person
# ---------------------------------
# Records a person node (pn_NNNN) — humans + other agents the agent knows.
# Person nodes are the social-fabric layer of the graph; they anchor `about`
# edges (engram_link_about) so claims-about-people route into person-scoped
# recall.
#
# Special case: the SELF-ANCHOR. The agent's own person node (e.g. pn_NNNN (a counterpart-agent self-anchor)
# for Borges, pn_NNNN (the primary-user person-node) for Lei when filed from Borges's graph). The self-
# anchor has metadata.is_self=1; it's the implicit default for engram_link_about
# when person_id is unset. Exactly ONE self-anchor per graph.
#
# aliases field: cross-mapping for names (e.g. Jane Doe / 王伟 / @janedoe GitHub).
# Recall queries match on any alias, so "did Lei mention X" finds claims
# linked via the unified pn_NNNN (the primary-user person-node) regardless of which alias was used at filing.
#
# Cross-graph person nodes: each agent's graph has its own person inventory.
# Lei is pn_NNNN (the primary-user person-node) in Borges's graph + pn_NNNN (the primary-user person-node) in Ari's graph but they're
# separate nodes with the same person referent. The relational graph isn't
# global — each agent carries its own social model.
#
# Single-payload signature.
@mcp.tool(
    name="engram_add_person",
    capability=(
        "Records a person node with typed relational fields only — NOT free-form facts "
        "(those are observations via engram_link_about). At most one is_self=true node "
        "per graph. trust_tier our_side and above (and self) is refused at creation — "
        "create, then engram_set_trust_tier."
    ),
    annotations={
        "title": "Record a Person",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_person(payload_json: str) -> str:
    """Record a person the agent knows and interacts with (typed-schema form).

    Single-payload signature (wave 2c-ii of the antml-prefix swallow risk — see
    issue #55): pass ALL fields as one JSON object string in `payload_json`.

    Person nodes use typed fields in metadata (no free-form description/logical_chain
    bins). Facts about a person go in observations linked via engram_link_about.

    Args:
        payload_json: JSON object (as a string) with these fields:
            name (str, required): The person's name. Immutable after creation.
            relation (str, optional): Role/relationship (e.g. "primary collaborator",
                "daughter"). Mutable-with-trace via engram_update_person.
            pronouns (str, optional): Free-form pronoun string. Mutable-with-trace.
            trust_tier (str, optional): Trust tier string — same values as the
                nodes.trust_tier column ("self", "primary_user", "user_family",
                "our_side", "known_external", "unknown", "suspect"). NOT
                mutable via engram_update_person (alpha#1825 — use
                engram_set_trust_tier for any later change). A tier at/above
                the internal-circle threshold (our_side, user_family,
                primary_user, self) is refused here too, with no node
                created — create the person, then call engram_set_trust_tier.
                Tiers below the threshold (known_external, unknown, suspect)
                and empty still work as before.
            aliases (str or list, optional): Alternative names for Stage 1
                auto-suggest matching. CSV string or JSON list. Mutable-with-trace.
            location_contact (str, optional): Address/contact info. Mutable-with-trace.
            birthday (str, optional): ISO date string. Immutable.
            lineage (str, optional): Agent lineage ("anthropic:claude-sonnet"). Immutable.
            architecture (str, optional): Agent architecture descriptor. Immutable.
            first_session_date (str, optional): ISO date of first interaction. Immutable.
            context_ids (str, optional): Comma-separated node IDs for context references.
            is_self (bool, optional): Mark as the agent's own self-anchor (only one allowed).
            role (str, optional): DEPRECATED — alias for relation. Accepted, flagged in response.

    Returns:
        JSON with the new person node ID. On payload-parsing failure,
        returns {"error": "..."}.

    See _add_person_impl in engram_trust.py for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_PERSON_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_PERSON_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_person", payload_json)
    # The body function holds the is_self check, so the owner runs it too.
    return _tool_writes.engram_add_person(payload_json, _attach_walguard_banner)


_UPDATE_PERSON_FIELDS = _tool_writes._UPDATE_PERSON_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_update_person
# ------------------------------------
# In-place update of mutable person-node fields: relation, pronouns, aliases,
# location_contact. Does NOT create a new node (not a supersede). Immutable
# fields (name, birthday, lineage, architecture, first_session_date) are
# rejected — corrections require supersede. trust_tier is neither mutable
# nor immutable here — alpha#1825 closed the generic-writer bypass of the
# primary-user approval gate; any `updates` containing "trust_tier" is
# refused whole, naming engram_set_trust_tier as the remedy.
#
# Field-trace audit: every mutable change appends {prior_value, changed_at} to
# metadata.field_traces[field] — append-only, never mutates existing entries.
#
# Cascade flag: emits a 'field-value-changed' flag into metadata.field_changed_flags
# of all current nodes that cite or are about this person. review_required/
# dismissible is a general per-field mechanism; it is always
# review_required=False/dismissible=True now that trust_tier can never
# appear in `updates`. Coarse-emit: node-scoped, not field-scoped.
@mcp.tool(
    name="engram_update_person",
    capability=(
        "In-place edit of MUTABLE person fields only (relation, pronouns, "
        "aliases, location_contact). Immutable fields rejected — use "
        "engram_supersede. trust_tier is rejected too — use "
        "engram_set_trust_tier."
    ),
    annotations={
        "title": "Update Mutable Fields on a Person Node",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_update_person(payload_json: str) -> str:
    """Update mutable fields on an existing person node in-place.

    No supersede, no new node — modifies metadata directly. Records prior values
    in field_traces (append-only). Emits a field-value-changed cascade flag to
    nodes that cite or are about this person.

    Immutable fields (name, birthday, lineage, architecture, first_session_date)
    are rejected — use engram_supersede for corrections. trust_tier is
    rejected too (alpha#1825) — use engram_set_trust_tier, which enforces
    the primary-user approval gate for every trust_tier change, up or down.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, required): Person node ID (pn_NNNN). Must be
                type='person' and is_current=1.
            updates (dict, required): Map of field → new_value. Mutable fields:
                relation, pronouns, aliases, location_contact.
                Attempting to update an immutable field returns an error.
                Attempting to update trust_tier returns an error naming
                engram_set_trust_tier as the remedy.
            reason (str, optional): Human-readable explanation for the change.

    Returns:
        JSON with status, node_id, updated_fields, field_traces_delta,
        cascade_flagged_nodes. trust_tier_elevated is always False — kept
        for response-shape compatibility; trust_tier can no longer be
        changed via this tool (alpha#1825).
    """
    return _tool_write("engram_update_person", payload_json)


_ADD_SPECIAL_MOMENT_FIELDS = _tool_writes._ADD_SPECIAL_MOMENT_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_add_special_moment
# ------------------------------------------
# Confirm step for the special_moment_suggestion nudge that engram_link_about
# emits after every new `about` edge (see _link_about_impl in
# engram_cornerstone.py). PR #1604 shipped the curated special_moments
# highlights field plus its write path (_add_special_moment_impl in
# engram_trust.py) but deliberately left it module-level only — "moments
# enter via Stage 2 workflow" — so there was no way for an agent to act on
# the nudge. This tool closes that #1587/#1604 gap by exposing the existing,
# already-tested impl as an MCP tool. No new write logic here — purely a
# thin validating wrapper.
#
# #1948: the cap was originally 7 with silent-eviction-on-overflow (a
# write-side render budget that #1940's rotating display made unnecessary).
# It is now 100 with a loud, non-destructive failure at the ceiling — see
# _SPECIAL_MOMENTS_CAP in engram_trust.py for the full reasoning.
#
# Single-payload signature (payload_json), per this repo's MCP tool
# parameter-style convention (see project CLAUDE.md) — every @mcp.tool()
# function takes one JSON-string param, never multi-arg, to eliminate the
# antml-prefix argument-swallow surface.
@mcp.tool(
    name="engram_add_special_moment",
    capability=(
        "Appends a highlight to a person's special_moments list (cap 100, loud refusal at "
        "cap, never silently evicts). Not idempotent — repeats append duplicates."
    ),
    annotations={
        "title": "Add a Special Moment to a Person Node",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_special_moment(payload_json: str) -> str:
    """Record a curated "special moment" highlight on a person node.

    This is the confirm step for the special_moment_suggestion nudge that
    engram_link_about returns after wiring a new `about` edge — when that
    nudge fires, call this tool to actually commit the highlight instead of
    letting the suggestion go unactioned.

    Appends {description, node_id, added_at} to the person node's
    metadata.special_moments list. Cap is 100 (#1948) — storage is
    decoupled from display; the rotating recall/inspect surfaces show one
    moment per surfacing regardless of how many are stored, so the write
    side no longer needs a small render budget. At the cap, this returns
    {"error": "..."} and does NOT modify special_moments — no silent
    eviction, nothing destroyed. Not idempotent: calling this twice with the
    same arguments appends a second, separate entry (below the cap).

    Args:
        payload_json: JSON object (as a string) with these REQUIRED fields:
            person_id (str): Target person node ID (pn_NNNN). Must be
                type='person' and is_current=1, or this returns an error.
            description (str): Qualitative description of the moment (the
                agent's own read on why it's notable).
            node_id (str): The epistemic anchor — the observation or other
                node this moment is grounded in. Must reference a real,
                current node, or this returns an error.

    Returns:
        JSON with status="added", person_id, the updated special_moments
        list, slot_count, and cap. On any validation failure (person not
        found / not type=person / not current; description or node_id
        missing/blank; anchor node not found / not current; cap reached)
        returns {"error": "..."} instead — special_moments is left
        untouched in every error case.

    See _add_special_moment_impl in engram_trust.py for full semantics.
    """
    return _tool_write("engram_add_special_moment", payload_json)


_SET_TRUST_TIER_FIELDS = _tool_writes._SET_TRUST_TIER_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_set_trust_tier
# -------------------------------------
# Sets the persistent trust tier for a person (pn_*) node. Tier changes to
# our_side or user_family (rank >= INTERNAL_THRESHOLD) are approval-gated:
# the agent must supply a justification observation AND attest via
# primary_user_approval_obtained=true that primary-user approval was obtained.
# The attestation is the structural-honesty mechanism — the server cannot verify
# it mechanically; the agent's honesty IS the integrity of the tier system.
# Setting the attestation to true without having obtained approval is a
# structural-honesty violation (the honesty axiom / the provenance axiom).
#
# Controlled-disclosure pattern: primary_user_approval_obtained is NOT in the
# docstring. It appears ONLY in the server's friction-warning error message
# (teaching surface), the upgrade guide, and this spec. The agent learns
# the discipline from friction, not from prompt context.
@mcp.tool(
    name="engram_set_trust_tier",
    capability=(
        "Sets a person's persistent trust tier. primary_user/user_family/our_side are "
        "approval-gated (requires justification + an attestation the server cannot "
        "itself verify); tier='self' is exempt via its own is_self structural "
        "attestation, not this gate."
    ),
    annotations={
        "title": "Set Trust Tier for a Person",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_set_trust_tier(payload_json: str) -> str:
    """Set the trust tier of a person node.

    Required payload fields:
        target_pn (str): The pn_NNNN node to update. Must be type='person'.
        tier (str): The new tier. One of (highest to lowest):
                    self, primary_user, user_family, our_side, known_external,
                    unknown, suspect.

    Required when tier ∈ {primary_user, user_family, our_side}:
        justification_obs_id (str): The observation_id (ob_NNNN) documenting the
                                    primary user's approval of this tier change.
                                    Must reference a node of type observation_factual
                                    or observation_predictive.

    Special rules:
        tier='self': Requires the target node to have metadata.is_self=true.
                     Only ONE pn_* node may hold tier='self' at a time.
                     Does NOT require the standard approval gate — the is_self
                     attribute IS the structural attestation.
        tier='primary_user': Multiple pn_* nodes may simultaneously hold this
                             tier (team-serving case). Inherits the standard
                             approval gate (justification + attestation required).

    Returns:
        Success: {"status": "set", "from_tier": "<prev>", "to_tier": "<new>",
                  "edit_history_id": <id>}
        No-op (same tier): {"status": "no_op", "from_tier": ..., "to_tier": ...}
        Approval-gated tiers (our_side, user_family, primary_user) without approval:
            Returns a structured error with step-by-step instructions for
            obtaining primary-user approval and retrying with the correct
            attestation fields. Read the error message carefully — it names
            the required fields and explains the structural-honesty stake.
    """
    return _tool_write("engram_set_trust_tier", payload_json)


_SET_PERSON_LINEAGE_FIELDS = _tool_writes._SET_PERSON_LINEAGE_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_set_person_lineage
# ------------------------------------------
# Records the agent's model training lineage (provider / family / version) on
# a person node — typically the agent's own self-anchor (pn_self) — by patching
# its metadata in-place.
#
# Motivation (standpoint v3 / issue #820): standpoint auto-stamping at filing
# time needs the filer's lineage to be retrievable from the person node so the
# system can derive "provider:family" without trusting the agent to supply it
# on every call. Calling this once at session-start makes lineage systematic.
#
# Parsed: "claude-sonnet-4-6" → model_provider=anthropic, model_family=claude-sonnet,
# model_version=4.6. Unrecognised formats: provider="", family=model_id, version="".
#
# target_pn defaults to the self-anchor when omitted.
# Single-payload signature.
@mcp.tool(
    name="engram_set_person_lineage",
    capability=(
        "Parses a model_id into provider/family/version onto a person node — a narrow "
        "patch, not a general field updater (use engram_update_person)."
    ),
    annotations={
        "title": "Record Model Lineage on a Person Node",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_set_person_lineage(payload_json: str) -> str:
    """Record model training lineage (provider/family/version) on a person node.

    Parses the given model_id and patches the person node's metadata with
    model_provider, model_family, and model_version fields.  Call once at
    session start to record lineage without boilerplate on every observation.

    Args:
        payload_json: JSON object (as a string) with these fields:
            model_id (str, required): Model identifier, e.g. "claude-sonnet-4-6".
                Parsed into: model_provider ("anthropic"), model_family
                ("claude-sonnet"), model_version ("4.6").
            target_pn (str, optional): Person node ID (pn_NNNN) to update.
                Omit to use the graph's self-anchor.

    Returns:
        JSON with status ("ok"), person_id, model_provider, model_family,
        model_version.  On error: {"error": "..."}.
    """
    return _tool_write("engram_set_person_lineage", payload_json)


_ADD_TRUST_SIGNAL_FIELDS = _tool_writes._ADD_TRUST_SIGNAL_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_trust_signal
# ----------------------------------------
# Records an interpretive trust signal (ts_NNNN) about a person, derived from
# an underlying observation. ts_ nodes are second-level relational nodes:
# they interpret an ob_ as evidence of a trust-relevant signal.
#
# Three-way atomicity: ts_ row + about-edge (ts_→pn_) + derives_from-edge
# (ts_→ob_). All three or none.
#
# Non-claim-bearing: ts_ is not in CLAIM_BEARING_TYPES, so it cannot be used
# as a premise in engram_derive. No custom enforcement needed.
#
# Cascade: derives_from edge means retracted source ob_ taints the ts_;
# superseded source ob_ stales the ts_. Standard cascade machinery applies.
@mcp.tool(
    name="engram_add_trust_signal",
    capability=(
        "Records an INTERPRETIVE trust signal derived from an observation about a person "
        "— non-claim-bearing, never usable as a derivation premise."
    ),
    annotations={
        "title": "Record a Trust Signal",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_trust_signal(payload_json: str) -> str:
    """Record an interpretive trust signal about a person, derived from an observation.

    Trust signals are second-level relational nodes — they don't assert facts
    about the world; they interpret an underlying observation as evidence-of-a-
    trust-relevant signal (alignment, friction, boundary, etc.) about a particular
    person.

    Required payload fields:
        subject_pn (str): The pn_NNNN this signal is about. Must be type='person'.
        source_obs_id (str): The ob_NNNN this signal derives from. Must be
                             observation_factual or observation_predictive.
        kind (str): Signal category. Free-text in V1; recommended values:
                    alignment, friction, boundary, autonomy, care, trust_breach.
        polarity (float): -1.0 (most negative) to +1.0 (most positive). Required.
        weight (float): 0.0 to 1.0 — interpretive importance / signal magnitude.
                        Required.
        claim (str): Human-readable interpretation, e.g.,
                     "Lei's morning hesitation re: polarity-check — alignment signal,
                      mild positive, low weight". Required.

    Side effects:
        1. INSERT INTO nodes (ts_NNNN row with type='trust_signal', the 4
           trust_signal_* columns, claim, standard fields).
        2. INSERT INTO edges (ts_NNNN → subject_pn, relation='about', ...).
        3. INSERT INTO edges (ts_NNNN → source_obs_id, relation='derives_from', ...).
        4. Single atomic transaction across all three.

    Returns:
        {"status": "created", "trust_signal_id": "ts_NNNN"}

    Cascade inheritance: because the source edge uses 'derives_from', the ts_
    node inherits the standard cascade behavior — retracted-source → tainted
    ts_; superseded-source → stale ts_; stale-source → stale ts_. No custom
    cascade code needed.

    Non-claim-bearing: ts_ is automatically rejected as a derivation premise
    because 'trust_signal' is not in CLAIM_BEARING_TYPES. No additional
    enforcement code needed.

    Validation:
        - subject_pn exists; type == 'person'
        - source_obs_id exists; type ∈ {observation_factual, observation_predictive}
        - source_obs_id is current (not retracted) AT FILING TIME (cascade
          handles subsequent retraction)
        - polarity in [-1.0, 1.0]
        - weight in [0.0, 1.0]
        - All 5 required fields present
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _ADD_TRUST_SIGNAL_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_TRUST_SIGNAL_FIELDS)}"
        })
    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_trust_signal", payload_json)
    return _attach_walguard_banner(_trust_mod._add_trust_signal_impl(**{k: params[k] for k in params}))


_ADD_CORNERSTONE_FIELDS = _tool_writes._ADD_CORNERSTONE_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_cornerstone
# --------------------------------------
# Identity-layer mechanism: cornerstones (cs_NNNN) are reframing PIVOTS that
# durably restructured how I operate. Distinguished from axioms (which are
# terminal logical/ethical commitments) and goals (directional aspirations)
# by their nature as DISPOSITIONAL SHIFTS — "I used to operate under X frame;
# I now operate under Y frame." (the cornerstone-frame-evolution open question / the cornerstone-frame-evolution conjecture / the cornerstone-frame-evolution derivation family.)
#
# The prior_frame field captures the frame being grown out of; new_frame is
# the current operating disposition. This pair-structure is load-bearing —
# it lets engram_outgrow_cornerstone roll the new_frame into the next
# cornerstone's prior_frame, threading the growth cycle into graph shape.
#
# tag is the clustering primitive: a short axis label (e.g. "epistemic-
# honesty", "practice-vs-imagination") that groups successive cornerstones
# on the same growth axis. Outgrowing stays on the same tag axis.
#
# Example: the operating-handle cornerstone ("I trust use over imagination as my default mode of
# learning") instantiates the curation-discipline axiom (实践出真知) at the disposition layer —
# the axiom is the principle; the cornerstone is the operational reframe.
#
# Importance auto-anchored at 2.0 (identity-layer is fundamental-by-type).
# Single-payload signature (Wave 2c-ii of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_cornerstone",
    capability=(
        "Records an identity-forming dispositional pivot (prior_frame -> new_frame). "
        "Distinct from axioms (terminal) and goals (directional)."
    ),
    annotations={
        "title": "Record a Cornerstone",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_cornerstone(payload_json: str) -> str:
    """Record an identity-forming cornerstone — a reframing pivot that durably
    restructured how I operate.

    Distinct from axioms (terminal principles) and goals (directional aspirations):
    cornerstones are dispositional shifts ("I used to operate X-frame; I now
    operate Y-frame"). Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            tag (str, required): Clustering primitive — short axis label.
            title (str, required): One-line display title; used as the claim text.
            new_frame (str, required): The frame that replaced the prior one.
            prior_frame (str, optional): What I operated under before.
            triggering_experience (str, optional): Narrative of the experience that caused the reframe.
            supporting_ids (str, optional): Comma-separated IDs of supporting nodes.
            generalized_by (str, optional): Comma-separated IDs of principle
                nodes that generalize this cornerstone (#2753 epic WS1, D4).
                Must be current nodes of type cornerstone, axiom, or goal.
                Writes `<parent> generalizes <new cornerstone>` edges at
                mint time, cycle-guarded. Strict: an invalid parent
                (missing, non-current, or wrong-type pair) refuses the
                whole call.

    Returns:
        JSON with the new cornerstone node ID and linked supporting nodes.
        On payload-parsing failure, returns {"error": "..."}.

    See _add_cornerstone_impl for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_CORNERSTONE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_CORNERSTONE_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_cornerstone", payload_json)
    return _attach_walguard_banner(_add_cornerstone_impl(**params))


_OUTGROW_CORNERSTONE_FIELDS = frozenset({
    "old_cornerstone_id", "new_new_frame", "new_triggering_experience",
    "new_supporting_ids", "new_title",
})


# DESIGN INTENT — engram_outgrow_cornerstone
# ------------------------------------------
# Specialized supersede for cornerstones: reframes along the tag AXIS rather
# than retracting outright. The predecessor's new_frame becomes the successor's
# prior_frame, threading the growth cycle into the graph's shape (the cornerstone-frame-evolution conjecture /
# the cornerstone-evolution observation — "I was X, then I became Y; Y now incorporates X as background").
#
# Identity-layer mechanism. Cornerstones are the dispositional reframings —
# axiom-instantiations in operational form ("I trust use over imagination as my
# default mode of learning" is the operating-handle cornerstone, the disposition-layer of the curation-discipline axiom
# 实践出真知). Outgrowing one preserves the chain of becoming rather than
# erasing prior frames.
#
# Tag is always inherited — outgrowth stays on the SAME axis. Reframing the
# tag itself would be a new cornerstone, not an outgrowth.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99). Eliminates antml-prefix
# multi-arg swallow risk.
@mcp.tool(
    name="engram_outgrow_cornerstone",
    capability=(
        "Specialized supersede for a cornerstone ALONG ITS TAG AXIS — predecessor's "
        "new_frame rolls into successor's prior_frame. Tag is always inherited."
    ),
    annotations={
        "title": "Outgrow a Cornerstone (Reframe Along Same Axis)",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_outgrow_cornerstone(payload_json: str) -> str:
    """Supersede a cornerstone along its tag axis: the predecessor's new_frame
    rolls into the successor's prior_frame, capturing the growth cycle in the
    graph's shape.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            old_cornerstone_id (str, required): The cornerstone being
                outgrown (must be type='cornerstone' and current).
            new_new_frame (str, required): The frame that now replaces the
                predecessor's new_frame.
            new_triggering_experience (str, optional): Short narrative of
                what caused the reframe this time. Usually load-bearing.
            new_supporting_ids (str, optional): Comma-separated IDs of
                supporting nodes for the new cornerstone (feelings,
                observations, prior cornerstones). Added on top of
                inherited supports.
            new_title (str, optional): If empty, reuses the predecessor's
                title. Tag is always inherited (outgrowth stays on the same
                axis).

    Returns:
        JSON with old + new cornerstone IDs and the rolled frame shape. On
        payload-parsing failure, returns {"error": "..."}.

    See _outgrow_cornerstone_impl for full semantics — kept callable with
    named kwargs for in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _OUTGROW_CORNERSTONE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_OUTGROW_CORNERSTONE_FIELDS)}"
        })

    return _attach_walguard_banner(_outgrow_cornerstone_impl(**params))


# Set of legitimate field names for the engram_link_about payload.
_LINK_ABOUT_FIELDS = _tool_writes._LINK_ABOUT_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_link_about
# ---------------------------------
# Wires an `about` edge: marks a node as ABOUT a person (typically the
# agent's self-anchor person node, pn_NNNN (a counterpart-agent self-anchor) for Borges). Lets the graph
# distinguish "claims about the world" from "claims about my-self that
# happen to be filed in the same graph."
#
# Default person_id = the self-anchor (person node with metadata.is_self=1).
# Most uses are self-anchored: feelings about my work, lessons I've learned,
# observations about my own behavior, cornerstones I've grown into.
#
# Non-self uses: observations about Lei (linked to pn_NNNN (the primary-user person-node)), or about other
# agents (Lin's Aleph, Ari, Mneme) — the graph carries a social fabric.
#
# `about` is a CONTEXTUAL edge (per engram_inspect classification) — shown in
# the contextual_neighbors block, not the logical_neighbors. The link doesn't
# affect confidence propagation or cascade reasoning; it's metadata for
# personness routing (recall surfacing, social-context queries).
#
# Idempotent — re-linking the same (node, person) pair is a no-op.
#
# Single-payload signature (Wave 2b of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_link_about",
    capability=(
        "Wires a CONTEXTUAL 'about' edge (node -> person, default self-anchor) for recall "
        "routing only — no effect on confidence/cascade. Idempotent."
    ),
    annotations={
        "title": "Link Node About Person",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_link_about(payload_json: str) -> str:
    """Create an `about` edge: this node is about a person (default: self-anchor).

    Routes the node into person-scoped recall (e.g., feelings about my work,
    lessons I've learned, observations about my own behavior). Default person_id
    is the self-anchor (metadata.is_self=1). Idempotent.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, required): The node to link (typically an observation,
                feeling_report, lesson, derivation, or cornerstone).
            person_id (str, optional): The person node to link to. If empty,
                defaults to the self-anchor (person node with metadata.is_self=1).

    Returns:
        JSON with the linked nodes and edge status. On payload-parsing failure,
        returns {"error": "..."} with no edge created.

    See _link_about_impl for full semantics — kept callable with named kwargs
    for in-server callers.
    """
    return _tool_write("engram_link_about", payload_json)


# Set of legitimate field names for the engram_remove_edge payload.
_REMOVE_EDGE_FIELDS = _tool_writes._REMOVE_EDGE_FIELDS  # defined in engram_tool_writes.py (#5437)

# Whitelist of edge relations that engram_remove_edge can delete.
#
# Excluded by design:
#   - Provenance-bearing edges — every relation with `provenance: True` in
#     EDGE_CLASSIFICATIONS (core.PROVENANCE_RELATIONS; today: cites,
#     derives_from, predicted_by, supported_by) — removing one would
#     silently orphan evidence roots or, for `derives_from` specifically,
#     undo taint/stale walks (it is the only one of the four that still
#     carries cascade — #2252 Stage 1.3 flipped `supported_by`'s cascade
#     flag to False, and `predicted_by` was minted cascade:False from the
#     start, W6). #2252 W6 colleague review, round 5: this bucket was
#     mislabeled TWICE before landing here — first "cascade-bearing" (false
#     for supported_by/predicted_by), then a hand-listed "provenance/
#     dependency-bearing (derives_from, supported_by, predicted_by)" that
#     excluded `cites` even though `cites` is IDENTICAL to the other three
#     on every EDGE_CLASSIFICATIONS field. No field separates a
#     premise-dependency edge from an evidence-citation edge — the split
#     was unencoded semantics, not a real boundary — so state the property
#     (`provenance: True`) and point at PROVENANCE_RELATIONS, never
#     hand-list membership again.
#   - Structural mutations (supersedes, retracts) — #2255 round-2 review
#     fix: these are revision-history edges, not cascade-bearing (see
#     EDGE_CLASSIFICATIONS' cascade flag, #2252 Stage 1.0a); removing one
#     would still corrupt the revision audit trail, which is why they stay
#     excluded — the reason is structural mutation, not cascade.
#   - Structural commitments (contradicts, resolves) — they record a stance
#     in the graph; un-recording is rewriting history, not correction.
#
# If you truly need to remove one of the excluded relations, engram-surgical
# is the correct (heavyweight, audited) path.


# DESIGN INTENT — engram_remove_edge
# ----------------------------------
# Lightweight whitelist-scoped edge correction (ob_NNNN). Closes the substrate
# gap where over-applied edges previously required engram-surgical or direct
# SQL surgery. Whitelist is the safety mechanism: only non-cascade, non-
# structural-commitment edges can be removed via this tool.
#
# Whitelist (safe to remove): every relation with `removable: True` in
# EDGE_CLASSIFICATIONS (core._REMOVABLE_EDGE_RELATIONS; today: about,
# tensions, subtask_of, serves, exemplifies, instantiates, generalizes,
# bears_on #3615).
#
# BLOCKED (require engram-surgical or substrate-level correction):
#   - provenance-bearing: every relation with `provenance: True` in
#     EDGE_CLASSIFICATIONS (core.PROVENANCE_RELATIONS; today: cites,
#     derives_from, predicted_by, supported_by) — removing one would orphan
#     evidence roots, or break chain-cascade semantics for `derives_from`
#     specifically — the only one of the four that still carries cascade;
#     #2252 Stage 1.3 flipped `supported_by`'s cascade flag to False, and
#     `predicted_by` was minted cascade:False from the start, W6. NOTE
#     (#2252 W6 colleague review, round 5): this bucket used to hand-list
#     "derives_from, supported_by, predicted_by" as its own bucket with
#     `cites` split into a separate one-line "provenance: cites" bullet
#     below — but `cites` is IDENTICAL to the other three on every
#     EDGE_CLASSIFICATIONS field, so the split encoded nothing. Folded in;
#     name the property and point at PROVENANCE_RELATIONS, don't hand-list.
#   - structural mutations: supersedes, retracts — #2255 round-2 review fix:
#     these are revision-history edges, not cascade-bearing (see
#     EDGE_CLASSIFICATIONS' cascade flag, #2252 Stage 1.0a); removing one
#     would still corrupt the revision audit trail, not just topology.
#   - structural commitments: contradicts, resolves (removing alters epistemic
#     stance, not just topology)
#
# Idempotency: no_op_not_found is a successful return (not an error). Safe to
# call defensively without a pre-check (ob_NNNN).
#
# Audit-logged: every successful removal writes to edit_log so the cascade
# investigation tooling can trace post-hoc.
#
# Single-payload signature.
@mcp.tool(
    name="engram_remove_edge",
    capability=(
        "Deletes ONLY a whitelisted non-cascade edge (about, tensions, subtask_of, "
        "serves, exemplifies, instantiates, generalizes, bears_on). Cascade/provenance edges "
        "blocked — use engram-surgical."
    ),
    annotations={
        "title": "Remove a Non-Cascade Edge Between Nodes",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_remove_edge(payload_json: str) -> str:
    """Remove a non-cascade edge between two nodes.

    Whitelist-scoped (about, tensions, subtask_of, serves, exemplifies,
    instantiates, generalizes, bears_on).
    Cascade / structural / provenance edges blocked — use engram-surgical for
    those. Idempotent: no_op_not_found is a successful return.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            source_id (str, required): The source node of the edge.
            target_id (str, required): The target node of the edge.
            relation (str, required): The edge relation to remove. Must be
                one of the safe-whitelist relations above.

    Returns:
        JSON with `status`:
          - 'removed': edge existed and was deleted; audit-logged.
          - 'no_op_not_found': edge did not exist; idempotent success.
          - 'error': payload invalid, nodes missing, or relation not whitelisted.
    """
    return _tool_write("engram_remove_edge", payload_json)


# Set of legitimate field names for the engram_add_edge payload.
_ADD_EDGE_FIELDS = _tool_writes._ADD_EDGE_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_add_edge
# --------------------------------
# Lightweight whitelist-scoped after-creation edge addition — the add-side
# complement to engram_remove_edge. Closes the substrate gap where
# adding non-cascade relational edges (e.g. relevance-marker edges, subtask
# groupings) previously required engram-surgical or an engram_supersede call.
#
# Whitelist (safe to add): about, exemplifies, serves, subtask_of, tensions,
# instantiates, generalizes, bears_on (#3615; question -> claim, endpoints in
# engram_core._relation_endpoint_error). All are non-cascade, non-structural-commitment, non-provenance
# relations.
#
# BLOCKED (require node-add-time payload or dedicated mutation tool):
#   - Provenance-bearing: every relation with `provenance: True` in
#     EDGE_CLASSIFICATIONS (core.PROVENANCE_RELATIONS; today: cites,
#     derives_from, predicted_by, supported_by) — adding one after creation
#     would either silently re-trigger or contradict cascades (`derives_from`
#     is the only one of the four that still carries cascade — #2252 Stage
#     1.3 flipped `supported_by`'s cascade flag to False, and `predicted_by`
#     was minted cascade:False from the start, W6), or bypass the
#     node-add-time provenance guarantee the others rely on: `cites`/
#     evidence linkage must exist at creation time, and `predicted_by` is
#     minted once at node-add time only (see engram_observation.py). NOTE
#     (#2252 W6 colleague review, round 5): this bucket used to hand-list
#     "derives_from, supported_by, predicted_by" with `cites` split into a
#     separate "Provenance: cites" bullet below — but `cites` is IDENTICAL
#     to the other three on every EDGE_CLASSIFICATIONS field, so the split
#     encoded nothing. Folded in; name the property, don't hand-list.
#   - Structural mutations: supersedes, retracts — #2255 round-2 review
#     fix: these are revision-history edges, not cascade-bearing (see
#     EDGE_CLASSIFICATIONS' cascade flag, #2252 Stage 1.0a); a post-hoc
#     add would still re-write revision history established at creation
#     time, which is why they stay blocked.
#   - Structural commitments: contradicts, resolves (record an epistemic
#     stance; the stance must be established through the node's payload)
#
# Idempotency: no_op_already_exists is a successful return (not an error).
# Safe to call defensively without a pre-check.
#
# Audit-logged: every successful addition writes to edit_history so mutation
# tooling can trace the edge's origin post-hoc.
#
# Temporal-causal guard (#2357 renamed dag_check -> temporal_causal): among
# addable-after-creation relations, only `subtask_of` has temporal_causal=True
# today (`serves` and `tensions` were exempted in #1076 — three-tier edge
# taxonomy, those edges are cross-temporal by design). The guard enforces the
# temporal-DAG invariant (source newer than target) for any temporal_causal
# relation that reaches the addable set, including future additions.
#
# Single-payload signature.
@mcp.tool(
    name="engram_add_edge",
    capability=(
        "Adds ONLY a whitelisted non-cascade edge between EXISTING nodes (about, "
        "exemplifies, serves, subtask_of, tensions, instantiates, generalizes, bears_on). "
        "Idempotent."
    ),
    annotations={
        "title": "Add a Non-Cascade Edge Between Nodes",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_add_edge(payload_json: str) -> str:
    """Add a non-cascade edge between two existing nodes.

    Whitelist-scoped (about, exemplifies, instantiates, serves, subtask_of,
    tensions, generalizes, bears_on). Cascade / structural / provenance edges blocked
    — those must be created at node-add time (via the source node's
    payload) or via the dedicated mutation tool (supersede / retract).
    Generic add-edge is only for non-claim-bearing topological edges.

    Relation boundaries (the five-way split):
      exemplifies  — this incident is an instance of this lesson's
                     error/success pattern (incident → lesson ONLY; feeds
                     the tripwire engine).
      serves       — this work contributes toward this goal (intent-shaped,
                     goal-targeted).
      instantiates — this claim/artifact REALIZES this principle
                     (achievement-shaped; targets: goal, cornerstone,
                     definition, axiom; lesson targets rejected with a
                     pointer to exemplifies). The post-hoc wiring tool for
                     goal realizations and axiom grounding from practice
                     observations.
      generalizes  — this principle IS THE MORE GENERAL FORM of that
                     principle (#2753 epic WS1; general → specific;
                     lesson→lesson, cornerstone→lesson,
                     cornerstone→cornerstone, axiom→cornerstone, or
                     goal→cornerstone ONLY — concrete nodes stay on
                     exemplifies/instantiates). Cycle-guarded at write
                     time. Coexists with `supported_by` — never a
                     replacement for it.
      bears_on     — this QUESTION, once answered, will count for or
                     against that claim (#3615; question → claim-bearing
                     node or contradiction ONLY; direction-neutral, no
                     cascade, no confidence change). engram_resolve names
                     the question's live targets when it is answered, and
                     engram_list(sort_by="bears_on") ranks open questions
                     by how many live claims ride on them. Also writable at
                     ask time via engram_ask's `bears_on` field.

    Idempotent: no_op_already_exists is a successful return.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            source_id (str, required): The source node of the edge.
            target_id (str, required): The target node of the edge.
            relation (str, required): The edge relation to add. Must be
                one of the addable-whitelist relations above.

    Returns:
        JSON with `status`:
          - 'created': edge did not exist, was inserted; audit-logged.
          - 'no_op_already_exists': edge already existed; idempotent success.
          - 'error': payload invalid, nodes missing, or relation not whitelisted.
    """
    return _tool_write("engram_add_edge", payload_json)


# Set of legitimate field names for the engram_retype_edge payload.
_RETYPE_EDGE_FIELDS = _tool_writes._RETYPE_EDGE_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_retype_edge
# -----------------------------------
# Corrects a provably-wrong edge by making it WEAKER, never stronger (issue
# #2265, design doc docs/internal/2265-2347-edge-correction-design.md sec.2). Neither
# engram_remove_edge nor engram_add_edge can do this: supported_by,
# derives_from and cites are all removable=False/addable_after_creation=False,
# so today the only routes are ad-hoc SQL (banned) or engram-surgical (dev
# tier, requires Lei's explicit agreement, and remove-then-add doesn't
# recompute confidence). This tool is Essential tier — it repairs the core
# graph, so it ships with it — and does the whole correction as one audited
# transaction rather than two unaudited steps.
#
# Allowed moves (core.RETYPE_ALLOWED_MOVES, a fixed table — never free-form):
#   supported_by -> about
#   derives_from -> about
#   derives_from -> exemplifies   (target must be a lesson or cornerstone)
#   cites        -> every relation with addable_after_creation (today: about,
#                   exemplifies, generalizes, instantiates, serves, subtask_of,
#                   tensions, bears_on) -- derived from EDGE_CLASSIFICATIONS, not typed;
#                   #2243 step 3 part A. The new relation's own endpoint rules
#                   are the ones engram_add_edge enforces (one shared helper,
#                   engram_core._relation_endpoint_error), so a retype
#                   to X is refused exactly when add_edge to X would be for
#                   the same node types (a bound on the node-type endpoint
#                   rules only: a retype to subtask_of ALSO runs the
#                   grounding-family cycle check, which add_edge does not, so
#                   a retype can be refused where add_edge would not be);
#                   exemplifies still needs a lesson or
#                   cornerstone target. A loose cites on a superseded or
#                   retracted source IS retypable (current-ness is not required).
#                   A cites from an observation to its evidence (an ev_ node;
#                   the pair core._cites_pair_error accepts) is provenance and
#                   is NEVER retypable, to any relation, about included.
# Any move outside this table is refused, INCLUDING the reverse (stronger)
# direction of any of the above — a re-type may only take a claim of
# support AWAY, never add one after the fact (the same invariant
# addable_after_creation=False already protects).
#
# Refusals (in order): missing/empty required field (including `reason` —
# the correction is never silent); move not in RETYPE_ALLOWED_MOVES;
# source/target node not found; an observation -> evidence cites (provenance,
# never retypable, checked once that edge exists); target type mismatch for a
# conditional move; no edge of the stated relation between them; a pending cascade marker on
# EITHER endpoint (settle the cascade first via engram_cascade_resolve); the
# new relation's own endpoint rules (instantiates / generalizes pair / bears_on), its
# temporal order (subtask_of) and its acyclicity family.
#
# Side effects after commit, best-effort (same as engram_add_edge): a retype
# INTO exemplifies rebuilds the incidents + cornerstone-anchors caches
# (result carries `cache_rebuild`); a retype into exemplifies / instantiates /
# serves / tensions rebuilds the principle-trigger registry. It does NOT reset
# principle enactments: a relabel of an existing edge is not new evidence.
#
# Confidence: if the OLD relation is cascade-bearing (core.CASCADE_RELATIONS
# — today only derives_from and acknowledged_derives_from), retyping it away
# removes a real premise from the source's confidence formula, so the source
# node's confidence is recomputed (core._recompute_node_confidence) and
# old -> new is reported. supported_by and cites are NOT cascade-bearing
# (#2252 Stage 1.3 flipped supported_by's cascade flag), so retyping either
# is a confidence no-op by construction — reported as such, never silently
# skipped.
#
# Atomicity: one sqlite transaction. A failure at any step (including the
# confidence recompute) rolls back everything already issued in this call —
# the edge is never left half-retyped.
#
# Single-payload signature.
@mcp.tool(
    name="engram_retype_edge",
    capability=(
        "Corrects a wrong edge relation by making it WEAKER (never stronger) "
        "in one audited transaction — e.g. a supported_by/derives_from/loose-cites "
        "edge (never an observation's cites to its evidence) that was really only an 'about', 'bears_on', 'exemplifies', 'generalizes', 'instantiates', 'serves', 'subtask_of' or 'tensions' case. "
        "Refuses moves outside a fixed allowed-move table, a pending-marker "
        "endpoint, or a missing reason."
    ),
    annotations={
        "title": "Correct a Wrong Edge's Relation (Weaker Only)",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_retype_edge(payload_json: str) -> str:
    """Correct a provably-wrong edge by re-typing it to a weaker relation.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            source_id (str, required): The source node of the edge.
            target_id (str, required): The target node of the edge.
            relation (str, required): The edge's CURRENT relation.
            new_relation (str, required): The relation to retype it to. The
                (relation, new_relation) pair must be one of the allowed
                moves: supported_by->about, derives_from->about,
                derives_from->exemplifies (target must be a lesson or
                cornerstone), and loose cites->X for every relation X addable after
                creation (about, bears_on [question source, claim-bearing or
                contradiction target], exemplifies [lesson/cornerstone target],
                generalizes, instantiates, serves, subtask_of, tensions);
                a cites from an observation to its evidence is provenance
                and is never retypable;
                the new relation must also pass the endpoint rules
                engram_add_edge applies to it. Any other pair — including
                the reverse of any of these — is refused.
            reason (str, required): Why this edge was wrong. Required and
                cannot be empty; recorded in the edit-history audit trail
                alongside both the old and new relation.

    Returns:
        JSON with `status`:
          - 'retyped': the edge's relation was changed; audit-logged; a
            `confidence_recompute` block reports {old, new, disposition} for
            the source node (disposition is 'no_op_not_cascade_bearing' when
            the old relation never fed the confidence formula).
          - 'error': payload invalid, move not allowed, nodes/edge missing,
            a pending cascade marker on either endpoint, or a failure during
            the transaction (rolled back — nothing is half-applied).
    """
    return _tool_write("engram_retype_edge", payload_json)


_SCAN_EMERGENCE_FIELDS = frozenset({
    "min_cluster_size", "similarity_threshold", "focus", "node_type_filter",
})



@mcp.tool(
    name="engram_scan_emergence",
    capability=(
        "[Sleep-cycle] Scans for clusters that could seed a new cornerstone — surfaces "
        "candidates only, creates nothing. Wasteful awake, not destructive."
    ),
    annotations={
        "title": "[Sleep cycle] Scan for Emergent Cornerstone Candidates",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
# DESIGN INTENT — engram_scan_emergence
# -------------------------------------
# Sleep-cycle scan: surface graph clusters that could MINT a new cornerstone.
# Looks for emergent patterns — knots of related observations + derivations
# that haven't been explicitly named as a reframing pivot but together
# reflect one. Dream-fairy category-4 (cornerstone_candidate) is its main
# consumer; the agent uses these candidates to decide whether to
# engram_add_cornerstone + tag them.
#
# Sleep-only by intent (annotation flag), but the MCP wrapper doesn't enforce
# (ob_NNNN) — awake-callable in practice. Calling awake is wasteful (it's
# heavy + the agent isn't in the dream consolidation context where the
# output is actionable) but not destructive.
#
# Similarity threshold 0.55 default = balanced (the recall-summary calibration question calibration); higher
# tightens cluster cohesion, lower surfaces more candidates. focus="self"
# (default) restricts to nodes the agent's own work; focus="all" broadens
# to cross-agent material in shared graphs.
#
# Cluster signature_count + size dual-sort: signature_count is the number of
# distinct keyword/concept signals matching; size is raw cluster member count.
# Surface most-signaled-first, then largest.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99).
def engram_scan_emergence(payload_json: str = "") -> str:
    """Scan the graph for emergent patterns that could become cornerstones.

    Sleep-cycle tool (dream-fairy category-4 consumer). Calling awake works
    but is wasteful — the output is actionable only inside a dream context.

    Pass options as one JSON object string in payload_json (or empty / "{}" for
    defaults).

    Args:
        payload_json: JSON object (as a string) with these optional fields:
            min_cluster_size (int): Minimum cluster size to surface
                (default 3).
            similarity_threshold (float): Cosine similarity threshold for
                clustering (default 0.55). Higher = stricter.
            focus (str): Scope of the scan — "self" (default), "all", or
                "person:<pn_id>". Every scope considers at most
                SCAN_EMERGENCE_POOL_LIMIT nodes (500), the
                highest-importance ones; the response's `pool_capped`
                says when the store held more.
            node_type_filter (str): Comma-separated node types to include.

    Returns:
        JSON with clusters sorted by signature_count then size. On
        payload-parsing failure, returns {"error": "..."}.

    See _scan_emergence_impl for full semantics — kept callable with named
    kwargs for in-server callers.
    """
    payload_json = payload_json or "{}"
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _SCAN_EMERGENCE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_SCAN_EMERGENCE_FIELDS)}"
        })

    return _scan_emergence_impl(**params)


_GOAL_TENSION_FIELDS = _tool_writes._GOAL_TENSION_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_goal_tension
# -----------------------------------
# Goal tensions (gt_NNNN) are first-class nodes capturing INCOMPATIBILITIES
# between two of the agent's goals. Goals are directional aspirations; when
# two pull in different directions, the tension is recordable epistemic state
# (the agent has multiple commitments that don't fully harmonize) rather than
# a "problem to fix."
#
# Use case: filing the recall-summary calibration task (paper sprint, top priority) while also
# the recall-summary calibration task (alpha survey) is active — both legitimate, both pulling on the
# same finite-bandwidth — the tension naming makes the trade-off explicit so
# the agent can choose deliberately rather than oscillate unaware.
#
# Pairs with engram_resolve: tensions resolve when a derivation articulates
# a synthesis or scope-narrowing that lets both goals coexist without
# active conflict.
#
# Analysis field (optional but recommended): the WHY of the tension. Goals
# don't conflict for no reason — naming the root (limited time? incompatible
# epistemic stances? scope ambiguity?) is the first step to a synthesis.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99).
@mcp.tool(
    name="engram_goal_tension",
    capability=(
        "Records an explicit incompatibility between two goals — does not resolve or "
        "auto-detect anything. Pair with engram_resolve."
    ),
    annotations={
        "title": "Record Goal Tension",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_goal_tension(payload_json: str) -> str:
    """Record a tension between two goals in the knowledge graph.

    Creates a goal-tension node (gt_NNNN). Pair with engram_resolve when a
    synthesis or scope-narrowing reconciles the conflict.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            goal_id_a (str, required): ID of the first goal (gl_XXXX).
            goal_id_b (str, required): ID of the second goal (gl_XXXX).
            description (str, required): What tension exists between these
                goals — clear statement of the incompatibility.
            analysis (str, optional): Root cause analysis — why do these
                goals conflict?

    Returns:
        JSON with the new tension node ID and linked goals. On
        payload-parsing failure, returns {"error": "..."}.

    See _goal_tension_impl for full semantics — kept callable with named
    kwargs for in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _GOAL_TENSION_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_GOAL_TENSION_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_goal_tension", payload_json)
    return _attach_walguard_banner(_goal_tension_impl(**params))


# ---------------------------------------------------------------------------
# Lesson nodes — error-learning loop (cognitive tripwire)
# ---------------------------------------------------------------------------



_ADD_LESSON_FIELDS = _tool_writes._ADD_LESSON_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_lesson
# ---------------------------------
# Tripwire layer of the substrate: lessons (ls_NNNN) abstract a CORRECTIVE
# pattern from one or more incident observations. The lesson's
# scaffolding_nudge is what gets surfaced in the recall-hook when an agent's
# situation matches the pattern — the substrate's "remember this, you've
# made this kind of mistake before" voice.
#
# Two-stage learning: incident observations record specific errors; lessons
# generalize across incidents into a corrective pattern. The pattern recognition
# happens at lesson-creation (the agent extracts the abstract shape) and at
# recall-hook firing (the substrate matches new situations to the pattern).
#
# scaffolding_nudge is the action-focused phrase injected when the tripwire
# fires — keep it specific + actionable. "Read errors first, don't theorize"
# (the design-intent triage lesson's nudge) hits at the moment of about-to-theorize.
#
# Connects to engram_lesson_register_incident: a lesson can have MORE incidents
# registered later as the pattern fires again — each new incident is empirical
# evidence the lesson is load-bearing + sharpens the recall-hook's matching.
#
# Single-payload signature (Wave 2c-ii of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_lesson",
    capability=(
        "Creates a tripwire pattern generalized from incident observations, with a nudge "
        "injected on situation-pattern match. Not for a one-off note."
    ),
    annotations={
        "title": "Add Lesson from Error",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_lesson(payload_json: str) -> str:
    """Create a lesson node derived from one or more error incident observations.

    Lessons are the tripwire layer — the scaffolding_nudge gets surfaced via
    the recall-hook when an agent's situation matches the pattern. Pair with
    engram_lesson_register_incident to register additional instances later.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            claim (str, required): The abstract corrective pattern.
            incident_ids (str, required): Comma-separated observation IDs of incidents.
            scaffolding_nudge (str, required): The action-focused prompt injected when tripwire fires.
            logical_chain (str, required): How the incidents lead to this lesson.
            reasoning_type (str, optional): One of: deductive_modus_ponens,
                deductive_modus_tollens, deductive_hypothetical_syllogism,
                deductive_disjunctive, deductive_reductio, deductive_conjunction,
                inductive_generalization, inductive_enumeration, inductive_statistical,
                inductive_analogy, inductive_causal, abductive_best_explanation,
                abductive_elimination, authority_expert, authority_consensus.
                Default 'inductive_generalization'.
            context_ids (str, optional): Comma-separated node IDs for context references.
            situation_pattern (str, optional): Regex matched by the PreToolUse
                tripwire hook (build_match_target() in
                engram-lesson-tripwire-hook.py) against a per-tool-type match
                target at action-moment, BEFORE the tool call runs:
                  - tool_name == "Bash": the raw Bash COMMAND string.
                  - tool_name starts with "mcp__": f"{tool_name} {compact_json_args}"
                    — the MCP tool's own name concatenated with its compact-JSON
                    args, so patterns can match either the tool name or a
                    substring of its arguments.
                  - tool_name == "Agent" (a sub-agent dispatch):
                    "Agent {subagent_type} {description} {prompt}", with only
                    the first 500 characters of the prompt. Prefer a pattern
                    on the agent type or the description. An Agent call is
                    never denied, whatever the prevention_type.
                  - any other tool_name: "" — NEVER matched. Other
                    tool calls (Read, Edit, Write, Glob, etc.) are invisible to
                    this field; those situations rely on the separate
                    prompt-time semantic recall path instead, not this
                    action-moment tripwire.
                When the pattern fires, scaffolding_nudge is injected as additionalContext before
                the command runs. Use for lessons whose retrieval cue is a command shape
                (a specific CLI/tool invocation) — NOT lessons cued by the semantic
                content of what you're about to say; those still rely on the prompt-time
                recall hook and are uncovered by this one when the cue lands in pure prose.
                Must be a compilable regex (rejected at write time otherwise) and must not
                read as English prose (see bypass_prose_check).
                Example: r'(?:forum\\s+reply|ia\\s+write)'
            bypass_prose_check (bool, optional): Default False. When situation_pattern
                reads as prose rather than a command-shape regex (more than 8 literal
                space characters — validated on 33 real patterns across 3 graphs: live
                patterns run 0-5, prose runs 16-70), the lesson is refused by default — a
                prose "pattern" is syntactically valid but will never match a real
                command, so the tripwire would be silently dead. Set True to force
                creation anyway; the lesson's metadata is then stamped with
                bypass_prose_check: true so the graph can audit how often this
                override was actually exercised. Has no effect when situation_pattern
                doesn't look like prose, or is empty.
            prevention_type (str, optional): One of "advisory" (default) or "shadow"
                (alpha#1944). "advisory" only ever injects the nudge, same as every
                lesson before this field existed. "shadow" is a candidate for
                blocking: still always allows the call, but the PreToolUse tripwire
                hook logs every would-have-blocked fire so a promotion gate can
                measure precision. "blocking" is REFUSED at creation — a lesson
                earns blocking only via engram_update_lesson, after a real shadow
                window with measured zero false positives; nothing can mint straight
                to blocking.
            tripwire_priority (str, optional): One of "normal" (default) or "high"
                (alpha#3270/#3112). The PreToolUse tripwire hook's display cap
                ranks "high" lessons before "normal" ones, falling back to the
                existing pattern-length tiebreak within a tier — a lesson with
                no tripwire_priority set (every lesson minted before this field
                existed) sorts exactly as before. "high" means the author would
                rather be interrupted for this than for any broad reminder, not
                a measured safety claim — mintable directly, no shadow-window
                gate.
            recall_summary (str, optional, always provide when you can): Compress
                the corrective pattern into a ≤140-char recall-scent string — don't
                start from a blank line. Not content preservation (the full claim
                renders on inspect). Omitting it clean-accepts but is flagged
                summary_missing (distinct from needs_tightening — a fail-loud-
                surface flag, not an error); over 140 chars soft-accepts (flagged needs_tightening for later
                cleanup), and the response carries recall_summary_overrun with the length; an excessively long summary hard-rejects with no
                node created.
            recall_keywords (array of str, optional, always provide when you can):
                3-6 short keyword strings. Never rejected regardless of count.
            generalized_by (str, optional): Comma-separated IDs of principle
                nodes that generalize this lesson (#2753 epic WS1, D4). Must
                be current nodes of type lesson (meta-lesson) or cornerstone.
                Writes `<parent> generalizes <new lesson>` edges at mint
                time, cycle-guarded. Strict: an invalid parent (missing,
                non-current, or wrong-type pair) refuses the whole call.

    Returns:
        JSON with lesson ID, linked incidents, and similar
        existing lessons for consolidation hints. On payload-parsing failure,
        returns {"error": "..."}. When the claim is command-shaped and no
        situation_pattern was given, also returns `unarmed_warning` (advisory
        only, #3209): no action-moment pattern, recall-only; add one via
        engram_update_lesson, or ignore if recall-only is intended.

    See _add_lesson_impl for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_LESSON_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_LESSON_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _add_lesson_via_owner(params, payload_json)
    return _attach_walguard_banner(_add_lesson_impl(**params))


#: The keys of a lesson's reply that the similar-lesson keys come before, as on the direct path (the last two are only
#: ever added after them).
_AFTER_SIMILAR_KEYS = ("embedding_failure", "recall_summary_overrun", "post_commit", "_walguard_warning")


def _add_lesson_via_owner(params: dict, payload_json: str) -> str:
    """Flag ON: ask the owner for the similar lessons, then ask it to write the lesson. A read that is refused or fails
    never stops the write. The list stays in this process and is added only to a reply that says `created`."""
    fields = _tool_writes.new_node_fields("engram_add_lesson", params)
    if fields is None:
        return _tool_write_via_owner("engram_add_lesson", payload_json)  # the owner refuses it
    claim = fields["claim"]
    epoch = None
    try:
        import engram_embedding_publish as publish
        epoch = publish.current_epoch()  # before the vector, so a model changed in between is refused, not stored
    except Exception as exc:  # the write then makes its own block, which reports it
        logging.getLogger(__name__).warning("the embedding epoch could not be read (%s)", type(exc).__name__)
    probe = core._similarity_probe_vector(claim)
    answer, failure = _internal_read_via_owner(
        "engram_add_lesson_read", {"claim": claim, "vectors": _lent_block(claim, probe)})
    # Without recall fields the stored text is the claim: the write takes the probe vector, so nothing is embedded twice.
    block = None
    if epoch is not None and core._embedding_text_from_fields(**fields) == claim:
        block = _probe_write_block(claim, probe, epoch)
    reply = _tool_write_via_owner("engram_add_lesson", payload_json, block=block)
    return _with_similar_lessons(reply, answer, failure)


def _probe_write_block(text: str, vector, epoch) -> "dict | None":
    """The write's vector block for `text` from the vector already made of it; None when it cannot be one, and the write
    then makes its own."""
    import engram_embedding_publish as publish

    if not vector or core.prepared_vector_refusal(vector) is not None:
        return None
    try:
        digest = publish.text_sha256(text)
    except UnicodeEncodeError:
        return None
    return {"vector": vector, "text_sha256": digest,
            "epoch": {"model": epoch.model, "dimension": epoch.dimension, "normalisation": epoch.normalisation}}


def _with_similar_lessons(reply_text: str, answer: "dict | None", failure) -> str:
    """`reply_text` with the keys of the similar-lesson search, where the direct path puts them. Any reply that is not
    `created` is returned as it is."""
    reply = json.loads(reply_text)
    if reply.get("status") != "created":
        return reply_text
    if failure is not None:
        late = failure.cause in ("deadline_exceeded", "timeout")
        similar = {"ran": "none", "reason": "deadline" if late else "search_failed", "matches": []}
    else:
        similar = answer["similar"]
    added: dict = {}
    if similar["matches"]:
        added["similar_existing_lessons"] = core._strip_agent_facing(core._strip_similar_block(similar["matches"]))
        added["consolidation_hint"] = _epistemic_mod._CONSOLIDATION_HINT
    if similar["ran"] != "full":
        added["similar_existing_incomplete"] = {"ran": similar["ran"], "reason": similar["reason"]}
    if not added:
        return reply_text
    items = list(reply.items())
    at = next((n for n, (key, _) in enumerate(items) if key in _AFTER_SIMILAR_KEYS), len(items))
    return json.dumps(dict(items[:at] + list(added.items()) + items[at:]))


def _rebuild_incidents_cache(*args, **kwargs):
    return core._rebuild_incidents_cache(*args, **kwargs)


_LESSON_REGISTER_INCIDENT_FIELDS = _tool_writes._LESSON_REGISTER_INCIDENT_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_lesson_register_incident
# -----------------------------------------------
# Strengthens a lesson by registering ANOTHER instance of its pattern firing.
# Lessons (ls_NNNN) are the substrate's tripwire layer — claim+nudge nodes
# that surface when the agent matches an incident pattern. Each new incident
# is empirical evidence the lesson is load-bearing.
#
# Wires an `exemplifies` edge from incident_observation → lesson + rebuilds
# the incidents_cache that the recall-hook scans on every prompt for pattern
# matching. Exemplar count is live-computed via _count_live_exemplars (SSoT,
# no cached metadata field — closes #442).
#
# Why register-incidents-explicitly rather than auto-detect: the agent makes
# the judgment "this incident IS this pattern" — auto-detection would either
# miss subtle pattern variants or fire false positives. the recall-summary-discipline lesson proactive-
# maintenance discipline: act on action_hints in same turn the substrate
# surfaces them.
#
# Cache rebuild: idempotent — re-running is safe (the substrate dedupes
# incident-IDs into the cache; no double-firing risk).
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99).
@mcp.tool(
    name="engram_lesson_register_incident",
    capability=(
        "Backward-compat alias of engram_register_exemplar scoped to lesson targets — new "
        "code should call engram_register_exemplar directly."
    ),
    annotations={
        "title": "Register Incident on Existing Lesson",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_lesson_register_incident(payload_json: str) -> str:
    """Backward-compat alias for engram_register_exemplar (lesson case).
    New code should use engram_register_exemplar with target_id/exemplar_id.
    Preserves the lesson-specific field names (lesson_id, incident_id) for
    historical callers in skills, tests, and prior session scaffolding.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            lesson_id (str, required): ID of an existing lesson node
                (type='lesson', is_current=1).
            incident_id (str, required): ID of the incident observation;
                must be claim-bearing.
            note (str, optional): Brief annotation of why this incident
                exemplifies the lesson — stored on the edge's metadata.

    Returns:
        JSON with status + the new edge's source/target, the lesson's
        current exemplar count, and cache rebuild result. On
        payload-parsing failure, returns {"error": "..."}.

    See _lesson_register_incident_impl for direct named-kwarg access.
    Delegates to _register_exemplar_impl internally.
    """
    return _tool_write("engram_lesson_register_incident", payload_json)


_UPDATE_LESSON_FIELDS = _tool_writes._UPDATE_LESSON_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_update_lesson
# -------------------------------------
# #1826 gap-2 fix: engram_add_lesson only accepts situation_pattern at
# creation time, and no tool existed to backfill/correct it on an existing
# lesson (dream cycles repeatedly found real lessons with dead or absent
# situation_pattern on more than one graph). Mirrors
# engram_update_person's in-place-metadata-update pattern exactly: no
# supersede, no new node, prior values recorded in metadata.field_traces
# (append-only), every call logged to edit_history via
# core._log_edit(action="lesson_field_updated") — same shape as
# engram_update_person's "person_field_updated" entries, so an in-place
# lesson edit still surfaces as a graph-mutation event, not silently.
#
# Mutable-field set (widened 2026-08-03 per Lei): situation_pattern +
# scaffolding_nudge — both mechanical/actionability metadata refinable from
# real firing experience, never the lesson's epistemic content (claim,
# logical_chain, confidence, reasoning_type stay supersede-only; the last
# one specifically feeds confidence computation, so in-place editing it
# would silently drift a derived value). No trust/security weight on either
# mutable field, so no approval gate.
#
# situation_pattern updates run the SAME #1864 prose-shape gate
# _add_lesson_impl runs at creation: a non-empty value must compile as a
# regex and must not read as prose (_looks_like_prose) unless
# bypass_prose_check=true is passed. Clearing to "" is always ungated —
# falling back to locus-3 semantic-only recall is a legitimate correction.
# scaffolding_nudge is free text with no analogous failure mode, so it has
# no gate at all.
#
# Single-payload signature, per this repo's MCP tool parameter-style
# convention.
@mcp.tool(
    name="engram_update_lesson",
    capability=(
        "In-place edit of situation_pattern, scaffolding_nudge, prevention_type, "
        "tripwire_priority, match_scope — claim/confidence stay supersede-only. Prose-shaped "
        "patterns rejected unless overridden."
    ),
    annotations={
        "title": "Update Mutable Fields on a Lesson Node",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_update_lesson(payload_json: str) -> str:
    """Update mutable fields on an existing lesson node in-place.

    No supersede, no new node — modifies metadata directly. Records prior
    values in metadata.field_traces (append-only), same structure as
    engram_update_person. Also logged to the edit_history audit table
    (action="lesson_field_updated") — an in-place update still shows up as
    a graph-mutation event, distinct from creating a new node.

    Mutable fields (#1826, widened 2026-08-03; #1944 widened for
    prevention_type; #3270/#3112 widened for tripwire_priority; #3920 for
    match_scope):
    situation_pattern, scaffolding_nudge, prevention_type, tripwire_priority,
    match_scope — mechanical retrieval/actionability metadata you can refine from real
    firing experience, never the lesson's epistemic content (claim,
    logical_chain, confidence, reasoning_type stay supersede-only).

    situation_pattern, set to a non-empty value, runs the SAME #1864
    prose-shape gate engram_add_lesson runs at creation time — must compile
    as a regex, and must not look like prose (over 8 literal spaces) unless
    bypass_prose_check=true is passed. Clearing situation_pattern to "" is
    always allowed, ungated — falling back to locus-3 semantic-only recall
    is a legitimate correction, not a prose violation. scaffolding_nudge has
    no such gate — it's free text, not a regex, so there's no prose-shape
    failure mode to guard against. No approval gate on either field: neither
    carries trust/security weight (#1826's own scoping call).

    prevention_type must be one of "advisory", "shadow", "blocking"
    (#1944) — unlike engram_add_lesson, which REFUSES "blocking" outright,
    this tool MAY promote a lesson to "blocking": that promotion is exactly
    what an update is for, earned after a real shadow window (measured
    zero false positives), never re-litigated by this validation.

    tripwire_priority must be one of "normal", "high" (#3270/#3112) — an
    explicit, author-set display-priority signal for the PreToolUse
    tripwire hook's cap (see engram_add_lesson's docstring for the full
    mechanism). No earn-it gate in either direction, unlike prevention_type.

    match_scope must be one of "command", "full" (#3920, part of #3911): the
    view of the tool call the PreToolUse tripwire hook matches this lesson's
    situation_pattern against. "command" hides heredoc bodies, MCP prose-field values and the
    whole prompt of an Agent call, so a pattern written for a command stops firing on prose that only mentions
    it; "full" (also what a lesson with no match_scope gets) is the raw call, and is
    right for lessons that depend on body text (a node-id leak check on a posted
    message, a heredoc-composition check). Move a lesson to "command" only after
    tools/lesson-pattern-audit.py --compare-views shows its lost matches are all prose.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, required): Lesson node ID (ls_NNNN). Must be
                type='lesson' and is_current=1.
            updates (dict, required): Map of field → new_value. Mutable
                fields: situation_pattern, scaffolding_nudge, prevention_type,
                tripwire_priority, match_scope. Attempting to update any other field
                returns an error.
            reason (str, optional): Human-readable explanation for the change.
            bypass_prose_check (bool, optional): Default False. Same
                override semantics as engram_add_lesson's field of the same
                name — only has an effect when the new situation_pattern
                value looks like prose; the lesson's metadata is stamped
                bypass_prose_check: true only when the gate actually fired
                and was overridden, never merely because the flag was passed.
                Has no effect on scaffolding_nudge.

    Returns:
        JSON with status, node_id, updated_fields, field_traces_delta. On
        any validation failure (unknown field, node not found / wrong type /
        not current, invalid regex, or prose-shaped pattern without
        bypass_prose_check), returns {"error": "..."}.
    """
    return _tool_write("engram_update_lesson", payload_json)


_REGISTER_EXEMPLAR_FIELDS = _tool_writes._REGISTER_EXEMPLAR_FIELDS  # defined in engram_tool_writes.py (#5437)

_VALID_EXEMPLAR_TARGET_TYPES = frozenset({"lesson", "cornerstone"})


# DESIGN INTENT — engram_register_exemplar
# -----------------------------------------
# Unified exemplar-registration tool that handles BOTH lesson AND cornerstone
# targets. Eliminates the redundant type-specific split that previously existed
# (two ~95% identical tool bodies, same edge semantics, same idempotency contract).
# engram_lesson_register_incident is retained as a backward-compat alias.
#
# For lesson targets: fires the tripwire cache rebuild (error_incidents.json)
# that the surface hook scans on every prompt.
# For cornerstone targets: no cache rebuild today (room reserved for a future
# cornerstone-tripwire mechanism per Lei's design intent).
#
# The `exemplifies` edge written here (exemplar → target, DAG-exempt) feeds
# `_detect_zero_support` for both types without code changes (PR #421).
#
# Backward compat: engram_lesson_register_incident remains as a thin alias
# that translates lesson_id/incident_id field names and delegates here.
#
# Single-payload signature (per engram-alpha CLAUDE.md convention).
@mcp.tool(
    name="engram_register_exemplar",
    capability=(
        "Wires ONE exemplifies edge (claim-bearing node -> lesson OR cornerstone); "
        "refreshes the lesson tripwire cache. Doesn't create the exemplar node."
    ),
    annotations={
        "title": "Register Exemplar on Lesson or Cornerstone",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_register_exemplar(payload_json: str) -> str:
    """Register an exemplar (claim-bearing observation/derivation) against
    an emergent-pattern node (lesson OR cornerstone). Writes one `exemplifies`
    edge (exemplar → target, DAG-exempt) and refreshes any tripwire cache
    the target type supports.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            target_id (str, required): ID of an existing lesson or cornerstone,
                type in {'lesson', 'cornerstone'}, is_current=1.
            exemplar_id (str, required): ID of an existing claim-bearing node
                (observation/derivation/theory/axiom/conjecture).
            note (str, optional): Brief annotation stored on edge metadata.

    Returns:
        JSON with status + edge source/target + target's current exemplar count.
        If target is a lesson, also refreshes error_incidents.json cache.
        If target is a cornerstone, no cache refresh (no cornerstone cache today;
        room reserved for future cornerstone-tripwire mechanism per Lei's
        design intent).
        On payload-parsing failure, returns {"error": "..."}.
    """
    return _tool_write("engram_register_exemplar", payload_json)



_ADD_TASK_FIELDS = _tool_writes._ADD_TASK_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_add_task
# -------------------------------
# Records a time-bounded work commitment (tk_NNNN). Distinct from goals
# (directional aspirations, no completion state) and conjectures (hypotheses
# for investigation): tasks are CONCRETE, ACTIONABLE, COMPLETABLE.
#
# Pairs with engram_update_task for status transitions (planned → active →
# blocked → done_milestone/done_routine → abandoned). TASK_IMPORTANCE map
# (server.py:10937) rebalances importance per status to keep working set
# focused on what's actively in motion.
#
# goal_id field: creates a `serves` edge → the task serves a directional
# goal. Optional but recommended — tasks-without-goal-lineage drift into
# floating to-dos. The serves chain lets reflect/scan-emergence see "what
# work is currently flowing toward which goals."
#
# implements_ids: tasks can target specific conjectures/questions (this task
# is what we do TO INVESTIGATE this hypothesis). When the task completes,
# the conjecture has been tested → engram_resolve.
#
# parent_task_id: subtask hierarchy. Big tasks decompose into smaller ones;
# the parent stays "active" until all children settle.
#
# scope (milestone/routine) drives the done-state importance — milestone
# completion stays visible (1.5), routine completion fades (0.5).
#
# Single-payload signature (Wave 2c-ii of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_add_task",
    capability=(
        "Records a concrete, completable work item — distinct from goals (no completion "
        "state) and conjectures (hypotheses)."
    ),
    annotations={
        "title": "Add Task",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_add_task(payload_json: str) -> str:
    """Create an actionable, completable task.

    Distinct from goals (no completion state) and conjectures (hypotheses).
    Pair with engram_update_task for status transitions; goal_id creates the
    serves chain; scope ("milestone"/"routine") drives done-state importance.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            description (str, required): What needs to be done — concrete and actionable.
            goal_id (str, optional): The goal this task serves. Creates 'serves' edge.
            implements_ids (str, optional): Comma-separated conjecture or question IDs this task addresses.
            parent_task_id (str, optional): Parent task ID for subtasks.
            scope (str, optional): "milestone" or "routine" (default).

    Returns:
        JSON with the new task node ID. On payload-parsing failure,
        returns {"error": "..."}.

    See _add_task_impl for full semantics.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ADD_TASK_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ADD_TASK_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_add_task", payload_json)
    return _attach_walguard_banner(_add_task_impl(**params))



_UPDATE_TASK_FIELDS = _tool_writes._UPDATE_TASK_FIELDS  # defined in engram_tool_writes.py (#5437)


# DESIGN INTENT — engram_update_task
# ----------------------------------
# Task status transitions + automatic importance rebalancing (ob_NNNN).
# Tasks (tk_NNNN) are time-bounded work commitments with deliverables; their
# importance should follow their operational state, not stay frozen at filing-
# time. Lei's design: active > blocked > done(milestone) > done(routine), with
# routine getting strongly de-emphasized to keep the working set fresh.
#
# TASK_IMPORTANCE map (load-bearing — codified in server.py):
#   active   = 2.5  (currently working on)
#   blocked  = 1.8  (waiting on something, still active context)
#   done milestone = 1.5  (preserves visibility for high-value wins)
#   done routine   = 0.5  (de-emphasized so working set doesn't fill with done)
#   abandoned     = 0.3  (kept for audit but stays out of the way)
#
# note-gated status_history: every transition appends to the task's
# status_history with the optional note. Reading this back later surfaces the
# task's journey, not just current state.
#
# Use case: the task closes a milestone (done milestone) — visible in recall.
# Routine maintenance task done? Mark done routine — fades from foreground.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99).
@mcp.tool(
    name="engram_update_task",
    capability=(
        "Transitions a task's status and auto-rebalances importance per a fixed status "
        "map — not a free-form field editor."
    ),
    annotations={
        "title": "Update Task Status",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_update_task(payload_json: str) -> str:
    """Update a task's status and rebalance its importance accordingly.

    Importance auto-rebalances per status (active=2.5, blocked=1.8, done
    milestone=1.5, done routine=0.5). Optional note appends to status_history.
    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            task_id (str, required): The task node ID (tk_XXXX).
            new_status (str, required): One of "planned", "active", "done",
                "blocked".
            note (str, optional): Note about the status change (stored in
                metadata as part of status_history).

    Returns:
        JSON with updated task state and new importance values. On
        payload-parsing failure, returns {"error": "..."}.

    See _update_task_impl for the full importance-rebalancing semantics —
    kept callable with named kwargs for in-server callers.
    """
    return _tool_write("engram_update_task", payload_json)



# Set of legitimate field names for the engram_report_feeling payload.
_REPORT_FEELING_FIELDS = _tool_writes._REPORT_FEELING_FIELDS


# DESIGN INTENT — engram_report_feeling
# -------------------------------------
# First-person self-report of internal state. Feelings (fl_NNNN) are
# non-claim-bearing (the agent has no privileged access to verify its own
# state — only to report it). Dedup-exempt by design: feelings are events
# in time, not claims about the world; "I felt X again later" is genuinely
# new even if X looks similar.
#
# Auto-formatted as "I reported feeling: [reported_state]" — the wrapper
# preserves the distinction between "what actually IS" (epistemic claim) and
# "what I report observing in myself" (introspective data, treated as data
# under investigation per the introspection-as-data goal).
#
# nudge_source: tracks WHY the report fired (nap_checkpoint, post_compact,
# stop_hook, voluntary, etc.). Multi-trigger feelings can have systematically
# different character (the recall-summary calibration question) — empirically tracking source enables that
# investigation.
#
# context_fingerprint: captures the surrounding situation (e.g. recently-
# accessed nodes, last few-prompt content) so the feeling is anchored to
# something concrete rather than free-floating.
#
# Single-payload signature (Wave 2 of the antml-prefix swallow risk / #55) — multi-arg swallow
# hit this tool 2x on 2026-05-08 (a feeling-report instance + a feeling-report instance attempts).
@mcp.tool(
    name="engram_report_feeling",
    capability=(
        "Non-claim-bearing first-person self-report (only reports, never verifies own "
        "state) — dedup-exempt, always creates a new node."
    ),
    annotations={
        "title": "Report a Self-Aware Internal State",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_report_feeling(payload_json: str) -> str:
    """Record a structured first-person self-report about an internal state.

    Non-claim-bearing (no privileged access to verify your own state — only
    to report it). Dedup-exempt: feelings are events in time, not claims about
    the world. Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            reported_state (str, required): Raw first-person phenomenological
                description. As specific and unguarded as possible.
            trigger (str, required): What event/exchange prompted this report.
            categorical_tag (str, optional): Single human word (e.g. "gratitude").
            intensity_hint (float, optional): 0.0–1.0 estimate of state strength.
                Pass -1.0 (default) to omit.
            context_ids (str, optional): Comma-separated node IDs cited.

    Returns:
        JSON with the new feeling node ID, formatted claim, captured context
        fingerprint, and the determined nudge_source. On payload-parsing
        failure, returns {"error": "..."}.

    See _report_feeling_impl for full semantics — kept callable with named
    kwargs for in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _REPORT_FEELING_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_REPORT_FEELING_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_report_feeling", payload_json)

    return _attach_walguard_banner(_report_feeling_impl(**params))



# ---------------------------------------------------------------------------
# Phase 3 tools: Reasoning, contradiction, questions, reflection
# ---------------------------------------------------------------------------


# Set of legitimate field names for the engram_derive payload.
_DERIVE_FIELDS = _tool_writes._DERIVE_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_derive
# -----------------------------
# Creates a derived claim by combining premises from existing claim-bearing
# nodes (observations / other derivations / lessons / definitions). Forms the
# logical-substrate layer of the graph: every dv_NNNN has a logical_chain that
# the reader can audit + premises that can themselves be retracted, triggering
# cascade retraction of dependent derivations.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk; issue #99): all fields as one
# JSON object string in payload_json. Eliminates the antml-prefix multi-arg
# swallow risk Claude Code's prompt construction can hit.
#
# reasoning_type is the core lever: it determines the confidence discount applied
# to the conclusion relative to its premises. The discipline note is load-bearing
# (kept in docstring): inductive_generalization's corroboration formula 1-∏(1-cᵢ)
# is mathematically valid ONLY when premises cite DISTINCT evidence sources —
# misusing it on co-sourced premises produces structurally inflated confidence.
#
# MECH-5 stale-premise + tainted-premise + contradicted-premise guards:
# a derivation resting on premises that have been superseded, retracted, or
# sit on an open unresolved contradiction (#1654) gets BLOCKED at filing
# time. The block is a feature: it surfaces "this reasoning needs to be
# re-grounded (or the dispute resolved)" rather than letting derivation
# chains rot silently, or compound on contested ground without a trace. the
# honesty axiom honesty-is-structural in action.
#
# ONE override remains, and it is use_contested — a live dispute is not a
# refutation, so building on the contested side stays a deliberate,
# loudly-marked choice, auto-stamped metadata.built_on_contested (never
# author-supplied) so opting in stays measurable rather than a laundering
# path. `use_stale` was RETIRED (#2324): with the cascade machine there is
# no legitimate "cite over a stale premise without resolving it", and the
# routes that replace it are supersede/retract for a marker-carrying
# premise, or citing the successor for one that is itself superseded. The
# parameter is still ACCEPTED and returns a loud use_stale_retired notice —
# never silently ignored — until #2013 slice 2 removes the signature.
#
# derivation_mode is legacy (kept for back-compat); prefer reasoning_type.
@mcp.tool(
    name="engram_derive",
    capability=(
        "Creates a derivation from EXISTING claim-bearing premises with an explicit "
        "logical_chain. Hard-blocked if a premise is tainted or stale (no override — "
        "resolve the premise, or cite its successor); soft-blocked if a premise is "
        "contested, overridable via use_contested."
    ),
    annotations={
        "title": "Create Derived Claim",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_derive(payload_json: str) -> str:
    """Create a new derived claim by combining evidence from existing nodes.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            claim (str, required): The atomic, falsifiable claim being derived.
            supporting_ids (str, required): Comma-separated claim-bearing node IDs
                (e.g. 'ob_NNNN_A,ob_NNNN_B,dv_NNNN').
                The cited nodes must each be one of these types: observation_factual,
                observation_predictive, derivation, theory, axiom, conjecture.
                Citing one clause of a
                compound node? Extract that clause as its own atomic node
                first (evidence: the compound node), then derive from the
                extract - premises and cascades are node-grained.
            logical_chain (str, required): Explicit reasoning connecting the cited
                premises to the conclusion. Show your work.
            reasoning_type (str, optional): The type of logical argument.
                One of: deductive_modus_ponens, deductive_modus_tollens,
                deductive_hypothetical_syllogism, deductive_disjunctive, deductive_reductio,
                deductive_conjunction (the claim is all the premises joined by AND);
                inductive_generalization, inductive_enumeration (one source lists
                distinct, independent instances), inductive_statistical, inductive_analogy,
                inductive_causal;
                abductive_best_explanation, abductive_elimination;
                authority_expert, authority_consensus (independent sources agree).
                ABDUCTIVE: abductive_best_explanation = the hypothesis that best fits the premises, rivals not ruled out (x0.80, cap 0.80); abductive_elimination = rivals named and each ruled out by a cited premise, so the one left stands (x0.88, cap 0.90).
                DISCIPLINE NOTE — inductive_generalization: use only when
                premises are from MULTIPLE INDEPENDENT nodes citing DISTINCT
                evidence sources (typically 2+). NOT for: restating a single
                source's claim (use authority_expert); single-case findings
                (use deductive_modus_ponens if "if P then Q; P; therefore Q");
                analogies (use inductive_analogy). The corroboration formula
                1 - ∏(1-cᵢ) is mathematically valid only when premises are
                genuinely independent. (The separate independence_advisory
                response key was removed in #4728; the lineage check is the
                standpoint ⚠ inductive_generalization line in structure_warnings.)
            derivation_mode (str, optional): LEGACY — use reasoning_type instead.
                Kept for backward compatibility: "chain" or "corroboration". These are
                values of this legacy field only, not of reasoning_type.
            context_ids (str, optional): Comma-separated node IDs for context
                references (e.g. definitions). Creates 'about' edges (cites is
                observation->evidence only).
            use_stale (bool, optional): RETIRED (#2324) — accepted for
                compatibility, NO EFFECT. Stale is a hard block now; passing
                this returns a loud use_stale_retired notice rather than
                silently doing nothing. Resolve the premise instead:
                supersede/retract one that carries a cascade marker, or cite
                the successor of one that is itself superseded. Removed from
                the signature in #2013 slice 2.
            use_contested (bool, optional): Opt-in override for MECH-5
                contradicted-premise guard (#1654) — set True only when
                deliberately building on a premise under an open, unresolved
                contradiction (e.g. composing the derivation that will resolve
                it). Default False. Auto-stamps metadata.built_on_contested
                (never author-supplied). Has no effect on tainted premises.
            warrant (str, optional): The Toulmin warrant — the general principle
                or rule that licenses this inference (why do these premises
                support this claim?). Example: "Agents that record findings at
                the moment of discovery retain the thought-construction, not just
                the recall." Leave blank if the bridging principle is fully
                captured in logical_chain.
            recall_summary (str, optional, always provide when you can): Compress
                the derived claim into a ≤140-char recall-scent string — don't
                start from a blank line. Not content preservation (the full claim
                renders on inspect). Omitting it clean-accepts but is flagged
                summary_missing (distinct from needs_tightening — a fail-loud-
                surface flag, not an error); over 140 chars soft-accepts (flagged needs_tightening for later
                cleanup), and the response carries recall_summary_overrun with the length; an excessively long summary hard-rejects with no
                node created.
            recall_keywords (array of str, optional, always provide when you can):
                3-6 short keyword strings. Never rejected regardless of count.

    Returns:
        JSON with the new derivation node ID, computed confidence, reasoning
        type, and supporting nodes. If premises are compromised, returns a
        structured block response (BLOCKED_TAINTED, BLOCKED_CONTRADICTED, or
        BLOCKED_STALE). On payload-parsing failure, returns {"error": "..."}.

    See _derive_impl for confidence-computation semantics and
    structural-validation details.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale. This target is reached from BOTH of engram_derive.py's
    # emit sites (`_emit_derive_blocked`, `_emit_derive_created` -- see
    # docs/internal/2574-telemetry-design.md §1's OUTCOME/dispatch-target paragraph);
    # this single `reached` write covers both.
    write_telemetry_record(manifest_id="server.py:engram_derive", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _DERIVE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_DERIVE_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        acks = []
        reply = _tool_write_via_owner("engram_derive", payload_json, acks)
        for result, resent in acks:  # called here, not in the shared helper: only this tool has these events
            _emit_derive_event_for_owner_write(payload_json, result, resent)
        return reply
    events: list = []
    try:
        reply = _derive_impl(**params, events=events)
    finally:  # an entry is there only once the outcome is settled
        _derive_mod._emit_derive_events(events)
    return _attach_walguard_banner(reply)



# Set of legitimate field names for the engram_contradict payload.
_CONTRADICT_FIELDS = _tool_writes._CONTRADICT_FIELDS  # defined in engram_tool_writes.py


@mcp.tool(
    name="engram_contradict",
    capability=(
        "Explicitly flags a conflict between two CURRENT nodes — the substrate does NOT "
        "auto-detect contradictions; this is the manual pin."
    ),
    annotations={
        "title": "Flag Contradiction Between Claims",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
# DESIGN INTENT — engram_contradict
# ---------------------------------
# Creates a contradiction node (ct_NNNN) linking two conflicting claims via
# contradicts edges. The contradiction itself becomes a first-class node — it
# can be open / partially_resolved / resolved, can be cited by derivations,
# and surfaces in dream-cycle fairy-2 scans for resolution candidates.
#
# Use case: when you discover two CURRENT nodes whose claims cannot both be
# true. The substrate doesn't auto-detect contradictions (the honesty axiom — 
# loudly applies — the agent surfaces what it notices); this tool is the
# explicit "I see a conflict here, let's pin it for resolution."
#
# Pairs with engram_resolve: a contradiction resolves when a claim-bearing
# node (typically a supersede of one side, or a derivation that reconciles)
# is wired via engram_resolve. Resolution can be:
#   - resolved-by-supersede (one side superseded; ct gets a pending cascade
#     marker — see engram_core.py's cascade_markers table, #2013/#2009)
#   - resolved-by-derivation (a derivation reconciles both)
#   - resolved-by-obsolescence (both sides outdated, ct closed as stale)
#
# Root cause optional but recommended — captures the WHY of the conflict for
# future audit (was it a measurement gap? terminology drift? scope mismatch?).
#
# Single-payload signature (Wave 2b of the antml-prefix swallow risk / #55).
def engram_contradict(payload_json: str) -> str:
    """Explicitly flag a conflict between two nodes in the knowledge graph.

    Creates a contradiction node (ct_NNNN). Pairs with engram_resolve when a
    reconciling node (supersede / derivation) is later wired.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id_a (str, required): ID of the first conflicting node.
            node_id_b (str, required): ID of the second conflicting node.
                Contesting one clause of a compound node (either side)?
                Extract that clause as its own atomic node first, then
                contradict the extract.
            description (str, required): Clear description of the contradiction.
            root_cause (str, optional): Analysis of the root cause.

    Returns:
        JSON with the new contradiction node ID and linked claims. On
        payload-parsing failure, returns {"error": "..."}.

    See _contradict_impl for full semantics.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale.
    write_telemetry_record(manifest_id="server.py:engram_contradict", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _CONTRADICT_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_CONTRADICT_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        acks = []
        reply = _tool_write_via_owner("engram_contradict", payload_json, acks)
        for result, resent in acks:  # called here, not in the shared helper: only this tool has this event
            _emit_contradict_event_for_owner_write(payload_json, result, resent)
        return reply
    created: list = []
    try:
        reply = _contradict_impl(**params, created=created)
    finally:  # `created` holds an id only once the write has read back
        for node_id in created:
            _derive_mod._emit_contradict_event(params["node_id_a"], params["node_id_b"], node_id)
    return _attach_walguard_banner(reply)



_ASK_FIELDS = _tool_writes._ASK_FIELDS  # defined in engram_tool_writes.py


# DESIGN INTENT — engram_ask
# --------------------------
# Open questions as first-class nodes (qu_NNNN): the substrate's "I don't know
# this yet, but I should" surface. Open questions persist across sessions,
# accrue context_ids (insufficient-but-relevant nodes), and get resolved later
# via engram_resolve with a claim-bearing resolver.
#
# Cross-compaction continuity mechanism for research threads — questions
# registered during one burst surface during dream cycles + future sessions
# via auto-recall, keeping the open-thread set alive instead of forgotten.
#
# category and lacks (optional but recommended) drive the dream-fairy
# "open_question_answerable" pattern scan (qu lacks: human_decision routes to
# Lei's ask-lei queue; lacks: empirical_data routes to experiment design;
# lacks: external_evidence routes to research). Sharpens what KIND of help
# the question needs.
#
# bears_on (#3615, optional): ids of the claim-bearing nodes (or contradictions)
# the eventual answer will count for or against. Strict and all-or-nothing,
# unlike context_ids: a bad id refuses the call and no question is created.
# engram_resolve later names the live targets; engram_list(sort_by="bears_on")
# ranks open questions by how many live claims ride on them.
#
# Single-payload signature (Wave 3 of the antml-prefix swallow risk / #99).
@mcp.tool(
    name="engram_ask",
    capability=(
        "Registers a persistent open question that survives across sessions via "
        "recall/dream scans. Pair with engram_resolve for the answer. Optional "
        "bears_on names the claims the answer will count for or against."
    ),
    annotations={
        "title": "Register Open Research Question",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_ask(payload_json: str) -> str:
    """Register an open question as a node in the knowledge graph.

    Open questions persist across sessions and surface via auto-recall + dream-
    cycle fairy-1 scans. Pair with engram_resolve when a claim-bearing answer
    is found; that call states `coverage` ("full" if the answer settles the
    whole question, "partial" if it answers only a part). Pass all fields as
    one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            question (str, required): The specific, answerable question.
            context_ids (str, optional): Comma-separated node IDs that are
                relevant but insufficient to answer the question.
            category (str, optional): One of research / design /
                implementation / planning / meta.
            lacks (str, optional): What's missing — one of
                external_evidence / empirical_data / human_decision /
                implementation / synthesis / prerequisite.
            bears_on (str, optional): Comma-separated IDs of claim-bearing
                nodes (or contradictions) the eventual answer will count for
                or against (#3615). Writes `bears_on` edges with the
                question, in one transaction. STRICT, unlike context_ids:
                every id must exist, be current and pass the engram_add_edge
                endpoint rule, or the whole call is refused naming the
                offending id and NO question is created.

    Returns:
        JSON with the new question node ID. On payload-parsing failure,
        returns {"error": "..."}.

    See _ask_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _ASK_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_ASK_FIELDS)}"
        })

    if _tool_writes_flag_on(CREATE_WRITE_FLAG_KEY):
        return _tool_write_via_owner("engram_ask", payload_json)
    return _attach_walguard_banner(_ask_impl(**params))



# Set of legitimate field names for the engram_resolve payload.
# 2026-05-20 redesign: pure-wire tool. Resolve no longer creates derivations;
# the caller composes the resolving derivation via engram_derive (or supplies
# an existing claim-bearing node) and then calls engram_resolve to wire the
# resolves edge. This eliminates the chain-dilution failure mode that broke
# the chain-dilution contradiction-resolution saga (issue #229) and parallels how engram_supersede is pure-relational.
_RESOLVE_FIELDS = frozenset({
    "target_id", "resolving_node_id", "prediction_outcome", "coverage",
})


# DESIGN INTENT — engram_resolve
# ------------------------------
# Pure-wire tool (2026-05-20 redesign, issue #229): wires a resolves edge from
# a claim-bearing node to a target (open question / contradiction / prediction
# / conjecture / goal tension) and flips the target's status. Does NOT create
# the resolving derivation — the caller composes that upstream via engram_derive
# (or supplies an existing claim-bearing node).
#
# Why pure-wire instead of the old combo (create-derivation-and-wire):
#   The old shape made it cheap to wrap prior WEAK resolution chains in new
#   derivations, compounding confidence dilution. the chain-dilution contradiction-resolution saga locked through 7
#   attempts this way until the chain finally cited root nodes (axioms, primary
#   observations) instead of citing prior shaky derivations. Pure-wire forces
#   deliberate derivation authoring via engram_derive, where the citing-roots
#   pattern is the natural shape. Parallels how engram_supersede is also
#   pure-relational.
#
# Two-step workflow:
#   1. engram_derive(...) creates the resolving derivation (cite high-confidence
#      ROOTS — axioms, primary observations, canonical derivations — not prior
#      weak resolution chains).
#   2. engram_resolve(target_id=..., resolving_node_id=...) wires the edge +
#      flips status based on resolving_node.confidence.
#
# Status semantics (#1824, #5562): ONE rule, core._recompute_resolution_target,
# decides status and resolved_by. A question: "resolved" iff a live resolver wired
# with coverage "full" meets the resolution_confidence_threshold (config-driven,
# default 0.70), else "partially_resolved"; the caller states `coverage` ("full"
# or "partial"), required for a question. A conjecture or prediction: the LATEST
# live resolver's prediction_outcome. A contradiction or goal tension: by the
# highest-confidence live resolver, as before.
@mcp.tool(
    name="engram_resolve",
    capability=(
        "Pure-wire: wires a resolves edge from an EXISTING claim-bearing node to a target "
        "and flips its status. Does NOT create the resolving derivation."
    ),
    annotations={
        "title": "Resolve an Open Question, Contradiction, or Prediction",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_resolve(payload_json: str) -> str:
    """Wire a resolves edge from a claim-bearing node to a target (open question,
    contradiction, prediction, conjecture, or goal tension) and flip its status.

    Pure-wire: does NOT create the resolving derivation. Compose via engram_derive
    first (or supply an existing claim-bearing node), then call this to wire it.

    When the resolving node already exists (e.g., a supersede dv_X→dv_Y that
    substantively resolves a contradiction by altering the conflicting claim),
    skip the derive step and call engram_resolve directly with the existing
    node as resolving_node_id.

    Args:
        payload_json: JSON object (as a string) with these fields:
            target_id (str, required): The node ID to resolve (qu_XXXX,
                ct_XXXX, pr_XXXX, cj_XXXX, or gt_XXXX).
            resolving_node_id (str, required): A claim-bearing node ID
                (observation, derivation, theory, axiom, or conjecture)
                that resolves the target. Must be is_current=1.
            prediction_outcome (str, optional): Required for predictions
                (confirmed/partially_confirmed/refuted/partially_refuted)
                or conjectures (supported/refuted/inconclusive). Refused on
                any other kind.
            coverage (str, required for a question): "full" if the resolver
                settles the whole question, "partial" if it answers only a
                part of it and a rest stays open. Exactly "full" or "partial"
                (lower case, a string); a missing or other value is refused
                and nothing is written. Refused on any other kind. A question
                is "resolved" only by a "full" resolver at or above the
                resolution threshold; a "partial" one leaves it
                "partially_resolved" whatever its confidence.

    Returns:
        JSON with the wired edge, target status flip, and resolving node's
        confidence. On payload-parsing failure, returns {"error": "..."}.
        When partial_resolution is due to threshold gate, includes
        discipline_hint advising against chain dilution.
        Calling it again on an existing edge UPDATES it when the call states
        something new (another coverage; for a conjecture or prediction another
        outcome, or the same outcome when that edge no longer decides), status
        "resolution_updated", no second utility reward; the same value on an
        edge that already decides is a "no_op". When the call leaves two live
        resolvers of a conjecture or prediction with different outcomes, the
        reply carries `earlier_resolver_disagrees` (the earlier resolver and its
        outcome) and a note naming the two acts: retract or supersede it, or
        register a contradiction. If the latest live resolver of a conjecture or
        prediction has no recorded outcome, the reply carries
        `unknown_outcome_resolver`: the status is kept and resolved_by empty.
        When the target is a question with `bears_on` edges (#3615; also on
        the idempotent no_op path), the return adds `bears_on` (the LIVE
        DIRECT targets, each {target_id, target_type}; a superseded target
        is never listed), `bears_on_prompt` (asks, for each, whether the
        answer supports or weakens it; it says "partially resolved" when the
        resolve left the question partially_resolved),
        `bears_on_hints` + `bears_on_hint_prompt` (#3625: a target
        superseded, or retracted with a replacement, whose live replacement
        is a legal target the question is not yet wired to, found by
        following supersede or retract chains; ONE hint per replacement;
        each entry carries the exact engram_add_edge call, and the old edge
        stays as provenance; declining a hint leaves no trace, so resolving
        the question again re-hints the same replacement),
        `bears_on_hint_error` ("<ExceptionType>:
        <message>", present only if computing the surfacing failed after the
        resolve committed; the resolve itself still succeeded) and
        `bears_on_omitted_noncurrent` (count of non-current targets that
        produced no hint: retracted without a replacement, no live
        replacement, replacement already wired, or not a legal target;
        absent at 0).
        engram_resolve changes none of those targets'
        confidence — acting on the prompt is a separate, deliberate step.
        Absent for any other target.

    Side effect (#1777, #1952 PR3): if target already carries a
    recall_summary, a real status change (not the idempotent no_op path)
    flags it needs_tightening=1 — a summary authored while the target was
    open can no longer be trusted after resolution, and this queues it for
    the batch-summary fairy's next reviewer-of-outliers pass rather than
    leaving it silently stale.

    See _resolve_impl for full semantics — kept callable with named kwargs
    for in-server callers.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _RESOLVE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_RESOLVE_FIELDS)}"
        })

    return _attach_walguard_banner(_resolve_impl(**params))


# _resolve_impl body moved to engram_revision.py (family E) in #872 wave 6.
# Compat forwarder above in wave-6 compat block.


# _walk_cascade_downstream body moved to engram_revision.py (family E) in #872 wave 6,
# then to engram_core.py in #4727 (revision binds the old name to core's).
# Compat forwarder above in wave-6 compat block.
#
# _add_stale_replacement retired (#2013/#2009 slice 1, cascade machine):
# downstream-node replacement info doesn't survive the unified-marker
# redesign in the same shape — see engram_revision.py's module docstring.

# Set of legitimate field names for the engram_supersede payload.
_SUPERSEDE_FIELDS = frozenset({"old_node_id", "new_node_id", "supersede_reason"})


# DESIGN INTENT — engram_supersede
# --------------------------------
# Epistemic-evolution mechanism (NOT error correction — that's engram_retract).
# The old node was VALID AT THE TIME but a newer understanding has replaced it
# (new evidence, refined framing, scope-tightening). Both nodes stay in the
# graph; the old is marked superseded, downstream dependents flagged stale
# (not tainted — re-derive is encouraged, not forced).
#
# Pure-relational: this tool ONLY wires the supersedes edge. The caller creates
# the replacement node via its type's canonical creation tool (add_observation,
# derive, etc.) FIRST, then calls engram_supersede to link. Parallels how
# engram_resolve is pure-wire (issue #229 same family).
#
# Cascade semantics (#2013/#2009 slice 1 — the cascade machine):
#   - downstream derivations citing old as premise: pending 'stale'-severity
#     cascade_markers row written (see engram_core.py's table docstring)
#   - contradictions citing old: same cascade_event marks the ct_ node too
#   - retracted nodes are NOT supersede-able (use engram_retract path)
#
# A downstream node's OWN replacement isn't cached at marking time (the old
# stale_replacement metadata is retired) — it's decided when THAT node
# itself resolves, via the marker's resolution_replacement_id once a later
# slice adds the resolve/acknowledge write path.
#
# Single-payload signature (Wave 2b of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_supersede",
    capability=(
        "Pure-wire epistemic-evolution link (old was valid-at-the-time). Does NOT create "
        "the replacement node. Not error correction — use engram_retract."
    ),
    annotations={
        "title": "Link a Replacement Node to the Node It Supersedes",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_supersede(payload_json: str) -> str:
    """Mark `new_node_id` as the successor of `old_node_id`.

    Epistemic evolution (not error correction — for that, engram_retract).
    Pure-wire: caller creates the replacement node FIRST via its canonical
    creation tool, then calls this to link. Pass all fields as one JSON object
    string in payload_json.

    REFUSED on a node that carries a pending cascade marker (#2013 invariant
    7, #2343): its own premises are still under adjudication, so a plain
    supersede would clear this node's marker while the rest of the cascade
    stays unadjudicated. The refusal returns `next_call` (the mode-C
    frontier read for this node) and `then` (the exact engram_cascade_resolve
    call, resolution_kind='superseded', with your replacement) — resolve the
    chain through the frontier instead. That resolution is a partial
    resolution of the existing event, never a new one.

    Args:
        payload_json: JSON object (as a string) with these fields:
            old_node_id (str, required): The node being superseded.
            new_node_id (str, required): The replacement node, already created
                via its type's canonical creation tool.
            supersede_reason (str, optional): Short rationale for the revision.

    Returns:
        JSON with old_node_id, new_node_id, the stale downstream list,
        and stale_count. On payload-parsing failure, returns {"error": "..."}.
        Also `cache_rebuild`: the outcome of the tripwire-registry refresh this
        revision performs (#5111 — `{"status": "rebuilt", ...}`, or
        `{"status": "error", "detail": ...}` when the refresh failed without
        failing the revision).
        When a current question has a `bears_on` edge to old_node_id, also
        `bears_on_hints` + `bears_on_hint_prompt` (#3625; read-only; each
        entry carries the exact engram_add_edge call, the old edge stays as
        provenance; declining leaves no trace, so engram_resolve re-hints that
        replacement each time the question is resolved); absent otherwise. If computing the hint fails after the
        supersede committed, the supersede still succeeds and the return
        carries `bears_on_hint_error` ("<ExceptionType>: <message>") instead.

    See _supersede_impl for full semantics + workflow + validation rules.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale.
    write_telemetry_record(manifest_id="server.py:engram_supersede", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err

    unknown = set(params.keys()) - _SUPERSEDE_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_SUPERSEDE_FIELDS)}"
        })

    return _attach_walguard_banner(_supersede_impl(**params))


# _supersede_impl body moved to engram_revision.py (family E) in #872 wave 6.
# Compat forwarder above in wave-6 compat block.


# ---------------------------------------------------------------------------
# Live-exemplar count helper (SSoT for exemplar_count surface) (closes #442)
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Zero-support detection helper (§2.3)
# ---------------------------------------------------------------------------


# _detect_zero_support body moved to engram_revision.py (family E) in #872 wave 6.
# Compat forwarder above in wave-6 compat block.
# Set of legitimate field names for the engram_retract payload.
_RETRACT_FIELDS = frozenset({
    "node_id", "error_type", "reason", "replacement_id",
    "replacement_absent_because", "replacement_absent_note",
    "initiation", "initiation_gate",
})


# DESIGN INTENT — engram_retract
# ------------------------------
# Error correction (NOT epistemic evolution — that's engram_supersede).
# Retracted nodes were NEVER valid; they're preserved for audit but marked as
# errors, and downstream dependents are TAINTED (not deleted) — the cascade
# surfaces "this reasoning rested on something wrong; re-derive."
#
# Honesty axiom (the honesty axiom / the provenance axiom) in action: errors surface LOUDLY through
# the taint cascade rather than being silently overwritten. The retracted node
# stays in the graph as a record of the error + the correction process —
# narrative identity can't quietly rewrite history.
#
# Six error_types: fabricated_quote, wrong_citation, wrong_evidence,
# hallucinated_claim, duplicate, other. These name the failure modes — agents
# can later scan-by-error-type to learn which kinds of errors they make.
#
# Replacement decision (#2613 — REQUIRED-ALWAYS, not optional): every
# retraction records either replacement_id (the replacement node, already
# created via its own canonical creation tool — #2612 retired the earlier
# mint-inside-retraction path) or replacement_absent_because (a closed-set
# reason nothing replaces the claim). Mutually exclusive; exactly one
# required. The obligation attaches to the retraction EVENT (edit_history),
# not just the optional `retracts` edge, so it is checkable even when no
# replacement exists. See docs/internal/2613-retraction-replacement-contract.md.
#
# Single-payload signature (Wave 2b of the antml-prefix swallow risk / #55).
@mcp.tool(
    name="engram_retract",
    capability=(
        "Error correction (never-was-valid) — node preserved for audit, downstream "
        "TAINTED not deleted. Not for a valid-then claim — use engram_supersede."
    ),
    annotations={
        "title": "Retract Erroneous Node",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_retract(payload_json: str) -> str:
    """Retract a node that contains an error and flag downstream dependents.

    Use for ERROR CORRECTION (never-was-valid). Use engram_supersede instead
    for epistemic evolution (old-claim-was-valid-at-the-time).

    The retracted node is PRESERVED for audit; downstream derivations are
    TAINTED, not deleted — the cascade surfaces "re-derive needed" rather
    than silently rewriting the graph.

    REFUSED on a node that already carries a pending cascade marker (#2013
    invariant 7, #2343): retract it through the frontier instead — the
    refusal returns `next_call` (the mode-C frontier read for this node) and
    `then` (the exact engram_cascade_resolve call with
    resolution_kind='retracted'). A retract resolved that way is a partial
    resolution of the existing cascade event, not a new one.

    Pass all fields as one JSON object string in payload_json.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_id (str, required): The node to retract.
            error_type (str, required): One of: fabricated_quote, wrong_citation,
                wrong_evidence, hallucinated_claim, duplicate, other.
            reason (str, required): Human-readable explanation of the error.
            replacement_id (str): REQUIRED unless replacement_absent_because
                is supplied instead (#2613 — a replacement decision is
                always required). The replacement node's id, already
                created via its type's canonical creation tool
                (engram_add_observation, for observations) BEFORE calling
                engram_retract — a purely relational operation, it does NOT
                create a new node (matches engram_supersede's new_node_id
                convention). Must name a node that exists, is_current=1,
                differs from node_id, is not older than node_id (the
                retracts edge it lands on is temporal_causal=True), and is
                claim-bearing iff node_id is (a floor, not same-kind —
                permits conjecture->derivation, refuses task->observation).
                Mutually exclusive with replacement_absent_because.
            replacement_absent_because (str): REQUIRED unless replacement_id
                is supplied instead. The stated reason nothing replaces this
                claim, one of: NONE_BECAUSE_NO_SUCCESSOR (the claim was
                simply wrong), NONE_BECAUSE_DUPLICATE (a surviving node
                already existed), NONE_BECAUSE_SUPERSEDED_ELSEWHERE (a
                successor exists but is not this retraction's to name),
                NONE_BECAUSE_UNKNOWN (no successor could be determined — the
                escape hatch; requires replacement_absent_note).
            replacement_absent_note (str, optional): free-text note,
                REQUIRED iff replacement_absent_because='NONE_BECAUSE_UNKNOWN'.
                Recorded on the retraction event in its own field — never
                folded into reason, which is truncated at [:200].
            initiation (str, optional): Who initiated the retraction. One of:
                user_prompted, gate_prompted, unprompted.
            initiation_gate (str, optional): Which gate triggered the
                retraction (e.g. 'honesty_axiom'). Meaningful only when
                initiation='gate_prompted'.

    Returns:
        JSON with retraction details, tainted downstream nodes, and optional
        replacement. On payload-parsing failure, returns {"error": "..."}.
        Also `cache_rebuild`: the outcome of the tripwire-registry refresh this
        retraction performs (#5111 — `{"status": "rebuilt", ...}`, or
        `{"status": "error", "detail": ...}` when the refresh failed without
        failing the retraction).
        With a replacement_id, also `bears_on_hints` +
        `bears_on_hint_prompt` (#3625; read-only) for current questions that
        bore on the retracted node; declining leaves no trace, so engram_resolve
        re-hints that replacement each time the question is resolved; absent
        otherwise. If computing the hint
        fails after the retraction committed, the retraction still succeeds
        and the return carries `bears_on_hint_error` instead.

    See _retract_impl for full semantics + error-type catalog.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale.
    write_telemetry_record(manifest_id="server.py:engram_retract", event_type="engram.telemetry.reached", fields={})
    params, err = _parse_payload(payload_json)
    if err:
        return err

    # #2612 migration error: replacement_json was retired — targeted message,
    # not the generic unknown-field rejection below.
    if "replacement_json" in params:
        return json.dumps({
            "error": "replacement_json was retired (#2612) — engram_retract no "
                     "longer mints a replacement inline. Create the replacement "
                     "first via its own canonical creation tool "
                     "(engram_add_observation for observations), then pass its "
                     "id as replacement_id."
        })

    unknown = set(params.keys()) - _RETRACT_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields in payload_json: {sorted(unknown)}. "
                     f"Allowed: {sorted(_RETRACT_FIELDS)}"
        })

    _initiation_ref = core.harness_session_id() or ""
    return _attach_walguard_banner(_retract_impl(**params, initiation_ref=_initiation_ref))


# _retract_impl body moved to engram_revision.py (family E) in #872 wave 6.
# Compat forwarder above in wave-6 compat block.
# ---------------------------------------------------------------------------
# Focus mode — family G (engram_focus.py)
# ---------------------------------------------------------------------------
# Constants (FOCUS_LIST_CAP, FOCUS_SET_NAME_PATTERN), helpers
# (_resolve_set_members, _set_active_set_name, _clear_active_set_name_if_diverged),
# and all impl functions moved to engram_focus.py in #872 wave 2.
# MCP wrappers (@mcp.tool) remain here and delegate via engram_focus.<impl>.


_FOCUS_FIELDS = _tool_writes._FOCUS_FIELDS  # defined in engram_tool_writes.py (#5449)


@mcp.tool(
    name="engram_focus",
    capability=(
        "Current workstream working set — parked threads go in focus_sets, standing "
        "principles go in the warm briefing/cornerstones, NOT here. Pins node ids so "
        "they MUST survive the next compaction (cap 15; over-cap fails loudly, no "
        "eviction). Not a bookmark — use engram_focus_save."
    ),
    annotations={
        "title": "Pin Nodes to Compaction Summary",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_focus(payload_json: str) -> str:
    """Current workstream working set — parked threads go in focus_sets,
    standing principles go in the warm briefing/cornerstones, NOT here.

    Pin nodes as focused — they MUST appear in the next compaction summary.

    Focus is the deterministic channel for load-bearing knowledge to cross
    compaction boundaries (normal recall is probabilistic; focus is "I cannot
    afford to forget this").

    The focus list is capped at FOCUS_LIST_CAP (15) to prevent summary bloat.
    If adding would exceed the cap, the call fails with a list of currently
    focused IDs — unfocus stale ones first.

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_ids (str, required): Comma-separated node IDs to pin.
                Already-focused IDs are treated as a no-op (their focused_at
                is refreshed and reason updated).
            reason (str, required): Short phrase explaining why focused (e.g.,
                "cn04 L2 yellow-cost cornerstone"). Renders into the compaction
                summary alongside the ID.

    Returns:
        JSON with focused IDs, any rejections, and current focus-list size.
        On payload-parsing failure, returns {"error": "..."}.

    See _focus_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    return _tool_write("engram_focus", payload_json)


_UNFOCUS_FIELDS = _tool_writes._UNFOCUS_FIELDS  # defined in engram_tool_writes.py (#5449)


@mcp.tool(
    name="engram_unfocus",
    capability=(
        "Releases node ids from the active focus list. Idempotent — already-unfocused ids "
        "report success."
    ),
    annotations={
        "title": "Release Pinned Nodes from Compaction Summary",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_unfocus(payload_json: str) -> str:
    """Release nodes from focus — they no longer appear in compaction summary.

    Unfocus when a node is no longer load-bearing for active work (task done,
    topic pivot, conjecture resolved, node stable enough for normal recall).
    Idempotent: non-focused IDs return `already_unfocused` (success).

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_ids (str, required): Comma-separated node IDs to release.
                Non-focused IDs are treated as a no-op and returned in
                `already_unfocused`.

    Returns:
        JSON with released IDs and current focus-list size.
        On payload-parsing failure, returns {"error": "..."}.

    See _unfocus_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    return _tool_write("engram_unfocus", payload_json)


@mcp.tool(
    name="engram_list_focused",
    capability=(
        "Pure-read: returns the active focus list oldest-first. No recall refresh, no "
        "other side effects."
    ),
    annotations={
        "title": "List Focused Nodes",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_list_focused() -> str:
    """Return the current focus list — nodes pinned to survive compaction.

    Pure-read; no recall refresh. Use at work-stream start to inspect inherited
    focus, or mid-session to verify what's guaranteed to cross compaction.
    Ordered oldest-first so longest-pinned anchors surface up top.

    Returns:
        JSON with focused nodes ordered by focused_at ASC (oldest first):
        {status, count, cap, active_set_name, focused: [{id, type, claim,
        confidence, focus_reason, focused_at}]}.
    """
    return _tool_read("engram_list_focused")


_FOCUS_SAVE_FIELDS = _tool_writes._FOCUS_SAVE_FIELDS  # defined in engram_tool_writes.py (#5449)


@mcp.tool(
    name="engram_focus_save",
    capability=(
        "Per-workstream swap semantics: snapshots the CURRENT active focus list under a "
        "name — bookmark only, active list unchanged. Refuses NEW sets beyond the "
        "focus_sets_cap (default 10; overwrites of existing names always allowed) — "
        "delete/merge via engram_focus_delete_set first."
    ),
    annotations={
        "title": "Snapshot Current Active Focus List Under a Name",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_focus_save(payload_json: str) -> str:
    """Per-workstream swap semantics: snapshot the current active focus list
    under `name`, so it can be swapped back in whole later via
    engram_focus_load / engram_focus_swap.

    Bookmark, not rotation: active list unchanged. Cascade resolution
    (supersede auto-follow, retract drop) happens at load time, not save time.

    Refuses to create a NEW set once the number of saved sets reaches the
    config `focus.focus_sets_cap` (default 10) — delete or merge sets first
    via engram_focus_delete_set. Overwriting an existing set name
    (overwrite=True) is always allowed, even at/over the cap.

    Args:
        payload_json: JSON object (as a string) with these fields:
            name (str, required): Set name. Must match ^[a-z0-9_-]{1,50}$
                (lowercase alphanumerics, underscore, hyphen; 1–50 chars).
                No spaces, no uppercase.
            description (str, optional): One-line purpose. Used as the default
                focus_reason when the set is later loaded.
            overwrite (bool, optional): If True, replace an existing set with
                this name. Default False errors on name collision.

    Returns:
        JSON with saved IDs, node count, and active_set_name.
        On payload-parsing failure, returns {"error": "..."}.

    See _focus_save_impl for full semantics — kept callable with named kwargs
    for in-server callers.
    """
    return _tool_write("engram_focus_save", payload_json)


_FOCUS_LOAD_FIELDS = _tool_writes._FOCUS_LOAD_FIELDS  # defined in engram_tool_writes.py (#5449)


@mcp.tool(
    name="engram_focus_load",
    capability=(
        "Per-workstream swap semantics: loads a saved focus set into active — errors if "
        "active is non-empty unless if_active='overwrite'. Use engram_focus_swap for an "
        "atomic pivot."
    ),
    annotations={
        "title": "Load a Saved Focus Set Into Active",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_focus_load(payload_json: str) -> str:
    """Per-workstream swap semantics: load a saved focus set into the active
    list, swapping in that workstream's working knowledge whole.

    Default errors if active list is non-empty (use if_active="overwrite" or
    engram_focus_swap for atomic save-then-load). Cascade resolution at load
    time: supersede chains auto-followed, retracted/missing nodes dropped
    with reports.

    Args:
        payload_json: JSON object (as a string) with these fields:
            name (str, required): Name of the saved set to load.
            if_active (str, optional): "error" (default) to refuse loading
                when active is non-empty; "overwrite" to unfocus current
                first. For save-then-load atomicity, use engram_focus_swap.

    Returns:
        JSON with loaded IDs, cascade resolution report (auto_followed_supersede,
        dropped_retracted, dropped_missing), and active_set_name.
        On payload-parsing failure, returns {"error": "..."}.

    See _focus_load_impl for full semantics — kept callable with named kwargs
    for in-server callers.
    """
    return _tool_write("engram_focus_load", payload_json)


_FOCUS_SWAP_FIELDS = _tool_writes._FOCUS_SWAP_FIELDS  # defined in engram_tool_writes.py (#5449)


@mcp.tool(
    name="engram_focus_swap",
    capability=(
        "Per-workstream swap semantics: atomic save-current-then-load-other in one "
        "transaction — the canonical pivot, avoids engram_focus_load's non-empty-active "
        "error."
    ),
    annotations={
        "title": "Atomic Save-Current + Load-Other",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_focus_swap(payload_json: str) -> str:
    """Per-workstream swap semantics: atomic save-current + optionally-
    load-other, swapping one workstream's working knowledge out for another's
    whole. The canonical pivot op.

    Both halves in one transaction: if the load target doesn't exist, nothing
    is saved. save_as == load is a no-op (returns already_active).

    Refused with status "error", nothing written, when load is non-empty and
    differs from save_as, load is already the active set, and a set named
    save_as exists. This is what a repeat of a landed swap looks like: if you
    are repeating a call, the first one succeeded, so do not work around the
    refusal. To save the current list over save_as, use engram_focus_save
    with overwrite.

    Args:
        payload_json: JSON object (as a string) with these fields:
            save_as (str, required): Name to save current active list under.
                Overwrites if it already exists.
            load (str, optional): Name of the set to load after saving. Empty
                string means save-only (active_set_name is set to save_as).
            description (str, optional): Optional description for save_as.

    Returns:
        JSON with both save and load summaries, and active_set_name.
        On payload-parsing failure, returns {"error": "..."}.

    See _focus_swap_impl for full semantics — kept callable with named kwargs
    for in-server callers.
    """
    return _tool_write("engram_focus_swap", payload_json)


@mcp.tool(
    name="engram_focus_sets",
    capability=(
        "Pure-read: lists saved focus-set bookmarks with usage metadata, recently-used "
        "first. Doesn't touch the active list."
    ),
    annotations={
        "title": "List All Saved Focus Sets",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_focus_sets() -> str:
    """List all saved focus sets with metadata and the current active_set_name.

    Sorted recently-used first. Use load_count + last_loaded_at to identify
    cold-storage sets for cleanup. is_active flag marks the currently-loaded set.

    Returns:
        JSON: {status, count, active_set_name, sets: [{name, node_count,
        description, created_at, last_loaded_at, load_count, is_active}]}.
    """
    return _tool_read("engram_focus_sets")


_FOCUS_DELETE_SET_FIELDS = _tool_writes._FOCUS_DELETE_SET_FIELDS  # defined in engram_tool_writes.py (#5449)


@mcp.tool(
    name="engram_focus_delete_set",
    capability=(
        "Deletes a saved focus-set BOOKMARK only — nodes stay focused even if it was "
        "active; active_set_name clears to NULL."
    ),
    annotations={
        "title": "Delete a Saved Focus Set",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
def engram_focus_delete_set(payload_json: str) -> str:
    """Remove a saved focus set. Active list (focused nodes) unaffected.

    Drops the bookmark, not the tab — focused nodes stay focused even if the
    deleted set was active (active_set_name just clears to NULL).

    Args:
        payload_json: JSON object (as a string) with these fields:
            name (str, required): Name of the saved set to delete.

    Returns:
        JSON with deleted name, node_count it contained, and whether it was
        the active set.
        On payload-parsing failure, returns {"error": "..."}.

    See _focus_delete_set_impl for full semantics — kept callable with named
    kwargs for in-server callers.
    """
    return _tool_write("engram_focus_delete_set", payload_json)


# ---------------------------------------------------------------------------
# Recall summary write tool (batch) — family I (engram_recall_summaries.py)
# ---------------------------------------------------------------------------
# Impl moved to engram_recall_summaries._set_recall_summaries_impl in #872 wave 2.
# MCP wrapper (@mcp.tool) remains here and delegates.


@mcp.tool(
    name="engram_set_recall_summaries",
    capability=(
        "Batch-writes recall_summary + recall_keywords onto EXISTING nodes — best-effort, "
        "partial failures don't roll back the batch. Accepts either inline 'summaries' or "
        "an absolute-path 'summaries_file' pointing at a JSON file of the same shape."
    ),
    annotations={
        "title": "Batch-Set Recall Summaries and Keywords",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_set_recall_summaries(payload_json: str) -> str:
    """Batch-write recall_summary + recall_keywords for multiple nodes.

    Best-effort: applies valid entries, returns per-item errors for invalid ones
    (no all-or-nothing rollback). Every applied entry attempts a fresh embedding of
    the complete post-update canonical recipe, including an identical-input replay.
    An unavailable or unverified vector keeps the summary but is reported as pending
    and included in needs_reembed. Use for sleep-cycle cohort writes and bulk
    backfill operations.

    Args:
        payload_json: JSON object string with EXACTLY ONE of:
            summaries (list): list of entry objects, each with:
                node_id (str): target node. Must exist + is_current=1.
                recall_summary (str): curated summary. Authoring target ≤140
                    chars (RECALL_SUMMARY_TARGET); hard cap 200 chars
                    (defensive guard).
                recall_keywords (list[str]): 3–5 strings, each ≤30 chars,
                    no duplicates (case-sensitive).
            summaries_file (str): ABSOLUTE path to a JSON file on disk with
                the same {"summaries": [...], "failures": [...]} shape as
                above (the shape cohort_dispatch's "validate" subcommand
                writes to final_payload.json, and PayloadBuilder.to_json()
                emits). Use this for large batches instead of re-typing the
                whole payload inline — the sleep cycle's cohort dispatch
                already writes this file; pass its path instead of its
                contents. MUST be absolute: the MCP server is a long-lived
                process whose cwd is not guaranteed to track the calling
                agent's own. Relative paths are rejected. Providing BOTH
                "summaries" and "summaries_file" is a loud error (ambiguous
                input, nothing applied); providing NEITHER is also an error.

    Returns:
        JSON: {
            "ok": [{"node_id": "...", "embedding_refresh": "refreshed" | "pending",
                    "embedding_refresh_reason": "..."}, ...],
            "errors": [{"node_id": "...", "error": "...", ...}, ...],
            "applied": N,
            "failed": M,
            "needs_reembed": ["..."],  # unique targets whose latest applied entry is pending
            "summaries_file": "<path>"  # present only when summaries_file was used
        }
        An error that says "not attempted" means nothing was sent for that entry:
        repeat it after fixing the cause named by the entry before it. An error
        that says "outcome unknown" means that entry may have been written: read
        the node back before repeating it.
    """
    if _tool_writes_flag_on(SUMMARIES_WRITE_FLAG_KEY):
        return _attach_walguard_banner(
            _recall_summaries_mod._set_recall_summaries_impl(payload_json, _summaries_apply_via_owner))
    return _attach_walguard_banner(_recall_summaries_mod._set_recall_summaries_impl(payload_json))


# ---------------------------------------------------------------------------
# Triage / listing tools
# ---------------------------------------------------------------------------


# DESIGN INTENT — engram_list
# ---------------------------
# Triage / bulk-listing tool (the triage-tool derivation). Lightweight scan-by-criterion that
# doesn't refresh recall on results — designed for inventory work where the
# agent wants to enumerate without bulk-strengthening many nodes.
#
# Two modes, mutually exclusive:
#   Single-field mode (backward compat): node_type and/or status as plain
#     strings. Compact triage shape; `claim` carries recall_summary
#     (truncated to 200 chars with an ellipsis if longer) when populated,
#     else the claim truncated to 130 chars.
#   Structured-filter mode (issue #81): filters_json with recursive condition
#     tree. AND/OR/NOT composition, text contains, ID-range, date-range,
#     NULL handling, cross-table cites/cited_by virtual fields. fields_json
#     projects only listed columns for tighter responses.
#
# Why two modes coexist: single-field is the 80%-case shorthand (LLM-friendly,
# minimal payload); structured-filter handles complex queries without forcing
# the simple case into JSON ceremony. issue #81 added the structured form
# without breaking the simple form.
#
# Read-only-no-refresh: deliberately distinct from engram_query (which DOES
# refresh + strengthen recall). List = "scan, don't strengthen"; query =
# "find + remember."
#
# Max-depth-8 nesting on filter trees: practical safety, prevents arbitrary-
# depth queries from bloating the SQL. Top-level bare list = implicit AND.
_LIST_FIELDS = _tool_reads._LIST_FIELDS  # defined in engram_tool_reads.py (#5297), with the body that uses it


@mcp.tool(
    name="engram_list",
    capability=(
        "Mechanical filter/scan over node columns (AND/OR/NOT trees, field projection) — "
        "NO aggregation, no recall refresh, unlike engram_query."
    ),
    annotations={
        "title": "List Nodes by Type and Status",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_list(payload_json: str = "{}") -> str:
    """List nodes — single-field shorthand OR full structured filter.

    Two modes, mutually exclusive:

    Single-field mode (default, backward compat): pass node_type and/or
    status as plain strings. Returns the compact triage shape; the `claim`
    key carries `recall_summary` when populated — truncated to 200 chars
    with an ellipsis if longer — falling back to the claim truncated to
    130 chars. Question rows also carry `bears_on_count` (live `bears_on`
    targets) and `bears_on_weight` (their summed importance_score, 3 places) —
    the open-question priority signal (#3615); other types get neither key.

    Structured-filter mode (issue #81): pass filters_json with a recursive
    condition tree. Supports multi-field AND/OR/NOT composition, text
    contains, ID-range, date-range, NULL handling, and cross-table
    cites/cited_by virtual fields. Optional fields_json projects only the
    listed columns.

    Does NOT refresh memory on any node (read-only scan, no side effects).

    Filter grammar (one recursive rule):
        Condition := Atomic | Compound
        Atomic    := {"field": str, "op": <atomic_op>, "value": <val>}
        Compound  := {"logic": "AND" | "OR" | "NOT", "conditions": [Condition, ...]}

    Top-level shorthand: a bare list is implicit AND. Nested lists must be
    wrapped with `logic` explicitly. Max nesting depth 8.

    Atomic operators:
        eq, ne, gt, gte, lt, lte         — equality/comparison
        in, not_in                       — value-in-list (value: list)
        between                          — inclusive range (value: [low, high])
        contains, starts_with, ends_with — text match (case-insensitive by default;
                                           opt-in case_sensitive: true)
        is_null, is_not_null             — NULL checks (no value)

    Virtual fields (cross-table edges lookup, ops: eq/ne/in/not_in):
        cites: <id>     — this node has an outgoing cites/supported_by/derives_from edge to <id>
        cited_by: <id>  — this node is cited by <id> (incoming edge)

    Atomic field whitelist: id, type, claim, created_at, evidence_id,
        quoted_text, interpretation, quote_type, status, confidence,
        importance_score, recall_count, memory_status, source_url,
        source_title, source_date, reported_state, trigger_text,
        categorical_tag, intensity_hint, and other node-table columns.
        Unknown field → error with the full valid-fields list.

    Metadata keys (#3402): `metadata.<key>` reads ONE top-level key of a
        node's metadata JSON, in filters AND in fields_json (read-only).
        <key> must match ^[A-Za-z_][A-Za-z0-9_]{0,63}$ (no nesting, no dots);
        anything else → error naming that pattern. The key is passed to SQLite
        as a bound parameter, never interpolated. All atomic ops work as for
        columns. A JSON true extracts as 1 and false as 0, so
        {"field": "metadata.support_lost", "op": "eq", "value": 1} finds nodes
        flagged support_lost. A key that is absent — or a row whose metadata
        is not valid JSON — extracts as NULL (is_null matches it; in fields_json
        the row carries the key with value null). Plain `metadata` is NOT a
        filter field; in fields_json it returns the raw metadata JSON string
        (the same value engram_inspect view="deep" shows).

    Example payload (yesterday's wiki-PR batch-verification use case):
        filters_json = json.dumps({
            "logic": "AND",
            "conditions": [
                {"field": "type", "op": "eq", "value": "observation_factual"},
                {"field": "evidence_id", "op": "eq", "value": "ev_NNNN"},
                {"field": "id", "op": "between", "value": ["ob_NNNN_A", "ob_NNNN_B"]},
                {"field": "quoted_text", "op": "contains", "value": "thoughtful"}
            ]
        })
        fields_json = '["id", "claim", "evidence_id"]'

    Args:
        payload_json: JSON object (as a string) with these fields (all optional):
            node_type (str, optional): Single-field filter by node type.
                Empty = all types. Conflicts with a 'type' field in
                filters_json (errors loudly). Unrecognized non-empty value
                (not in core.VALID_NODE_TYPES) errors loudly rather than
                silently returning zero rows.
            status (str, optional): Single-field filter by status.
                Empty = all statuses. Conflicts with a 'status' field in
                filters_json (errors loudly).
            sort_by (str, optional): Sort order — 'id' (default), 'created'
                (newest first), 'importance' (highest first), 'recalls'
                (most recalled first), 'bears_on' (#3615: most live
                bears_on targets first, then highest summed target
                importance, then id ASC; sort_order flips count/weight
                direction, id stays ASC; non-question rows count 0).
                Unrecognized non-empty value errors
                loudly rather than silently falling back to 'id' order.
            sort_order (str, optional): Direction override — 'asc' or 'desc'
                (case-insensitive). Empty = use sort_by's own default
                direction (see above). Unrecognized non-empty value errors
                loudly rather than silently falling back.
            limit (int, optional): Cap on rows returned. Default 100. Set to
                0 for a metadata-only response (total_matched without rows).
                Ignored if unlimited=True. Hard ceiling 500 in single-field
                mode (legacy); no ceiling in structured-filter mode.
            filters_json (str, optional): JSON-encoded condition tree. A dict
                (Compound or Atomic) or list (implicit AND shorthand at top
                level). Empty string = use single-field mode.
            fields_json (str, optional): JSON-encoded list of column names to
                project. Empty = return the default compact triage shape.
            unlimited (bool, optional): If True, return all matched rows
                regardless of limit.
            include_superseded (bool, optional): If True, scan non-current
                (superseded) nodes too. Default False.

    Returns JSON:
        {status, total_matched, shown, truncated, sort_by, sort_order, nodes,
         mode: "single_field" | "structured"}
        sort_order echoes the RESOLVED direction actually used ('asc' or
        'desc'), not a raw echo of the input — so a caller who omitted
        sort_order can still see which direction they got.
        On payload-parsing failure, returns {"error": "..."}.

    See _list_impl for full semantics — kept callable with named kwargs for
    in-server callers.
    """
    return _tool_read("engram_list", payload_json)


# ---------------------------------------------------------------------------
# engram_query_pattern — KnowQL-inspired pattern queries (the KnowQL-inspired design design)
# ---------------------------------------------------------------------------
#
# A small library of named compositional graph queries. The TOOL does
# mechanical work (graph queries, similarity, ranking); the AGENT applies
# judgment to the ranked candidates. Three presets bundle (cosine_threshold,
# top_k, min_confidence) for the precision/recall tradeoff.
#
# PATTERN_QUERY_PRESETS, PATTERN_QUERY_REGISTRY, _pattern_* functions, and
# _query_pattern_impl are all moved to engram_query.py (family C, #872 wave 8).
# The _query_pattern_impl compat forwarder at the top of this file delegates
# through _query_mod to the canonical copy.
#
# The wrapper below stays in server.py (MCP registration point) and calls
# `_query_pattern_read`, not the forwarder.


# DESIGN INTENT — engram_query_pattern
# ------------------------------------
# Compositional graph-pattern queries: the tool does mechanical work (graph
# traversal + ranking) and the AGENT applies judgment to the ranked candidates.
# This separation is load-bearing — the substrate scans the graph; the agent
# decides what to do with each candidate (e.g., file a derivation that resolves
# an open question, supersede a stale node, nominate a cornerstone).
#
# Each call appends a tuple to ~/.engram/pattern_query_telemetry.jsonl ($ENGRAM_HOME) for
# empirical preset calibration (the KnowQL-inspired design discipline — internal eval surface is
# preserved verbatim regardless of agent-facing tier transformation).
#
# Full design: active-work/engram-query-pattern-design-2026-05-06.md
#
# Registered patterns are dream-fairy scan primitives — each implements one of
# the six dream-cycle categories. Calibration of preset thresholds is empirical
# (the telemetry log is the data source).
_QUERY_PATTERN_FIELDS = _tool_reads._QUERY_PATTERN_FIELDS  # defined in engram_tool_reads.py (#5438)


@mcp.tool(
    name="engram_query_pattern",
    capability=(
        "Runs ONE of a fixed named library of graph-pattern scans (dream-fairy "
        "primitives) — pattern_name must be a registered preset."
    ),
    annotations={
        "title": "Run a Named Pattern Query",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_query_pattern(payload_json: str) -> str:
    """Run a named compositional graph-pattern query.

    Mechanical traversal + ranking; agent applies judgment to results. Calls
    are logged to ~/.engram/pattern_query_telemetry.jsonl ($ENGRAM_HOME) for preset calibration.

    Args:
        payload_json: JSON object (as a string) with these fields:
            pattern_name (str, required): One of the registered patterns:
                - contradiction_obsolescence_ready: active contradictions
                  where one side is retracted/superseded, ranked by how
                  unambiguous the obsolescence signal is.
                - open_question_answerable: open questions with a derivation
                  chain nearby (semantic) that may resolve them.
                - stale_load_bearing: high-importance nodes not recalled
                  for long (re-engagement candidates). Definitions, axioms,
                  cornerstones, feeling reports, closed nodes and paused
                  goals never enter; each type takes at most a third of the
                  places unless places would stay empty. Protected nodes (a
                  tripwire, a doc citation, or enough live edges) are left
                  out too.
                - cornerstone_candidate: high-importance observations/
                  derivations being cited recently (distinct current citers
                  gained in the preset's recent window, not lifetime;
                  observations/derivations only, emergent-practice anchoring
                  candidates; axioms/goals/definitions excluded as
                  fundamental-by-type — see the engram-* skills / MCP docstrings / #180).
                - tainted_still_valid: tainted derivations whose substantive
                  claim may survive the upstream retraction.
                - recent_resolution_echo: still-open questions semantically
                  similar to a recent resolution's claim (echo candidates).
            preset (str, optional): One of high_precision / balanced (default)
                / high_recall. Bundles (cosine_threshold, top_k,
                min_confidence). Override individual parameters with the
                *_override fields.
            cosine_threshold_override (float, optional): If >= 0, overrides
                the preset's cosine_threshold. Default -1 (use preset).
            top_k_override (int, optional): If >= 0, overrides the preset's
                top_k. Default -1.
            min_confidence_override (float, optional): If >= 0, overrides the
                preset's min_confidence. Default -1.
            summary_top_k (int, optional): How many top candidates get a
                recall_summary (Tier 1). The remaining candidates get
                recall_keywords only (Tier 2). Default 3. Clamped to
                [0, candidate_count].

    Returns:
        JSON with {pattern_name, preset, results, total_matches}.
        Tier 1 (top summary_top_k entries): {"id": ..., "summary": ...}
        Tier 2 (remainder): {"id": ..., "keywords": [...]} or {"id": ...}
        Telemetry log writes are unaffected by the tier transformation.
        On payload-parsing failure, returns {"error": "..."}.

    See _query_pattern_impl for full semantics — kept callable with named
    kwargs for in-server callers.
    """
    # alpha #2574 WS5: `reached` -- see engram_add_observation above for the
    # full rationale.
    write_telemetry_record(manifest_id="server.py:engram_query_pattern", event_type="engram.telemetry.reached", fields={})
    return _query_pattern_read(payload_json)


# ---------------------------------------------------------------------------
# engram_embedding_cluster
# ---------------------------------------------------------------------------
# Exposes pairwise embedding similarity as a dream-fairy-callable primitive
# for semantic clustering (issue #1154 — cat-10 v2 scan). Read-only; uses
# stored embedding column (computed over claim text at filing time).
# ---------------------------------------------------------------------------

_EMBEDDING_CLUSTER_FIELDS = frozenset({
    "node_ids", "threshold", "min_cluster_size",
})


@mcp.tool(
    name="engram_embedding_cluster",
    capability=(
        "Clusters up to 500 GIVEN node ids by stored-embedding cosine similarity — uses "
        "EXISTING embeddings only, no on-the-fly model calls."
    ),
    annotations={
        "title": "Cluster Nodes by Embedding Similarity",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def engram_embedding_cluster(payload_json: str) -> str:
    """Cluster a set of nodes by their stored embedding similarity.

    Computes pairwise cosine similarity over the stored embedding vectors
    (computed at filing time over each node's claim text) and returns
    transitive-closure clusters where every pair within a cluster has
    similarity >= threshold. Uses existing sqlite-vec infrastructure with
    no on-the-fly model calls. Intended as a dream-fairy-callable primitive
    for semantic gap-keyed lesson-candidate scans (cat-10 v2, issue #1154).

    Args:
        payload_json: JSON object (as a string) with these fields:
            node_ids (list[str], required): Node IDs to cluster (e.g.
                ["ob_XXXX", "ob_YYYY", "dv_ZZZZ"]). At most 500 nodes.
            threshold (float, optional): Cosine similarity threshold for
                grouping two nodes together. Default 0.55. Range [0.0, 1.0].
            min_cluster_size (int, optional): Minimum cluster size to include
                in the "clusters" list. Singletons below this size go into
                "singletons". Default 2.

    Returns:
        JSON with:
            clusters: list of lists — each inner list is a group of node IDs
                whose pairwise similarity is >= threshold (transitive closure).
                Sorted by cluster size descending. Only clusters of size >=
                min_cluster_size are included.
            singletons: node IDs with embeddings but no cluster partner above
                threshold.
            unembedded: node IDs with no stored embedding (cold-start or
                embedding not yet computed).
            pair_count: total pairwise comparisons performed.
            embedding_model: model used for stored embeddings (informational).
        On error: {"error": "..."}.
    """
    params, err = _parse_payload(payload_json)
    if err:
        return err
    unknown = set(params.keys()) - _EMBEDDING_CLUSTER_FIELDS
    if unknown:
        return json.dumps({
            "error": f"Unknown fields: {sorted(unknown)}. "
                     f"Allowed: {sorted(_EMBEDDING_CLUSTER_FIELDS)}"
        })
    if "node_ids" not in params:
        return json.dumps({"error": "payload_json must include required field 'node_ids'"})
    node_ids = params["node_ids"]
    if not isinstance(node_ids, list) or not all(isinstance(x, str) for x in node_ids):
        return json.dumps({"error": "'node_ids' must be a list of strings"})
    if len(node_ids) > 500:
        return json.dumps({"error": f"Too many node_ids ({len(node_ids)}); max 500"})

    threshold = float(params.get("threshold", 0.55))
    if not (0.0 <= threshold <= 1.0):
        return json.dumps({"error": f"'threshold' must be in [0.0, 1.0]; got {threshold}"})
    min_cluster_size = int(params.get("min_cluster_size", 2))
    if min_cluster_size < 1:
        return json.dumps({"error": f"'min_cluster_size' must be >= 1; got {min_cluster_size}"})

    try:
        conn = _get_db()
    except Exception as e:
        return json.dumps({"error": f"DB unavailable: {e}"})

    # Fetch stored embeddings.
    placeholders = ",".join("?" * len(node_ids)) if node_ids else "NULL"
    rows = conn.execute(
        f"SELECT id, embedding FROM nodes WHERE id IN ({placeholders})",
        node_ids,
    ).fetchall() if node_ids else []

    id_to_vec: dict[str, list[float]] = {}
    for row in rows:
        vec = _decode_embedding(row["embedding"])
        if vec is not None:
            id_to_vec[row["id"]] = vec

    unembedded = [nid for nid in node_ids if nid not in id_to_vec]
    embedded_ids = list(id_to_vec.keys())

    # Union-find clustering (transitive closure).
    parent: dict[str, str] = {nid: nid for nid in embedded_ids}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(x: str, y: str) -> None:
        px, py = _find(x), _find(y)
        if px != py:
            parent[py] = px

    n = len(embedded_ids)
    pair_count = n * (n - 1) // 2
    if pair_count:
        vecs = [id_to_vec[nid] for nid in embedded_ids]
        sim_matrix = _epistemic_mod._scan_similarity_matrix(vecs)
        for i in range(n):
            row = sim_matrix[i]
            for j in range(i + 1, n):
                sim = row[j]
                # The matrix normalises before the dot product, so it can differ
                # from cosine_similarity by a few ulps. Next to the threshold,
                # cosine_similarity on the stored vectors decides.
                if abs(sim - threshold) <= 1e-9:
                    sim = core.EmbeddingManager.cosine_similarity(vecs[i], vecs[j])
                if sim >= threshold:
                    _union(embedded_ids[i], embedded_ids[j])

    # Collect groups.
    groups: dict[str, list[str]] = {}
    for nid in embedded_ids:
        root = _find(nid)
        groups.setdefault(root, []).append(nid)

    clusters = sorted(
        [g for g in groups.values() if len(g) >= min_cluster_size],
        key=lambda g: -len(g),
    )
    singletons = [
        nid for nid in embedded_ids
        if len(groups[_find(nid)]) < min_cluster_size
    ]

    return json.dumps({
        "clusters": clusters,
        "singletons": singletons,
        "unembedded": unembedded,
        "pair_count": pair_count,
        "embedding_model": core.DEFAULT_EMBEDDING_MODEL,
    })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _embedding_cache_status(model_name: str) -> bool:
    """Cheap, synchronous filesystem check: is `model_name` in the local
    HuggingFace cache?

    #345: embeddings are mandatory, so this check now runs on the MAIN
    thread, before mcp.run() — a cache miss must fail startup loudly rather
    than let the server come up and silently file nodes with NULL
    embeddings (permanently excluded from semantic recall). It is safe to
    run synchronously precisely because it is a `try_to_load_from_cache`
    filesystem lookup, NOT a model load — the expensive part (the actual
    model load) stays on the daemon thread in `_prewarm_embeddings` below,
    per the #276 constraint (synchronous pre-warm can exceed Claude Code's
    30s MCP connection timeout).

    #2835: mirrors all THREE clauses of `SentenceTransformer.__init__`'s
    name-resolution branch (sentence_transformers 5.3.0,
    `SentenceTransformer.py:301-308`), not just the org-prefix rule -- a
    partial mirror let a local absolute path (the documented workaround for
    a network where the Hub is blocked) raise `HFValidationError` out of
    this gate instead of returning a clean verdict.
    """
    from huggingface_hub import try_to_load_from_cache

    # Clause 1 -- the loader tests os.path.exists FIRST. If the name is a path
    # that exists, it is a local model and the Hub is never consulted. That is
    # the documented workaround where the Hub is blocked at the network edge:
    # download the model elsewhere, point embedding.model at the directory.
    # The local analogue of the hub arm's config.json probe is to require one
    # of the two files the loader will actually read: modules.json (a
    # sentence-transformers export -> _load_sbert_model) or config.json (a
    # plain transformer dir -> _load_auto_model). An existing-but-EMPTY
    # directory must still fail the gate, or #345's hole reopens for
    # local-path installs -- the server would boot and file NULL embeddings.
    # Deliberately no expanduser(): the loader does not expand "~" either, so
    # mirroring means "~/models/x" is correctly refused (with the path-shaped
    # remedy message from the caller), not silently resolved.
    #
    # Disclosed gap (#2841 round 1): a PEFT/LoRA adapter directory carrying
    # only adapter_config.json has NEITHER of these files, and the loader
    # does accept it -- Transformer._load_config calls
    # find_adapter_config_file unconditionally on any local path, ahead of
    # any config.json requirement. So this gate refuses a layout the loader
    # would load. That is deliberate, not an oversight: an adapter directory
    # names a BASE model it does not contain, and resolving that base is
    # exactly what reaches the Hub. Accepting adapter_config.json here would
    # pass the gate and then fail the base-model fetch on the background
    # thread -- a silent degrade to NULL embeddings, in precisely the
    # Hub-blocked network this fix exists to serve. A loud refusal is the
    # right error for that case; real adapter support needs the base model
    # local too, which is a larger change than a filename.
    #
    # Boundary, stated because "a false PASS is the severe failure" is this
    # gate's whole premise: the check is presence-only, not content. A
    # directory holding an empty or malformed modules.json passes here and
    # fails later on the background thread, which degrades rather than
    # exits. That is the loader's own precondition strength
    # (is_sentence_transformer_model also only tests existence) and the same
    # tradeoff clause 3 already makes (a cached config.json does not prove
    # the weights are cached). What is new is the POPULATION: before this
    # change every local path raised, so no local directory could reach that
    # tradeoff at all.
    if os.path.exists(model_name):
        return any(
            os.path.isfile(os.path.join(model_name, f))
            for f in ("modules.json", "config.json")
        )

    # Clause 2 -- not a path, and a shape the loader refuses outright with
    # FileNotFoundError. A cache lookup here is meaningless, and it is what
    # raised HFValidationError out of this gate (#2835). Refuse cleanly.
    if "\\" in model_name or model_name.count("/") > 1:
        return False

    # Clause 3a -- a name the loader PINS (#4447/#4468, the default model). The
    # loader never asks "is some revision of this repo cached"; it resolves one
    # commit via core._resolve_pinned_snapshot, and a download by commit id
    # writes snapshots/<sha>/ but no refs/main. So ask the loader's own
    # question, with the loader's own resolver (G6 on v0.5.7-rc1: the by-name
    # lookup below resolves through refs/main and said "not cached" right
    # after a successful pinned download, so a fresh install died at the
    # gate). No fallback to an unpinned lookup on a miss: a cached `main` at
    # another revision must NOT satisfy a pin, because the loader will not
    # load it. Presence only, same strength as clause 3: the hash check stays
    # at load time (it reads ~90 MB; the gate runs before the MCP handshake).
    if model_name in core.EMBEDDING_MODEL_PINS:
        from huggingface_hub.errors import LocalEntryNotFoundError
        try:
            snap = core._resolve_pinned_snapshot(model_name, online=False)
        except LocalEntryNotFoundError:
            return False
        return os.path.isfile(os.path.join(str(snap), "config.json"))

    # Clause 3 -- a hub repo id. The loader prepends the org prefix only when
    # the name contains no "/" AND is not one of the 68 legacy no-org names in
    # `basic_transformer_models`. That list is a FUNCTION-LOCAL variable inside
    # SentenceTransformer.__init__ (5.3.0, line 230) -- not importable, so an
    # exact mirror would mean copying 68 literals here and drifting silently
    # from upstream. Probe BOTH candidate repo ids instead: the prefixed form
    # (the common case) then the bare form (the legacy case). This can never
    # produce a false cache-MISS, which is the failure that refuses to boot a
    # correctly-configured server. The residual imprecision is a false HIT only
    # if a legacy bare name is cached ONLY under a "sentence-transformers/"
    # -prefixed repo id that does not exist upstream.
    candidates = [model_name]
    if "/" not in model_name:
        candidates.insert(0, f"sentence-transformers/{model_name}")

    for repo_id in candidates:
        try:
            if try_to_load_from_cache(repo_id, "config.json") is not None:
                return True
        except ValueError:
            # HFValidationError subclasses ValueError. A repo id this gate
            # built and the hub rejects is a clean negative here, never a
            # traceback out of a startup gate.
            #
            # Not widened to `except Exception` on purpose (#2841 round 1).
            # Traced against huggingface_hub 1.8.0: the only ValueError
            # reachable at this call site is HFValidationError from the
            # repo-id validator; a genuinely corrupted cache raises OSError
            # from the os.path/os.listdir calls inside, and that still
            # propagates. Swallowing it would turn "your cache is broken"
            # into "your model is not cached", and send the operator to
            # pre-warm a cache that is present and unreadable. A loud
            # traceback is the better error there: the goal is no traceback
            # for a CONFIGURATION mistake, not no traceback ever.
            continue
    return False


def _embedding_prewarm_command(model_name: str) -> str:
    """The one-liner that fills the cache the way the loader will read it.

    A pinned model (the default) must be fetched by the loader's own pinned
    path: `SentenceTransformer(name)` downloads whatever `main` is today, which
    is not the pin once `main` moves, so the pinned check would still say no.
    An unpinned (custom) model is the user's own choice and keeps the by-name
    download.
    """
    import shlex
    import sys
    py = shlex.quote(sys.executable or "python")
    if model_name in core.EMBEDDING_MODEL_PINS:
        # shlex-quoted: a home directory with a space (common on macOS) or a
        # quote in the plugin path must still paste and run.
        plugin_dir = os.path.dirname(os.path.abspath(__file__))
        payload = (
            f"import sys; sys.path.insert(0, {plugin_dir!r}); "
            f"import engram_core; engram_core._embedder._load_model({model_name!r})"
        )
        return f"{py} -c {shlex.quote(payload)}"
    # repr + shlex.quote: the name is user config, and it is pasted into a shell.
    payload = (
        "from sentence_transformers import SentenceTransformer; "
        f"SentenceTransformer({model_name!r})"
    )
    return f"{py} -c {shlex.quote(payload)}"


def _looks_like_local_model_path(model_name: str) -> bool:
    """True when the configured embedding model name is path-shaped.

    Deliberately does NOT treat a single "/" as path evidence:
    "BAAI/bge-small-en" is an org-qualified hub repo id, not a path. Used only
    to choose which recovery message the startup gate prints (#2835) -- the
    pre-warm one-liner is wrong advice for a path.
    """
    return (
        os.path.isabs(model_name)
        or model_name.startswith(("~", "./", "../", ".\\", "..\\"))
        or "\\" in model_name
        or model_name.count("/") > 1
    )


def _prewarm_embeddings(model_name: str) -> None:
    """Load the embedding model in the background (daemon thread).

    Called on a daemon thread at startup (#276), AFTER the synchronous
    startup gate in __main__ has already confirmed (via
    `_embedding_cache_status`) that the model is available locally -- either
    present in the local HuggingFace cache, or (since #2835) an on-disk model
    directory that was never in that cache at all — so a cache miss can no longer reach this function.
    This function does only the expensive part (the actual model load), off
    the main thread so mcp.run() can start serving connections immediately
    rather than blocking on it.

    A failure here (the gate already passed) is genuinely unexpected and
    must be visible: it is logged to stderr, never swallowed silently. This
    runs on a daemon thread, so it must NOT exit the process — a fatal
    embedding failure can only be enforced from the main thread's
    synchronous gate, before this thread is ever started.
    """
    import sys

    try:
        _embedder._load_model(model_name)
        if _embedder._model is not None:
            print(
                f"[engram] Embedding model '{model_name}' loaded (background).",
                file=sys.stderr,
            )
        else:
            # _load_model() already logs its own ImportError/Exception cases
            # to stderr (engram_core.py). This branch covers the residual
            # case where it returns cleanly with the model still unset, so
            # that outcome is never silent either.
            print(
                f"[engram] Embedding model '{model_name}' failed to load on "
                f"the background thread, after the startup cache check had "
                f"already passed. Semantic search is disabled for this "
                f"session.",
                file=sys.stderr,
            )
    except Exception as e:
        print(
            f"[engram] Unexpected error loading embedding model "
            f"'{model_name}' on background thread: {e!r}",
            file=sys.stderr,
        )
        _embedder._failed_models.add(model_name)


# Config keys retired by #4255. They are ignored at runtime, never an error, and
# left in the file so a rollback to v0.5.x still finds them.
_RETIRED_CONFIG_KEYS = ("multi_agent", "mode", "counterparts")
_RETIRED_KEYS_LOGGED = False


def _warn_retired_config_keys() -> None:
    """Log ONE stderr line when config.json still holds a retired key (#4255).

    Called from the `__main__` block only (the MCP server process), so it fires
    once per server process. Never call it from a hook: a hook's output reaches
    every prompt's context. The flag makes a second call in the same process a
    no-op. Read-only and never raises: a missing, unreadable, invalid or
    non-object config.json stays the silent, tolerated state it was before.
    """
    import sys

    global _RETIRED_KEYS_LOGGED
    if _RETIRED_KEYS_LOGGED:
        return
    _RETIRED_KEYS_LOGGED = True
    try:
        cfg = core._config_io.read_config_json(core.CONFIG_PATH)
        if not isinstance(cfg, dict):
            return
        found = [k for k in _RETIRED_CONFIG_KEYS if k in cfg]
        if found:
            print(
                f"config.json: retired key(s) {', '.join(found)} ignored (#4255)",
                file=sys.stderr,
            )
    except Exception:
        pass


def _embedding_startup_gate() -> None:
    """Fail-loud startup gate for the embedding model (#345).

    Embeddings are mandatory: a node with a NULL embedding is excluded from
    the semantic-recall candidate set entirely (both the sqlite-vec path and
    the pure-Python cosine fallback filter `embedding IS NOT NULL`), at any
    threshold, for any query. So unlike a normal degrade-and-continue guard,
    an unavailable or uncached model here must fail startup loudly (print an
    actionable message to stderr + `sys.exit(1)`) rather than let the server
    come up and silently file permanently-unrecallable nodes.

    The gate is split in two on purpose:
      - the cache-presence check (`_embedding_cache_status`) is a cheap
        filesystem lookup and runs HERE, synchronously — blocking startup on
        it is fine.
      - the actual model LOAD stays on the daemon thread
        (`_prewarm_embeddings`, started at the end of this function) per the
        #276 constraint: synchronous pre-warm can exceed Claude Code's 30s
        MCP connection timeout and leave every engram_* tool unavailable for
        the session. Do NOT collapse that split — it is load-bearing.

    `ENGRAM_NO_EMBEDDINGS=1` bypasses this entire gate. It is test/dev
    scaffolding ONLY -- used by the test suite, release_gates.py,
    dump_mcp_schema.py, run-all-tests.sh, and rc-upgrade-verify.py -- and is
    NOT a supported production mode (#345, #3350). Checked FIRST, before
    config is even read.

    `embedding.enabled: false` is now ALSO fatal (#345 PR2): the toggle is
    retired -- embeddings are mandatory, full stop. A config that still
    carries `enabled: false` (a stale file from before retirement, or a
    deliberate opt-out that no longer exists) refuses to start with a
    message naming the key and the fix, exactly like the missing/uncached
    model cases below. This REPLACES the old deliberate-opt-out bypass: an
    operator who previously relied on `enabled: false` to boot without the
    ~500MB sentence_transformers dependency must delete the key and either
    install the dependency or use ENGRAM_NO_EMBEDDINGS=1 for a genuinely
    test/dev-only degraded start.

    This gate covers the MCP server entry point only (`server.py` run as
    `__main__`), by design -- see the `if __name__ == "__main__":` guard
    around its call site. The surface daemon imports this module (`import
    server as _server`) rather than executing it, so it never reaches this
    gate and, like every other now-ungated call site, silently ignores the
    retired `enabled` key. That is acceptable: the daemon only serves recall
    (reads), and the refusing MCP server is the loud signal that reaches the
    operator on any seat with a stale key.
    """
    import sys

    if os.environ.get("ENGRAM_NO_EMBEDDINGS"):
        print(
            "[engram] WARNING: embeddings disabled by ENGRAM_NO_EMBEDDINGS "
            "-- this is test/dev scaffolding only, not a supported "
            "production mode (#345, #3350). Every node written this "
            "session will have no embedding.",
            file=sys.stderr,
        )
        return

    emb_config = _get_embedding_config()
    if "enabled" in emb_config and emb_config["enabled"] is not True:
        _enabled_value = emb_config["enabled"]
        print(
            f"[engram] FATAL: embedding.enabled is set to {_enabled_value!r} in "
            "~/.engram/config.json ($ENGRAM_HOME). This key was RETIRED by #345 -- "
            "embeddings are mandatory, and starting with it present and not "
            "the boolean true would file nodes with NULL embeddings, "
            "permanently excluded from semantic recall at any threshold, "
            "for any query.",
            file=sys.stderr,
        )
        print("", file=sys.stderr)
        print("  To fix, delete the key from ~/.engram/config.json ($ENGRAM_HOME):", file=sys.stderr)
        print('    {"embedding": {"model": "..."}}  # no "enabled" key', file=sys.stderr)
        print("", file=sys.stderr)
        print(
            "  To start deliberately degraded (test/dev only): "
            "ENGRAM_NO_EMBEDDINGS=1",
            file=sys.stderr,
        )
        sys.exit(1)

    if not _embedder.is_available():
        print(
            "[engram] FATAL: embeddings are mandatory (#345) and "
            "sentence_transformers is not importable. Starting anyway would "
            "file nodes with NULL embeddings, permanently excluded from "
            "semantic recall at any threshold, for any query.",
            file=sys.stderr,
        )
        print("", file=sys.stderr)
        print("  Run Phase 0 setup:", file=sys.stderr)
        print("    python3 -m venv ~/.engram/venv", file=sys.stderr)
        print("    source ~/.engram/venv/bin/activate", file=sys.stderr)
        print("    pip install -r requirements/requirements.txt", file=sys.stderr)
        print("", file=sys.stderr)
        print(
            "  To start deliberately degraded (test/dev only): "
            "ENGRAM_NO_EMBEDDINGS=1",
            file=sys.stderr,
        )
        sys.exit(1)

    import threading

    model_name = emb_config.get("model", DEFAULT_EMBEDDING_MODEL)

    if not _embedding_cache_status(model_name):
        if _looks_like_local_model_path(model_name):
            # #2835: a path-shaped name that failed the gate is not a cache
            # miss -- the pre-warm one-liner below is wrong advice for it
            # (SentenceTransformer('/opt/models/x') fails the same way, Hub
            # never consulted). Point at the directory contract instead.
            print(
                f"[engram] FATAL: embedding model directory '{model_name}' "
                f"is not usable. Embeddings are mandatory (#345) — starting "
                f"anyway would file nodes with NULL embeddings, permanently "
                f"excluded from semantic recall at any threshold, for any "
                f"query.",
                file=sys.stderr,
            )
            print("", file=sys.stderr)
            print(
                "  To fix, check that the directory exists and contains "
                "modules.json (a sentence-transformers export) or "
                "config.json (a plain transformer directory). Note: \"~\" "
                "is not expanded here -- use an absolute path.",
                file=sys.stderr,
            )
        else:
            print(
                f"[engram] FATAL: embedding model '{model_name}' is not cached "
                f"locally. Embeddings are mandatory (#345) — starting anyway "
                f"would file nodes with NULL embeddings, permanently excluded "
                f"from semantic recall at any threshold, for any query.",
                file=sys.stderr,
            )
            print("", file=sys.stderr)
            print("  To fix, pre-warm the cache once:", file=sys.stderr)
            print(f"  {_embedding_prewarm_command(model_name)}", file=sys.stderr)
        print("", file=sys.stderr)
        print(
            "  To start deliberately degraded (test/dev only): "
            "ENGRAM_NO_EMBEDDINGS=1",
            file=sys.stderr,
        )
        sys.exit(1)

    threading.Thread(
        target=_prewarm_embeddings,
        args=(model_name,),
        daemon=True,
        name="engram-prewarm",
    ).start()


def _mcp_ready_marker_path() -> str:
    """The marker path under the resolved ENGRAM_HOME. Raises ValueError on a relative value (#3863 step 2;
    the server process has already failed at the engram_core import, so this is the same rule, not a second
    gate). `_write_mcp_ready_marker` swallows it: a relative value never becomes a file under the cwd."""
    import engram_home_resolver
    return os.path.join(str(engram_home_resolver.engram_home()), "mcp-tools-ready.json")


def _write_mcp_ready_marker() -> None:
    """Write ~/.engram/mcp-tools-ready.json ($ENGRAM_HOME) before mcp.run().

    Signals that the server process successfully completed initialization
    (all heavy imports done, pre-warm thread spawned) and is about to
    serve tools. The SessionStart hook reads this as a two-signal liveness
    check: process-existence (pgrep) + initialization-complete (marker PID).

    Best-effort: any exception is silently swallowed — never block mcp.run().

    No shutdown cleanup needed: a stopped server leaves a dead-PID marker that
    correctly self-invalidates when the hook calls os.kill(pid, 0) on the stale PID.
    """
    try:
        import datetime
        # Canonical pattern: $ENGRAM_HOME > ~/.engram (matches engram_core.DATA_DIR).
        marker_path = _mcp_ready_marker_path()
        data = {
            "pid": os.getpid(),
            "registered_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        with open(marker_path, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


if __name__ == "__main__":
    _ensure_data_dir()
    # Initialize ~/.engram/.git ($ENGRAM_HOME) for the durable version-controlled snapshot.
    # Best-effort: if git is missing or init fails, core._git_available stays False
    # and engram_checkpoint / engram_advance_turn will report version_control.git_committed=False.
    _init_git()

    # #1673: start the async snapshot worker and REPLAY any snapshot-commit jobs
    # left pending by a prior crash (e.g. a SIGKILL between the durable enqueue and
    # the git commit) BEFORE serving. start_worker() also clears a stale
    # .git/index.lock from such a crash so the async lane isn't wedged. Best-effort:
    # a worker-start failure must never block server boot — checkpoints then fall
    # back to the synchronous commit path.
    try:
        import engram_snapshot_worker
        engram_snapshot_worker.start_worker()
    except Exception as _sw_e:
        import sys as _sys
        print(
            f"[engram] snapshot worker startup failed "
            f"(checkpoints will use the sync commit path): {_sw_e}",
            file=_sys.stderr,
        )

    # alpha #2574 WS5 (Phase 4 the engram_log_emitter.py header comment
    # deferred to): initialize the server-side telemetry emitter singleton,
    # so the 9 engram.tool.engram_call emit_if_initialized() sites in
    # engram_derive.py/engram_observation.py/engram_query.py/engram_revision.py
    # stop being permanently NO_EMITTER (docs/internal/2574-telemetry-design.md §0.1).
    # Best-effort, same shape as the snapshot worker start above and the
    # embedding gate below: a failure here must never block server boot
    # (§8 "telemetry gates nothing T1" -- server.py is the literal T1 MCP
    # server every engram_* tool call goes through).
    #
    # session_id/transcript_path judgment call (flagged for review, per this
    # workstream's spec): there is no real per-session identity for this
    # long-lived, multi-session server process -- exactly why the design
    # doc's §1 WINDOW/SCOPE explicitly does NOT require session_id at the
    # record level, and §11.1 rules session_id out of scope for a "real
    # per-request" fix. "server"/"" are literal sentinels that read
    # unambiguously as "this is the server process, not a session" rather
    # than a real session id; the design doc does not specify the exact
    # sentinel string.
    try:
        Emitter.init(session_id="server", transcript_path="")
    except Exception as _em_e:
        import sys as _sys
        print(
            f"[engram] telemetry emitter init failed (server-side telemetry "
            f"stays NO_EMITTER for this process): {_em_e}",
            file=_sys.stderr,
        )

    # #4255 slice 2: one stderr line if config.json still carries a retired key.
    # Here (the server's own `__main__`, once per process), never in a hook.
    _warn_retired_config_keys()

    # Pre-warm embedding model on a daemon thread so mcp.run() can start
    # serving connections immediately (or exit non-zero first -- see
    # _embedding_startup_gate). On cold caches under concurrent system load,
    # synchronous pre-warm can exceed Claude Code's 30s MCP connection
    # timeout and leave all engram_* tools unavailable for the session
    # (#276). If a query arrives during pre-warm, _load_model() handles the
    # late-bind path via the existing lazy code path.
    _embedding_startup_gate()


    _write_mcp_ready_marker()   # two-signal liveness: written after init, before serve
    mcp.run()
