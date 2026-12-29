"""Contract tests for #3058: deliberate recall (engram_query) searches every
current node, whatever its importance.

Contract C1-C9 (stated by the spec, written before the implementation):

  C1  query, keyword path: a node below the importance anchor is returned
      (compact shape and return_debug shape).
  C2  semantic path: _search_nodes calls _semantic_search with no importance floor.
  C3  surface reaches below the anchor too.
  C4  the importance normalisation anchor is the Nth note's importance.
  C6  superseded / retracted / evidence nodes are still excluded.
  C7  add_* similarity hints reach low-importance duplicates.
  C8  refresh_recall restamps a low-importance result (and not when False).
  C9  degenerate graph (all importance 0/NULL) does not divide by zero.

The mark C1 and C5 once pinned (below_tier_floor) is gone (#5501); its absence
is pinned in test_limit_anchor_only_5501.py.

Every test puts its graph over the limit by setting memory.tier2_max_nodes low
(``_over_limit``); importance scores are set by direct INSERT.
ENGRAM_NO_EMBEDDINGS=1, so the FTS path is deterministic; the semantic path is
checked with a spy on ``core._semantic_search`` and a stub embedder.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


TEST_DIR = tempfile.mkdtemp(prefix="engram_test_query_all_tiers_3058_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

_NOW = "2026-01-01T00:00:00"


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    return server


def _insert(conn, nid, claim, importance, ntype="observation_factual",
            is_current=1, status=None):
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, is_current, status, "
        "confidence, importance_score, quote_type, metadata) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (nid, ntype, claim, _NOW, is_current, status,
         None if ntype == "evidence" else 0.85, importance,
         None if ntype == "evidence" else "hard_data", "{}"),
    )


def _over_limit(server, max_nodes=1):
    """Set memory.tier2_max_nodes, so that the anchor is the Nth note's importance."""
    mem = {"decay_base": 1.014, "current_turn": 0, "tier2_max_nodes": max_nodes}
    server.core._get_memory_config = lambda: dict(mem)


def _query(server, **payload):
    return json.loads(server.engram_query(payload_json=json.dumps(payload)))


def _seed_low_high(server):
    """One below-floor and one above-floor node, both matching 'zorblax'."""
    conn = server._get_db()
    _insert(conn, "node_low", "zorblax quartz lantern below the floor", 0.1)
    _insert(conn, "node_high", "zorblax quartz lantern above the floor", 3.0)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# C1
# ---------------------------------------------------------------------------

def test_c1_query_returns_below_floor_node_keyword_path():
    """C1 (#3058): the anchor is node_high's 3.0; node_low has importance 0.1.
    Pre-#3058 engram_query dropped it silently; now it is returned."""
    server = fresh_server()
    _seed_low_high(server)
    _over_limit(server)
    r = _query(server, query="zorblax quartz lantern", refresh_recall=False)
    assert {"node_low", "node_high"} <= {e["id"] for e in r["results"]}, r
    d = _query(server, query="zorblax quartz lantern", refresh_recall=False,
               return_debug=True)
    assert {"node_low", "node_high"} <= {e["id"] for e in d["results"]}, d


# ---------------------------------------------------------------------------
# C2 / C3 (semantic spy)
# ---------------------------------------------------------------------------

class _StubEmbedder:
    def is_available(self):
        return True

    def embed(self, *a, **k):
        return [1.0, 0.0, 0.0]


def _spy_semantic(server):
    """Install a stub embedder + spy on core._semantic_search.
    Returns (calls, restore)."""
    calls = []
    orig_embedder = server.core._embedder
    orig_search = server.core._semantic_search

    def _spy(conn, query, **kw):
        calls.append(kw)
        return []

    server.core._embedder = _StubEmbedder()
    server.core._semantic_search = _spy

    def restore():
        server.core._embedder = orig_embedder
        server.core._semantic_search = orig_search

    return calls, restore


def test_c2_search_nodes_passes_no_importance_floor():
    """C2 (#3058, #5501): no _search_nodes call passes an importance floor to
    _semantic_search, with the graph over the limit."""
    server = fresh_server()
    _seed_low_high(server)
    _over_limit(server)
    calls, restore = _spy_semantic(server)
    try:
        conn = server._get_db()
        server._search_nodes(conn, "zorblax")
        assert "importance_threshold" not in calls[-1], calls
        conn.close()
    finally:
        restore()


def test_c2_engram_query_passes_no_importance_floor():
    """C2 (#3058): the engram_query tool itself searches with no floor."""
    server = fresh_server()
    _seed_low_high(server)
    _over_limit(server)
    calls, restore = _spy_semantic(server)
    try:
        _query(server, query="zorblax", refresh_recall=False)
        assert calls and "importance_threshold" not in calls[-1], calls
    finally:
        restore()


# ---------------------------------------------------------------------------
# C3
# ---------------------------------------------------------------------------

def test_c3_surface_reaches_below_floor_unmarked():
    """C3 (#3058, reversed by #5501): engram_surface on the same graph returns
    node_low (FTS path) and passes no floor to _semantic_search."""
    server = fresh_server()
    _seed_low_high(server)
    _over_limit(server)
    raw = server.engram_surface(payload_json=json.dumps(
        {"query": "zorblax quartz lantern", "semantic": False}))
    assert "node_high" in raw, raw
    assert "node_low" in raw, raw

    calls, restore = _spy_semantic(server)
    try:
        server.engram_surface(payload_json=json.dumps(
            {"query": "zorblax quartz lantern"}))
        assert calls and "importance_threshold" not in calls[-1], calls
    finally:
        restore()


# ---------------------------------------------------------------------------
# C4
# ---------------------------------------------------------------------------

def _seed_all_above(server):
    conn = server._get_db()
    _insert(conn, "node_a", "marimba cadence rhythm marimba", 1.0)
    _insert(conn, "node_b", "marimba cadence rhythm extra words here", 2.0)
    _insert(conn, "node_c", "marimba rhythm", 3.0)
    _insert(conn, "node_d", "marimba cadence", 4.5)
    # A searchable node under the anchor that does not match the query: with a
    # limit of 4 the anchor is 1.0, while the global minimum is 0.1.
    _insert(conn, "node_unrelated", "completely different subject", 0.1)
    conn.commit()
    conn.close()


def test_c4_normalisation_anchor_stays_at_the_floor():
    """C4 (#3058): over the limit the importance normalisation anchor is the Nth
    note's importance, 1.0 here while the global minimum is 0.1, so
    imp_norm_factor must be 1.0, not 10.0. Mutation M5 (anchor taken over all
    notes) turns this red."""
    server = fresh_server()
    _seed_all_above(server)
    _over_limit(server, 4)
    conn = server._get_db()
    res = server._search_nodes(conn, "marimba", use_semantic=False, return_debug=True)
    per = res["debug"]["per_result"]
    assert per, res
    for entry in per:
        assert abs(entry["imp_norm_factor"] - 1.0) < 1e-9, entry
    conn.close()


# ---------------------------------------------------------------------------
# C6
# ---------------------------------------------------------------------------

def test_c6_exclusions_unchanged_below_the_floor():
    """C6 (#3058): below a positive floor, superseded, retracted and evidence
    nodes matching the query are still not returned by engram_query."""
    server = fresh_server()
    conn = server._get_db()
    _insert(conn, "node_ok", "glimmerfox visible current node", 0.1)
    _insert(conn, "node_sup", "glimmerfox superseded node", 0.1, is_current=0)
    _insert(conn, "node_ret", "glimmerfox retracted node", 0.1,
            status="retracted")
    _insert(conn, "node_evi", "glimmerfox evidence file node", 0.1,
            ntype="evidence")
    conn.commit()
    conn.close()
    _over_limit(server)
    r = _query(server, query="glimmerfox", refresh_recall=False)
    ids = {e["id"] for e in r["results"]}
    assert ids == {"node_ok"}, ids


# ---------------------------------------------------------------------------
# C7
# ---------------------------------------------------------------------------

def test_c7_dedup_reaches_below_floor_duplicates():
    """C7 (#3058): _similar_existing_matches finds a below-floor current node
    of the requested type by keyword, and passes no importance floor to
    _semantic_search (graph over the limit)."""
    server = fresh_server()
    conn = server._get_db()
    _insert(conn, "node_dup", "quokka telemetry anomaly detected", 0.1)
    _insert(conn, "node_other_type", "quokka telemetry anomaly detected", 0.1,
            ntype="derivation")
    conn.commit()
    _over_limit(server)
    matches = server._similar_existing_matches(
        conn, "quokka telemetry anomaly",
        probe_vector=None,
        type_filter={"observation_factual"},
    )
    ids = {m["id"] for m in matches}
    assert ids == {"node_dup"}, matches

    calls, restore = _spy_semantic(server)
    try:
        server._similar_existing_matches(
            conn, "quokka telemetry anomaly",
            probe_vector=[1.0, 0.0, 0.0],
            type_filter={"observation_factual"},
        )
        assert calls and "importance_threshold" not in calls[-1], calls
    finally:
        restore()
        conn.close()


# ---------------------------------------------------------------------------
# C8
# ---------------------------------------------------------------------------

def _recall_count(server, nid):
    conn = server._get_db()
    try:
        return conn.execute(
            "SELECT recall_count FROM nodes WHERE id = ?", (nid,)
        ).fetchone()[0] or 0
    finally:
        conn.close()


def test_c8_refresh_restamps_below_floor_result():
    """C8 (#3058): a below-floor node returned by engram_query has recall_count
    incremented (default refresh_recall); refresh_recall=false leaves it."""
    server = fresh_server()
    _seed_low_high(server)
    _over_limit(server)
    before = _recall_count(server, "node_low")
    _query(server, query="zorblax quartz lantern", refresh_recall=False)
    assert _recall_count(server, "node_low") == before
    r = _query(server, query="zorblax quartz lantern")
    assert "node_low" in {e["id"] for e in r["results"]}
    assert _recall_count(server, "node_low") > before


# ---------------------------------------------------------------------------
# C9
# ---------------------------------------------------------------------------

def test_c9_degenerate_graph_all_zero_or_null_importance():
    """C9 (#3058): every searchable node has importance 0 or NULL, with the
    graph over the limit: engram_query returns without error."""
    server = fresh_server()
    conn = server._get_db()
    _insert(conn, "node_zero", "plinthwort zero importance", 0.0)
    _insert(conn, "node_null", "plinthwort null importance", None)
    conn.commit()
    conn.close()
    _over_limit(server)
    r = _query(server, query="plinthwort", refresh_recall=False)
    assert "error" not in r, r
    ids = {e["id"] for e in r["results"]}
    assert ids == {"node_zero", "node_null"}, r
