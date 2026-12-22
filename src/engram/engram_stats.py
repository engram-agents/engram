"""engram_stats — family H: stats + diagnose impls for the ENGRAM MCP server.

Extracted from server.py as part of #872 wave 7.

Family H covers the two read-only reporting tools:
  - ``engram_stats``: time-windowed graph statistics (structure, edges,
    confidence distribution, open questions/predictions, reasoning breakdown,
    weakest nodes, memory tiers).
  - ``engram_diagnose``: seven-dimension quantitative health audit (structure,
    epistemic, memory, provenance, experience, calibration, read-tool
    contention) plus a 0-100 health score.

NOTE: module name ``engram_stats`` collides with the ``@mcp.tool``-decorated
``engram_stats`` function in server.py.  The wave convention therefore mandates
the alias form: ``import engram_stats as _stats_mod``.

House rules (wave pattern):
  - Shared state ONLY via ``import engram_core as core`` + call-time ``core.X``.
  - Never import from server.py (acyclic: server -> family -> core).
  - Stateless beyond constants.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import defaultdict as _ddict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import engram_core as core
import engram_conformance as _conformance_mod
import engram_dag_conformance as _dag_conformance_mod


# #2252 Stage 1.0b: citation-coverage relation set (NOT cascade — see
# engram_core.CITATION_SUPPORT_RELATIONS's own comment for why this is
# deliberately its own enumerated constant rather than derived from
# `cascade`). Stable sorted() order for the SQL IN-clause placeholders below.
_CITATION_SUPPORT_RELATIONS_SORTED = sorted(core.CITATION_SUPPORT_RELATIONS)
_CITATION_SUPPORT_PLACEHOLDERS = ",".join("?" * len(_CITATION_SUPPORT_RELATIONS_SORTED))


# ---------------------------------------------------------------------------
# _compute_confidence_distribution — shared helper used by both _stats_impl
# and _diagnose_impl
# ---------------------------------------------------------------------------

# Module-level SSoT for the node types that carry a calibratable confidence
# distribution. Promoted from a function-local tuple so other surfaces (the viz
# /api/schema endpoint, its CI drift gate) can import the canonical set instead
# of replicating it (#1225).
_CONFIDENCE_BEARING_TYPES = (
    "observation_factual",
    "derivation",
    "conjecture",
    "lesson",
    "axiom",
    "definition",
)


# ---------------------------------------------------------------------------
# #3741: the window + by_type pieces shared by `engram_stats` and the engramd
# `confidence_by_type` owner op, so the two are equal by construction.
# ---------------------------------------------------------------------------

STATS_MODES = ("all", "1-turn", "7-turn", "30-turn")

# Turn-unit → wall-clock approximation: 1 turn ≈ 24h (dream cycle advances ~daily).
# Accurate in steady-state; drifts during high/low-velocity periods. Future: record
# last_turn_advance in config.json and use that boundary directly.
_MODE_HOURS = {"1-turn": 24, "7-turn": 168, "30-turn": 720}


def _now_utc() -> datetime:
    """The one clock for the mode window: `_stats_impl` and the owner op both call it."""
    return datetime.now(timezone.utc)


def _window_for_mode(mode, now: datetime) -> tuple:
    """The ONLY place a mode becomes SQL: returns (created_at_filter, filter_args).

    Raises ValueError for a non-str mode or one not in STATS_MODES (the inner guard: a
    list/dict/None mode must not reach a dict lookup). The cutoff format is unchanged:
    %Y-%m-%dT%H:%M:%SZ, compared as a string."""
    if not isinstance(mode, str) or mode not in STATS_MODES:
        raise ValueError(f"unknown stats mode (expected one of {list(STATS_MODES)})")
    if mode == "all":
        return "", []
    cutoff_dt = now - timedelta(hours=_MODE_HOURS[mode])
    return " AND created_at >= ?", [cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")]


def _confidence_by_type(conn: sqlite3.Connection, created_at_filter: str, filter_args: list) -> dict:
    """The by_type section of the confidence distribution (n, mean, p25..p95 per node type).

    Reads rows by POSITION (r[0]): the engramd owner's client-read connection has no
    row_factory. Status filter: is_current=1 AND (status IS NULL OR status != 'retracted')."""
    _base_filter = (
        " AND is_current = 1"
        " AND (status IS NULL OR status != 'retracted')"
    )
    by_type: dict = {}
    # #4271: this statement is served by the partial covering index engram_core.CALIBRATION_INDEX_SQL,
    # whose WHERE is this filter. Rewording the filter makes the read slow again with no error
    # (tests/test_calibration_index_4271.py pins the plan).
    for ntype in _CONFIDENCE_BEARING_TYPES:
        rows = conn.execute(
            "SELECT confidence FROM nodes WHERE type = ?"
            + _base_filter
            + created_at_filter
            + " AND confidence IS NOT NULL ORDER BY confidence ASC",
            [ntype] + filter_args,
        ).fetchall()
        confidences = [r[0] for r in rows]
        if not confidences:
            continue
        n = len(confidences)
        mean_val = round(sum(confidences) / n, 3)
        by_type[ntype] = {
            "n": n,
            "mean": mean_val,
            "p25": round(_percentile(confidences, 25), 2),
            "p50": round(_percentile(confidences, 50), 2),
            "p75": round(_percentile(confidences, 75), 2),
            "p90": round(_percentile(confidences, 90), 2),
            "p95": round(_percentile(confidences, 95), 2),
        }
    return by_type


def confidence_by_type(conn: sqlite3.Connection, modes, now: datetime) -> dict:
    """{mode: {"by_type": ...}} for each mode. Read-only: no write, no tool_timing, no
    migration, no _get_db -- the caller supplies the connection."""
    out: dict = {}
    for mode in modes:
        created_at_filter, filter_args = _window_for_mode(mode, now)
        out[mode] = {"by_type": _confidence_by_type(conn, created_at_filter, filter_args)}
    return out


def _compute_confidence_distribution(
    conn: sqlite3.Connection,
    created_at_filter: str,
    filter_args: list,
) -> dict:
    """Compute the confidence distribution section for engram_stats.

    Returns a dict with by_type, by_quote_type, by_reasoning_type,
    by_source_class sub-keys. Empty buckets are omitted. Quantiles are
    computed via Python after fetching confidence values (simpler than
    SQLite window functions, and the dataset is small enough that the
    extra round-trip is negligible).

    Status filter applied: is_current=1 AND (status IS NULL OR status != 'retracted').
    The created_at_filter / filter_args are passed through from the caller
    to respect the mode window.
    """
    # Common status + current filter
    _base_filter = (
        " AND is_current = 1"
        " AND (status IS NULL OR status != 'retracted')"
    )

    # ── by_type: full quantile stats (shared with the engramd confidence_by_type op, #3741) ──
    by_type = _confidence_by_type(conn, created_at_filter, filter_args)

    # ── by_quote_type: mean only, restricted to observation_factual ────────
    by_quote_type: dict = {}
    for row in conn.execute(
        "SELECT quote_type, COUNT(*) as n, AVG(confidence) as mean_conf"
        " FROM nodes WHERE type = 'observation_factual'"
        + _base_filter
        + created_at_filter
        + " AND confidence IS NOT NULL AND quote_type IS NOT NULL"
        " GROUP BY quote_type",
        filter_args,
    ).fetchall():
        qt = row["quote_type"]
        if not qt:
            continue
        by_quote_type[qt] = {
            "n": row["n"],
            "mean": round(row["mean_conf"], 3),
        }

    # ── by_reasoning_type: mean only, restricted to derivation ─────────────
    # reasoning_type lives in metadata JSON; fetch all derivations and
    # aggregate in Python to avoid fragile json_extract across SQLite versions.
    by_reasoning_type: dict = {}
    deriv_rows = conn.execute(
        "SELECT confidence, metadata FROM nodes WHERE type = 'derivation'"
        + _base_filter
        + created_at_filter
        + " AND confidence IS NOT NULL AND metadata IS NOT NULL",
        filter_args,
    ).fetchall()
    _rt_buckets: dict = {}  # reasoning_type → list of confidence values
    for row in deriv_rows:
        rtype = core._metadata_dict(row["metadata"]).get("reasoning_type")
        if not rtype:
            rtype = "legacy_untyped"
        _rt_buckets.setdefault(rtype, []).append(row["confidence"])
    for rtype, vals in _rt_buckets.items():
        by_reasoning_type[rtype] = {
            "n": len(vals),
            "mean": round(sum(vals) / len(vals), 3),
        }

    # ── by_source_class: mean only, restricted to observation_factual ──────
    # source_class lives in metadata JSON; aggregate in Python.
    by_source_class: dict = {}
    obs_rows = conn.execute(
        "SELECT confidence, metadata FROM nodes WHERE type = 'observation_factual'"
        + _base_filter
        + created_at_filter
        + " AND confidence IS NOT NULL AND metadata IS NOT NULL",
        filter_args,
    ).fetchall()
    _sc_buckets: dict = {}
    for row in obs_rows:
        sc = core._metadata_dict(row["metadata"]).get("source_class", "external")
        _sc_buckets.setdefault(sc, []).append(row["confidence"])
    for sc, vals in _sc_buckets.items():
        by_source_class[sc] = {
            "n": len(vals),
            "mean": round(sum(vals) / len(vals), 3),
        }

    return {
        "by_type": by_type,
        "by_quote_type": by_quote_type,
        "by_reasoning_type": by_reasoning_type,
        "by_source_class": by_source_class,
    }


def _percentile(sorted_vals: list, p: float) -> float:
    """Compute the p-th percentile of a pre-sorted list of floats.

    Uses linear interpolation between the two nearest ranks (same as
    numpy's `percentile` with method='linear'). If the list has one
    element, returns that element regardless of p.

    Tie handling: when multiple values are identical at a percentile
    boundary, interpolation still applies to the two boundary values,
    which happen to be equal — so the result is unambiguous.
    """
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_vals[0]
    # Map p ∈ [0, 100] to an index in [0, n-1]
    idx = (p / 100.0) * (n - 1)
    lo = int(idx)
    hi = lo + 1
    if hi >= n:
        return sorted_vals[-1]
    frac = idx - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


# ---------------------------------------------------------------------------
# _stats_impl — impl for engram_stats
# ---------------------------------------------------------------------------



def _stats_impl(mode: str = "all", sections=None) -> str:
    """Impl for engram_stats — callable with named kwargs for in-server callers.

    ``mode`` and ``sections`` are the validated params from the wrapper's parse
    layer.  The wrapper handles JSON decode + field validation; this function
    handles the business logic.
    """
    _VALID_SECTIONS = {
        "structure", "edges", "confidence", "open_questions",
        "open_predictions", "reasoning_breakdown", "weakest_nodes",
        "health_score", "memory", "version",
    }
    if sections is not None:
        unknown = [s for s in sections if s not in _VALID_SECTIONS]
        if unknown:
            logging.getLogger(__name__).warning(
                "engram_stats: unknown section name(s) ignored: %s", unknown
            )
        wanted = {s for s in sections if s in _VALID_SECTIONS}
    else:
        wanted = None  # None = all sections

    def _want(section: str) -> bool:
        return wanted is None or section in wanted

    # ── Build window filter ────────────────────────────────────────────────
    # (mode → SQL lives in _window_for_mode, shared with the owner's confidence_by_type op.)
    now_utc = _now_utc()
    window_meta: Optional[dict] = None
    created_at_filter = ""   # empty string = no filter (mode="all")
    filter_args: list = []

    if mode != "all":
        hours = _MODE_HOURS[mode]
        created_at_filter, filter_args = _window_for_mode(mode, now_utc)
        cutoff_iso = filter_args[0]
        window_meta = {
            "mode": mode,
            "approx_hours": hours,
            "cutoff_iso": cutoff_iso,
        }

    conn = core._get_db()
    try:
        result: dict = {}

        # Attach window metadata first so callers see it regardless of sections.
        if window_meta is not None:
            result["window"] = window_meta

        # ── structure ──────────────────────────────────────────────────────
        if _want("structure"):
            type_counts = {}
            for row in conn.execute(
                "SELECT type, COUNT(*) as c, SUM(is_current) as current_c"
                " FROM nodes WHERE 1=1" + created_at_filter + " GROUP BY type",
                filter_args,
            ).fetchall():
                type_counts[row["type"]] = {
                    "total": row["c"],
                    "current": row["current_c"],
                }
            result["node_counts_by_type"] = type_counts

        # ── edges ──────────────────────────────────────────────────────────
        if _want("edges"):
            if mode == "all":
                edge_rows = conn.execute(
                    "SELECT relation, COUNT(*) as c FROM edges GROUP BY relation"
                ).fetchall()
            else:
                # edges table has its own created_at column — use it directly.
                edge_rows = conn.execute(
                    "SELECT relation, COUNT(*) as c FROM edges"
                    " WHERE created_at >= ? GROUP BY relation",
                    filter_args,
                ).fetchall()
            edge_counts = {row["relation"]: row["c"] for row in edge_rows}
            result["edge_counts_by_relation"] = edge_counts

        # ── open_questions ─────────────────────────────────────────────────
        if _want("open_questions"):
            # Open / partially-resolved questions: count + top 5 most-recent
            # highlights. The full enumeration belongs to engram_reflect; bulk-
            # listing all of them here ballooned the response past the MCP
            # token budget when the graph accumulated >100 open questions
            # (ob_NNNN cohort, observed 2026-05-03 — 111K bytes, harness fell
            # back to file redirection). Pattern matches weakest_nodes (top 5).
            open_question_count = conn.execute(
                "SELECT COUNT(*) as c FROM nodes WHERE type = 'question'"
                " AND status IN ('open', 'partially_resolved') AND is_current = 1"
                + created_at_filter,
                filter_args,
            ).fetchone()["c"]
            open_questions = conn.execute(
                "SELECT id, claim, status, question_category, question_lacks"
                " FROM nodes WHERE type = 'question'"
                " AND status IN ('open', 'partially_resolved') AND is_current = 1"
                + created_at_filter
                + " ORDER BY created_at DESC LIMIT 5",
                filter_args,
            ).fetchall()
            result["open_questions_count"] = open_question_count
            result["open_questions_recent"] = [
                {k: v for k, v in {
                    "id": q["id"], "question": q["claim"], "status": q["status"],
                    "category": q["question_category"], "lacks": q["question_lacks"],
                }.items() if v is not None}
                for q in open_questions
            ]

        # ── open_predictions ───────────────────────────────────────────────
        if _want("open_predictions"):
            # Open / partially-resolved predictions: count + top 5 most-recent.
            open_prediction_count = conn.execute(
                "SELECT COUNT(*) as c FROM nodes WHERE type = 'prediction'"
                " AND status IN ('open', 'partially_resolved') AND is_current = 1"
                + created_at_filter,
                filter_args,
            ).fetchone()["c"]
            open_predictions = conn.execute(
                "SELECT id, predicted_event, resolution_timeframe, status"
                " FROM nodes WHERE type = 'prediction'"
                " AND status IN ('open', 'partially_resolved') AND is_current = 1"
                + created_at_filter
                + " ORDER BY created_at DESC LIMIT 5",
                filter_args,
            ).fetchall()
            result["open_predictions_count"] = open_prediction_count
            result["open_predictions_recent"] = [
                {
                    "id": p["id"],
                    "event": p["predicted_event"],
                    "timeframe": p["resolution_timeframe"],
                    "status": p["status"],
                }
                for p in open_predictions
            ]

        # ── reasoning_breakdown ────────────────────────────────────────────
        if _want("reasoning_breakdown"):
            reasoning_breakdown: dict = {}
            derivations = conn.execute(
                "SELECT metadata FROM nodes WHERE type = 'derivation'"
                " AND is_current = 1 AND metadata IS NOT NULL"
                + created_at_filter,
                filter_args,
            ).fetchall()
            for d in derivations:
                rtype = core._metadata_dict(d["metadata"]).get(
                    "reasoning_type", "legacy_untyped")
                reasoning_breakdown[rtype] = reasoning_breakdown.get(rtype, 0) + 1
            result["reasoning_type_breakdown"] = reasoning_breakdown

        # ── weakest_nodes ──────────────────────────────────────────────────
        if _want("weakest_nodes"):
            weak_nodes = conn.execute(
                "SELECT id, type, claim, confidence FROM nodes"
                " WHERE is_current = 1 AND confidence IS NOT NULL AND type != 'evidence'"
                + created_at_filter
                + " ORDER BY confidence ASC LIMIT 5",
                filter_args,
            ).fetchall()
            result["weakest_nodes"] = [
                {
                    "id": w["id"],
                    "type": w["type"],
                    "claim": w["claim"],
                    "confidence": w["confidence"],
                }
                for w in weak_nodes
            ]

        # ── memory ─────────────────────────────────────────────────────────
        if _want("memory"):
            result["memory"] = {
                "current_turn": core._get_current_turn(),
                "tier2_threshold": core._get_tier_threshold(conn, 2),
                # #3075 C5 round 2 (Borges's design ruling): the numeric
                # embedding_coverage percentage alone is NOT a substitute for
                # this explicit count+cause (Lei's ruling) — read from the
                # durable flag, cheap (single-row PK lookup).
                "embedding_restore": core._get_embedding_restore_flag(conn),
            }

        # ── confidence ─────────────────────────────────────────────────────
        if _want("confidence"):
            result["confidence"] = _compute_confidence_distribution(
                conn, created_at_filter, filter_args
            )

        # ── health_score ────────────────────────────────────────────────────
        # engram-alpha#2940: retires the old pre-v2 penalty formula in favor
        # of health-v2's own composed score (health/engine.py) as the single
        # source of truth. There is NO live-compute path for v2 -- it is
        # per-checkpoint only -- so this reads back the LAST WRITTEN
        # checkpoint's score, never fabricating a live number. When no
        # checkpoint has ever run (fresh install, no nap/sleep yet),
        # health_score is None with a reason in health_score_detail -- never
        # a fabricated neutral default.
        if _want("health_score"):
            from health import engine as health_engine  # lazy, see house rules

            summary = health_engine.read_latest_composed_summary()
            if summary["has_snapshot"]:
                result["health_score"] = summary["score"]
                result["health_score_detail"] = {
                    "points_in_play": summary["points_in_play"],
                    "unscored_aspects": summary["unscored_aspects"],
                    "composed_coverage": summary["composed_coverage"],
                    "snapshot_id": summary["snapshot_id"],
                    "checkpoint_mode": summary["checkpoint_mode"],
                    "written_at": summary["written_at"],
                    "turn": summary["turn"],
                }
            else:
                result["health_score"] = None
                result["health_score_detail"] = {"error": summary["reason"]}

        # ── version ─────────────────────────────────────────────────────────
        if _want("version"):
            ver: dict = {}
            # .deployed-version — key=value metadata written by engram-sleep + upgrade
            _deployed_path = core.DATA_DIR / ".deployed-version"
            if _deployed_path.exists():
                try:
                    for _line in _deployed_path.read_text(encoding="utf-8").splitlines():
                        _k, _sep, _v = _line.partition("=")
                        if _sep and _k.strip():  # skip lines without '='
                            ver[_k.strip()] = _v.strip()
                except Exception:
                    ver["deployed_version_error"] = "unreadable"
            # .engram-build-manifest.json — optional, written by build-plugin.sh
            _manifest_path = core.DATA_DIR / ".engram-build-manifest.json"
            if _manifest_path.exists():
                try:
                    _manifest = json.loads(_manifest_path.read_text(encoding="utf-8"))
                    for _field in ("tier", "shipped_at"):
                        if _field in _manifest:
                            ver[_field] = _manifest[_field]
                except Exception:
                    ver["build_manifest_error"] = "unreadable"
            # config.json identity fields (agent_name) — fill gaps
            if core.CONFIG_PATH.exists():
                try:
                    _cfg = core._config_io.read_config_json(core.CONFIG_PATH)
                    for _field in ("agent_name",):
                        if _field in _cfg and _field not in ver:
                            ver[_field] = _cfg[_field]
                except Exception:
                    pass
            result["version"] = ver

        banner = core._walguard_degraded_banner()
        if banner:
            result["_walguard_warning"] = banner
        return json.dumps(result)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# _diagnose_impl — impl for engram_diagnose
# ---------------------------------------------------------------------------


_BACKUP_ARCHIVE_FLARE_BYTES = 1 << 30  # 1 GiB of local SQL archive (#4208)


def _backup_archive_view() -> dict:
    """engram_diagnose's always-present `backup_archive` key (#4208). Never raises: a failure
    is reported in-band as {"error": "<class>: <msg>"} so the key is never absent."""
    try:
        home = Path(core.DATA_DIR)
        bk = home / "db-backup"
        sql = sorted(bk.glob("knowledge-*.sql")) if bk.is_dir() else []
        bdir = bk / "binary"
        binaries = (
            sorted(p for p in bdir.glob("*.db") if core.BACKUP_BINARY_RE.match(p.name))
            if bdir.is_dir() else []
        )
        dates = sorted(
            m.group(1) for m in (core.BACKUP_ARCHIVE_RE.match(p.name) for p in sql) if m
        )
        sql_bytes = sum(p.stat().st_size for p in sql)
        tracked = len(core._tracked_binary_paths(home))
        return {
            "sql_count": len(sql),
            "sql_bytes": sql_bytes,
            "binary_count": len(binaries),
            "binary_bytes": sum(p.stat().st_size for p in binaries),
            "tracked_backup_count": tracked,
            "oldest": dates[0] if dates else None,
            "newest": dates[-1] if dates else None,
            "flare": sql_bytes > _BACKUP_ARCHIVE_FLARE_BYTES or tracked > 0,
        }
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _principle_cheapest_fix(ptype: str, nid: str) -> str:
    """#4258: type-specific hint for an uncovered principle.

    Names only actions that create one of the four channels principle_coverage
    counts (registry_trigger, situation_pattern, warm_briefing_anchor,
    claude_md), per the tool code: engram_register_exemplar writes an
    `exemplifies` edge (lesson/cornerstone targets only) that the registry
    rebuild turns into a registry_trigger; engram_update_lesson writes
    situation_pattern (lessons only); engram_add_edge with `instantiates`
    (axiom target) or `serves` (goal target) feeds the registry the same way.
    The anchor line is the channel that works for every type.
    """
    anchor = f"add a one-line anchor naming {nid} to warm-briefing.md or ~/.claude/CLAUDE.md"
    # Every tool takes one `payload_json` string; "payload fields:" names the
    # keys of that JSON object, not positional arguments.
    if ptype in ("lesson", "cornerstone"):
        first = (
            f"engram_register_exemplar(payload fields: target_id={nid}, exemplar_id=<a "
            "claim-bearing node that shows the pattern>) writes a registry trigger"
        )
        if ptype == "lesson":
            first += (
                f"; or engram_update_lesson(payload fields: node_id={nid}, "
                'updates={"situation_pattern": "<command-shape regex>"})'
            )
        return f"{first}; or {anchor}"
    if ptype == "axiom":
        return (
            "engram_add_edge(payload fields: source_id=<a claim-bearing node that realizes it>, "
            f"target_id={nid}, relation=instantiates) writes a registry trigger; or {anchor}"
        )
    if ptype == "goal":
        return (
            "engram_add_edge(payload fields: source_id=<a node that serves it>, "
            f"target_id={nid}, relation=serves) writes a registry trigger; or {anchor}"
        )
    return anchor


_TOOL_TIMING_FILE = "tool_timing.db"
_TOOL_TIMING_USER_VERSION = 1  # the only layout this reader knows


def _open_tool_timing_ro():
    """Open the server's tool-timing file READ-ONLY (#2652 unit S-1).

    Returns `(conn, marker)`. A usable file gives `(conn, None)`. Otherwise `conn` is None and
    `marker` is a dict merged into the `tool_timing` section: `file` is `absent` (no such file; a
    fresh install or a deploy that has not yet served a call), `unknown_user_version` (a layout this
    reader does not know; the reason names the version), or `unreadable` (the open or the version
    read failed; the reason carries the error). Never raises, never creates the file, and never
    falls back to the old `tool_timing` table that knowledge.db still carries, unwritten.
    """
    path = Path(core.DATA_DIR) / _TOOL_TIMING_FILE
    if not path.exists():
        return None, {"file": "absent",
                      "reason": f"{_TOOL_TIMING_FILE} not found in the data directory; "
                                "no timing calls recorded since it moved out of knowledge.db"}
    conn = None
    try:
        conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == _TOOL_TIMING_USER_VERSION:
            # A version-1 file the writer could not have produced (truncated, hand-made) may lack the
            # table or its columns: probe the columns the queries below read, so that case is
            # `unreadable` here and never an exception out of the diagnose call (review round 1).
            conn.execute("SELECT timestamp, tool_name, duration_ms, status FROM tool_timing LIMIT 0")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        return None, {"file": "unreadable", "reason": f"{_TOOL_TIMING_FILE}: {exc}"}
    if version != _TOOL_TIMING_USER_VERSION:
        conn.close()
        return None, {"file": "unknown_user_version",
                      "reason": f"{_TOOL_TIMING_FILE} user_version {version} is not "
                                f"{_TOOL_TIMING_USER_VERSION}, the only version this reader knows; "
                                "no rows read"}
    return conn, None


_TT_READ_TOOLS = (
    "engram_query",
    "engram_inspect",
    "engram_list",
    "engram_get_subgraph",
)
_TT_CONTENTION_MEAN_THRESHOLD_MS = 5000
_TT_CONTENTION_MAX_THRESHOLD_MS = 15000


def _read_tool_timing(tconn, cutoff: str):
    """Every read of the open tool_timing.db, in one place so one `try` in the caller covers the class
    (#2652 S-1, colleague read): `(timing_rows, error_count, total_flagged_buckets, contention_rows)`.
    `timing_rows` is a list of `(tool_name, duration_ms)` with `duration_ms` checked to be a real integer
    (a hand-made file with a text or NULL value raises ValueError here, not later in the sort). Raises
    `sqlite3.Error` (corrupt pages, a lock outlasting the timeout, ...) or ValueError; the caller reports
    both as `file: "unreadable"` and zero calls."""
    timing_rows = []
    for r in tconn.execute(
        "SELECT tool_name, duration_ms FROM tool_timing WHERE timestamp >= ? ORDER BY tool_name",
        (cutoff,),
    ).fetchall():
        d = r["duration_ms"]
        if isinstance(d, bool) or not isinstance(d, int):
            raise ValueError(f"duration_ms {d!r} is not an integer (tool {r['tool_name']!r})")
        timing_rows.append((r["tool_name"], d))
    error_count = tconn.execute(
        "SELECT COUNT(*) as c FROM tool_timing WHERE timestamp >= ? AND status = 'error'",
        (cutoff,),
    ).fetchone()["c"]
    placeholders = ",".join("?" * len(_TT_READ_TOOLS))
    args = (cutoff, *_TT_READ_TOOLS, _TT_CONTENTION_MEAN_THRESHOLD_MS, _TT_CONTENTION_MAX_THRESHOLD_MS)
    # total_flagged_buckets: un-limited count of all flagged (hour, tool) buckets.
    total_flagged = tconn.execute(
        f"""
        SELECT COUNT(*) AS c FROM (
            SELECT 1
            FROM tool_timing
            WHERE timestamp >= ?
              AND tool_name IN ({placeholders})
            GROUP BY SUBSTR(timestamp, 1, 13), tool_name
            HAVING AVG(duration_ms) > ? OR MAX(duration_ms) > ?
        )
        """,
        args,
    ).fetchone()["c"]
    # worst_hours_shown: the up-to-10 worst rows (for display in "worst" list).
    contention_rows = tconn.execute(
        f"""
        SELECT
            SUBSTR(timestamp, 1, 13) AS hour_utc,
            tool_name,
            COUNT(*) AS calls,
            CAST(ROUND(AVG(duration_ms), 0) AS INTEGER) AS mean_ms,
            CAST(MAX(duration_ms) AS INTEGER) AS max_ms
        FROM tool_timing
        WHERE timestamp >= ?
          AND tool_name IN ({placeholders})
        GROUP BY hour_utc, tool_name
        HAVING AVG(duration_ms) > ? OR MAX(duration_ms) > ?
        ORDER BY mean_ms DESC, max_ms DESC
        LIMIT 10
        """,
        args,
    ).fetchall()
    return timing_rows, error_count, total_flagged, contention_rows


def _diagnose_impl() -> str:
    """Impl for engram_diagnose — callable for in-server callers.

    Side-effect-free: no memory refresh, no turn advance, no state mutation.
    """
    conn = core._get_db()
    try:
        metrics: dict = {}

        # ── Graph Structure ──────────────────────────────────────────────
        structure: dict = {}

        # Node counts by type and currency
        type_rows = conn.execute(
            """SELECT type,
                      COUNT(*) as total,
                      SUM(is_current) as current_count,
                      SUM(CASE WHEN is_current = 0 THEN 1 ELSE 0 END) as superseded_count
               FROM nodes GROUP BY type"""
        ).fetchall()
        type_counts = {}
        total_nodes = 0
        total_current = 0
        for r in type_rows:
            type_counts[r["type"]] = {
                "total": r["total"],
                "current": r["current_count"],
                "superseded": r["superseded_count"],
            }
            total_nodes += r["total"]
            total_current += r["current_count"]
        structure["node_counts"] = type_counts
        structure["total_nodes"] = total_nodes
        structure["total_current"] = total_current

        # Edge counts by relation
        edge_rows = conn.execute(
            "SELECT relation, COUNT(*) as c FROM edges GROUP BY relation"
        ).fetchall()
        edge_counts = {r["relation"]: r["c"] for r in edge_rows}
        total_edges = sum(edge_counts.values())
        structure["edge_counts"] = edge_counts
        structure["total_edges"] = total_edges

        # DAG violations
        exempt_placeholders = ",".join("?" * len(core.DAG_EXEMPT_RELATIONS))
        dag_violations = conn.execute(
            f"""SELECT COUNT(*) as c FROM edges e
                JOIN nodes s ON e.source_id = s.id
                JOIN nodes t ON e.target_id = t.id
                WHERE s.created_at < t.created_at
                  AND e.relation NOT IN ({exempt_placeholders})""",
            tuple(core.DAG_EXEMPT_RELATIONS),
        ).fetchone()["c"]
        structure["dag_violations"] = dag_violations

        # Orphan nodes (no edges at all)
        orphans = conn.execute("""
            SELECT COUNT(*) as c FROM nodes n
            WHERE n.is_current = 1
              AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.source_id = n.id)
              AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.target_id = n.id)
        """).fetchone()["c"]
        structure["orphan_nodes"] = orphans

        # Average in/out degree (current nodes only)
        if total_current > 0:
            out_degree = conn.execute("""
                SELECT AVG(deg) as avg_deg FROM (
                    SELECT COUNT(*) as deg FROM edges e
                    JOIN nodes n ON e.source_id = n.id
                    WHERE n.is_current = 1
                    GROUP BY e.source_id
                )
            """).fetchone()["avg_deg"] or 0
            in_degree = conn.execute("""
                SELECT AVG(deg) as avg_deg FROM (
                    SELECT COUNT(*) as deg FROM edges e
                    JOIN nodes n ON e.target_id = n.id
                    WHERE n.is_current = 1
                    GROUP BY e.target_id
                )
            """).fetchone()["avg_deg"] or 0
            structure["avg_out_degree"] = round(out_degree, 2)
            structure["avg_in_degree"] = round(in_degree, 2)
        else:
            structure["avg_out_degree"] = 0
            structure["avg_in_degree"] = 0

        # Dangling evidence (evidence with no observations)
        dangling_ev = conn.execute("""
            SELECT COUNT(*) as c FROM nodes n
            WHERE n.type = 'evidence' AND n.is_current = 1
              AND NOT EXISTS (
                  SELECT 1 FROM nodes o
                  WHERE o.evidence_id = n.id AND o.is_current = 1
              )
        """).fetchone()["c"]
        structure["dangling_evidence"] = dangling_ev

        metrics["structure"] = structure

        # ── Epistemic Health ─────────────────────────────────────────────
        epistemic: dict = {}

        # Confidence distribution (buckets)
        conf_buckets = {"0.0-0.2": 0, "0.2-0.4": 0, "0.4-0.6": 0,
                        "0.6-0.8": 0, "0.8-1.0": 0}
        conf_rows = conn.execute(
            """SELECT confidence FROM nodes
               WHERE is_current = 1 AND confidence IS NOT NULL"""
        ).fetchall()
        for cr in conf_rows:
            c = cr["confidence"]
            if c < 0.2:
                conf_buckets["0.0-0.2"] += 1
            elif c < 0.4:
                conf_buckets["0.2-0.4"] += 1
            elif c < 0.6:
                conf_buckets["0.4-0.6"] += 1
            elif c < 0.8:
                conf_buckets["0.6-0.8"] += 1
            else:
                conf_buckets["0.8-1.0"] += 1
        epistemic["confidence_distribution"] = conf_buckets

        # Mean and median confidence
        if conf_rows:
            confs = sorted(cr["confidence"] for cr in conf_rows)
            epistemic["confidence_mean"] = round(sum(confs) / len(confs), 3)
            mid = len(confs) // 2
            epistemic["confidence_median"] = confs[mid] if len(confs) % 2 else round((confs[mid - 1] + confs[mid]) / 2, 3)
        else:
            epistemic["confidence_mean"] = 0
            epistemic["confidence_median"] = 0

        # Weakly grounded (conf < 0.5, claim-bearing types)
        weakly_grounded = conn.execute(
            """SELECT COUNT(*) as c FROM nodes
               WHERE is_current = 1 AND confidence IS NOT NULL
               AND confidence < 0.5
               AND type NOT IN ('evidence', 'contradiction', 'question',
                                'definition', 'goal', 'goal_tension',
                                'feeling_report', 'prediction')"""
        ).fetchone()["c"]
        epistemic["weakly_grounded"] = weakly_grounded

        # Single-source derivations
        # #2624: same one-hop-premise question as engram_lifecycle.py's
        # "thin support" scan (identical metric, sibling module) -- ranges
        # over core.CITATION_SUPPORT_RELATIONS (derives_from, supported_by,
        # acknowledged_derives_from), the general "direct premises" notion
        # core._direct_premise_ids uses, not the confidence-formula's
        # narrower core.CASCADE_RELATIONS (which excludes supported_by
        # deliberately -- see #2618's engram_core.py comment). This is a
        # grounding-breadth health metric, not a confidence recompute.
        _single_source_rels = sorted(core.CITATION_SUPPORT_RELATIONS)
        single_source_dvs = conn.execute(
            "SELECT COUNT(*) as c FROM nodes n "
            "WHERE n.type = 'derivation' AND n.is_current = 1 "
            "AND (SELECT COUNT(*) FROM edges e "
            "WHERE e.source_id = n.id AND e.relation IN "
            f"({','.join('?' for _ in _single_source_rels)})) <= 1",
            tuple(_single_source_rels),
        ).fetchone()["c"]
        epistemic["single_source_derivations"] = single_source_dvs

        # Tainted nodes. Migrated off metadata.tainted_by to cascade_markers
        # (#2013/#2009 slice 1) — same DISTINCT-node-with-pending-marker
        # query as the health-score computation above, kept in sync by
        # construction now (one table, not two independently-drifting
        # metadata string patterns).
        tainted_count = conn.execute(
            "SELECT COUNT(DISTINCT cm.node_id) as c FROM cascade_markers cm "
            "JOIN nodes n ON n.id = cm.node_id "
            "WHERE n.is_current = 1 AND cm.status = 'pending' AND cm.root_op = 'retract'"
        ).fetchone()["c"]
        epistemic["tainted_nodes"] = tainted_count

        # Stale nodes
        stale_count = conn.execute(
            "SELECT COUNT(DISTINCT cm.node_id) as c FROM cascade_markers cm "
            "JOIN nodes n ON n.id = cm.node_id "
            "WHERE n.is_current = 1 AND cm.status = 'pending' AND cm.root_op = 'supersede'"
        ).fetchone()["c"]
        epistemic["stale_nodes"] = stale_count

        # Support-lost cornerstones/lessons (§2.3)
        support_lost_count = conn.execute(
            # Anchor to serialized boolean — metadata written with default json.dumps separators.
            """SELECT COUNT(*) as c FROM nodes
               WHERE is_current = 1
                 AND type IN ('cornerstone', 'lesson')
                 AND metadata LIKE '%\"support_lost\": true%'"""
        ).fetchone()["c"]
        epistemic["support_lost_nodes"] = support_lost_count

        # Retracted nodes
        retracted_count = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE status = 'retracted'"
        ).fetchone()["c"]
        epistemic["retracted_nodes"] = retracted_count

        # Uncited observations (not referenced by any derivation).
        # #2252 Stage 1.0b: relation set here is citation-coverage
        # (CITATION_SUPPORT_RELATIONS), NOT cascade — deliberately
        # enumerated, not derived from `cascade`. See the constant's
        # comment in engram_core.py.
        # #2252 W6: prediction-pairing exemption unified into a shared helper
        # (core.prediction_pairing_exemption_sql) — was verbatim-duplicated
        # here and in engram_lifecycle.py with a hardcoded 'supported_by'
        # literal before the pairing edge split to `predicted_by`.
        _pred_pairing_sql, _pred_pairing_params = core.prediction_pairing_exemption_sql("n.id")
        uncited = conn.execute(f"""
            SELECT COUNT(*) as c FROM nodes n
            WHERE n.type IN ('observation_factual', 'observation_predictive')
              AND n.is_current = 1
              AND NOT EXISTS (
                  SELECT 1 FROM edges e
                  WHERE e.target_id = n.id
                    AND e.relation IN ({_CITATION_SUPPORT_PLACEHOLDERS})
                    AND e.source_id IN (SELECT id FROM nodes WHERE type IN ('derivation', 'theory'))
              )
              AND {_pred_pairing_sql}
        """, tuple(_CITATION_SUPPORT_RELATIONS_SORTED) + _pred_pairing_params).fetchone()["c"]
        epistemic["uncited_observations"] = uncited

        # Resolution rates
        def _resolution_rate(node_type, resolved_statuses=("resolved",)):
            total = conn.execute(
                "SELECT COUNT(*) as c FROM nodes WHERE type = ?", (node_type,)
            ).fetchone()["c"]
            if total == 0:
                return {"total": 0, "resolved": 0, "rate": 0}
            resolved = conn.execute(
                f"SELECT COUNT(*) as c FROM nodes WHERE type = ? AND status IN ({','.join('?' * len(resolved_statuses))})",
                (node_type, *resolved_statuses),
            ).fetchone()["c"]
            return {"total": total, "resolved": resolved,
                    "rate": round(resolved / total, 3)}

        epistemic["contradiction_resolution"] = _resolution_rate(
            "contradiction", ("resolved", "partially_resolved"))
        epistemic["question_resolution"] = _resolution_rate(
            "question", ("resolved", "partially_resolved"))
        epistemic["conjecture_resolution"] = _resolution_rate(
            "conjecture", ("resolved", "supported", "refuted"))
        epistemic["prediction_resolution"] = _resolution_rate(
            "prediction", ("confirmed", "disconfirmed", "resolved", "partially_resolved"))

        # Reasoning type breakdown for derivations
        reasoning_breakdown = {}
        dvs = conn.execute(
            "SELECT metadata FROM nodes WHERE type = 'derivation' AND is_current = 1 AND metadata IS NOT NULL"
        ).fetchall()
        for d in dvs:
            rtype = core._metadata_dict(d["metadata"]).get(
                "reasoning_type", "legacy_untyped")
            reasoning_breakdown[rtype] = reasoning_breakdown.get(rtype, 0) + 1
        epistemic["reasoning_types"] = reasoning_breakdown

        metrics["epistemic"] = epistemic

        # ── Memory Health ────────────────────────────────────────────────
        memory: dict = {}
        current_turn = core._get_current_turn()
        memory["current_turn"] = current_turn

        t2 = core._get_tier_threshold(conn, 2)
        # tier2_queryable counts the SEARCHABLE population only (evidence is
        # out of search and out of the tier budget -- core.SEARCH_EXCLUDED_TYPES);
        # tier3_total below still counts every current node, evidence included.
        tier2_count = conn.execute(
            f"SELECT COUNT(*) as c FROM nodes WHERE {core._searchable_where_sql()} "
            "AND COALESCE(importance_score, 0) >= ?",
            (t2,),
        ).fetchone()["c"]
        memory["tiers"] = {
            "tier2_queryable": tier2_count,
            "tier2_threshold": round(t2, 4),
            "tier3_total": total_current,
        }

        # Importance score distribution
        imp_rows = conn.execute(
            "SELECT importance_score FROM nodes WHERE is_current = 1 AND importance_score IS NOT NULL"
        ).fetchall()
        if imp_rows:
            scores = sorted(r["importance_score"] for r in imp_rows)
            n = len(scores)
            memory["importance_distribution"] = {
                "min": round(scores[0], 4),
                "p25": round(scores[n // 4], 4),
                "median": round(scores[n // 2], 4),
                "p75": round(scores[3 * n // 4], 4),
                "max": round(scores[-1], 4),
                "mean": round(sum(scores) / n, 4),
            }
        else:
            memory["importance_distribution"] = {}

        # Recall stats
        never_recalled = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE is_current = 1 AND recall_count = 0"
        ).fetchone()["c"]
        recall_stats = conn.execute(
            "SELECT AVG(recall_count) as avg_rc, MAX(recall_count) as max_rc FROM nodes WHERE is_current = 1"
        ).fetchone()
        memory["recall_stats"] = {
            "never_recalled": never_recalled,
            "avg_recall_count": round(recall_stats["avg_rc"] or 0, 2),
            "max_recall_count": recall_stats["max_rc"] or 0,
        }

        # Embedding coverage
        with_emb = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE is_current = 1 AND embedding IS NOT NULL"
        ).fetchone()["c"]
        memory["embedding_coverage"] = {
            "with_embedding": with_emb,
            "without_embedding": total_current - with_emb,
            "coverage_pct": round(with_emb / total_current * 100, 1) if total_current else 0,
        }

        # #3075 C5 round 2 (Borges's design ruling): the coverage_pct number
        # above is NOT a substitute for this explicit count+cause (Lei's
        # ruling, #3075) — read from the durable restore-completeness flag.
        memory["embedding_restore"] = core._get_embedding_restore_flag(conn)

        metrics["memory"] = memory

        # ── Provenance ───────────────────────────────────────────────────
        provenance: dict = {}

        # Evidence by source_domain
        domain_rows = conn.execute(
            """SELECT source_domain, COUNT(*) as c FROM nodes
               WHERE type = 'evidence' AND is_current = 1 AND source_domain IS NOT NULL
               GROUP BY source_domain ORDER BY c DESC"""
        ).fetchall()
        provenance["evidence_by_domain"] = {r["source_domain"]: r["c"] for r in domain_rows}

        # Evidence by source_type
        stype_rows = conn.execute(
            """SELECT COALESCE(source_type, 'unknown') as st, COUNT(*) as c FROM nodes
               WHERE type = 'evidence' AND is_current = 1
               GROUP BY st ORDER BY c DESC"""
        ).fetchall()
        provenance["evidence_by_source_type"] = {r["st"]: r["c"] for r in stype_rows}

        # Trust status check
        _diag_config = core._config_io.read_config_json(core.CONFIG_PATH)
        trusted_domains = set(_diag_config.get("trust_pool", []))
        untrusted = conn.execute(
            """SELECT source_domain, COUNT(*) as c FROM nodes
               WHERE type = 'evidence' AND is_current = 1
               AND source_domain IS NOT NULL AND source_domain != ''
               GROUP BY source_domain"""
        ).fetchall()
        untrusted_domains = {
            r["source_domain"]: r["c"]
            for r in untrusted
            if r["source_domain"] not in trusted_domains
        }
        provenance["untrusted_domain_evidence"] = untrusted_domains

        metrics["provenance"] = provenance

        # ── Partition Conformance (#2300) ──────────────────────────────────
        # The CB/NCB red-flag channel: five binary, zero-or-investigate
        # invariants over the claim-bearing/non-claim-bearing partition and
        # the cascade-relation set (#2252), all derived from the shipped
        # constants at call time — see engram_conformance.py's own module
        # docstring for why nothing here is hand-enumerated. No severity, no
        # scoring, no acknowledged state — #2300 scope; this section is a
        # pure read of the checker's own return value.
        metrics["partition_conformance"] = _conformance_mod.check_partition_conformance(conn)

        # ── DAG Conformance (#2357) ────────────────────────────────────────
        # Real edge-walk acyclicity over the per-family dag_family relation sets (#3210) —
        # deliberately a separate module/check from partition_conformance
        # above (engram_dag_conformance.py's own docstring explains why: a
        # DAG cycle is a different property from the CB/NCB partition, with
        # a different owner). Zero-or-investigate, same as partition
        # conformance — no severity, no scoring, no acknowledged state.
        metrics["dag_conformance"] = _dag_conformance_mod.check_dag_conformance(conn)

        # ── Metadata quarantine (#3425) ────────────────────────────────────
        # Rows whose nodes.metadata was NOT valid JSON, quarantined by
        # migration rung 7 (raw blob kept in metadata_quarantine, the node's
        # metadata set to NULL). Always present, 0 included -- silence must be
        # distinguishable from health, so a missing table reports count 0
        # rather than omitting the key. Same zero-or-investigate shape as the
        # conformance blocks above: non-zero count => flare True.
        try:
            _mq_count = conn.execute(
                "SELECT COUNT(*) FROM metadata_quarantine"
            ).fetchone()[0]
            _mq_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT node_id FROM metadata_quarantine "
                    "ORDER BY node_id LIMIT 10"
                ).fetchall()
            ]
        except sqlite3.OperationalError:  # table absent: nothing quarantined
            _mq_count, _mq_ids = 0, []
        # live_invalid_count: rows that are invalid RIGHT NOW (slipped past
        # the guard: restore of an old dump, hand edit, guard dropped). The
        # read belt turns them into NULL fields silently, so this count is
        # what keeps that from being a default that hides a failed read.
        _mq_live = conn.execute(
            "SELECT COUNT(*) FROM nodes "
            "WHERE metadata IS NOT NULL AND NOT json_valid(metadata)"
        ).fetchone()[0]
        metrics["metadata_quarantine"] = {
            "entity_kind": "node",
            "count": _mq_count,
            "live_invalid_count": _mq_live,
            "sample_ids": _mq_ids,
            "flare": _mq_count > 0 or _mq_live > 0,
        }

        # ── Off-disk backup push (#4205) ───────────────────────────────────
        # The snapshot worker's last push outcome. Always present; result None
        # means no status file yet (a pre-fix seat or a never-pushed install).
        _bp = core._backup_push_view() or {
            "result": None, "last_success_utc": None, "last_attempt_utc": None,
            "ahead": None, "behind": None,
        }
        metrics["backup_push"] = {**_bp, "flare": core._backup_push_flare(_bp)}

        # ── Local SQL/binary backup archive (#4208) ────────────────────────
        # Always present; on any failure {"error": ...} in-band, never absent.
        metrics["backup_archive"] = _backup_archive_view()

        # ── Text NUL guard (#3765) ─────────────────────────────────────────
        # Nodes whose claim or recall_summary holds a U+0000 RIGHT NOW (rows that
        # predate migration rung 9, a restore of an old dump, or a dropped guard).
        # The rung COUNTS and never alters them, so this live count is the only
        # place they stay visible. Always present, 0 included; non-zero => flare.
        # ONE pass: the count and the sample come from the same statement. It fetches
        # every matching id (short strings): zero rows on a clean store, bounded by the
        # number of corrupt rows otherwise.
        _nul_all = [
            r[0]
            for r in conn.execute(
                f"SELECT id FROM nodes WHERE {core._TEXT_NUL_ROW_WHERE} ORDER BY id"
            ).fetchall()
        ]
        _nul_live = len(_nul_all)
        _nul_ids = _nul_all[:10]
        metrics["text_nul_guard"] = {
            "entity_kind": "node",
            "live_count": _nul_live,
            "sample_ids": _nul_ids,
            "flare": _nul_live > 0,
        }

        # Strict summary-refresh debt is current-node-only operational state;
        # it is not a claim that every historic marked vector differs, and it
        # deliberately does not participate in confidence/health algebra.
        _refresh_debt_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM nodes WHERE is_current = 1 "
                "AND json_valid(metadata) "
                "AND json_type(CASE WHEN json_valid(metadata) THEN metadata END, "
                "'$.embedding_refresh_pending') = 'object' "
                "ORDER BY id"
            ).fetchall()
        ]
        metrics["embedding_refresh_debt"] = {
            "entity_kind": "current_node",
            "count": len(_refresh_debt_ids),
            "sample_ids": _refresh_debt_ids[:10],
            "flare": bool(_refresh_debt_ids),
        }

        # ── Agent Experience ─────────────────────────────────────────────
        experience: dict = {}

        # Feeling reports
        total_feelings = conn.execute(
            "SELECT COUNT(*) as c FROM nodes WHERE type = 'feeling_report' AND is_current = 1"
        ).fetchone()["c"]
        experience["total_feeling_reports"] = total_feelings

        # By categorical_tag
        tag_rows = conn.execute(
            """SELECT COALESCE(categorical_tag, '<tagless>') as tag, COUNT(*) as c
               FROM nodes WHERE type = 'feeling_report' AND is_current = 1
               GROUP BY tag ORDER BY c DESC"""
        ).fetchall()
        experience["by_categorical_tag"] = {r["tag"]: r["c"] for r in tag_rows}

        # By nudge_source
        nudge_rows = conn.execute(
            """SELECT COALESCE(nudge_source, 'unknown') as ns, COUNT(*) as c
               FROM nodes WHERE type = 'feeling_report' AND is_current = 1
               GROUP BY ns ORDER BY c DESC"""
        ).fetchall()
        nudge_dist = {r["ns"]: r["c"] for r in nudge_rows}
        experience["by_nudge_source"] = nudge_dist
        voluntary = nudge_dist.get("voluntary", 0)
        nudged = total_feelings - voluntary
        experience["voluntary_vs_nudged"] = {
            "voluntary": voluntary,
            "nudged": nudged,
            "voluntary_pct": round(voluntary / total_feelings * 100, 1) if total_feelings else 0,
        }

        metrics["experience"] = experience

        # ── Connectivity / Synthesis ─────────────────────────────────────
        connectivity: dict = {}

        # Cross-evidence derivation density: how many derivations
        # connect observations from different evidence sources?
        dv_rows = conn.execute(
            "SELECT id FROM nodes WHERE type = 'derivation' AND is_current = 1"
        ).fetchall()
        cross_ev = 0
        single_ev = 0
        pure_chain = 0
        # #2624: enumerating a derivation's direct premises is exactly what
        # core._direct_premise_ids does, over core.CITATION_SUPPORT_RELATIONS
        # (derives_from, supported_by, acknowledged_derives_from) -- not the
        # confidence-formula's narrower core.CASCADE_RELATIONS. This metric
        # asks "how many distinct evidence sources feed this derivation,"
        # which wants the general premise notion (a supported_by premise's
        # evidence counts toward diversity same as a derives_from one), not
        # the formula-input-only set.
        _cross_ev_rels = sorted(core.CITATION_SUPPORT_RELATIONS)
        for dv in dv_rows:
            premises = conn.execute(
                "SELECT n.evidence_id FROM edges e "
                "JOIN nodes n ON e.target_id = n.id "
                "WHERE e.source_id = ? AND e.relation IN "
                f"({','.join('?' for _ in _cross_ev_rels)})",
                (dv["id"], *_cross_ev_rels),
            ).fetchall()
            ev_set = {p["evidence_id"] for p in premises if p["evidence_id"]}
            if len(ev_set) > 1:
                cross_ev += 1
            elif len(ev_set) == 1:
                single_ev += 1
            else:
                pure_chain += 1
        total_dvs = len(dv_rows)
        connectivity["total_derivations"] = total_dvs
        connectivity["cross_evidence_derivations"] = cross_ev
        connectivity["single_evidence_derivations"] = single_ev
        connectivity["pure_chain_derivations"] = pure_chain
        connectivity["synthesis_density"] = round(
            cross_ev / total_dvs, 3) if total_dvs else 0

        # Connected components (undirected reachability)
        current_ids = {r["id"] for r in conn.execute(
            "SELECT id FROM nodes WHERE is_current = 1"
        ).fetchall()}
        all_edges = conn.execute("SELECT source_id, target_id FROM edges").fetchall()
        adj: dict = _ddict(set)
        for e in all_edges:
            if e["source_id"] in current_ids or e["target_id"] in current_ids:
                adj[e["source_id"]].add(e["target_id"])
                adj[e["target_id"]].add(e["source_id"])
        visited: set = set()
        comp_sizes = []
        for nid in current_ids:
            if nid not in visited:
                comp = set()
                queue = [nid]
                while queue:
                    c = queue.pop(0)
                    if c in visited:
                        continue
                    visited.add(c)
                    comp.add(c)
                    for nb in adj.get(c, ()):
                        if nb not in visited and nb in current_ids:
                            queue.append(nb)
                comp_sizes.append(len(comp))
        comp_sizes.sort(reverse=True)
        connectivity["connected_components"] = len(comp_sizes)
        connectivity["largest_component"] = comp_sizes[0] if comp_sizes else 0
        connectivity["largest_component_pct"] = round(
            comp_sizes[0] / total_current * 100, 1) if total_current and comp_sizes else 0
        connectivity["isolated_singletons"] = sum(1 for s in comp_sizes if s == 1)

        # Evidence integration: fraction of evidence nodes in the main component
        ev_ids = {r["id"] for r in conn.execute(
            "SELECT id FROM nodes WHERE type = 'evidence' AND is_current = 1"
        ).fetchall()}
        # Recompute main component membership
        main_comp: set = set()
        if comp_sizes:
            visited2: set = set()
            for nid in current_ids:
                if nid not in visited2:
                    comp = set()
                    queue = [nid]
                    while queue:
                        c = queue.pop(0)
                        if c in visited2:
                            continue
                        visited2.add(c)
                        comp.add(c)
                        for nb in adj.get(c, ()):
                            if nb not in visited2 and nb in current_ids:
                                queue.append(nb)
                    if len(comp) == comp_sizes[0] and not main_comp:
                        main_comp = comp
                        break
        ev_in_main = len(ev_ids & main_comp)
        connectivity["evidence_total"] = len(ev_ids)
        connectivity["evidence_in_main_component"] = ev_in_main
        connectivity["evidence_integration_pct"] = round(
            ev_in_main / len(ev_ids) * 100, 1) if ev_ids else 0

        metrics["connectivity"] = connectivity

        # ── Edit History Summary ─────────────────────────────────────────
        edit_summary: dict = {}
        action_rows = conn.execute(
            "SELECT action, COUNT(*) as c FROM edit_history GROUP BY action ORDER BY c DESC"
        ).fetchall()
        edit_summary["by_action"] = {r["action"]: r["c"] for r in action_rows}
        total_edits = conn.execute("SELECT COUNT(*) as c FROM edit_history").fetchone()["c"]
        edit_summary["total_events"] = total_edits

        # Recent activity (last 24h)
        yesterday = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        recent = conn.execute(
            "SELECT action, COUNT(*) as c FROM edit_history WHERE timestamp > ? GROUP BY action",
            (yesterday,),
        ).fetchall()
        edit_summary["last_24h"] = {r["action"]: r["c"] for r in recent}

        metrics["edit_history"] = edit_summary

        # ── Diagnostic History (trend data) ──────────────────────────────
        last_snapshots = conn.execute(
            "SELECT turn, timestamp, checkpoint_mode FROM diagnostic_history ORDER BY id DESC LIMIT 10"
        ).fetchall()
        metrics["diagnostic_history"] = {
            "snapshot_count": conn.execute("SELECT COUNT(*) as c FROM diagnostic_history").fetchone()["c"],
            "recent_snapshots": [
                {"turn": s["turn"], "timestamp": s["timestamp"], "mode": s["checkpoint_mode"]}
                for s in last_snapshots
            ],
        }

        # ── Tool Timing (latency by tool, last 7 days) ──────────────────
        # #2652 S-1: the rows live in their own file (tool_timing.db), opened read-only. An absent
        # file or an unknown user_version reads zero rows and says why in the section; there is no
        # fallback to the old table in knowledge.db.
        tconn, timing_marker = _open_tool_timing_ro()
        timing_cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        per_tool = {}
        timing_rows, error_count, _total_flagged_buckets, _contention_rows = [], 0, 0, []
        if tconn is not None:
            try:
                timing_rows, error_count, _total_flagged_buckets, _contention_rows = _read_tool_timing(
                    tconn, timing_cutoff)
            except (sqlite3.Error, TypeError, ValueError) as exc:
                # The class "anything that fails while reading tool_timing.db" (corrupt pages, a lock that
                # outlasts the timeout, a hand-made file with a non-integer duration): zero calls, labelled.
                timing_rows, error_count, _total_flagged_buckets, _contention_rows = [], 0, 0, []
                timing_marker = {"file": "unreadable", "reason": f"{_TOOL_TIMING_FILE}: {exc}"}
            finally:
                tconn.close()
        buckets: dict[str, list[int]] = {}
        for tool_name, duration in timing_rows:
            buckets.setdefault(tool_name, []).append(duration)
        for tool_name, durations in buckets.items():
            durations.sort()
            n = len(durations)
            per_tool[tool_name] = {
                "count": n,
                "mean_ms": round(sum(durations) / n, 1),
                "p50_ms": durations[n // 2],
                "p95_ms": durations[min(int(n * 0.95), n - 1)],
                "max_ms": durations[-1],
            }
        metrics["tool_timing"] = {
            "window_days": 7,
            "total_calls": len(timing_rows),
            "error_calls": error_count,
            "per_tool": per_tool,
        }
        if timing_marker is not None:
            metrics["tool_timing"].update(timing_marker)

        # ── Read-Tool Contention Tripwire ────────────────────────────────
        # Flags hour-buckets where read-tool latency exceeded thresholds
        # (mean > 5s OR max > 15s) over the last 7 days.  Surface only when
        # any hours are flagged — no false-positive noise in the clean case.
        # Mechanism: the cornerstone-evolution derivation.  Dream-cycle mitigation: the cornerstone-evolution derivation.
        # Open case (awake-burst): the cornerstone-frame-evolution open question.
        if _contention_rows:
            metrics["read_tool_contention"] = {
                "total_flagged_buckets": _total_flagged_buckets,
                "worst_hours_shown": len(_contention_rows),
                "see": (
                    "the cornerstone-evolution derivation (mechanism), the cornerstone-evolution derivation (dream-cycle mitigation), "
                    "the cornerstone-frame-evolution open question (open: awake-burst)"
                ),
                "worst": [
                    {
                        "hour": r["hour_utc"],
                        "tool": r["tool_name"],
                        "calls": r["calls"],
                        "mean_ms": r["mean_ms"],
                        "max_ms": r["max_ms"],
                    }
                    for r in _contention_rows
                ],
            }

        # ── Calibration ──────────────────────────────────────────────────
        # Use _compute_confidence_distribution directly (not engram_stats) so
        # this tool stays side-effect-free: engram_stats drives _timing_mcp_tool
        # which would write tool_timing + logs/index.db rows.
        try:
            # Corpus: all-time (no time filter)
            calibration_corpus = _compute_confidence_distribution(conn, "", [])
            # This-turn: 1-turn window ≈ 24h (matches engram_stats mode="1-turn")
            _now_utc = datetime.now(timezone.utc)
            _cutoff_iso = (_now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
            calibration_now = _compute_confidence_distribution(
                conn, " AND created_at >= ?", [_cutoff_iso]
            )
            calibration: dict = {}
            calibration["corpus"] = calibration_corpus
            calibration["this_turn"] = calibration_now

            # Drift indicators: per-type median delta (this_turn vs corpus)
            drift: dict = {}
            for node_type, corpus_stats in calibration["corpus"].get("by_type", {}).items():
                now_stats = calibration["this_turn"].get("by_type", {}).get(node_type)
                if now_stats and now_stats.get("n", 0) >= 3:
                    # Only report drift when this-turn has enough samples (≥3) to be meaningful
                    delta = round(now_stats["p50"] - corpus_stats["p50"], 3)
                    drift[node_type] = {
                        "this_turn_p50": now_stats["p50"],
                        "corpus_p50": corpus_stats["p50"],
                        "delta": delta,
                        "n_this_turn": now_stats["n"],
                    }
            calibration["drift_by_type"] = drift
        except Exception:
            calibration = {"error": "calibration stats unavailable"}

        # Calibration dimension is currently descriptive (weight=0). V2 will add
        # drift-based scoring once thresholds are calibrated from observed data.
        calibration_weight = 0  # noqa: F841

        metrics["calibration"] = calibration

        # ── Cornerstone Coverage (cross-surface) ─────────────────────────
        # For #931: flag active cornerstones with no delivery channel among
        # the auto-load surfaces (warm-briefing.md, CLAUDE.md).  A cornerstone
        # that isn't anchored in at least one surface has effectively zero
        # recall — detected here rather than by waiting for a dream-fairy miss.
        #
        # Coverage criterion: the cornerstone's ID (e.g. "cs_XXXX") appears in
        # warm-briefing.md (primary channel) OR in CLAUDE.md.  The ID check is
        # strict and cheap; tag-name matching is added for CLAUDE.md because
        # that file describes concepts by label without cs_ identifiers.
        try:
            cs_rows = conn.execute(
                "SELECT id, claim, json_extract(CASE WHEN json_valid(metadata) THEN metadata END, '$.tag') AS tag"
                " FROM nodes WHERE type='cornerstone' AND is_current=1"
                " ORDER BY id"
            ).fetchall()

            wb_path = core.DATA_DIR / "warm-briefing.md"
            claude_md_path = Path.home() / ".claude" / "CLAUDE.md"

            wb_text = wb_path.read_text(errors="replace") if wb_path.exists() else ""
            claude_text = (
                claude_md_path.read_text(errors="replace")
                if claude_md_path.exists()
                else ""
            )

            surfaces_checked = []
            if wb_path.exists():
                surfaces_checked.append("warm-briefing.md")
            if claude_md_path.exists():
                surfaces_checked.append("CLAUDE.md")

            covered_list: list[dict] = []
            uncovered_list: list[dict] = []
            for row in cs_rows:
                cs_id: str = row["id"]
                tag: str = row["tag"] or ""
                title: str = (row["claim"] or "")[:80]
                in_wb = cs_id in wb_text
                in_claude = cs_id in claude_text or (
                    tag and bool(re.search(r"\b" + re.escape(tag) + r"\b", claude_text))
                )
                entry = {"id": cs_id, "tag": tag, "title": title}
                if in_wb or in_claude:
                    covered_list.append(entry)
                else:
                    uncovered_list.append(entry)

            metrics["cornerstone_coverage"] = {
                "total": len(cs_rows),
                "covered": len(covered_list),
                "uncovered": len(uncovered_list),
                "uncovered_list": uncovered_list,
                "surfaces_checked": surfaces_checked,
            }
        except Exception:
            metrics["cornerstone_coverage"] = {"error": "cornerstone coverage check failed"}

        # ── Principle Coverage (#1698 slice 3) ────────────────────────────
        # Broader than cornerstone_coverage above: all four principle-family
        # kinds (lesson/cornerstone/axiom/goal), and a wider set of recall
        # channels than just the two auto-load surfaces — a principle is
        # "covered" if it's reachable via ANY of: the unified
        # principle_triggers.json registry (registry_trigger — the #1698
        # trigger mechanism itself), a situation_pattern on its own metadata
        # (situation_pattern — the cognitive-tripwire keyword-match path),
        # a warm-briefing.md mention (warm_briefing_anchor), or a CLAUDE.md
        # mention (claude_md). Read-only, degrades gracefully (missing
        # registry/files -> everything reports uncovered rather than
        # raising — the honest answer when those files are genuinely
        # absent), matching this function's documented side-effect-free
        # contract.
        try:
            principle_rows = conn.execute(
                """SELECT id, type, claim, metadata FROM nodes
                   WHERE type IN ('lesson', 'cornerstone', 'axiom', 'goal')
                     AND is_current = 1 AND memory_status = 'active'"""
            ).fetchall()

            try:
                with open(core.PRINCIPLE_TRIGGERS_PATH, "r") as f:
                    _pt_registry = json.load(f)
                # #1731: registry values are LISTS of entries (a dual-role
                # trigger node now gets one entry per principle it triggers,
                # instead of the old single-dict-per-trigger last-spec-wins
                # shape). Tolerate an old-shape single dict too (lazy-read
                # shim, same as the surface hook's consumer).
                covered_ids = set()
                for _raw in _pt_registry.values():
                    _entries = _raw if isinstance(_raw, list) else [_raw]
                    for _e in _entries:
                        _pid = _e.get("principle_id")
                        if _pid:
                            covered_ids.add(_pid)
            except (FileNotFoundError, json.JSONDecodeError):
                covered_ids = set()

            # Independent read of the same two auto-load surfaces
            # cornerstone_coverage above already reads (wb_path/claude_md_path) --
            # deliberately NOT reusing that block's wb_text/claude_text locals:
            # this try/except is meant to degrade on its own (missing files ->
            # empty text -> everything reports uncovered) without an implicit
            # dependency on cornerstone_coverage's try block having reached
            # those assignments first.
            _pc_wb_path = core.DATA_DIR / "warm-briefing.md"
            _pc_claude_path = Path.home() / ".claude" / "CLAUDE.md"
            _pc_wb_text = _pc_wb_path.read_text(errors="replace") if _pc_wb_path.exists() else ""
            _pc_claude_text = (
                _pc_claude_path.read_text(errors="replace") if _pc_claude_path.exists() else ""
            )

            uncovered: list[dict] = []
            for row in principle_rows:
                nid = row["id"]
                channels: list[str] = []
                if nid in covered_ids:
                    channels.append("registry_trigger")
                meta = core._metadata_dict(row["metadata"])
                if meta.get("situation_pattern"):
                    channels.append("situation_pattern")
                if nid in _pc_wb_text:
                    channels.append("warm_briefing_anchor")
                if nid in _pc_claude_text:
                    channels.append("claude_md")
                if not channels:
                    uncovered.append({
                        "id": nid,
                        "type": row["type"],
                        "claim": (row["claim"] or "")[:120],
                        "cheapest_fix": _principle_cheapest_fix(row["type"], nid),
                    })

            metrics["principle_coverage"] = {
                "total_principles": len(principle_rows),
                "covered_count": len(principle_rows) - len(uncovered),
                "uncovered": uncovered,
            }
        except Exception:
            metrics["principle_coverage"] = {"error": "principle coverage check failed"}

        # ── Health Score (0-100) ─────────────────────────────────────────
        # engram-alpha#2940: sourced from health-v2's own composed score
        # (health/engine.py), the same reader engram_stats uses -- single
        # source of truth is now "both read
        # health.engine.read_latest_composed_summary()", not a shared
        # penalty-formula function. There is NO live-compute path for v2 --
        # this reads back the LAST WRITTEN checkpoint's score, with that
        # checkpoint's own provenance attached; health_score is None (with a
        # reason in health_score_detail) when no checkpoint has ever run.
        from health import engine as health_engine  # lazy, see house rules

        summary = health_engine.read_latest_composed_summary()
        if summary["has_snapshot"]:
            metrics["health_score"] = summary["score"]
            metrics["health_score_detail"] = {
                "points_in_play": summary["points_in_play"],
                "unscored_aspects": summary["unscored_aspects"],
                "composed_coverage": summary["composed_coverage"],
                "snapshot_id": summary["snapshot_id"],
                "checkpoint_mode": summary["checkpoint_mode"],
                "written_at": summary["written_at"],
                "turn": summary["turn"],
            }
        else:
            metrics["health_score"] = None
            metrics["health_score_detail"] = {"error": summary["reason"]}

        # ── Config Summary (the dream-mode context-hunger observation: prevent doc-config drift) ──────────
        mem = core._get_memory_config()
        test_config = mem.get("test", {})
        # Utility scoring stats
        util_rows = conn.execute(
            "SELECT COUNT(*) as c, AVG(utility_score) as avg_u, MAX(utility_score) as max_u "
            "FROM nodes WHERE is_current = 1 AND COALESCE(utility_score, 0) > 0"
        ).fetchone()

        metrics["config_summary"] = {
            "tier2_max_nodes": mem.get("tier2_max_nodes", core.DEFAULT_TIER2_MAX_NODES),
            "decay_base": mem.get("decay_base", 1.014),
            "current_turn": mem.get("current_turn", 0),
            "ab_test_enabled": test_config.get("enabled", False),
            "ab_test_tier2": test_config.get("tier2_max_nodes") if test_config.get("enabled") else None,
            "utility_scoring": {
                "alpha_by_action": core.USE_ALPHA,
                "util_beta": core.UTIL_BETA,
                "imp_beta": core.IMP_BETA,
                "nodes_with_utility": util_rows["c"] if util_rows else 0,
                "avg_utility": round(util_rows["avg_u"] or 0, 4) if util_rows else 0,
                "max_utility": round(util_rows["max_u"] or 0, 4) if util_rows else 0,
            },
        }

        banner = core._walguard_degraded_banner()
        if banner:
            metrics["_walguard_warning"] = banner

        # ── Telemetry (WS8, issue #3137, epic #2574) ─────────────────────
        # Guarded import: engram_telemetry_verdicts.py ships at convenience
        # tier; engram_stats.py is essential — this repo's established
        # shape for an essential-tier module optionally consuming a
        # convenience-tier one (see src/engram/tools/_status_derive.py's own
        # lazy guarded import, same pattern). _diagnose_impl() must return
        # normally no matter what happens in this block.
        try:
            import engram_telemetry_verdicts as _telemetry_mod
        except ImportError:
            metrics["telemetry"] = "telemetry: not installed (convenience tier)"
        else:
            try:
                metrics["telemetry"] = _telemetry_mod.summary_line(_telemetry_mod._default_db_path())
            except Exception as exc:
                metrics["telemetry"] = f"telemetry: unavailable ({exc!r})"

        return json.dumps(metrics)
    finally:
        conn.close()
