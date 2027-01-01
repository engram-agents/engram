"""Tests for dream-fairy scan calibration: importance_base gating + inflation-gap sort.

Covers:
  1. stale_load_bearing filters feeling_report nodes.
  2. stale_load_bearing sorts by inflation-gap (old-recall > recent-recall).
  3. stale_load_bearing gates on importance_base floor (0.7); nodes below are excluded.
  4. cornerstone_candidate filters feeling_report nodes.
  5. cornerstone_candidate gates on importance_base floor (0.7); low-base nodes excluded
     even when heavily cited. High-base nodes with sufficient citations are included.
  6. stale_load_bearing candidate pool: excluded types and closed statuses, no cut
     before the ranking, type shares with backfill, ordering, protected nodes, cost,
     paused goals, whole-id doc citations.

All tests call internal _pattern_* functions directly so score/field assertions are
visible. Follows the fresh_server() pattern from test_query_pattern.py.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_dream_fairy_patterns_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))


def fresh_server():
    """Reset state and return the server module rebound to the test dir."""
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if sys.path[0] != repo_root:
        sys.path.insert(0, repo_root)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def _add_observation(server, claim: str, url: str = "https://example.com/test") -> str:
    """Create an observation, return its id."""
    r = json.loads(server.engram_add_observation(payload_json=json.dumps({
        "url": url,
        "title": "Test source",
        "quoted_text": claim,
        "interpretation": f"Interpretation of: {claim}",
        "claim": claim,
        "quote_type": "hard_data",
    })))
    return r["observation_id"]


def _add_feeling(server, claim: str) -> str:
    """Create a feeling_report, return its id."""
    r = json.loads(server.engram_report_feeling(payload_json=json.dumps({
        "reported_state": claim,
        "trigger": "test fixture",
        "categorical_tag": "curiosity",
        "intensity_hint": 0.5,
    })))
    return r["feeling_id"]


def _set_node_importance(server, node_id: str, importance_base: float,
                         importance_score: float, recall_count: int = 0,
                         recall_turn: int = 0):
    """Directly set importance fields on a node for test setup."""
    conn = server._get_db()
    try:
        conn.execute(
            "UPDATE nodes SET importance_base=?, importance_score=?, "
            "recall_count=?, recall_turn=? WHERE id=?",
            (importance_base, importance_score, recall_count, recall_turn, node_id),
        )
        conn.commit()
    finally:
        conn.close()


def _add_edge(server, source_id: str, target_id: str, relation: str = "derives_from"):
    """Add a citation edge directly to the DB."""
    import datetime
    created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    conn = server._get_db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO edges (source_id, target_id, relation, created_at) "
            "VALUES (?, ?, ?, ?)",
            (source_id, target_id, relation, created_at),
        )
        conn.commit()
    finally:
        conn.close()


# ── stale_load_bearing ────────────────────────────────────────────────────────


def test_stale_load_bearing_filters_feeling_report():
    """feeling_report nodes must not appear in stale_load_bearing results,
    even when they have importance_base=2.0 and a stale recall_turn."""
    server = fresh_server()

    fl_id = _add_feeling(server, "I notice something interesting here")
    # Set the feeling to look maximally stale: high base, old recall_turn
    _set_node_importance(server, fl_id, importance_base=2.0, importance_score=2.0,
                         recall_count=0, recall_turn=0)

    conn = server._get_db()
    try:
        params = dict(server.PATTERN_QUERY_PRESETS["balanced"])
        params["top_k"] = 100
        candidates = server._pattern_stale_load_bearing(conn, params)
    finally:
        conn.close()

    ids = [c["id"] for c in candidates]
    assert fl_id not in ids, (
        f"feeling_report {fl_id} appeared in stale_load_bearing results; "
        f"feeling_reports must be filtered at SQL level."
    )


def test_stale_load_bearing_sorts_by_inflation_gap():
    """The node with the larger inflation gap must rank first.

    Setup: advance current_turn so gap arithmetic is meaningful.
      Node A: importance_base=2.0, importance_score=2.0 (recalled at turn 0,
              so score froze at base; now many turns later its gap is large).
      Node B: importance_base=2.0, importance_score=current_inflated_value
              (recalled "just now" so gap is ~0).
    """
    server = fresh_server()

    # Advance the turn counter so inflation is non-trivial
    server._set_current_turn(100)
    mem = server._get_memory_config()
    current_turn = mem.get("current_turn", 100)
    decay_base = mem.get("decay_base", 1.014)

    # Node A: frozen at importance_score=2.0 (as if never recalled since write)
    nid_a = _add_observation(server, "Node A: high importance, old recall")
    _set_node_importance(server, nid_a, importance_base=2.0, importance_score=2.0,
                         recall_count=1, recall_turn=0)

    # Node B: refreshed just now — score equals what base would be at current_turn
    nid_b = _add_observation(server, "Node B: high importance, recent recall")
    fresh_score = round(2.0 * (decay_base ** current_turn), 6)
    _set_node_importance(server, nid_b, importance_base=2.0,
                         importance_score=fresh_score,
                         recall_count=5, recall_turn=current_turn)

    conn = server._get_db()
    try:
        params = dict(server.PATTERN_QUERY_PRESETS["balanced"])
        params["top_k"] = 10
        candidates = server._pattern_stale_load_bearing(conn, params)
    finally:
        conn.close()

    ids = [c["id"] for c in candidates]
    assert nid_a in ids, "Node A (large gap) must appear in results"
    assert nid_b in ids, "Node B (small gap) must appear in results"

    pos_a = ids.index(nid_a)
    pos_b = ids.index(nid_b)
    assert pos_a < pos_b, (
        f"Node A (large inflation gap) should rank before Node B (small gap), "
        f"but got positions A={pos_a}, B={pos_b}."
    )

    # Verify gap values are in the result dict and correctly ordered
    cand_a = next(c for c in candidates if c["id"] == nid_a)
    cand_b = next(c for c in candidates if c["id"] == nid_b)
    assert cand_a["inflation_gap"] > cand_b["inflation_gap"], (
        f"inflation_gap A={cand_a['inflation_gap']} should exceed B={cand_b['inflation_gap']}"
    )
    # Node A gap should be positive and substantial (2.0 * decay^100 - 2.0 >> 0)
    assert cand_a["inflation_gap"] > 1.0, (
        f"Expected Node A inflation_gap > 1.0 at turn 100, got {cand_a['inflation_gap']}"
    )
    # Node B gap should be near 0
    assert abs(cand_b["inflation_gap"]) < 0.1, (
        f"Expected Node B inflation_gap near 0, got {cand_b['inflation_gap']}"
    )


def test_stale_load_bearing_gates_on_importance_base_floor():
    """Nodes with importance_base <= 0.7 must not appear even if they have a large
    inflation gap (e.g., due to a very old recall_turn)."""
    server = fresh_server()

    nid_low = _add_observation(server, "Low base node, very old, never recalled")
    # importance_base=0.5 < 0.7 floor; importance_score=0.5 (never recalled)
    # Gap would be large because recall_turn=0 and current turn may be > 0,
    # but the SQL gate should exclude it before gap is even computed.
    _set_node_importance(server, nid_low, importance_base=0.5, importance_score=0.5,
                         recall_count=0, recall_turn=0)

    conn = server._get_db()
    try:
        params = dict(server.PATTERN_QUERY_PRESETS["balanced"])
        params["top_k"] = 100
        candidates = server._pattern_stale_load_bearing(conn, params)
    finally:
        conn.close()

    ids = [c["id"] for c in candidates]
    assert nid_low not in ids, (
        f"Node with importance_base=0.5 (below 0.7 floor) appeared in results. "
        f"SQL gate must exclude it."
    )


# ── cornerstone_candidate ─────────────────────────────────────────────────────


def test_cornerstone_candidate_filters_feeling_report():
    """feeling_report nodes must not appear in cornerstone_candidate results,
    even when they have importance_base=2.0 and are heavily cited."""
    server = fresh_server()

    fl_id = _add_feeling(server, "I feel strongly that this is important")
    _set_node_importance(server, fl_id, importance_base=2.0, importance_score=2.0)

    # Add 5 citation edges pointing to the feeling node to clear the min_citations=3 gate
    for i in range(5):
        src_id = _add_observation(server, f"Citation source {i} for feeling test")
        _add_edge(server, src_id, fl_id, "supports")

    conn = server._get_db()
    try:
        params = dict(server.PATTERN_QUERY_PRESETS["balanced"])
        params["top_k"] = 100
        candidates = server._pattern_cornerstone_candidate(conn, params)
    finally:
        conn.close()

    ids = [c["id"] for c in candidates]
    assert fl_id not in ids, (
        f"feeling_report {fl_id} appeared in cornerstone_candidate results; "
        f"feeling_reports must be filtered at SQL level."
    )


def test_cornerstone_candidate_gates_on_importance_base_floor():
    """A node with importance_base=0.6 (below 0.7 floor) should NOT appear as a
    cornerstone candidate even when heavily cited. A node with importance_base=1.5
    and sufficient citations SHOULD appear."""
    server = fresh_server()

    # Low-base node with many citations — should not pass the gate
    nid_low = _add_observation(server, "Low base but heavily cited")
    _set_node_importance(server, nid_low, importance_base=0.6, importance_score=0.6)
    for i in range(5):
        src = _add_observation(server, f"Citer of low-base node {i}")
        _add_edge(server, src, nid_low, "derives_from")

    # High-base node with sufficient citations — should pass
    nid_high = _add_observation(server, "High base and heavily cited")
    _set_node_importance(server, nid_high, importance_base=1.5, importance_score=1.5)
    for i in range(5):
        src = _add_observation(server, f"Citer of high-base node {i}")
        _add_edge(server, src, nid_high, "cites")

    conn = server._get_db()
    try:
        params = dict(server.PATTERN_QUERY_PRESETS["balanced"])
        params["top_k"] = 100
        candidates = server._pattern_cornerstone_candidate(conn, params)
    finally:
        conn.close()

    ids = [c["id"] for c in candidates]
    assert nid_low not in ids, (
        f"Node with importance_base=0.6 (below 0.7 floor) appeared in cornerstone_candidate."
    )
    assert nid_high in ids, (
        f"Node with importance_base=1.5 and 5 citations should appear in cornerstone_candidate."
    )

    # Verify the returned field is importance_base, not importance_score
    cand = next(c for c in candidates if c["id"] == nid_high)
    assert "importance_base" in cand, "Result dict should have importance_base field"
    assert cand["importance_base"] == 1.5


# ── stale_load_bearing protection-channel floor (forum #275) ──────────────────
#
# A high-inflation-gap node is only a genuine erosion candidate when it has NO
# visible protection channel. recall_count / inflation_gap is one observation
# port; a node kept live by a tripwire, a doc citation, or edge-traversal has a
# benign gap (importance_score never inflated because those channels aren't
# deliberate recall). Each test isolates ONE channel: the node is made a genuine
# stale candidate, its baseline edges are cleared, and only the channel under
# test is added — so the exclusion (or, for the control, the inclusion) is
# attributable to exactly that channel.


def _set_node_metadata(server, node_id: str, meta: dict):
    """Overwrite a node's metadata JSON (for situation_pattern setup)."""
    conn = server._get_db()
    try:
        conn.execute("UPDATE nodes SET metadata=? WHERE id=?", (json.dumps(meta), node_id))
        conn.commit()
    finally:
        conn.close()


def _clear_edges(server, node_id: str):
    """Remove all edges touching a node, so edge-degree starts at a known 0."""
    conn = server._get_db()
    try:
        conn.execute("DELETE FROM edges WHERE source_id=? OR target_id=?", (node_id, node_id))
        conn.commit()
    finally:
        conn.close()


def _retract_node(server, node_id: str):
    """Mark a node retracted so it should not count as a live edge endpoint."""
    conn = server._get_db()
    try:
        conn.execute("UPDATE nodes SET status='retracted' WHERE id=?", (node_id,))
        conn.commit()
    finally:
        conn.close()


def _make_stale_candidate(server, claim: str) -> str:
    """A high-importance, long-uncrecalled observation with edges cleared — a
    genuine erosion candidate (large inflation gap at turn 100) absent any
    protection channel. Callers advance the turn and add the channel under test."""
    nid = _add_observation(server, claim)
    _set_node_importance(server, nid, importance_base=2.0, importance_score=2.0,
                         recall_count=0, recall_turn=0)
    _clear_edges(server, nid)
    return nid


def _hermetic_surfaces(server):
    """Point the host-derived protection surfaces (CLAUDE.md, plugin skills/) at
    nonexistent paths under the test dir, so the host's real CLAUDE.md or an
    exported CLAUDE_PLUGIN_ROOT never leaks a false doc_cited hit into tests not
    exercising those channels. (warm-briefing.md + principle_triggers.json are
    already DATA_DIR-isolated by fresh_server, so they need no neutralizing.)"""
    os.environ["ENGRAM_CLAUDE_MD_PATH"] = os.path.join(TEST_DIR, "no-such-claude.md")
    os.environ["CLAUDE_PLUGIN_ROOT"] = os.path.join(TEST_DIR, "no-such-plugin-root")


def _run_stale_scan(server, top_k: int = 100):
    conn = server._get_db()
    try:
        params = dict(server.PATTERN_QUERY_PRESETS["balanced"])
        params["top_k"] = top_k
        return server._pattern_stale_load_bearing(conn, params)
    finally:
        conn.close()


def test_protection_unprotected_node_still_flagged():
    """CONTROL: a genuine stale candidate with NO protection channel (no
    situation_pattern, not doc-cited, edge-degree 0) MUST still be flagged.
    Guards against the fix over-suppressing real erosion candidates."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Genuinely eroding, unprotected node")

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid in ids, (
        "An unprotected high-gap node must still be flagged as an erosion "
        "candidate — the protection floor must not suppress real candidates."
    )


def test_protection_skips_own_situation_pattern():
    """A node with situation_pattern on its OWN metadata is tripwire-protected
    and must be excluded despite a large gap."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Tripwire-protected node")
    _set_node_metadata(server, nid, {"situation_pattern": "about to assert.*first"})

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, (
        "A node with its own situation_pattern tripwire must be excluded."
    )


def test_protection_skips_owning_lesson_situation_pattern():
    """The ob_0668 case: the scanned node has NO own situation_pattern, but it
    `exemplifies` a lesson whose metadata DOES — the node->owning-lesson
    traversal must find that protection. Without the traversal the exemplar
    observation looks unprotected and false-alarms forever."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Exemplar of a tripwire-protected lesson")
    # The owning lesson (any node row will do for the traversal mechanism);
    # give it the situation_pattern the scanned node lacks.
    lesson_id = _add_observation(server, "Lesson: probe before asserting first-ness")
    _set_node_metadata(server, lesson_id, {"situation_pattern": "first.*contact"})
    # node --exemplifies--> lesson (source=exemplar, target=lesson).
    _add_edge(server, nid, lesson_id, "exemplifies")

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, (
        "A node exemplifying a lesson whose situation_pattern protects it must "
        "be excluded via the node->owning-lesson traversal (the ob_0668 miss)."
    )


def test_protection_skips_doc_cited_warm_briefing():
    """A node whose id appears in warm-briefing.md is read-time-load-protected
    and must be excluded."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Node cited in warm-briefing")
    with open(os.path.join(TEST_DIR, "warm-briefing.md"), "w") as f:
        f.write(f"Currently focused:\n- [{nid}] some load-bearing claim\n")

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, "A node cited in warm-briefing.md must be excluded."


def test_protection_skips_doc_cited_claude_md(monkeypatch):
    """A node whose id appears in the CLAUDE.md surface (via the env seam) is
    read-time-load-protected and must be excluded."""
    server = fresh_server()
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Node cited in CLAUDE.md")
    claude_path = os.path.join(TEST_DIR, "test-claude.md")
    with open(claude_path, "w") as f:
        f.write(f"Operating principle ({nid}, focus-pinned): ...\n")
    monkeypatch.setenv("ENGRAM_CLAUDE_MD_PATH", claude_path)

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, "A node cited in the CLAUDE.md surface must be excluded."


def test_protection_skips_high_edge_degree():
    """A node with live edge-degree >= the floor (2) is traversal-reachable and
    must be excluded."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Highly-connected node")
    n1 = _add_observation(server, "Live neighbor 1")
    n2 = _add_observation(server, "Live neighbor 2")
    _add_edge(server, nid, n1, "derives_from")
    _add_edge(server, n2, nid, "cites")  # in-edge counts too

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, (
        "A node with live edge-degree >= 2 must be excluded (traversal-protected)."
    )


def test_protection_edge_degree_below_floor_still_flagged():
    """A node with edge-degree 1 (below the floor of 2) is NOT edge-protected and
    must still be flagged — verifies the floor boundary."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Weakly-connected node")
    n1 = _add_observation(server, "Sole live neighbor")
    _add_edge(server, nid, n1, "derives_from")  # degree 1 < floor

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid in ids, (
        "A node with edge-degree 1 (below floor 2) must still be flagged."
    )


def test_protection_retracted_edges_do_not_count():
    """Edges to retracted/non-current nodes must NOT count toward edge-degree —
    a node connected only to dead nodes is not traversal-protected."""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Connected only to retracted nodes")
    d1 = _add_observation(server, "Dead neighbor 1")
    d2 = _add_observation(server, "Dead neighbor 2")
    _add_edge(server, nid, d1, "derives_from")
    _add_edge(server, nid, d2, "cites")
    _retract_node(server, d1)
    _retract_node(server, d2)

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid in ids, (
        "Edges to retracted nodes must not protect a node — it should still be "
        "flagged when its only edges point to dead nodes."
    )


def test_protection_skips_doc_cited_registry():
    """The registry_trigger branch of the doc_cited channel: a node whose id is
    registered as a principle in principle_triggers.json is read-time-load
    protected and must be excluded. (Complements the warm-briefing/CLAUDE.md
    doc_cited tests, which don't exercise the registry branch.)"""
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Node registered in principle_triggers.json")
    # principle_triggers.json lives at DATA_DIR/principle_triggers.json (= TEST_DIR,
    # test-isolated). Registry values are lists of entries keyed by principle_id.
    with open(os.path.join(TEST_DIR, "principle_triggers.json"), "w") as f:
        json.dump({"some_trigger_node": [{"principle_id": nid}]}, f)

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, (
        "A node registered in principle_triggers.json must be excluded "
        "(registry_trigger branch of doc_cited)."
    )


def test_protection_skips_doc_cited_skill_file(monkeypatch):
    """The skill-file branch of the doc_cited channel: a node whose id appears in
    a *.md under $CLAUDE_PLUGIN_ROOT/skills/ is read-time-load protected and must
    be excluded. (Not covered by the warm-briefing/CLAUDE.md doc_cited tests.)"""
    server = fresh_server()
    # Hermetic CLAUDE.md, but set CLAUDE_PLUGIN_ROOT explicitly to the temp skill
    # tree under test (do NOT use _hermetic_surfaces, which blanks it).
    os.environ["ENGRAM_CLAUDE_MD_PATH"] = os.path.join(TEST_DIR, "no-such-claude.md")
    server._set_current_turn(100)

    nid = _make_stale_candidate(server, "Node cited in a skill file")
    plugin_root = os.path.join(TEST_DIR, "plugin")
    skill_dir = os.path.join(plugin_root, "skills", "some-skill")
    os.makedirs(skill_dir, exist_ok=True)
    with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
        f.write(f"# Some skill\n\nSee {nid} for the load-bearing rule.\n")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", plugin_root)

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert nid not in ids, (
        "A node cited in a skill file under CLAUDE_PLUGIN_ROOT/skills must be "
        "excluded (skill-file branch of doc_cited)."
    )


# ── stale_load_bearing candidate pool: types, closed states, type shares ──────
#
# Nodes are inserted directly so type, status and gap are exact. The scan runs at
# turn 0, where inflation_gap = importance_base - importance_score.


def _pool_server():
    server = fresh_server()
    _hermetic_surfaces(server)
    server._set_current_turn(0)
    return server


def _insert(server, ntype: str, nid: str, gap: float, *, base: float = 2.0,
            status="open", meta: dict | None = None, raw_meta=...):
    conn = server._get_db()
    try:
        conn.execute(
            "INSERT INTO nodes (id, type, claim, created_at, status, metadata, "
            "importance_base, importance_score, recall_count) "
            "VALUES (?, ?, ?, '2026-01-01T00:00:00Z', ?, ?, ?, ?, 0)",
            (nid, ntype, f"claim of {nid}", status,
             json.dumps(meta or {}) if raw_meta is ... else raw_meta,
             base, base - gap),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_many(server, ntype: str, count: int, gap: float, **kwargs):
    """Insert `count` nodes of one type with one gap, highest id first so that an
    id tie-break cannot come from insertion order."""
    ids = [f"synth-{ntype}-{i:03d}" for i in range(count)]
    for nid in reversed(ids):
        _insert(server, ntype, nid, gap, **kwargs)
    return ids


def _by_type(candidates) -> dict:
    out: dict = {}
    for c in candidates:
        out[c["type"]] = out.get(c["type"], 0) + 1
    return out


_PROTECTED = {"situation_pattern": "about to assert"}


def test_stale_pool_excludes_structural_types():
    server = _pool_server()
    for ntype in ("cornerstone", "feeling_report", "definition", "axiom",
                  "observation_factual"):
        _insert(server, ntype, f"synth-{ntype}", 1.0)

    ids = [c["id"] for c in _run_stale_scan(server)]
    assert ids == ["synth-observation_factual"]


def test_stale_pool_excludes_closed_nodes_only():
    """One closed and one open node per (type, closed status), equal in base and
    gap. The table is written out here so the test does not copy the code's map."""
    closed = {
        "task": (("done",), "planned"),
        "question": (("resolved",), "open"),
        "contradiction": (("resolved",), "active"),
        "prediction": (("confirmed", "partially_confirmed", "refuted",
                        "partially_refuted"), "open"),
        "conjecture": (("refuted",), "active"),
        "goal": (("achieved", "abandoned"), "open"),
        "goal_tension": (("resolved",), "open"),
    }
    server = _pool_server()
    closed_ids, open_ids = [], []
    for ntype, (statuses, open_status) in closed.items():
        open_ids.append(f"synth-{ntype}-open")
        _insert(server, ntype, open_ids[-1], 1.0, status=open_status)
        for status in statuses:
            closed_ids.append(f"synth-{ntype}-{status}")
            _insert(server, ntype, closed_ids[-1], 1.0, status=status)

    ids = {c["id"] for c in _run_stale_scan(server)}
    assert not ids & set(closed_ids), sorted(ids & set(closed_ids))
    assert set(open_ids) <= ids, sorted(set(open_ids) - ids)


def test_stale_pool_closed_statuses_apply_to_their_own_type_only():
    server = _pool_server()
    expected = set()
    for ntype, status in (("task", "resolved"), ("question", "done"),
                          ("goal", "confirmed"), ("conjecture", "supported"),
                          ("conjecture", "inconclusive"),
                          ("question", "partially_resolved")):
        nid = f"synth-{ntype}-{status}"
        _insert(server, ntype, nid, 1.0, status=status)
        expected.add(nid)

    ids = {c["id"] for c in _run_stale_scan(server)}
    assert ids == expected, sorted(expected - ids)


def test_stale_pool_excludes_paused_goals_only():
    server = _pool_server()
    goal_id = json.loads(server.engram_add_goal(payload_json=json.dumps({
        "claim": "A goal to set aside", "motivation": "test fixture",
    })))["goal_id"]
    _set_node_importance(server, goal_id, importance_base=2.0, importance_score=1.0)
    server.engram_deactivate_goal(payload_json=json.dumps({"goal_id": goal_id}))
    _insert(server, "goal", "synth-goal-paused", 1.0,
            meta={"lifecycle_state": "paused"})
    # The store refuses invalid JSON on write; a row from before that guard can
    # still hold it, so drop the guard to build one.
    conn = server._get_db()
    try:
        conn.execute("DROP TRIGGER nodes_metadata_json_guard_insert")
        conn.commit()
    finally:
        conn.close()
    expected = set()
    for label, raw in (("active", '{"lifecycle_state": "active"}'),
                       ("nokey", "{}"), ("null", None), ("badjson", "{paused"),
                       ("list", '["paused"]'), ("string", '"paused"')):
        nid = f"synth-goal-{label}"
        _insert(server, "goal", nid, 1.0, raw_meta=raw)
        expected.add(nid)
    for ntype in ("task", "question", "observation_factual"):
        nid = f"synth-{ntype}-paused"
        _insert(server, ntype, nid, 1.0, meta={"lifecycle_state": "paused"})
        expected.add(nid)

    ids = {c["id"] for c in _run_stale_scan(server)}
    assert ids == expected, (sorted(ids - expected), sorted(expected - ids))


def test_stale_pool_paused_goal_takes_no_share_place():
    server = _pool_server()
    for i in range(2):
        _insert(server, "goal", f"synth-paused-{i}", 1.5,
                meta={"lifecycle_state": "paused"})
    goals = _insert_many(server, "goal", 3, 0.9)
    drv = _insert_many(server, "derivation", 3, 0.5)
    qst = _insert_many(server, "question", 3, 0.4)
    _insert_many(server, "conjecture", 3, 0.3, status="active")

    result = _run_stale_scan(server, top_k=6)
    assert [c["id"] for c in result] == goals[:2] + drv[:2] + qst[:2]


# Doc citations. The ids below are made up.


def _cite(server, warm_briefing: str, claude_md: str = ""):
    """Write the two text surfaces the scan reads for citations."""
    with open(os.path.join(TEST_DIR, "warm-briefing.md"), "w") as f:
        f.write(warm_briefing)
    path = os.path.join(TEST_DIR, "cited-claude.md")
    with open(path, "w") as f:
        f.write(claude_md)
    os.environ["ENGRAM_CLAUDE_MD_PATH"] = path


def _cited_scan(server, node_ids, warm_briefing: str, claude_md: str = ""):
    for nid in node_ids:
        _insert(server, "observation_factual", nid, 1.0)
    _cite(server, warm_briefing, claude_md)
    return {c["id"] for c in _run_stale_scan(server)}


def test_stale_pool_doc_citation_counts_a_whole_id():
    server = _pool_server()
    cited = ["ob_1001", "ob_1002", "ob_1003", "cs_0043", "cs_0044", "ob_1250",
             "ob_1004", "ob_1005", "ob_1006"]
    text = ("ob_1001 starts the text; `ob_1002` [ob_1003] cs_0043/cs_0044 "
            "see ob_1250. also ob_1004x, \u89c1ob_1005 and last ob_1006")

    assert _cited_scan(server, cited + ["ob_1999"], text) == {"ob_1999"}


def test_stale_pool_doc_citation_ignores_part_of_a_longer_token():
    server = _pool_server()
    uncited = ["ob_1250", "ob_1251", "ob_1252", "ob_1253", "ob_1254"]
    text = "ob_12507 job_1251 foo_ob_1252 9ob_1253 Job_1254"

    assert _cited_scan(server, uncited, text) == set(uncited)


def test_stale_pool_doc_citation_does_not_fuse_across_surfaces():
    server = _pool_server()
    cited = ["ob_1250", "ob_1251"]

    # One id ends the first surface before a digit, the other starts the second
    # after a letter.
    ids = _cited_scan(server, cited + ["ob_1999"], "see ob_1250", "9 lives")
    _cite(server, "ends in a letter x", "ob_1251 is cited")
    second = {c["id"] for c in _run_stale_scan(server)}

    assert "ob_1250" not in ids, sorted(ids)
    assert "ob_1251" not in second, sorted(second)
    assert "ob_1999" in ids and "ob_1999" in second


def test_stale_pool_doc_citation_counts_markdown_underscore_emphasis():
    server = _pool_server()
    cited = ["ob_1250", "cs_0043"]
    text = "_ob_1250_ and __cs_0043__"

    assert _cited_scan(server, cited + ["ob_1999"], text) == {"ob_1999"}


def test_stale_pool_doc_citation_recognises_every_id_prefix():
    """The prefixes come from engram_core, so a new node type is covered without
    editing this test."""
    server = _pool_server()
    core = sys.modules["engram_core"]
    query_mod = sys.modules["engram_query"]
    ids = [f"{prefix}_{number}" for prefix in sorted(set(core.TYPE_PREFIX.values()))
           for number in ("0007", "12345")]
    _cite(server, " ".join(ids))

    cited, _ = query_mod._load_protection_surfaces()
    assert set(ids) <= cited, sorted(set(ids) - cited)

    assert _cited_scan(server, ["ob_12345", "ob_19999"], "see ob_12345") == {"ob_19999"}


def test_stale_pool_classifies_every_status_the_resolver_writes():
    """Each (type, status) pair built from the resolver's constants is either
    closed in the scan or listed here as deliberately open. A new outcome
    constant value or resolvable type fails this until someone classifies it; a
    new status literal written elsewhere in the resolver does not."""
    fresh_server()
    revision = sys.modules["engram_revision"]
    query_mod = sys.modules["engram_query"]
    outcomes = {
        "prediction": revision.VALID_PREDICTION_OUTCOMES,
        "conjecture": revision.VALID_CONJECTURE_OUTCOMES,
    }
    written = {
        (ntype, status)
        for ntype in revision.RESOLVABLE_TYPES
        for status in outcomes.get(ntype, ("resolved", "partially_resolved"))
    }
    deliberately_open = {
        ("conjecture", "supported"),
        ("conjecture", "inconclusive"),
        ("question", "partially_resolved"),
        ("contradiction", "partially_resolved"),
        ("goal_tension", "partially_resolved"),
    }
    closed = {
        (ntype, status)
        for ntype, statuses in query_mod._STALE_CLOSED_STATUSES.items()
        for status in statuses
    }

    unclassified = written - closed - deliberately_open
    assert not unclassified, sorted(unclassified)
    assert not closed & deliberately_open, sorted(closed & deliberately_open)


def test_stale_pool_keeps_null_and_unknown_statuses():
    server = _pool_server()
    expected = set()
    for ntype in ("task", "question", "contradiction", "prediction",
                  "conjecture", "goal", "observation_factual"):
        for label, status in (("null", None), ("unknown", "some-new-status")):
            nid = f"synth-{ntype}-{label}"
            _insert(server, ntype, nid, 1.0, status=status)
            expected.add(nid)

    ids = {c["id"] for c in _run_stale_scan(server)}
    assert ids == expected, sorted(expected - ids)


def test_stale_pool_has_no_cut_before_the_ranking():
    server = _pool_server()
    _insert_many(server, "observation_factual", 205, 0.05)
    _insert(server, "derivation", "synth-derivation", 0.7, base=0.71)

    result = _run_stale_scan(server, top_k=15)
    assert result[0]["id"] == "synth-derivation"


def test_stale_pool_type_share_holds_while_others_wait():
    server = _pool_server()
    _insert_many(server, "observation_factual", 20, 1.0)
    _insert_many(server, "derivation", 5, 0.5)
    _insert_many(server, "question", 5, 0.4)
    _insert_many(server, "conjecture", 5, 0.3, status="active")

    result = _run_stale_scan(server, top_k=9)
    assert _by_type(result) == {
        "observation_factual": 3, "derivation": 3, "question": 3}


def test_stale_pool_share_rounds_up():
    server = _pool_server()
    _insert_many(server, "observation_factual", 10, 1.0)
    _insert_many(server, "derivation", 10, 0.5)
    _insert_many(server, "question", 10, 0.4)

    result = _run_stale_scan(server, top_k=7)
    assert _by_type(result) == {
        "observation_factual": 3, "derivation": 3, "question": 1}


def test_stale_pool_backfills_a_single_type():
    server = _pool_server()
    ids = _insert_many(server, "observation_factual", 20, 1.0)

    result = _run_stale_scan(server, top_k=9)
    assert [c["id"] for c in result] == ids[:9]


def test_stale_pool_order_with_backfill_is_by_score_then_id():
    server = _pool_server()
    obs = _insert_many(server, "observation_factual", 20, 1.0)
    drv = _insert_many(server, "derivation", 2, 0.1)

    result = _run_stale_scan(server, top_k=9)
    assert [c["id"] for c in result] == obs[:7] + drv
    assert _run_stale_scan(server, top_k=9) == result


def test_stale_pool_top_k_one_and_two():
    server = _pool_server()
    obs = _insert_many(server, "observation_factual", 3, 1.0)
    drv = _insert_many(server, "derivation", 3, 0.5)

    assert [c["id"] for c in _run_stale_scan(server, top_k=1)] == obs[:1]
    assert [c["id"] for c in _run_stale_scan(server, top_k=2)] == [obs[0], drv[0]]
    assert _run_stale_scan(server, top_k=0) == []


def test_stale_pool_protected_node_takes_no_share_place():
    server = _pool_server()
    for i in range(2):
        _insert(server, "observation_factual", f"synth-protected-{i}", 1.5,
                meta=_PROTECTED)
    obs = _insert_many(server, "observation_factual", 5, 0.9)
    drv = _insert_many(server, "derivation", 5, 0.5)
    qst = _insert_many(server, "question", 5, 0.4)
    _insert_many(server, "conjecture", 5, 0.3, status="active")

    result = _run_stale_scan(server, top_k=6)
    assert [c["id"] for c in result] == obs[:2] + drv[:2] + qst[:2]


def test_stale_pool_protected_node_never_backfills():
    server = _pool_server()
    obs = _insert_many(server, "observation_factual", 3, 0.5)
    # Ranked after the share is full, so only the backfill pass can reach them.
    for i in range(3):
        _insert(server, "observation_factual", f"synth-protected-{i}", 0.4,
                meta=_PROTECTED)
    last = "synth-observation_factual-last"
    _insert(server, "observation_factual", last, 0.3)

    result = _run_stale_scan(server, top_k=6)
    assert [c["id"] for c in result] == obs + [last]


def test_stale_pool_checks_protection_only_as_far_as_needed():
    server = _pool_server()
    _insert_many(server, "observation_factual", 300, 1.0)
    _insert_many(server, "derivation", 100, 0.5)

    query_mod = sys.modules["engram_query"]
    real = query_mod._visible_protection_channels
    calls = []

    def counting(conn, node_id, *args):
        calls.append(node_id)
        return real(conn, node_id, *args)

    query_mod._visible_protection_channels = counting
    try:
        result = _run_stale_scan(server, top_k=9)
    finally:
        query_mod._visible_protection_channels = real

    assert len(result) == 9
    assert 9 <= len(calls) <= 18, len(calls)


if __name__ == "__main__":
    import traceback

    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    failed = []
    for t in tests:
        try:
            t()
            passed += 1
            print(f"PASS  {t.__name__}")
        except Exception:
            failed.append(t.__name__)
            print(f"FAIL  {t.__name__}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
    if failed:
        sys.exit(1)
