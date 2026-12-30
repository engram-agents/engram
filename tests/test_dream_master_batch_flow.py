"""Tests for dream-master batch-by-type bucketing + snapshot-divergence safety.

PR-B: self-sufficient fairy reports + dream-master batch-by-type orchestration.

Coverage:
  1. bucket_findings() — the ``action`` field alone decides the bucket (#3536).
  2. bucket_findings() — a finding without an action lands in BUCKET_UNKNOWN.
  3. bucket_findings() — multi-fairy input is merged; _source_fairy is set.
  4. bucket_findings() — empty / malformed input is handled safely.
  5. bucket_findings() — _bucket traceability key is added to every finding.
  6. check_snapshot_divergence() — clean snapshot passes silently.
  7. check_snapshot_divergence() — is_current divergence raises.
  8. check_snapshot_divergence() — status divergence raises.
  9. check_snapshot_divergence() — superseded_by divergence raises.
  10. check_snapshot_divergence() — partial snapshot (missing fields) passes.
  11. SnapshotDivergence — attributes are accessible for dream-record logging.
  12. BatchResult — accumulates executed / skipped entries.
  13. Resolution bucket execution sequence: findings are processed in order
      and check_snapshot_divergence fires before each write.
  14. Goal-tension findings route to goal_tension_resolutions, not resolutions.
  15. The dream agent specs and the sleep skill agree with the router's table.
  19. check_snapshot_divergence() — missing node (fetch_safety_row → None)
      raises SnapshotDivergence(field="existence"), not TypeError.
  21. fetch_safety_row() — #2008: robust to a DEFAULT connection (no
      row_factory), the documented usage. Existing node, missing node,
      row_factory=sqlite3.Row parity, the end-to-end guard path, and query
      errors propagating instead of masquerading as a missing node.
"""

from __future__ import annotations

import sys
import os
import re
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.dream_master_batch import (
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
    ALL_BUCKET_NAMES,
    ACTION_TO_BUCKET,
    BatchResult,
    SnapshotDivergence,
    bucket_findings,
    check_snapshot_divergence,
    fetch_safety_row,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_finding(
    node_id: str,
    suggestion: str,
    *,
    status: str = "open",
    is_current: bool = True,
    superseded_by: str | None = None,
    confidence: float = 0.75,
    extra_snapshot: dict | None = None,
    action: str | None = None,
    target_id: str | None = None,
) -> dict:
    """Build a finding dict with a well-formed node_snapshot."""
    snapshot = {
        "claim": f"Claim for {node_id}",
        "status": status,
        "confidence": confidence,
        "is_current": is_current,
        "supersedes": None,
        "superseded_by": superseded_by,
        "key_neighbors": [],
        "recall_count": 3,
        "memory_status": "active",
    }
    if extra_snapshot:
        snapshot.update(extra_snapshot)
    finding = {
        "node_id": node_id,
        "node_snapshot": snapshot,
        "suggestion": suggestion,
        "rationale": f"Rationale for {node_id}.",
        "verification_state": "snapshot taken at 2026-05-27T12:00:00Z; dream_mode=true",
    }
    if action is not None:
        finding["action"] = action
        finding["target_id"] = node_id if target_id is None else target_id
    if action == "wire_edge":
        finding["relation"] = "serves"
    return finding


def _make_report(
    findings: list[dict],
    *,
    category: int = 1,
    fairy_id: str = "fairy-1",
) -> dict:
    return {
        "category": category,
        "fairy_id": fairy_id,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 1. Routing (#3536) — the ``action`` field alone decides the bucket
# ---------------------------------------------------------------------------


# The contract's table, written out so the code's copy is checked against it.
ACTION_TABLE = {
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
WRITE_ACTIONS = (
    "resolve", "supersede", "retract", "derive", "register_incident",
    "cornerstone", "resolve_tension", "wire_edge", "close_task",
)
NO_TARGET_ACTIONS = ("coverage_gap", "adjudicate", "none")

# One cell per recorded wrong route: (label, category, prose, explicit action).
MIS_ROUTES = [
    ("negation", 3, "keep the lesson; do not supersede it", "register_incident"),
    ("hedge", 3, "mark abandoned if superseded", "adjudicate"),
    ("conditional", 3, "confirm the policy still applies; if not, supersede", "adjudicate"),
    ("either_or", 3, "re-engage, or supersede the claim with the narrowed scope", "adjudicate"),
    ("quoted_external_state", 1, "the upstream thread reads 'closed as resolved'", "none"),
    ("candidate_verb", 4, "candidate to retract or anchor after a second look", "derive"),
    ("misleading_wording", 3, "not stale: update the task recall_summary when the PR merges", "resolve"),
    ("none_no_action", 11, "none - no action", "none"),
]


def _route_one(finding: dict, category: object = 1) -> tuple[str, dict]:
    """(bucket name, enriched finding) for a single finding."""
    buckets = bucket_findings([{"category": category, "fairy_id": "f", "findings": [finding]}])
    hits = [(name, item) for name, items in buckets.items() for item in items]
    assert len(hits) == 1, hits
    return hits[0]


@pytest.mark.parametrize("label,category,prose,action", MIS_ROUTES, ids=[m[0] for m in MIS_ROUTES])
def test_recorded_mis_route_follows_the_action_field(label, category, prose, action):
    bucket, item = _route_one(_make_finding("ob_0001", prose, action=action), category)
    assert bucket == ACTION_TABLE[action]
    assert item["_routed_via"] == "action"
    assert "_unknown_reason" not in item


@pytest.mark.parametrize("label,category,prose,action", MIS_ROUTES, ids=[m[0] for m in MIS_ROUTES])
def test_recorded_mis_route_without_action_is_unknown(label, category, prose, action):
    bucket, item = _route_one(_make_finding("ob_0001", prose), category)
    assert bucket == BUCKET_UNKNOWN
    assert item["_routed_via"] == "unknown"
    assert item["_unknown_reason"] == "no_action_field"


@pytest.mark.parametrize("category", [7, 8, 9])
def test_category_without_action_is_unknown(category):
    prose = "close task and mark done; wire via engram_add_edge; no auto-load surface"
    bucket, item = _route_one(_make_finding("ob_0001", prose), category)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "no_action_field"


def test_bucket_key_without_action_is_unknown():
    finding = _make_finding("ob_0001", "supersede it")
    finding["bucket"] = BUCKET_SUPERSEDES
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "no_action_field"


def test_bucket_key_does_not_override_the_action():
    finding = _make_finding("ob_0001", "x", action="none")
    finding["bucket"] = BUCKET_SUPERSEDES
    assert _route_one(finding)[0] == BUCKET_NO_ACTION


@pytest.mark.parametrize(
    "action",
    ["Resolve", "SUPERSEDE", " resolve", "resolve\n", "wire-edge", "engram_resolve", "", None, 7, ["resolve"], {"a": 1}],
)
def test_unrecognised_or_non_string_action_is_unknown(action):
    finding = _make_finding("ob_0001", "close as resolved")
    finding["action"] = action
    finding["target_id"] = "ob_0001"
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "unrecognised_action"


@pytest.mark.parametrize("action", WRITE_ACTIONS)
@pytest.mark.parametrize(
    "target", ["absent", "", " \t\n", None, 12, ["ob_0001"]], ids=["absent", "empty", "blank", "null", "int", "list"]
)
def test_write_action_without_target_is_unknown(action, target):
    finding = _make_finding("ob_0001", "x")
    finding["action"] = action
    if target != "absent":
        finding["target_id"] = target
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "no_target"


@pytest.mark.parametrize("action", NO_TARGET_ACTIONS)
def test_action_without_writes_needs_no_target(action):
    finding = _make_finding("ob_0001", "x")
    finding["action"] = action
    assert _route_one(finding)[0] == ACTION_TABLE[action]


SAME_NODE_ACTIONS = tuple(a for a in WRITE_ACTIONS if a not in ("wire_edge", "register_incident"))


@pytest.mark.parametrize("action", SAME_NODE_ACTIONS)
@pytest.mark.parametrize("node_id", ["ob_0002", "absent"])
def test_write_action_on_another_node_is_a_target_mismatch(action, node_id):
    finding = _make_finding("ob_0002", "x", action=action, target_id="ob_0001")
    if node_id == "absent":
        del finding["node_id"]
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "target_mismatch"


def test_register_incident_may_target_another_node():
    finding = _make_finding("ob_0002", "x", action="register_incident", target_id="ls_0001")
    assert _route_one(finding)[0] == BUCKET_LESSONS


@pytest.mark.parametrize("node_id", ["cs_0001", "ob_0002"])
def test_cornerstone_on_a_cornerstone_is_unknown(node_id):
    finding = _make_finding(node_id, "retire it", action="cornerstone", target_id="cs_0001")
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "already_cornerstone"


def test_another_action_may_target_a_cornerstone():
    assert _route_one(_make_finding("cs_0001", "x", action="retract"))[0] == BUCKET_RETRACTIONS


@pytest.mark.parametrize("node_id", ["absent", None, "", " \t", 7], ids=["absent", "null", "empty", "blank", "int"])
def test_register_incident_without_an_incident_node_is_unknown(node_id):
    finding = _make_finding("ob_0002", "x", action="register_incident", target_id="ls_0001")
    if node_id == "absent":
        del finding["node_id"]
    else:
        finding["node_id"] = node_id
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "no_node_id"


@pytest.mark.parametrize("relation", ["instantiates", "serves"])
def test_wire_edge_with_a_listed_relation_is_routed(relation):
    finding = _make_finding("ob_0002", "x", action="wire_edge", target_id="gl_0001")
    finding["relation"] = relation
    assert _route_one(finding)[0] == BUCKET_EDGE_WIRING


@pytest.mark.parametrize(
    "key,value",
    [("relation", v) for v in ("absent", None, "", "Serves", " serves", "exemplifies", "serves|instantiates", ["serves"])]
    + [("node_id", v) for v in ("absent", None, "", "  ", 7)],
)
def test_wire_edge_without_source_or_relation_is_a_bad_edge(key, value):
    finding = _make_finding("ob_0002", "x", action="wire_edge", target_id="gl_0001")
    if value == "absent":
        del finding[key]
    else:
        finding[key] = value
    bucket, item = _route_one(finding)
    assert bucket == BUCKET_UNKNOWN
    assert item["_unknown_reason"] == "bad_edge"


def test_every_bucket_but_unknown_is_reached_by_exactly_the_table():
    assert ACTION_TO_BUCKET == ACTION_TABLE
    assert sorted(ACTION_TO_BUCKET.values()) == sorted(set(ALL_BUCKET_NAMES) - {BUCKET_UNKNOWN})
    assert ALL_BUCKET_NAMES[-1] == BUCKET_UNKNOWN
    for action, expected in ACTION_TABLE.items():
        assert _route_one(_make_finding("ob_0001", "x", action=action))[0] == expected


def test_stale_unknown_reason_is_not_carried_over():
    finding = _make_finding("ob_0001", "x", action="none")
    finding["_unknown_reason"] = "no_target"
    _, item = _route_one(finding)
    assert "_unknown_reason" not in item
    assert finding["_unknown_reason"] == "no_target", "input was mutated"


# ---------------------------------------------------------------------------
# 2. Unknown suggestions land in BUCKET_UNKNOWN
# ---------------------------------------------------------------------------


def test_unknown_suggestion_lands_in_unknown_bucket():
    finding = _make_finding("ob_0099", "do something never before described")
    report = _make_report([finding])
    buckets = bucket_findings([report])
    assert len(buckets[BUCKET_UNKNOWN]) == 1
    assert buckets[BUCKET_UNKNOWN][0]["node_id"] == "ob_0099"


# ---------------------------------------------------------------------------
# 3. Multi-fairy input merges; _source_fairy is set
# ---------------------------------------------------------------------------


def test_multi_fairy_input_merged():
    """Six fairy reports, mixed suggestion types — all findings appear in buckets."""
    reports = [
        _make_report([_make_finding("qu_0001", "close as resolved", action="resolve")], fairy_id="fairy-1"),
        _make_report([_make_finding("ct_0002", "resolve contradiction stale-by-premise", action="resolve")], fairy_id="fairy-2"),
        _make_report([_make_finding("ob_0003", "supersede with updated framing", action="supersede")], fairy_id="fairy-3"),
        _make_report([_make_finding("dv_0004", "retract due to tainted premise", action="retract")], fairy_id="fairy-4"),
        _make_report([_make_finding("dv_0005", "anchor as cornerstone", action="cornerstone")], fairy_id="fairy-5"),
        _make_report([_make_finding("qu_0006", "derive synthesis from ob_0001 and ob_0002", action="derive")], fairy_id="fairy-6"),
    ]
    buckets = bucket_findings(reports)

    all_findings = [f for b in buckets.values() for f in b]
    assert len(all_findings) == 6

    # Check _source_fairy is set on each finding
    source_fairies = {f["_source_fairy"] for f in all_findings}
    assert source_fairies == {"fairy-1", "fairy-2", "fairy-3", "fairy-4", "fairy-5", "fairy-6"}


def test_source_fairy_label_from_fairy_id():
    """_source_fairy uses fairy_id when present."""
    finding = _make_finding("ob_0001", "close as resolved")
    report = {"fairy_id": "dream-fairy-3", "findings": [finding]}
    buckets = bucket_findings([report])
    items = [f for b in buckets.values() for f in b]
    assert items[0]["_source_fairy"] == "dream-fairy-3"


def test_source_fairy_label_falls_back_to_category():
    """_source_fairy falls back to category when fairy_id absent."""
    finding = _make_finding("ob_0001", "close as resolved")
    report = {"category": 5, "findings": [finding]}
    buckets = bucket_findings([report])
    items = [f for b in buckets.values() for f in b]
    assert items[0]["_source_fairy"] == 5


# ---------------------------------------------------------------------------
# 4. bucket_findings — empty / malformed input handled safely
# ---------------------------------------------------------------------------


def test_empty_fairy_reports():
    """Empty fairy_reports list returns empty buckets."""
    buckets = bucket_findings([])
    for name in ALL_BUCKET_NAMES:
        assert buckets[name] == [], f"Bucket {name} should be empty"


def test_report_with_empty_findings():
    """Report with findings=[] produces no items in any bucket."""
    report = {"fairy_id": "fairy-1", "findings": []}
    buckets = bucket_findings([report])
    total = sum(len(v) for v in buckets.values())
    assert total == 0


def test_report_with_missing_findings_key():
    """Report without 'findings' key produces no items."""
    report = {"fairy_id": "fairy-1"}  # no 'findings' key
    buckets = bucket_findings([report])
    total = sum(len(v) for v in buckets.values())
    assert total == 0


def test_report_with_non_list_findings():
    """Report with findings=None / string is skipped safely."""
    for bad_findings in (None, "not a list", 42):
        report = {"fairy_id": "fairy-1", "findings": bad_findings}
        buckets = bucket_findings([report])
        total = sum(len(v) for v in buckets.values())
        assert total == 0, f"Expected 0 items for findings={bad_findings!r}"


def test_non_dict_finding_skipped():
    """Non-dict items in findings list are skipped without error."""
    report = {"fairy_id": "fairy-1", "findings": [None, "bad", {"node_id": "ob_0001", "suggestion": "retract"}]}
    buckets = bucket_findings([report])
    # Only the valid dict finding should appear
    total = sum(len(v) for v in buckets.values())
    assert total == 1


# ---------------------------------------------------------------------------
# 5. _bucket traceability key on every finding
# ---------------------------------------------------------------------------


def test_bucket_key_added_to_every_finding():
    """Every finding in buckets has a '_bucket' key matching the bucket it's in."""
    reports = [
        _make_report([
            _make_finding("qu_0001", "close as resolved", action="resolve"),
            _make_finding("ob_0002", "supersede with updated claim", action="supersede"),
            _make_finding("ob_0003", "something novel"),
        ], fairy_id="fairy-1"),
    ]
    buckets = bucket_findings(reports)
    for bucket_name, items in buckets.items():
        for item in items:
            assert item["_bucket"] == bucket_name, (
                f"finding in bucket {bucket_name} has _bucket={item['_bucket']!r}"
            )


def test_original_finding_not_mutated():
    """bucket_findings must not mutate the original finding dict."""
    finding = _make_finding("ob_0001", "close as resolved")
    original_keys = set(finding.keys())
    report = _make_report([finding])
    bucket_findings([report])
    assert set(finding.keys()) == original_keys, "Original finding was mutated"


# ---------------------------------------------------------------------------
# 6. check_snapshot_divergence — clean snapshot passes silently
# ---------------------------------------------------------------------------


def test_clean_snapshot_passes():
    """Snapshot matching DB state raises nothing."""
    snapshot = {
        "status": "open",
        "is_current": True,
        "superseded_by": None,
        "confidence": 0.75,
    }
    current = {
        "status": "open",
        "is_current": 1,          # DB stores as int
        "superseded_by": None,
        "confidence": 0.75,
    }
    check_snapshot_divergence("qu_0001", snapshot, current)  # must not raise


# ---------------------------------------------------------------------------
# 7. check_snapshot_divergence — is_current divergence raises
# ---------------------------------------------------------------------------


def test_is_current_divergence_raises():
    """If snapshot says current=True but DB shows 0, raise SnapshotDivergence."""
    snapshot = {"status": "open", "is_current": True, "superseded_by": None}
    current = {"status": "open", "is_current": 0, "superseded_by": "ob_0099"}
    try:
        check_snapshot_divergence("ob_0001", snapshot, current)
        assert False, "Expected SnapshotDivergence to be raised"
    except SnapshotDivergence as e:
        assert e.node_id == "ob_0001"
        assert e.field == "is_current"
        assert e.snapshot_value is True
        assert e.current_value == 0


def test_is_current_stays_false_no_divergence():
    """snapshot is_current=False, DB also 0 — not a divergence (consistent)."""
    snapshot = {"is_current": False}
    current = {"is_current": 0}
    check_snapshot_divergence("ob_0001", snapshot, current)  # no raise


# ---------------------------------------------------------------------------
# 8. check_snapshot_divergence — status divergence raises
# ---------------------------------------------------------------------------


def test_status_divergence_raises():
    """If status changed since dispatch, raise SnapshotDivergence."""
    snapshot = {"status": "open", "is_current": True}
    current = {"status": "resolved", "is_current": 1}
    try:
        check_snapshot_divergence("qu_0002", snapshot, current)
        assert False, "Expected SnapshotDivergence"
    except SnapshotDivergence as e:
        assert e.node_id == "qu_0002"
        assert e.field == "status"
        assert e.snapshot_value == "open"
        assert e.current_value == "resolved"


def test_status_matches_no_divergence():
    snapshot = {"status": "active"}
    current = {"status": "active"}
    check_snapshot_divergence("ob_0003", snapshot, current)


# ---------------------------------------------------------------------------
# 9. check_snapshot_divergence — superseded_by divergence raises
# ---------------------------------------------------------------------------


def test_superseded_by_divergence_raises():
    """If snapshot had no superseded_by but DB now has one, raise."""
    snapshot = {"status": "active", "superseded_by": None, "is_current": True}
    current = {"status": "active", "superseded_by": "ob_0100", "is_current": 0}
    try:
        check_snapshot_divergence("ob_0004", snapshot, current)
        assert False, "Expected SnapshotDivergence"
    except SnapshotDivergence as e:
        assert e.field in ("is_current", "superseded_by"), (
            f"Expected divergence on is_current or superseded_by, got {e.field}"
        )


def test_superseded_by_both_null_no_divergence():
    snapshot = {"superseded_by": None}
    current = {"superseded_by": None}
    check_snapshot_divergence("ob_0005", snapshot, current)


# ---------------------------------------------------------------------------
# 10. check_snapshot_divergence — partial snapshot (missing fields) passes
# ---------------------------------------------------------------------------


def test_partial_snapshot_no_divergence():
    """If snapshot omits a field, that field is not checked."""
    # snapshot omits is_current and superseded_by
    snapshot = {"status": "active"}
    current = {"status": "active", "is_current": 0, "superseded_by": "ob_0099"}
    check_snapshot_divergence("ob_0006", snapshot, current)  # must not raise


def test_empty_snapshot_always_passes():
    """Empty snapshot performs no checks — always passes."""
    snapshot = {}
    current = {"status": "retracted", "is_current": 0, "superseded_by": "ob_0099"}
    check_snapshot_divergence("ob_0007", snapshot, current)  # no raise


# ---------------------------------------------------------------------------
# 11. SnapshotDivergence — attributes accessible for dream-record logging
# ---------------------------------------------------------------------------


def test_snapshot_divergence_attributes():
    e = SnapshotDivergence("qu_0001", "status", "open", "resolved")
    assert e.node_id == "qu_0001"
    assert e.field == "status"
    assert e.snapshot_value == "open"
    assert e.current_value == "resolved"
    assert "qu_0001" in e.message
    assert "status" in e.message
    assert "Skip this finding" in e.message
    assert str(e) == e.message


# ---------------------------------------------------------------------------
# 12. BatchResult — accumulates executed / skipped entries
# ---------------------------------------------------------------------------


def test_batch_result_accumulates():
    result = BatchResult(BUCKET_RESOLUTIONS)
    f1 = _make_finding("qu_0001", "close as resolved")
    f2 = _make_finding("qu_0002", "close as resolved")
    f3 = _make_finding("qu_0003", "close as resolved")

    result.record_executed(f1, mcp_result={"status": "resolution_created"})
    result.record_executed(f2, mcp_result={"status": "resolution_created"})

    divergence = SnapshotDivergence("qu_0003", "status", "open", "resolved")
    result.record_skip_divergence(f3, divergence)

    summary = result.summary()
    assert summary["bucket"] == BUCKET_RESOLUTIONS
    assert summary["executed"] == 2
    assert summary["skipped_diverged"] == 1
    assert summary["skipped_other"] == 0
    assert summary["total"] == 3


def test_batch_result_record_skip_other():
    result = BatchResult(BUCKET_SUPERSEDES)
    finding = _make_finding("ob_0001", "supersede with newer")
    result.record_skip_other(finding, reason="node_not_found")
    summary = result.summary()
    assert summary["skipped_other"] == 1
    assert result.skipped_other[0]["reason"] == "node_not_found"


# ---------------------------------------------------------------------------
# 13. Resolution bucket execution sequence — divergence fires before write
# ---------------------------------------------------------------------------


def test_resolution_bucket_divergence_fires_before_write():
    """Dream-master pattern: check divergence BEFORE calling engram_resolve.

    Simulates the dream-master loop for a resolution bucket:
      - finding-A: snapshot matches DB → write fires
      - finding-B: snapshot diverges (status changed) → write is skipped
      - finding-C: snapshot matches DB → write fires
    """
    # Synthetic "DB" rows keyed by node_id
    db_state = {
        "qu_0001": {"status": "open", "is_current": 1, "superseded_by": None},
        "qu_0002": {"status": "resolved", "is_current": 1, "superseded_by": None},  # already resolved
        "qu_0003": {"status": "open", "is_current": 1, "superseded_by": None},
    }

    findings = [
        _make_finding("qu_0001", "close as resolved", action="resolve", status="open"),
        _make_finding("qu_0002", "close as resolved", action="resolve", status="open"),  # snapshot says open; DB says resolved
        _make_finding("qu_0003", "close as resolved", action="resolve", status="open"),
    ]
    for f in findings:
        f["coverage"] = "full"  # #1824: a question resolve finding states its coverage, or it is not routed here
    report = _make_report(findings)
    buckets = bucket_findings([report])
    resolution_findings = buckets[BUCKET_RESOLUTIONS]
    assert len(resolution_findings) == 3

    result = BatchResult(BUCKET_RESOLUTIONS)
    written_node_ids: list[str] = []

    for finding in resolution_findings:
        nid = finding["node_id"]
        snapshot = finding.get("node_snapshot", {})
        current = db_state[nid]
        try:
            check_snapshot_divergence(nid, snapshot, current)
            # Simulated MCP write
            written_node_ids.append(nid)
            result.record_executed(finding, mcp_result={"status": "resolution_created"})
        except SnapshotDivergence as div:
            result.record_skip_divergence(finding, div)

    assert written_node_ids == ["qu_0001", "qu_0003"], (
        f"Only non-diverged findings should be written; got {written_node_ids}"
    )
    summary = result.summary()
    assert summary["executed"] == 2
    assert summary["skipped_diverged"] == 1


# ---------------------------------------------------------------------------
# 14. Goal-tension findings route to goal_tension_resolutions, not resolutions
# ---------------------------------------------------------------------------


def test_goal_tension_routes_separately():
    """gt_* findings must not land in BUCKET_RESOLUTIONS."""
    gt_finding = {
        "node_id": "gt_0001",
        "node_snapshot": {
            "claim": "Tension between exploration and rigor",
            "status": "open",
            "is_current": True,
            "superseded_by": None,
        },
        "suggestion": "resolve goal-tension gt_0001 via prioritization derivation",
        "action": "resolve_tension",
        "target_id": "gt_0001",
        "rationale": "Rigor wins in high-stakes graph operations.",
        "verification_state": "snapshot taken at 2026-05-27T12:00:00Z",
    }
    report = _make_report([gt_finding], fairy_id="fairy-2")
    buckets = bucket_findings([report])

    assert len(buckets[BUCKET_GOAL_TENSION_RESOLUTIONS]) == 1, (
        f"Goal-tension finding should be in goal_tension_resolutions bucket, "
        f"got resolutions={buckets[BUCKET_RESOLUTIONS]}"
    )
    assert len(buckets[BUCKET_RESOLUTIONS]) == 0, (
        f"resolutions bucket should be empty; got {buckets[BUCKET_RESOLUTIONS]}"
    )


# ---------------------------------------------------------------------------
# 17. fetch_safety_row + check_snapshot_divergence: full stale-detection path
#
# Exercises the BLOCKER fix: fetch_safety_row supplies a fresh current_db_row
# so check_snapshot_divergence has real DB state to compare against.
# ---------------------------------------------------------------------------


def test_fetch_safety_row_detects_stale_snapshot():
    """fetch_safety_row + check_snapshot_divergence catches a superseded node.

    Scenario: fairy snapshot shows node as current (is_current=True, status="open").
    Between fairy dispatch and dream-master execution, the node was superseded
    (is_current=0 in DB).  fetch_safety_row returns the fresh DB state; the
    guard detects divergence and raises SnapshotDivergence.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, is_current INTEGER, "
        "status TEXT, superseded_by TEXT)"
    )
    # DB state: node was superseded after fairy dispatch
    conn.execute(
        "INSERT INTO nodes VALUES (?, ?, ?, ?)",
        ("qu_0010", 0, "open", "qu_0099"),
    )
    conn.commit()

    # Fairy snapshot captured the node as still current
    snapshot = {"is_current": True, "status": "open", "superseded_by": None}

    current = fetch_safety_row(conn, "qu_0010")
    assert current is not None, "fetch_safety_row should find the row"
    assert current["is_current"] == 0

    try:
        check_snapshot_divergence("qu_0010", snapshot, current)
        assert False, "Expected SnapshotDivergence to be raised"
    except SnapshotDivergence as e:
        assert e.node_id == "qu_0010"
        assert e.field == "is_current"


def test_fetch_safety_row_returns_none_for_missing_node():
    """fetch_safety_row returns None when the node does not exist in DB."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, is_current INTEGER, "
        "status TEXT, superseded_by TEXT)"
    )
    conn.commit()

    result = fetch_safety_row(conn, "qu_9999")
    assert result is None


def test_fetch_safety_row_clean_node_passes_guard():
    """fetch_safety_row + check_snapshot_divergence: no divergence for a clean node."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, is_current INTEGER, "
        "status TEXT, superseded_by TEXT)"
    )
    conn.execute(
        "INSERT INTO nodes VALUES (?, ?, ?, ?)",
        ("ob_0020", 1, "active", None),
    )
    conn.commit()

    snapshot = {"is_current": True, "status": "active", "superseded_by": None}
    current = fetch_safety_row(conn, "ob_0020")
    check_snapshot_divergence("ob_0020", snapshot, current)  # must not raise


# ---------------------------------------------------------------------------
# 18. check_snapshot_divergence — fail-closed when DB row is missing a field
#
# Exercises the SUGGESTION fix: if the snapshot has a field but the DB row
# does not (e.g. fetch_safety_row returned a row from a schema missing the
# column), the guard must raise — "cannot verify → treat as divergent."
# ---------------------------------------------------------------------------


def test_fail_closed_when_snapshot_has_is_current_but_db_row_missing_field():
    """Guard raises when snapshot has is_current but DB row omits it entirely.

    If the DB row came back without is_current (e.g. partial schema, migration
    gap), we cannot verify the field is still consistent — fail-closed to
    prevent executing on unverifiable state.
    """
    snapshot = {"is_current": True, "status": "open"}
    current = {"status": "open"}  # is_current key absent from DB row

    try:
        check_snapshot_divergence("ob_0050", snapshot, current)
        assert False, "Expected SnapshotDivergence (fail-closed on missing DB field)"
    except SnapshotDivergence as e:
        assert e.node_id == "ob_0050"
        assert e.field == "is_current"


def test_fail_closed_when_snapshot_has_status_but_db_row_missing_field():
    """Guard raises when snapshot has status but DB row omits it entirely."""
    snapshot = {"status": "open"}
    current = {}  # status key absent from DB row

    try:
        check_snapshot_divergence("ob_0051", snapshot, current)
        assert False, "Expected SnapshotDivergence (fail-closed on missing DB field)"
    except SnapshotDivergence as e:
        assert e.node_id == "ob_0051"
        assert e.field == "status"


def test_empty_snapshot_still_passes_with_missing_db_fields():
    """Empty snapshot performs no checks — still passes even if DB row is empty.

    Fail-closed only applies when the SNAPSHOT has the field (we have
    something to compare).  If the snapshot omits a field entirely,
    there's nothing to compare — skip that check.
    """
    snapshot = {}
    current = {}  # both empty — nothing to compare
    check_snapshot_divergence("ob_0052", snapshot, current)  # must not raise


# ---------------------------------------------------------------------------
# 19. check_snapshot_divergence — missing node (fetch_safety_row → None)
#     raises SnapshotDivergence with field="existence", not TypeError
# ---------------------------------------------------------------------------


def test_missing_node_raises_snapshot_divergence_not_type_error():
    """fetch_safety_row returning None must produce SnapshotDivergence(existence).

    Scenario: a node referenced in the fairy report was deleted (or never
    committed) between fairy dispatch and dream-master invocation.
    fetch_safety_row returns None; passing that None to check_snapshot_divergence
    must raise SnapshotDivergence(field="existence") — not TypeError — so the
    caller's existing except SnapshotDivergence handler catches + logs it cleanly.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, is_current INTEGER, "
        "status TEXT, superseded_by TEXT)"
    )
    conn.commit()
    # Table is empty — node does not exist

    missing_row = fetch_safety_row(conn, "ob_9999")
    assert missing_row is None, "fetch_safety_row must return None for absent node"

    snapshot = {"is_current": True, "status": "open", "superseded_by": None}

    try:
        check_snapshot_divergence("ob_9999", snapshot, missing_row)
        assert False, "Expected SnapshotDivergence to be raised for missing node"
    except SnapshotDivergence as e:
        assert e.node_id == "ob_9999"
        assert e.field == "existence", (
            f"Expected field='existence', got {e.field!r}"
        )
        assert e.current_value is None
    except TypeError:
        assert False, (
            "check_snapshot_divergence raised TypeError instead of "
            "SnapshotDivergence for a missing node (None current_db_row)"
        )


# ---------------------------------------------------------------------------
# 21. fetch_safety_row on a DEFAULT connection (no row_factory set) — #2008
#
# The documented usage block (engram-dream-master.md) and fetch_safety_row's
# own docstring both show a bare `conn` with no row_factory requirement.
# Before the #2008 fix, `dict(row)` on a default connection raised TypeError
# for an EXISTING node but returned None cleanly for a MISSING one — the
# wrong failure direction for a guard that feeds check_snapshot_divergence
# before every MCP write (loud on the safe path, silent on the dangerous
# one). These three cases are exactly the table in the issue.
# ---------------------------------------------------------------------------


def _default_conn_with_nodes_table():
    """A plain sqlite3 connection with NO row_factory set (the documented
    usage: fetch_safety_row(conn, target_id) with a bare conn)."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    assert conn.row_factory is None, "test setup must use a default connection"
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, is_current INTEGER, "
        "status TEXT, superseded_by TEXT)"
    )
    return conn


def test_fetch_safety_row_default_connection_existing_node():
    """Default connection + existing node: returns a plain dict, does not raise.

    Before the fix: dict(row) on a bare tuple raised TypeError here — the
    'loud on the safe path' half of the wrong-direction bug.
    """
    conn = _default_conn_with_nodes_table()
    conn.execute(
        "INSERT INTO nodes VALUES (?, ?, ?, ?)",
        ("ob_0100", 1, "active", None),
    )
    conn.commit()

    current = fetch_safety_row(conn, "ob_0100")
    assert current == {"is_current": 1, "status": "active", "superseded_by": None}
    assert isinstance(current, dict)


def test_fetch_safety_row_default_connection_missing_node():
    """Default connection + missing node: returns None cleanly (unchanged)."""
    conn = _default_conn_with_nodes_table()
    conn.commit()

    result = fetch_safety_row(conn, "ob_9999")
    assert result is None


def test_fetch_safety_row_row_factory_connection_existing_node():
    """sqlite3.Row connection + existing node: still returns an equivalent dict.

    Confirms the fix does not regress the row_factory=sqlite3.Row path all
    the other tests in this file exercise.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE nodes (id TEXT PRIMARY KEY, is_current INTEGER, "
        "status TEXT, superseded_by TEXT)"
    )
    conn.execute(
        "INSERT INTO nodes VALUES (?, ?, ?, ?)",
        ("ob_0101", 1, "active", None),
    )
    conn.commit()

    current = fetch_safety_row(conn, "ob_0101")
    assert current == {"is_current": 1, "status": "active", "superseded_by": None}


def test_fetch_safety_row_default_connection_feeds_guard_end_to_end():
    """Full documented usage path on a DEFAULT connection: fetch → guard.

    This is the end-to-end regression for the issue's documented usage
    block — `current = fetch_safety_row(conn, target_id)` followed by
    `check_snapshot_divergence(...)` — run against a bare `conn`, which is
    exactly what shipped broken. Covers both branches: an existing,
    diverged node (guard must raise) and a missing node (guard must also
    raise, with field="existence", not let the fetch step blow up first).
    """
    conn = _default_conn_with_nodes_table()
    conn.execute(
        "INSERT INTO nodes VALUES (?, ?, ?, ?)",
        ("qu_0011", 0, "resolved", "qu_0088"),
    )
    conn.commit()

    snapshot = {"is_current": True, "status": "open", "superseded_by": None}

    # Existing node, diverged — must not raise TypeError getting there.
    current = fetch_safety_row(conn, "qu_0011")
    try:
        check_snapshot_divergence("qu_0011", snapshot, current)
        assert False, "Expected SnapshotDivergence for diverged node"
    except SnapshotDivergence as e:
        assert e.node_id == "qu_0011"
        assert e.field == "is_current"

    # Missing node — the dangerous, previously-silent case: must raise too.
    missing_current = fetch_safety_row(conn, "qu_9999")
    assert missing_current is None
    try:
        check_snapshot_divergence("qu_9999", snapshot, missing_current)
        assert False, "Expected SnapshotDivergence for missing node"
    except SnapshotDivergence as e:
        assert e.node_id == "qu_9999"
        assert e.field == "existence"


def test_fetch_safety_row_propagates_query_errors_instead_of_masking_as_none():
    """A broken query (e.g. missing table) must raise, not resolve to None.

    Folding a fetch failure into None would let it masquerade as a normal
    'node not found' result and be silently treated as a divergence by
    check_snapshot_divergence's existence check — arriving at the right
    downstream behavior for the wrong reason, and only by accident. The
    fetch step itself must fail loudly so the two situations are never
    conflated.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    # No `nodes` table created at all.

    try:
        fetch_safety_row(conn, "ob_0102")
        assert False, "Expected an exception for a query against a missing table"
    except sqlite3.OperationalError:
        pass


# ---------------------------------------------------------------------------
# 20. edge_wiring bucket order
# ---------------------------------------------------------------------------


class TestEdgeWiringBucket:
    """Position of the edge_wiring bucket in the walk."""

    def test_edge_wiring_bucket_in_all_bucket_names(self):
        """BUCKET_EDGE_WIRING is registered in ALL_BUCKET_NAMES."""
        assert BUCKET_EDGE_WIRING in ALL_BUCKET_NAMES

    def test_edge_wiring_before_unknown_in_all_bucket_names(self):
        """BUCKET_EDGE_WIRING appears before BUCKET_UNKNOWN in ALL_BUCKET_NAMES."""
        names = list(ALL_BUCKET_NAMES)
        assert names.index(BUCKET_EDGE_WIRING) < names.index(BUCKET_UNKNOWN)


# ---------------------------------------------------------------------------
# 22. task_closures bucket order
# ---------------------------------------------------------------------------


class TestTaskClosuresBucket:
    """Position of the task_closures bucket in the walk."""

    def test_task_closures_in_all_bucket_names(self):
        assert BUCKET_TASK_CLOSURES in ALL_BUCKET_NAMES

    def test_task_closures_before_unknown_in_all_bucket_names(self):
        names = list(ALL_BUCKET_NAMES)
        assert names.index(BUCKET_TASK_CLOSURES) < names.index(BUCKET_UNKNOWN)

    def test_task_closures_after_edge_wiring_in_all_bucket_names(self):
        names = list(ALL_BUCKET_NAMES)
        assert names.index(BUCKET_EDGE_WIRING) < names.index(BUCKET_TASK_CLOSURES)


# ---------------------------------------------------------------------------
# 15. The agent specs and the sleep skill agree with the router
# ---------------------------------------------------------------------------

_SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
_FAIRY = (_SRC / "agents" / "claude" / "engram-dream-fairy.md").read_text(encoding="utf-8")
_MASTER = (_SRC / "agents" / "claude" / "engram-dream-master.md").read_text(encoding="utf-8")
_SLEEP = (_SRC / "skills" / "claude" / "engram-sleep" / "SKILL.md").read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    body = text.split(f"\n{heading}\n", 1)[1]
    return re.split(r"\n#{1,2} ", body, maxsplit=1)[0]


def test_fairy_spec_action_vocabulary_equals_the_code():
    rows = re.findall(r"^\| `([a-z_]+)` \|", _section(_FAIRY, "# The action vocabulary"), re.MULTILINE)
    assert len(rows) == len(set(rows)), rows
    assert set(rows) == set(ACTION_TO_BUCKET)


def test_every_report_format_line_ends_with_a_listed_action_and_a_target():
    contract = _FAIRY.split("\n# Output contract\n", 1)[1]
    fmt = contract.split("\n```\n", 1)[1].split("\n```\n", 1)[0]
    lines = [ln for ln in fmt.splitlines() if ln.startswith("- [")]
    assert len(lines) >= 12, lines
    for ln in lines:
        m = re.search(r" — action: (\S+) — target_id: \S+$", ln)
        assert m, ln
        assert set(m.group(1).split("|")) <= set(ACTION_TO_BUCKET), ln


@pytest.mark.parametrize("category", ["5", "11", "12"])
def test_adjudicated_categories_say_adjudicate_in_the_report_format(category):
    block = _FAIRY.split(f"\n## Category {category} — ", 1)[1].split("\n## ", 1)[0]
    lines = [ln for ln in block.splitlines() if ln.startswith("- [")]
    assert lines and all(" — action: adjudicate — " in ln for ln in lines), lines


def test_fairy_json_shape_carries_action_and_target():
    shape = _FAIRY.split("## Snapshot shape (all suggestion types)", 1)[1].split("\n```\n", 1)[0]
    assert '"action":' in shape and '"target_id":' in shape


def test_master_spec_no_longer_routes_on_category_or_prose():
    for gone in ('"regex"', '"category"', "regex-over-prose"):
        assert gone not in _MASTER, gone
    for needed in ("`action`", "`target_id`", "**no_action**", "**adjudicate**", "`_unknown_reason`"):
        assert needed in _MASTER, needed


@pytest.mark.parametrize("spec", [_FAIRY, _MASTER], ids=["fairy", "master"])
def test_both_specs_state_the_router_checks(spec):
    for needed in ("`already_cornerstone`", "`no_node_id`", "`target_mismatch`", "`bad_edge`", "`no_target`", "`instantiates`", "`serves`"):
        assert needed in spec, needed


def test_master_safety_check_reads_the_snapshot_node_then_the_target():
    block = _MASTER.split("**Before each MCP write**", 1)[1].split("**A failed read is not a missing node.**", 1)[0]
    assert "safety-row <node_id>" in block and "safety-row <target_id>" in block
    assert "check_snapshot_divergence(node_id, snapshot, current)" in block
    assert "check_snapshot_divergence(target_id" not in block


def test_master_contradiction_record_counts_both_buckets():
    step = _MASTER.split('`repair == "tool:resolve"`', 1)[1].split("\n5. ", 1)[0]
    assert "**resolutions**" in step and "**adjudicate**" in step and "unsettled" in step


def test_master_contradiction_record_carries_an_unknown_bucket_finding():
    step = _MASTER.split('`repair == "tool:resolve"`', 1)[1].split("\n5. ", 1)[0]
    status = step.split("`status`:", 1)[1]
    assert "**unknown**" in status and "`node_id` or `target_id`" in status


def test_fairy_category_1_line_separates_resolve_from_adjudicate():
    line = next(ln for ln in _FAIRY.splitlines() if ln.startswith("- [qu_XXXX] (verified)"))
    assert "already exists" in line and "must first be composed" in line


def test_master_sets_category_as_a_label():
    step = _MASTER.split("3. Call `bucket_findings(fairy_reports)`", 1)[1].split("\n4. ", 1)[0]
    assert "Set `category` on each report dict" in step and "label only" in step


def test_fairy_states_the_one_call_and_cornerstone_rules():
    vocab = _section(_FAIRY, "# The action vocabulary")
    for needed in ("one call settles it", "already exists", "Retiring or replacing a cornerstone", "the usual ones"):
        assert needed in vocab, needed
    assert "target_id: target_id" not in _FAIRY


def test_no_spec_says_the_cornerstone_action_retires():
    for spec in (_FAIRY, _MASTER):
        assert "retiring a cornerstone |" not in spec and "means retire" not in spec
    step = _MASTER.split("**cornerstone_moves**", 1)[1].split("- Then:", 1)[0]
    assert "engram_add_cornerstone" in step and "outgrow" not in step


def test_sleep_skill_bucket_order_is_the_codes_order():
    order = _SLEEP.split("tools/dream_master_batch.py is canonical: ", 1)[1].split(")", 1)[0]
    assert re.findall(r"[a-z]+(?:_[a-z]+)*", order.split(";")[0]) == [n for n in ALL_BUCKET_NAMES if n != BUCKET_UNKNOWN]


if __name__ == "__main__":
    import traceback

    tests: list = []
    for name, val in list(globals().items()):
        if name.startswith("test_") and callable(val):
            tests.append((name, val))

    # Also collect class-level tests
    for name, val in list(globals().items()):
        if isinstance(val, type) and name.startswith("Test"):
            for method_name, method in vars(val).items():
                if method_name.startswith("test_") and callable(method):
                    tests.append((f"{name}.{method_name}", lambda m=method, v=val: m(v())))

    passed = 0
    failed = []
    for test_name, test_fn in tests:
        try:
            test_fn()
            passed += 1
            print(f"PASS  {test_name}")
        except Exception:
            failed.append(test_name)
            print(f"FAIL  {test_name}")
            traceback.print_exc()

    print(f"\n{passed}/{len(tests)} passed")
    if failed:
        sys.exit(1)
