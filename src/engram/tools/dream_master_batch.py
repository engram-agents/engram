"""dream_master_batch.py — Dream-master batch-by-type bucketing helpers.

Implements the bucket_findings() + check_snapshot_divergence() logic the
dream-master uses to process pre-packed fairy reports without re-inspecting
every node. This module is pure Python (no ENGRAM server dependency) so it
is easily unit-tested.

Architecture context (PR-B):
  Each dream-fairy now includes a node_snapshot in every finding — the
  inspection state the fairy already gathered while doing its analysis.
  The dream-master calls bucket_findings() once to partition all findings
  by action type, then executes one bucket at a time (all resolutions, then
  all supersedes, …), calling check_snapshot_divergence() before each MCP
  write to guard against stale state.

Bucket names match the dream-master's action categories:
  resolutions         — engram_resolve calls
  supersedes          — engram_supersede calls
  retractions         — engram_retract calls
  new_derivations     — engram_derive calls
  lessons             — engram_lesson_register_incident calls
  cornerstone_moves   — engram_add_cornerstone calls (anchor only)
  goal_tension_resolutions — engram_resolve on gt_* nodes
  edge_wiring         — engram_add_edge calls (Category 7 missing-edge suggestions)
  task_closures       — engram_update_task calls (Category 8 stale-task-ref closures)
  coverage_gaps       — Category 9 cornerstone auto-load surface gaps (human-action items)
  adjudicate          — findings the dream-master judges itself; the bucket walk skips them.
                        Also a ``resolve`` finding on a question (``qu_``) with no ``coverage``
                        ("full" or "partial") or an unknown one: never wired, never dropped,
                        listed for the awake seat with ``_adjudicate_reason`` in words (#1824)
  no_action           — findings that recommend nothing
  unknown             — findings the router cannot read; logged, never executed

Routing (#3536): a finding's ``action`` field alone decides its bucket, by exact
match against ACTION_TO_BUCKET. The category and the prose route nothing: a regex
cannot tell a recommendation from a negation, a hedge or a quotation. A finding
that fails a check goes to ``unknown`` with one of these reasons:

  no_action_field      no ``action``
  unrecognised_action  not a string in ACTION_TO_BUCKET
  no_target            a write action whose ``target_id`` is missing or blank
  target_mismatch      ``target_id`` differs from ``node_id``, on a write action
                       other than wire_edge and register_incident
  already_cornerstone  ``cornerstone`` with a ``cs_`` target: the action only anchors
  no_node_id           register_incident without a ``node_id``, the incident checked
  bad_edge             wire_edge without a ``node_id``, or with a ``relation``
                       other than instantiates or serves

The action names are also listed in engram-dream-fairy.md; a test holds the two
equal.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Bucket name constants
# ---------------------------------------------------------------------------

BUCKET_RESOLUTIONS = "resolutions"
BUCKET_SUPERSEDES = "supersedes"
BUCKET_RETRACTIONS = "retractions"
BUCKET_NEW_DERIVATIONS = "new_derivations"
BUCKET_LESSONS = "lessons"
BUCKET_CORNERSTONE_MOVES = "cornerstone_moves"
BUCKET_GOAL_TENSION_RESOLUTIONS = "goal_tension_resolutions"
BUCKET_EDGE_WIRING = "edge_wiring"
BUCKET_TASK_CLOSURES = "task_closures"
BUCKET_COVERAGE_GAPS = "coverage_gaps"
BUCKET_ADJUDICATE = "adjudicate"
BUCKET_NO_ACTION = "no_action"
BUCKET_UNKNOWN = "unknown"

ALL_BUCKET_NAMES = (
    BUCKET_RESOLUTIONS,
    BUCKET_SUPERSEDES,
    BUCKET_RETRACTIONS,
    BUCKET_NEW_DERIVATIONS,
    BUCKET_LESSONS,
    BUCKET_CORNERSTONE_MOVES,
    BUCKET_GOAL_TENSION_RESOLUTIONS,
    BUCKET_EDGE_WIRING,
    BUCKET_TASK_CLOSURES,
    BUCKET_COVERAGE_GAPS,
    BUCKET_ADJUDICATE,
    BUCKET_NO_ACTION,
    BUCKET_UNKNOWN,
)

# ---------------------------------------------------------------------------
# Action → bucket (#3536): the only routing there is
# ---------------------------------------------------------------------------

ACTION_TO_BUCKET: dict[str, str] = {
    "resolve": BUCKET_RESOLUTIONS,
    "supersede": BUCKET_SUPERSEDES,
    "retract": BUCKET_RETRACTIONS,
    "derive": BUCKET_NEW_DERIVATIONS,
    "register_incident": BUCKET_LESSONS,
    "cornerstone": BUCKET_CORNERSTONE_MOVES,
    "resolve_tension": BUCKET_GOAL_TENSION_RESOLUTIONS,
    "wire_edge": BUCKET_EDGE_WIRING,
    "close_task": BUCKET_TASK_CLOSURES,
    "coverage_gap": BUCKET_COVERAGE_GAPS,
    "adjudicate": BUCKET_ADJUDICATE,
    "none": BUCKET_NO_ACTION,
}

# The actions that write nothing from the bucket walk. Every other action needs a
# target_id, so an action added to the table is held to that by default.
_NO_TARGET_ACTIONS = frozenset({"coverage_gap", "adjudicate", "none"})

# The write actions whose target may be another node than the one the snapshot
# describes. For every other write action the two must be the same.
_OTHER_TARGET_ACTIONS = frozenset({"wire_edge", "register_incident"})

_EDGE_RELATIONS = ("instantiates", "serves")

# #1824: engram_resolve on a QUESTION needs `coverage`, stated by the helper that found the finding. The
# master passes it on and NEVER infers it: a question finding without it is not wired, it is listed for the
# awake seat (the adjudicate bucket), with the reason in words.
_COVERAGE_VALUES = ("full", "partial")


def _coverage_problem(finding: dict) -> "str | None":
    """Why a `resolve` finding on a question (a ``qu_`` target) cannot be wired, or None when it can.

    Only a question needs coverage: a ``ct_`` or ``cj_`` finding returns None whatever it carries."""
    target = finding.get("target_id")
    if not isinstance(target, str) or not target.startswith("qu_"):
        return None
    coverage = finding.get("coverage")
    if isinstance(coverage, str) and coverage in _COVERAGE_VALUES:
        return None
    shown = "no coverage" if "coverage" not in finding else f"coverage {coverage!r}"
    return (f"resolve on question {target} carries {shown}; engram_resolve needs coverage 'full' (the resolver "
            f"settles the whole question) or 'partial' (it answers a part and a rest stays open), stated by the "
            f"helper that found it and never inferred by the master. Not wired: for the awake seat to decide.")


def _is_blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _route_finding(finding: dict) -> "tuple[str, str | None]":
    """``(bucket, unknown_reason)``; the reason is None for a routed finding."""
    if "action" not in finding:
        return BUCKET_UNKNOWN, "no_action_field"
    action = finding["action"]
    if not isinstance(action, str) or action not in ACTION_TO_BUCKET:
        return BUCKET_UNKNOWN, "unrecognised_action"
    if action not in _NO_TARGET_ACTIONS:
        target = finding.get("target_id")
        if _is_blank(target):
            return BUCKET_UNKNOWN, "no_target"
        if action == "cornerstone" and target.startswith("cs_"):
            return BUCKET_UNKNOWN, "already_cornerstone"
        if action not in _OTHER_TARGET_ACTIONS and finding.get("node_id") != target:
            return BUCKET_UNKNOWN, "target_mismatch"
    if action == "register_incident" and _is_blank(finding.get("node_id")):
        return BUCKET_UNKNOWN, "no_node_id"
    if action == "wire_edge" and (
        _is_blank(finding.get("node_id")) or finding.get("relation") not in _EDGE_RELATIONS
    ):
        return BUCKET_UNKNOWN, "bad_edge"
    return ACTION_TO_BUCKET[action], None


def bucket_findings(fairy_reports: list[dict]) -> dict[str, list[dict]]:
    """Partition findings from all fairy reports into action-type buckets.

    Args:
        fairy_reports: list of report dicts.  Each report has shape::

            {
              "category": int,        # 1–12, optional; a label only, routes nothing
              "fairy_id": str,        # optional label
              "findings": [           # the core list
                {
                  "node_id": str,
                  "node_snapshot": dict,        # pre-packed inspection state
                  "action": str,                # decides the bucket (ACTION_TO_BUCKET)
                  "target_id": str,             # required for every write action
                  "coverage": str,              # resolve on a qu_ target only: "full" or "partial"
                  "relation": str,              # wire_edge only: instantiates or serves
                  "suggestion": str,            # human-readable text; routes nothing
                  "rationale": str,             # human-readable audit trail
                  "verification_state": str,    # optional ISO timestamp + notes
                  ...                           # category-specific extra fields
                },
                ...
              ]
            }

    Returns:
        dict mapping each bucket name to a list of finding dicts.
        Every finding carries an added ``_source_fairy`` key (value =
        ``fairy_report.get("fairy_id")`` or ``fairy_report.get("category")``),
        an added ``_bucket`` key for traceability, and an added
        ``_routed_via`` key (``"action"`` or ``"unknown"``). An unknown finding
        also carries ``_unknown_reason`` (see the module docstring); a question
        ``resolve`` finding sent to ``adjudicate`` for want of coverage carries
        ``_adjudicate_reason``. Original finding dicts are not
        mutated; copies are used.
    """
    buckets: dict[str, list[dict]] = {name: [] for name in ALL_BUCKET_NAMES}

    for report in fairy_reports:
        fairy_label = report.get("fairy_id") or report.get("category") or "unknown"
        findings = report.get("findings", [])
        if not isinstance(findings, list):
            continue

        for finding in findings:
            if not isinstance(finding, dict):
                continue

            bucket, unknown_reason = _route_finding(finding)
            adjudicate_reason = None
            if bucket == BUCKET_RESOLUTIONS:
                adjudicate_reason = _coverage_problem(finding)
                if adjudicate_reason is not None:
                    bucket = BUCKET_ADJUDICATE

            enriched = dict(finding)
            enriched["_source_fairy"] = fairy_label
            enriched["_bucket"] = bucket
            enriched["_routed_via"] = "action" if unknown_reason is None else "unknown"
            enriched.pop("_unknown_reason", None)
            enriched.pop("_adjudicate_reason", None)
            if unknown_reason is not None:
                enriched["_unknown_reason"] = unknown_reason
            if adjudicate_reason is not None:
                enriched["_adjudicate_reason"] = adjudicate_reason
            buckets[bucket].append(enriched)

    return buckets


# ---------------------------------------------------------------------------
# Snapshot divergence check
# ---------------------------------------------------------------------------

class SnapshotDivergence(Exception):
    """Raised by check_snapshot_divergence when a divergence is detected.

    Attributes:
        node_id:    The node whose state diverged.
        field:      The field that diverged.
        snapshot_value: What the fairy's snapshot said.
        current_value:  What the DB shows now.
        message:    Human-readable summary.
    """

    def __init__(
        self,
        node_id: str,
        field: str,
        snapshot_value: Any,
        current_value: Any,
    ):
        self.node_id = node_id
        self.field = field
        self.snapshot_value = snapshot_value
        self.current_value = current_value
        self.message = (
            f"Snapshot divergence for {node_id}: field '{field}' "
            f"snapshot={snapshot_value!r}, current={current_value!r}. "
            f"Skip this finding and log in dream record."
        )
        super().__init__(self.message)


def check_snapshot_divergence(
    node_id: str,
    snapshot: dict,
    current_db_row: "dict | None",
) -> None:
    """Guard: raise SnapshotDivergence if snapshot conflicts with current DB state.

    The dream-master calls this before each MCP write.  If the node's state
    changed between fairy dispatch and dream-master invocation (e.g., the
    parent resolved or superseded the node while fairies were running), the
    MCP write would act on stale state — silently incorrect.

    Checks performed (in order; first divergence raises immediately):

    0. ``existence``: if ``current_db_row`` is ``None``, the node no longer
       exists in the DB (deleted or never committed).  Treated as divergent —
       raise SnapshotDivergence with ``field="existence"`` so the caller's
       existing ``except SnapshotDivergence`` handler skips + logs the action.

    1. ``is_current``: if the snapshot says the node was current (``True`` /
       ``1``) but the DB now shows ``0`` or ``False``, the node was superseded
       after fairy dispatch.  All write operations on a non-current node are
       likely wrong.

    2. ``status``: if the snapshot status differs from the DB status, the
       node's lifecycle state changed.  E.g., the node was ``open`` in the
       snapshot but is now ``resolved`` — no need to re-resolve.

    3. ``superseded_by``: if the snapshot had ``None`` but the DB now has a
       non-null ``superseded_by``, the node was superseded after dispatch.

    Args:
        node_id:       The node ID being checked.
        snapshot:      The ``node_snapshot`` dict from the fairy finding.
                       May omit fields; only present fields are checked.
        current_db_row: A dict representing the current DB state for the node,
                       or ``None`` if ``fetch_safety_row`` found no row (node
                       missing / deleted).  Must include at least the fields
                       present in snapshot when not ``None``.

    Raises:
        SnapshotDivergence: if any checked field diverges, or if the node is
                       missing from the DB (``current_db_row is None``).
        TypeError: if ``snapshot`` is not a dict.
    """
    if not isinstance(snapshot, dict):
        raise TypeError(f"snapshot must be a dict, got {type(snapshot)!r}")
    if current_db_row is None:
        raise SnapshotDivergence(
            node_id,
            "existence",
            snapshot.get("is_current") if isinstance(snapshot, dict) else True,
            None,
        )
    if not isinstance(current_db_row, dict):
        raise TypeError(f"current_db_row must be a dict, got {type(current_db_row)!r}")

    # 1. is_current divergence (node superseded after fairy dispatch)
    snap_current = snapshot.get("is_current")
    db_current = current_db_row.get("is_current")
    if snap_current is not None:
        if db_current is None:
            # Snapshot has the field but DB row does not — cannot verify; fail-closed.
            raise SnapshotDivergence(
                node_id, "is_current", snap_current, db_current
            )
        # Normalize to bool for comparison (DB stores 0/1 int; snapshot may use bool)
        snap_current_bool = bool(snap_current)
        db_current_bool = bool(db_current)
        if snap_current_bool and not db_current_bool:
            raise SnapshotDivergence(
                node_id, "is_current", snap_current, db_current
            )

    # 2. status divergence
    snap_status = snapshot.get("status")
    db_status = current_db_row.get("status")
    if snap_status is not None:
        if db_status is None:
            # Snapshot has the field but DB row does not — cannot verify; fail-closed.
            raise SnapshotDivergence(
                node_id, "status", snap_status, db_status
            )
        if snap_status != db_status:
            raise SnapshotDivergence(
                node_id, "status", snap_status, db_status
            )

    # 3. superseded_by divergence (node was superseded after fairy dispatch)
    # Use a sentinel to distinguish "key absent from snapshot" (don't check)
    # from "key present with value None" (snapshot explicitly says no superseder).
    _MISSING = object()
    snap_sup_by = snapshot.get("superseded_by", _MISSING)
    if snap_sup_by is not _MISSING:
        # The snapshot explicitly included superseded_by.
        # Only flag if snapshot said None (no superseder) but DB now shows one.
        db_sup_by = current_db_row.get("superseded_by")
        if snap_sup_by is None and db_sup_by is not None:
            raise SnapshotDivergence(
                node_id, "superseded_by", snap_sup_by, db_sup_by
            )


# ---------------------------------------------------------------------------
# Safety-row fetch helper
# ---------------------------------------------------------------------------

# The one statement `fetch_safety_row` sends, registered byte for byte as a read template under the site
# `tools/dream_master_batch.py:fetch_safety_row` (U17, #3880). `_SAFETY_FIELDS` is its column order: the owner
# returns rows as positional lists with no `description`, so the mapping to names must come from here.
_SAFETY_FIELDS = ("is_current", "status", "superseded_by")
_SAFETY_ROW_SQL = "SELECT is_current, status, superseded_by FROM nodes WHERE id = ?"
if _SAFETY_ROW_SQL != f"SELECT {', '.join(_SAFETY_FIELDS)} FROM nodes WHERE id = ?":
    raise RuntimeError("dream_master_batch: _SAFETY_ROW_SQL and _SAFETY_FIELDS disagree")


class DreamReadError(RuntimeError):
    """A store read the dream master asked for could not be answered (U17, #3880).

    Raised for every owner failure (flag ON) and for a malformed answer from either path. The CLI turns it
    into a non-zero exit with EMPTY stdout: a failed read must never print `null` (a missing node), `0`, or
    a coverage fraction."""


def fetch_safety_row(conn: Any, node_id: str) -> "dict | None":
    """Cheap targeted read of just the fields check_snapshot_divergence compares.

    The dream-master calls this immediately before each MCP write to obtain a
    fresh current_db_row for check_snapshot_divergence.  Only the three fields
    the guard inspects are fetched — this is intentionally NOT a full
    engram_inspect, so it does not restore the 50-turn re-inspection cost the
    snapshot architecture eliminated.

    Usage pattern (per dream-master spec):

        current = fetch_safety_row(conn, target_id)
        check_snapshot_divergence(target_id, finding["node_snapshot"], current)
        # … proceed with MCP write only if no exception raised …

    Args:
        conn:    A sqlite3.Connection (or compatible) to the ENGRAM knowledge.db.
                 Works regardless of the connection's ``row_factory`` — a
                 default connection (rows as tuples) and a
                 ``sqlite3.Row``-factory connection both return an equivalent
                 dict.  The dict is built locally from the cursor's own
                 ``description`` rather than relying on ``dict(row)``, which
                 only works when the connection already uses
                 ``sqlite3.Row`` and raises ``TypeError`` on a plain tuple.
        node_id: The node ID to look up.

    Returns:
        dict with keys ``is_current``, ``status``, ``superseded_by`` if the
        node exists, or None if the node is not found. A missing node is a
        distinct outcome from a fetch failure: any error from the query
        itself (bad connection, missing table, …) propagates as an
        exception rather than being folded into ``None`` — collapsing the
        two would let a broken connection masquerade as a normal "node not
        found" result, which is exactly the silent-on-the-dangerous-path
        failure this helper exists to avoid feeding into
        ``check_snapshot_divergence``.
    """
    cursor = conn.execute(_SAFETY_ROW_SQL, (node_id,))
    # A SELECT by the unique node id answers zero or one row. The owner's read cursor has only
    # fetchone()/fetchall() (no fetchmany), so read them all: more than one is malformed and must never
    # become a plausible pre-write safety result, whether the extra rows agree or not.
    rows = cursor.fetchall()
    if len(rows) > 1:
        raise DreamReadError(
            f"fetch_safety_row: expected zero or one row for node id {node_id!r}, got {len(rows)}"
        )
    if not rows:
        return None
    row = rows[0]
    if isinstance(row, dict):
        # An exotic dict-returning row_factory: tuple(row) would yield the
        # KEYS, silently returning column names as pseudo-values — the exact
        # silent-wrong-answer class this helper exists to avoid. Take the
        # dict as-is instead. (No in-repo caller uses such a factory today;
        # reviewer-constructed edge case, PR #2091.)
        return dict(row)
    # The owner's read cursor has no `description` (U17, #3880): its columns are the SELECT list, in order.
    description = getattr(cursor, "description", None)
    columns = [col[0] for col in description] if description else list(_SAFETY_FIELDS)
    cells = tuple(row)
    if len(cells) != len(columns):
        # zip() would silently truncate a short or wide row into a dict missing a key.
        raise DreamReadError(
            f"fetch_safety_row: the row has {len(cells)} cells, expected {len(columns)} ({', '.join(columns)})"
        )
    return dict(zip(columns, cells))


# ---------------------------------------------------------------------------
# Batch execution result helpers
# ---------------------------------------------------------------------------

class BatchResult:
    """Accumulates the outcome of executing one bucket's findings.

    The dream-master iterates over a bucket's findings, calls
    ``check_snapshot_divergence``, and either executes the MCP write or
    records a skip.  BatchResult collects that state for the dream record.
    """

    def __init__(self, bucket: str) -> None:
        self.bucket = bucket
        self.executed: list[dict] = []       # findings that ran successfully
        self.skipped_diverged: list[dict] = []   # findings skipped for divergence
        self.skipped_other: list[dict] = []  # findings skipped for other reasons

    def record_executed(self, finding: dict, mcp_result: Any = None) -> None:
        entry = {"node_id": finding.get("node_id"), "mcp_result": mcp_result}
        self.executed.append(entry)

    def record_skip_divergence(
        self, finding: dict, divergence: SnapshotDivergence
    ) -> None:
        entry = {
            "node_id": finding.get("node_id"),
            "reason": "snapshot_divergence",
            "detail": divergence.message,
        }
        self.skipped_diverged.append(entry)

    def record_skip_other(self, finding: dict, reason: str) -> None:
        entry = {"node_id": finding.get("node_id"), "reason": reason}
        self.skipped_other.append(entry)

    def summary(self) -> dict:
        return {
            "bucket": self.bucket,
            "executed": len(self.executed),
            "skipped_diverged": len(self.skipped_diverged),
            "skipped_other": len(self.skipped_other),
            "total": len(self.executed) + len(self.skipped_diverged) + len(self.skipped_other),
        }


# ---------------------------------------------------------------------------
# CLI: the dream master's three store reads, so no agent ever opens knowledge.db (U17, #3880 of #2652)
# ---------------------------------------------------------------------------
#
#   safety-row <node_id>               one JSON object {"is_current","status","superseded_by"}, or `null`
#                                      for a MISSING node (exit 0)
#   coverage {recall_summary|recall_keywords}
#                                      the fraction health.metrics.recall_*_coverage(conn) computes, for
#                                      every value engram_core can write (see the note above the SQL)
#                                      (the string "UNAVAILABLE" when no claim-bearing node is current,
#                                      as health reports it)
#   null-embeddings --population P     the count health.engine._count_null_embeddings(conn, P) computes
#
# ONE stdout/exit contract for all three: a successful read prints exactly one JSON line and exits 0; ANY
# failure prints NOTHING on stdout, one `<ClassName>: <message>` line on stderr, and exits non-zero. A
# failed read is never `null`, `0` or a fraction.
#
# Behind `engramd.dream_safety_reads_via_owner` (default OFF) every statement goes to the engramd owner as
# one registered read template; flag ON with the owner down, refusing or answering malformed FAILS, with no
# direct fallback. Flag OFF opens the store `mode=ro`. The two aggregates are computed IN SQL (counts, not
# every summary and keyword list over the socket); a cell in tests/test_dream_safety_owner_read_3880.py holds
# them equal to the health functions for every value engram_core can write (NULL, or the json.dumps of a list).
# Five hand-written recall_keywords shapes engram_core cannot write DIVERGE and are pinned, not fixed, in
# test_round1_keywords_shapes_engram_core_cannot_write_diverge_in_exactly_the_pinned_way: [NaN], [Infinity],
# [-Infinity] and nesting past SQLite's depth limit (python: present, SQL: missing), and a NUL byte after the
# list (python: missing, SQL: present). All five are unreachable through a normal write.

OWNER_FLAG_KEY = "dream_safety_reads_via_owner"

# engram_core.CLAIM_BEARING_TYPES, sorted, as a literal: this CLI must not import engram_core (on a host without
# sqlite-vec the import prints a notice on stderr, and a successful call must leave stderr empty). A test pins
# the literal equal to sorted(engram_core.CLAIM_BEARING_TYPES), so there is still no second list to drift.
CLAIM_BEARING_TYPES_SORTED = (
    "axiom",
    "conjecture",
    "derivation",
    "observation_factual",
    "observation_predictive",
    "theory",
)

_COVERAGE_UNAVAILABLE = "UNAVAILABLE"
_POPULATION_CLAIM_BEARING = "claim_bearing_nodes"

# The three aggregate statements, each registered byte for byte under its own function's site. The claim-bearing
# type list travels as ONE json parameter (the registry's admitted json_each form): the same set the health
# functions read from engram_core.CLAIM_BEARING_TYPES (held here as CLAIM_BEARING_TYPES_SORTED, pinned by a test). The summary test
# trims exactly the characters Python's str.strip() trims (health.metrics.recall_summary_coverage uses `.strip()`):
# those with str.isspace() true, the list the session-start hook's registered statements use too.
_RECALL_SUMMARY_COUNTS_SQL = (
    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN trim(coalesce(recall_summary, ''), '\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') = '' "
    "THEN 1 ELSE 0 END), 0) FROM nodes WHERE is_current = 1 AND type IN (SELECT value FROM json_each(?))"
)
_RECALL_KEYWORDS_COUNTS_SQL = (
    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN json_valid(recall_keywords) THEN CASE WHEN "
    "json_type(recall_keywords) = 'array' AND json_array_length(recall_keywords) > 0 THEN 0 ELSE 1 END "
    "ELSE 1 END), 0) FROM nodes WHERE is_current = 1 AND type IN (SELECT value FROM json_each(?))"
)
_NULL_EMBEDDINGS_SQL = (
    "SELECT COUNT(*) FROM nodes WHERE is_current = 1 AND type IN (SELECT value FROM json_each(?)) "
    "AND embedding IS NULL"
)


def _owner_read():
    """The shared owner-read helper (tools/_owner_read.py), imported lazily so the library functions above
    keep their import-time purity. Resolves the package root through the symlink, so it works run as a script,
    loaded by path, or from the flattened plugin layout."""
    pkg_root = str(Path(__file__).resolve().parent.parent)
    if pkg_root not in sys.path:
        sys.path.insert(0, pkg_root)
    from tools import _owner_read as owner_read

    return owner_read


def _owner_spec(owner_read: Any) -> Any:
    return owner_read.OwnerReadSpec(
        flag_key=OWNER_FLAG_KEY,
        error_cls=DreamReadError,
        home=owner_read.engram_home(),
        never_empty="Not answering from a default: a failed read must never read as a missing node, "
                    "zero coverage or zero findings.",
    )


def _claim_bearing_types_json() -> str:
    """The claim-bearing types, sorted, as the json_each parameter (the order health.metrics uses)."""
    return json.dumps(list(CLAIM_BEARING_TYPES_SORTED))


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _one_row(rows: list, width: int, what: str) -> tuple:
    """An aggregate statement returns exactly one row of `width` cells; anything else is malformed, never a
    value (an empty answer would otherwise read as zero coverage)."""
    if len(rows) != 1 or not isinstance(rows[0], (list, tuple)) or len(rows[0]) != width:
        raise DreamReadError(f"{what}: expected exactly one row of {width} cells, got {str(rows)[:120]}")
    return tuple(rows[0])


def _checked_counts(rows: list, what: str) -> tuple[int, int]:
    total, missing = _one_row(rows, 2, what)
    if not (_is_count(total) and _is_count(missing) and missing <= total):
        raise DreamReadError(f"{what}: counts are not 0 <= missing <= total integers: {str((total, missing))[:120]}")
    return total, missing


def recall_summary_counts(conn: Any) -> tuple[int, int]:
    """(current claim-bearing nodes, of those with no recall_summary) -- the denominator and numerator
    health.metrics.recall_summary_coverage works from, computed in SQL."""
    rows = conn.execute(_RECALL_SUMMARY_COUNTS_SQL, (_claim_bearing_types_json(),)).fetchall()
    return _checked_counts(rows, "recall_summary coverage")


def recall_keywords_counts(conn: Any) -> tuple[int, int]:
    """(current claim-bearing nodes, of those with no non-empty recall_keywords list)."""
    rows = conn.execute(_RECALL_KEYWORDS_COUNTS_SQL, (_claim_bearing_types_json(),)).fetchall()
    return _checked_counts(rows, "recall_keywords coverage")


def coverage_value(total: int, missing: int) -> "float | str":
    """health.metrics's own arithmetic: 1.0 - missing/total, or its UNAVAILABLE sentinel (named, never a
    number) when there is no claim-bearing node to cover."""
    return _COVERAGE_UNAVAILABLE if total == 0 else 1.0 - (missing / total)


def _check_population(population: str) -> None:
    if population != _POPULATION_CLAIM_BEARING:
        raise ValueError(
            f"null-embeddings only implements the '{_POPULATION_CLAIM_BEARING}' population, got {population!r}"
        )


def count_null_embeddings(conn: Any, population: str) -> int:
    """Count of CURRENT claim-bearing nodes with a NULL embedding -- health.engine._count_null_embeddings."""
    _check_population(population)
    (count,) = _one_row(
        conn.execute(_NULL_EMBEDDINGS_SQL, (_claim_bearing_types_json(),)).fetchall(), 1, "null-embeddings"
    )
    if not _is_count(count):
        raise DreamReadError(f"null-embeddings: the count is not a non-negative integer: {str(count)[:120]}")
    return count


def _checked_safety_row(row: "dict | None") -> "dict | None":
    """Types of a safety row, on BOTH paths: is_current an int or null, status and superseded_by text or null."""
    if row is None:
        return None
    cur = row.get("is_current")
    ok = (
        list(row) == list(_SAFETY_FIELDS)
        and (cur is None or (isinstance(cur, int) and not isinstance(cur, bool)))
        and all(row[k] is None or isinstance(row[k], str) for k in ("status", "superseded_by"))
    )
    if not ok:
        raise DreamReadError(f"safety-row: the row does not match the node schema: {str(row)[:200]}")
    return row


def _with_reader(read: Any) -> Any:
    """Open the read connection the flag selects, call read(conn), close. Flag ON: the owner's answer replaces
    the db_path.exists() precondition and nothing is opened directly; flag OFF: a `mode=ro` connection."""
    owner_read = _owner_read()
    spec = _owner_spec(owner_read)
    db_path = owner_read.default_db_path()
    use_owner = owner_read.flag_applies(spec, db_path)
    if use_owner:
        owner_read.ping(spec)
    # Flag OFF: `open_reader` runs `check_store_path` first (#3960), so a missing, unusable or non-regular store
    # raises its class here with nothing in between.
    conn = owner_read.open_reader(spec, db_path, use_owner)
    try:
        return read(conn)
    finally:
        conn.close()


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="dream_master_batch.py",
        description="The dream master's store reads. One JSON line on stdout and exit 0, or NOTHING on stdout "
                    "and a non-zero exit with the error class on stderr. Never open knowledge.db yourself.",
    )
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("safety-row", help="is_current, status, superseded_by of one node (null if missing)")
    p.add_argument("node_id")
    p = sub.add_parser("coverage", help="fraction of current claim-bearing nodes with a summary / keywords")
    p.add_argument("which", choices=["recall_summary", "recall_keywords"])
    p = sub.add_parser("null-embeddings", help="count of current claim-bearing nodes with a NULL embedding")
    p.add_argument("--population", required=True)
    return ap


def main(argv: "list[str] | None" = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "safety-row":
            result = _with_reader(lambda conn: _checked_safety_row(fetch_safety_row(conn, args.node_id)))
        elif args.command == "coverage":
            counts = recall_summary_counts if args.which == "recall_summary" else recall_keywords_counts
            result = coverage_value(*_with_reader(counts))
        else:
            _check_population(args.population)
            result = _with_reader(lambda conn: count_null_embeddings(conn, args.population))
        line = json.dumps(result)
    except Exception as exc:  # every failure is loud and empty on stdout; KeyboardInterrupt propagates
        sys.stderr.write(f"{type(exc).__name__}: {' '.join(str(exc).split())}\n")
        return 1
    sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
