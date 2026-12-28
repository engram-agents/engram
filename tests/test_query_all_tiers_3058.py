"""Contract tests for #3058: deliberate recall (engram_query) searches every
current node; only the auto-surface (engram_surface) keeps the tier-2 floor.

Contract C1-C9 (stated by the spec, written before the implementation):

  C1  query, keyword path: a below-floor current node is returned and carries
      below_tier_floor=true (compact shape and return_debug shape).
  C2  semantic path: _search_nodes, with or without the marker (#5501), calls
      _semantic_search with importance_threshold=0.0; default passes the floor.
  C3  surface keeps the floor (result and semantic threshold).
  C4  ordering above the floor is unchanged by mark_below_tier_floor; no marker.
      Also pins the importance normalisation anchor at the floor.
  C5  no marker when the floor is 0.
  C6  superseded / retracted / evidence nodes are still excluded.
  C7  add_* similarity hints reach below-floor duplicates.
  C8  refresh_recall restamps a below-floor result (and not when False).
  C9  degenerate graph (all importance 0/NULL) does not divide by zero.

Every test forces a positive floor by stubbing ``server.core._get_tier_threshold``
(except where the docstring says otherwise); importance scores are set by direct
INSERT. ENGRAM_NO_EMBEDDINGS=1, so the FTS path is deterministic; the semantic
path is checked with a spy on ``core._semantic_search`` and a stub embedder.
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
FLOOR = 0.5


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


def _stub_floor(server, floor):
    """Stub core._get_tier_threshold: `floor` for tier 2, 0.0 otherwise."""
    original = server.core._get_tier_threshold
    server.core._get_tier_threshold = (
        lambda c, tier, max_nodes=None: floor if tier == 2 else 0.0
    )
    return original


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
    """C1 (#3058): floor stubbed to 0.5; node_low has importance 0.1.
    Pre-#3058 engram_query dropped it silently; now it is returned, marked."""
    server = fresh_server()
    _seed_low_high(server)
    original = _stub_floor(server, FLOOR)
    try:
        r = _query(server, query="zorblax quartz lantern", refresh_recall=False)
        by_id = {e["id"]: e for e in r["results"]}
        assert "node_low" in by_id, r
        assert by_id["node_low"].get("below_tier_floor") is True, by_id["node_low"]
        assert "node_high" in by_id
        assert "below_tier_floor" not in by_id["node_high"], by_id["node_high"]

        d = _query(server, query="zorblax quartz lantern", refresh_recall=False,
                   return_debug=True)
        dby = {e["id"]: e for e in d["results"]}
        assert dby["node_low"].get("below_tier_floor") is True
        assert "below_tier_floor" not in dby["node_high"]
    finally:
        server.core._get_tier_threshold = original


def test_c1_marker_on_tier2_shape_too():
    """C1 (#3058): the marker rides on tier-2 entries (summary_top_k=0) as well."""
    server = fresh_server()
    _seed_low_high(server)
    original = _stub_floor(server, FLOOR)
    try:
        r = _query(server, query="zorblax quartz lantern", summary_top_k=0,
                   refresh_recall=False)
        by_id = {e["id"]: e for e in r["results"]}
        assert "summary" not in by_id["node_low"]
        assert by_id["node_low"].get("below_tier_floor") is True
        assert "below_tier_floor" not in by_id["node_high"]
    finally:
        server.core._get_tier_threshold = original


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


def test_c2_semantic_threshold_zero_when_floor_off():
    """C2 (#3058, #5501): every _search_nodes call passes
    importance_threshold=0.0 to _semantic_search, whatever the (stubbed 0.5)
    floor and whether the marker is asked for."""
    server = fresh_server()
    _seed_low_high(server)
    original = _stub_floor(server, FLOOR)
    calls, restore = _spy_semantic(server)
    try:
        conn = server._get_db()
        server._search_nodes(conn, "zorblax", mark_below_tier_floor=True)
        assert calls[-1]["importance_threshold"] == 0.0, calls
        server._search_nodes(conn, "zorblax")
        assert calls[-1]["importance_threshold"] == 0.0, calls
        server._search_nodes(conn, "zorblax", mark_below_tier_floor=False)
        assert calls[-1]["importance_threshold"] == 0.0, calls
        conn.close()
    finally:
        restore()
        server.core._get_tier_threshold = original


def test_c2_engram_query_end_to_end_passes_zero():
    """C2 (#3058): the engram_query tool itself searches with no floor."""
    server = fresh_server()
    _seed_low_high(server)
    original = _stub_floor(server, FLOOR)
    calls, restore = _spy_semantic(server)
    try:
        _query(server, query="zorblax", refresh_recall=False)
        assert calls and calls[-1]["importance_threshold"] == 0.0, calls
    finally:
        restore()
        server.core._get_tier_threshold = original


def test_c3_surface_reaches_below_floor_unmarked():
    """C3 (#3058, reversed by #5501): engram_surface on the same graph returns
    node_low (FTS path), with no marker, and passes no floor to
    _semantic_search."""
    server = fresh_server()
    _seed_low_high(server)
    original = _stub_floor(server, FLOOR)
    try:
        raw = server.engram_surface(payload_json=json.dumps(
            {"query": "zorblax quartz lantern", "semantic": False}))
        assert "node_high" in raw, raw
        assert "node_low" in raw, raw
        assert "below_tier_floor" not in raw, raw
    finally:
        server.core._get_tier_threshold = original

    original = _stub_floor(server, FLOOR)
    calls, restore = _spy_semantic(server)
    try:
        server.engram_surface(payload_json=json.dumps(
            {"query": "zorblax quartz lantern"}))
        assert calls and calls[-1]["importance_threshold"] == 0.0, calls
    finally:
        restore()
        server.core._get_tier_threshold = original


# ---------------------------------------------------------------------------
# C4
# ---------------------------------------------------------------------------

def _seed_all_above(server):
    conn = server._get_db()
    _insert(conn, "node_a", "marimba cadence rhythm marimba", 1.0)
    _insert(conn, "node_b", "marimba cadence rhythm extra words here", 2.0)
    _insert(conn, "node_c", "marimba rhythm", 3.0)
    _insert(conn, "node_d", "marimba cadence", 4.5)
    # A searchable node BELOW the floor that does not match the query. It moves
    # the anchor: min importance among searchable nodes >= floor is 1.0, but
    # the global minimum is 0.1.
    _insert(conn, "node_unrelated", "completely different subject", 0.1)
    conn.commit()
    conn.close()


def test_c4_ordering_unchanged_above_the_floor():
    """C4 (#3058): floor stubbed to 0.5, every candidate above it. Same ids,
    same order with mark_below_tier_floor True and False; no marker anywhere."""
    server = fresh_server()
    _seed_all_above(server)
    original = _stub_floor(server, FLOOR)
    try:
        conn = server._get_db()
        on = server._search_nodes(conn, "marimba",
                                  use_semantic=False, mark_below_tier_floor=False)
        off = server._search_nodes(conn, "marimba",
                                   use_semantic=False, mark_below_tier_floor=True)
        conn.close()
        ids_on = [n["id"] for n in on["results"]]
        ids_off = [n["id"] for n in off["results"]]
        assert len(ids_on) >= 3, ids_on
        assert ids_on == ids_off
        assert not any("below_tier_floor" in n
                       for n in on["results"] + off["results"])
    finally:
        server.core._get_tier_threshold = original


def test_c4_normalisation_anchor_stays_at_the_floor():
    """C4 (#3058): the importance normalisation anchor is
    _get_min_queryable_importance(tier2_threshold=floor), also when
    mark_below_tier_floor=True. Here the searchable minimum >= floor is 1.0 while
    the global minimum is 0.1, so imp_norm_factor must be 1.0, not 10.0.
    Mutation M5 (anchor computed with threshold 0.0) turns this red."""
    server = fresh_server()
    _seed_all_above(server)
    original = _stub_floor(server, FLOOR)
    try:
        conn = server._get_db()
        for flag in (True, False):
            res = server._search_nodes(conn, "marimba",
                                       use_semantic=False,
                                       mark_below_tier_floor=flag, return_debug=True)
            per = res["debug"]["per_result"]
            assert per, res
            for entry in per:
                assert abs(entry["imp_norm_factor"] - 1.0) < 1e-9, (flag, entry)
        conn.close()
    finally:
        server.core._get_tier_threshold = original


# ---------------------------------------------------------------------------
# C5
# ---------------------------------------------------------------------------

def test_c5_no_marker_without_a_floor():
    """C5 (#3058): _get_tier_threshold stubbed to 0.0 (the natural value while
    the graph is under tier2_max_nodes): no result carries the marker."""
    server = fresh_server()
    _seed_low_high(server)
    original = _stub_floor(server, 0.0)
    try:
        r = _query(server, query="zorblax quartz lantern", refresh_recall=False)
        ids = {e["id"] for e in r["results"]}
        assert {"node_low", "node_high"} <= ids
        assert not any("below_tier_floor" in e for e in r["results"])
        d = _query(server, query="zorblax quartz lantern", refresh_recall=False,
                   return_debug=True)
        assert not any("below_tier_floor" in e for e in d["results"])
    finally:
        server.core._get_tier_threshold = original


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
    original = _stub_floor(server, FLOOR)
    try:
        r = _query(server, query="glimmerfox", refresh_recall=False)
        ids = {e["id"] for e in r["results"]}
        assert ids == {"node_ok"}, ids
    finally:
        server.core._get_tier_threshold = original


# ---------------------------------------------------------------------------
# C7
# ---------------------------------------------------------------------------

def test_c7_dedup_reaches_below_floor_duplicates():
    """C7 (#3058): _similar_existing_matches finds a below-floor current node
    of the requested type by keyword, and passes importance_threshold=0.0 to
    _semantic_search (floor stubbed to 0.5)."""
    server = fresh_server()
    conn = server._get_db()
    _insert(conn, "node_dup", "quokka telemetry anomaly detected", 0.1)
    _insert(conn, "node_other_type", "quokka telemetry anomaly detected", 0.1,
            ntype="derivation")
    conn.commit()
    original = _stub_floor(server, FLOOR)
    try:
        matches = server._similar_existing_matches(
            conn, "quokka telemetry anomaly",
            type_filter={"observation_factual"},
        )
        ids = {m["id"] for m in matches}
        assert ids == {"node_dup"}, matches
    finally:
        server.core._get_tier_threshold = original

    original = _stub_floor(server, FLOOR)
    calls, restore = _spy_semantic(server)
    try:
        server._similar_existing_matches(
            conn, "quokka telemetry anomaly",
            type_filter={"observation_factual"},
        )
        assert calls and calls[-1]["importance_threshold"] == 0.0, calls
    finally:
        restore()
        server.core._get_tier_threshold = original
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
    original = _stub_floor(server, FLOOR)
    try:
        before = _recall_count(server, "node_low")
        _query(server, query="zorblax quartz lantern", refresh_recall=False)
        assert _recall_count(server, "node_low") == before
        r = _query(server, query="zorblax quartz lantern")
        assert "node_low" in {e["id"] for e in r["results"]}
        assert _recall_count(server, "node_low") > before
    finally:
        server.core._get_tier_threshold = original


# ---------------------------------------------------------------------------
# C9
# ---------------------------------------------------------------------------

def test_c9_degenerate_graph_all_zero_or_null_importance():
    """C9 (#3058): every searchable node has importance 0 or NULL, with a
    positive stubbed floor: engram_query returns without error."""
    server = fresh_server()
    conn = server._get_db()
    _insert(conn, "node_zero", "plinthwort zero importance", 0.0)
    _insert(conn, "node_null", "plinthwort null importance", None)
    conn.commit()
    conn.close()
    original = _stub_floor(server, FLOOR)
    try:
        r = _query(server, query="plinthwort", refresh_recall=False)
        assert "error" not in r, r
        ids = {e["id"] for e in r["results"]}
        assert ids == {"node_zero", "node_null"}, r
        assert all(e.get("below_tier_floor") is True for e in r["results"])
    finally:
        server.core._get_tier_threshold = original
