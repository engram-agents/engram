"""Tests for the special-type bypass in _search_nodes (2026-05-19 PM, person-node diversity case).

Covers:
  1. test_special_types_bypass_composite_when_sim_above_floor
     a person just above FTS_SIM_FLOOR surfaces unranked among stronger observations
  2. test_special_types_filtered_out_when_below_sim_floor
     special-type node with sim < FTS_SIM_FLOOR does not appear
  2a. test_special_types_kept_when_at_sim_floor
      control: the same node at the floor does appear
  3. test_generic_types_still_composite_ranked
     observation_factual only: result count stays within top_k
  4. test_generic_and_special_both_appear_in_results
     mixed corpus: ranked observations and an unranked person merge
  5. test_special_pool_independent_of_tier2_cutoff
     more special nodes than the TIER2_MULTIPLIER cut, all surface
  5a. test_special_pool_capped_at_special_pool_cap
      input > SPECIAL_POOL_CAP → output is exactly SPECIAL_POOL_CAP
  5b. test_special_pool_cap_preserves_top_per_type
      diversity guarantee: top-1 per type survives the cap even when one
      type dominates (12 persons + 1 goal → goal still surfaces)
  5c. test_special_pool_cap_constant_value
      SPECIAL_POOL_CAP == 10
  6. test_no_double_count_when_same_id_in_both
     a keyword hit that semantic search also returns appears once
  7. test_each_special_type_bypasses_ranking
     each of the 8 special types surfaces unranked
  8. test_engram_surface_routes_person_definition_goal_to_special_nodes
     engram_surface integration: person/definition/goal land in special_nodes, not top_claims
  9. test_constants_have_expected_values
     SPECIAL_TYPES_BYPASS contains exactly the 8 expected types
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


TEST_DIR = tempfile.mkdtemp(prefix="engram_test_special_type_bypass_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

EXPECTED_SPECIAL_TYPES = frozenset({
    "axiom", "contradiction", "question", "conjecture", "lesson",
    "definition", "person", "goal",
})


@pytest.fixture(autouse=True)
def _restore_no_embeddings(monkeypatch):
    """Undo fresh_server()'s ENGRAM_NO_EMBEDDINGS after each test."""
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")


def fresh_server():
    """Create a clean server module instance in a temp sandbox directory."""
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    # Remove any cached server module so constants re-evaluate.
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    return server


def fresh_conn(srv):
    return srv._get_db()


def _add_obs(srv, claim: str, quoted_text: str = "test quote") -> str:
    payload = {
        "quoted_text": quoted_text,
        "interpretation": "test interpretation",
        "claim": claim,
        "quote_type": "personal_communication",
        "url": "https://example.com/test",
        "title": "Test",
    }
    r = json.loads(srv.engram_add_observation(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r["observation_id"]


def _add_person(srv, name: str, role: str = "test person") -> str:
    payload = {"name": name, "role": role}
    r = json.loads(srv.engram_add_person(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r["person_id"]


def _add_definition(srv, term: str, definition: str) -> str:
    payload = {"term": term, "definition": definition}
    r = json.loads(srv.engram_add_definition(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r["definition_id"]


def _add_goal(srv, claim: str, motivation: str = "test motivation") -> str:
    payload = {"claim": claim, "motivation": motivation}
    r = json.loads(srv.engram_add_goal(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r["goal_id"]


def _add_axiom(srv, claim: str) -> str:
    payload = {
        "claim": claim,
        "basis": "test axiom basis for special-type bypass test",
    }
    r = json.loads(srv.engram_add_axiom(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r["axiom_id"]


def _search(srv, query: str, **kwargs) -> dict:
    conn = fresh_conn(srv)
    try:
        return srv._search_nodes(conn, query, **kwargs)
    finally:
        conn.close()


def _stub_semantic_search(monkeypatch, srv, similarities: dict) -> list:
    """Stand in for the embedding search with the given {node_id: similarity}.

    Like the real search, it leaves out a row below the ``min_similarity`` it
    is given, so a below-floor node reaches the merge with NO similarity.
    Returns a list that gets, per call, the {node_id: similarity} handed back.
    """
    calls: list[dict] = []

    def stub(conn, query, top_k, **kwargs):
        rows = []
        for node_id, similarity in similarities.items():
            if similarity < kwargs["min_similarity"]:
                continue
            row = conn.execute(
                "SELECT id, type, claim, confidence, quote_type FROM nodes WHERE id = ?",
                (node_id,),
            ).fetchone()
            rows.append({**dict(row), "similarity": similarity})
        calls.append({r["id"]: r["similarity"] for r in rows})
        return rows

    # _search_nodes looks both names up on engram_core, not on server.
    monkeypatch.setattr(srv.core, "_semantic_search", stub)
    monkeypatch.setattr(srv.core._embedder, "is_available", lambda: True)
    return calls


def _assert_stub_called(calls: list) -> None:
    assert calls, (
        "the semantic search stub was never called: it is not where "
        "_search_nodes looks the search up, so this test checks nothing"
    )


# ---------------------------------------------------------------------------
# Test 1: a person just above the floor is not out-ranked away
# ---------------------------------------------------------------------------


def test_special_types_bypass_composite_when_sim_above_floor(monkeypatch):
    """A person just above FTS_SIM_FLOOR surfaces unranked, although 25
    observations with the same word are far more similar."""
    srv = fresh_server()
    floor = srv.core.FTS_SIM_FLOOR
    keyword = "goodnight"
    similarities = {
        _add_obs(srv, f"{keyword} greetings farewell observation node {i:03d}"): 0.9
        for i in range(25)
    }
    person_id = _add_person(srv, f"Sample {keyword} person test", role="test collaborator")
    similarities[person_id] = floor + 0.01
    calls = _stub_semantic_search(monkeypatch, srv, similarities)

    result = _search(srv, keyword, use_semantic=True, top_k=10)

    _assert_stub_called(calls)
    ranked = {n["id"]: n["ranked"] for n in result["results"]}
    assert ranked.get(person_id) is False, (
        f"person node {person_id} should surface unranked via the special-type "
        f"bypass; similarity={similarities[person_id]}, FTS_SIM_FLOOR={floor}; "
        f"got id -> ranked: {ranked}"
    )


# ---------------------------------------------------------------------------
# Test 2: the similarity floor on special-type nodes
# ---------------------------------------------------------------------------


def _search_person_near_floor(monkeypatch, offset: float):
    """Search for one person node at similarity FTS_SIM_FLOOR + ``offset``.

    Returns (person_id, result_ids, floor, calls); ``calls`` is what
    ``_stub_semantic_search`` recorded.
    """
    srv = fresh_server()
    floor = srv.core.FTS_SIM_FLOOR
    keyword = "telescope"
    person_id = _add_person(srv, f"Telescope Astronomer unique person {keyword}")
    calls = _stub_semantic_search(monkeypatch, srv, {person_id: floor + offset})

    result = _search(srv, keyword, use_semantic=True, top_k=10)

    _assert_stub_called(calls)
    result_ids = [n["id"] for n in result["results"]]
    return person_id, result_ids, floor, calls


def test_special_types_filtered_out_when_below_sim_floor(monkeypatch):
    """A person node whose similarity is below FTS_SIM_FLOOR is absent."""
    person_id, result_ids, floor, calls = _search_person_near_floor(
        monkeypatch, offset=-0.05,
    )
    assert person_id not in result_ids, (
        f"person node {person_id} should be absent at similarity={floor - 0.05}: "
        f"stub returned {calls}, FTS_SIM_FLOOR={floor}; got ids: {result_ids}"
    )


def test_special_types_kept_when_at_sim_floor(monkeypatch):
    """Control for the test above: at the floor, the same node is present."""
    person_id, result_ids, floor, calls = _search_person_near_floor(
        monkeypatch, offset=0.0,
    )
    assert person_id in result_ids, (
        f"person node {person_id} should be present: stub returned {calls}, "
        f"FTS_SIM_FLOOR={floor}; got ids: {result_ids}"
    )


# ---------------------------------------------------------------------------
# Test 3: generic types still go through composite + MMR
# ---------------------------------------------------------------------------


def test_generic_types_still_composite_ranked():
    """observation_factual and derivation nodes still proceed through composite + MMR.

    We add many observations and verify:
    - result count is capped at top_k (tier-3 output bound)
    - results contain only observation_factual types (no special-type bypass occurred)
    """
    srv = fresh_server()

    keyword = "photosynthesis"
    for i in range(20):
        _add_obs(srv, f"{keyword} chloroplast light biology test node {i:03d}")

    conn = fresh_conn(srv)
    try:
        result = srv._search_nodes(
            conn, keyword, use_semantic=False, top_k=5,
        )
    finally:
        conn.close()

    # MMR returns top_k for generic-only corpus.
    assert len(result["results"]) <= 5, (
        f"Expected ≤ 5 results from generic-only corpus, got {len(result['results'])}"
    )
    for n in result["results"]:
        ntype = n.get("type")
        assert ntype == "observation_factual", (
            f"Expected only observation_factual in generic-only corpus, got type={ntype}"
        )


# ---------------------------------------------------------------------------
# Test 4: mixed corpus — generic + special both appear
# ---------------------------------------------------------------------------


def test_generic_and_special_both_appear_in_results():
    """Mixed corpus: ranked observations and the unranked person both come back."""
    srv = fresh_server()

    keyword = "entropy"
    for i in range(10):
        _add_obs(srv, f"{keyword} thermodynamics heat disorder observation node {i:03d}")

    person_id = _add_person(srv, f"Entropy Professor {keyword} unique person", role="physicist")

    conn = fresh_conn(srv)
    try:
        result = srv._search_nodes(
            conn, keyword, use_semantic=False, top_k=5,
        )
    finally:
        conn.close()

    ranked = {n["id"]: n["ranked"] for n in result["results"]}

    # Person node appears via bypass.
    assert ranked.get(person_id) is False, (
        f"person {person_id} should be in the results unranked; got {ranked}"
    )
    # Observation nodes also appear, through ranking.
    assert any(
        n["type"] == "observation_factual" and n["ranked"] for n in result["results"]
    ), f"no ranked observation_factual in mixed-corpus results; got {ranked}"


# ---------------------------------------------------------------------------
# Test 5: special pool is independent of TIER2_MULTIPLIER cap
# ---------------------------------------------------------------------------


def test_special_pool_independent_of_tier2_cutoff():
    """Special-type nodes are not subject to the TIER2_MULTIPLIER cap.

    More special nodes than top_k × TIER2_MULTIPLIER, and no more than
    SPECIAL_POOL_CAP, so all of them must surface.
    """
    srv = fresh_server()

    keyword = "galaxy"
    top_k = 2
    person_ids = []
    for i in range(6):
        pid = _add_person(srv, f"Galaxy Person {keyword} bypass test {i:02d}", role="astronomer")
        person_ids.append(pid)

    goal_ids = []
    for i in range(4):
        gid = _add_goal(srv, f"Study {keyword} formation mechanisms bypass test {i:02d}")
        goal_ids.append(gid)

    special_ids = set(person_ids + goal_ids)
    tier2_cut = top_k * srv.core.TIER2_MULTIPLIER
    assert tier2_cut < len(special_ids) <= srv.core.SPECIAL_POOL_CAP, (
        f"precondition: tier-2 cut {tier2_cut} < {len(special_ids)} special nodes "
        f"<= SPECIAL_POOL_CAP {srv.core.SPECIAL_POOL_CAP}"
    )

    conn = fresh_conn(srv)
    try:
        result = srv._search_nodes(
            conn, keyword, use_semantic=False, top_k=top_k,
        )
    finally:
        conn.close()

    result_ids = set(n["id"] for n in result["results"])

    # All special nodes matched (all have the keyword) and must appear.
    missing = special_ids - result_ids
    assert not missing, (
        f"Special-type nodes {missing} missing despite matching keyword — "
        f"they may have been incorrectly cut by tier-2. "
        f"result_ids={result_ids}"
    )
    # Generic top_k constraint does not apply: result count may exceed top_k.
    assert len(result["results"]) >= len(special_ids), (
        f"Expected at least {len(special_ids)} results (all special nodes), "
        f"got {len(result['results'])}"
    )


def test_special_pool_capped_at_special_pool_cap():
    """When special_pool exceeds SPECIAL_POOL_CAP, the cap trims to 10."""
    srv = fresh_server()
    keyword = "supernova"
    top_k = 5
    # 15 special nodes total > SPECIAL_POOL_CAP=10
    person_ids = []
    for i in range(9):
        pid = _add_person(srv, f"Supernova researcher {keyword} cap test {i:02d}", role="astronomer")
        person_ids.append(pid)
    goal_ids = []
    for i in range(6):
        gid = _add_goal(srv, f"Map {keyword} remnants in NGC galaxies cap test {i:02d}")
        goal_ids.append(gid)

    conn = fresh_conn(srv)
    try:
        result = srv._search_nodes(conn, keyword, use_semantic=False, top_k=top_k)
    finally:
        conn.close()

    # Identify special-type results
    special_result_nodes = [n for n in result["results"]
                            if n.get("type") in srv.SPECIAL_TYPES_BYPASS]
    # Cap is enforced
    assert len(special_result_nodes) == srv.SPECIAL_POOL_CAP, (
        f"Expected {srv.SPECIAL_POOL_CAP} special results, "
        f"got {len(special_result_nodes)} (input pool was 15)"
    )


def test_special_pool_cap_preserves_top_per_type():
    """Diversity preservation: top-1 of each present type survives the cap.

    Even when one type dominates (9 persons vs 1 goal), the cap must keep
    at least 1 of each type — guarantees the lone-person-node case
    isn't starved by 9 high-sim definitions.
    """
    srv = fresh_server()
    keyword = "calibration"
    top_k = 5
    # 9 persons + 1 goal = 10 (at cap exactly). To force the cap trim with
    # a clear type imbalance, push to 12 persons + 1 goal.
    person_ids = []
    for i in range(12):
        pid = _add_person(srv, f"Calibration {keyword} expert preserve top per type {i:02d}", role="engineer")
        person_ids.append(pid)
    goal_id = _add_goal(srv, f"Improve {keyword} via empirical study preserve top per type")

    conn = fresh_conn(srv)
    try:
        result = srv._search_nodes(conn, keyword, use_semantic=False, top_k=top_k)
    finally:
        conn.close()

    special_results = [n for n in result["results"]
                       if n.get("type") in srv.SPECIAL_TYPES_BYPASS]
    types_in_result = {n["type"] for n in special_results}
    # Both types present in input must appear in capped output.
    assert "person" in types_in_result, (
        f"person type starved out of cap; only got {types_in_result}"
    )
    assert "goal" in types_in_result, (
        f"goal type starved by 12 high-sim persons; only got {types_in_result}. "
        f"This is exactly the lone-person-node regression the diversity cap is meant to prevent."
    )
    assert len(special_results) == srv.SPECIAL_POOL_CAP, (
        f"Expected {srv.SPECIAL_POOL_CAP} special results, got {len(special_results)}"
    )


def test_special_pool_cap_constant_value():
    """SPECIAL_POOL_CAP == 10 (calibrated 2026-05-19 PM)."""
    srv = fresh_server()
    assert hasattr(srv, "SPECIAL_POOL_CAP"), (
        "SPECIAL_POOL_CAP constant not found on server module"
    )
    assert srv.SPECIAL_POOL_CAP == 10, (
        f"Expected SPECIAL_POOL_CAP=10, got {srv.SPECIAL_POOL_CAP}"
    )


# ---------------------------------------------------------------------------
# Test 6: no node appears twice
# ---------------------------------------------------------------------------


def test_no_double_count_when_same_id_in_both(monkeypatch):
    """A keyword hit that semantic search also returns appears once.

    Two guards cover this (the ``fts_ids`` filter and the ``seen`` check on
    semantic-only rows); either one alone keeps the test green. The ``seen``
    check on keyword rows and the final generic/special check are NOT tested:
    this search cannot produce the duplicate they would stop.
    """
    srv = fresh_server()

    keyword = "recursion"
    person_id = _add_person(srv, f"Recursion Expert {keyword} unique dedup test", role="engineer")
    calls = _stub_semantic_search(monkeypatch, srv, {person_id: 0.9})

    result = _search(srv, keyword, use_semantic=True, top_k=10)

    _assert_stub_called(calls)
    assert person_id in calls[0], f"stub did not return {person_id}: {calls}"
    rows = [n for n in result["results"] if n["id"] == person_id]
    assert [n["match_type"] for n in rows] == ["keyword"], (
        f"{person_id} should appear once, as a keyword hit; "
        f"got {[(n['id'], n['match_type']) for n in result['results']]}"
    )


# ---------------------------------------------------------------------------
# Test 7: each special type bypasses ranking
# ---------------------------------------------------------------------------


def _add_special(srv, node_type: str, keyword: str, observation_ids: list) -> str:
    """Create one node of ``node_type`` mentioning ``keyword``, via the public tool."""
    text = f"{keyword} unique {node_type} bypass test"
    if node_type == "axiom":
        return _add_axiom(srv, text)
    if node_type == "definition":
        return _add_definition(srv, text, f"A {keyword} is a particle.")
    if node_type == "goal":
        return _add_goal(srv, text)
    if node_type == "person":
        return _add_person(srv, text)
    tool, payload = {
        "conjecture": (srv.engram_add_conjecture, {"claim": text, "basis": "test basis"}),
        "contradiction": (srv.engram_contradict, {
            "node_id_a": observation_ids[0],
            "node_id_b": observation_ids[1],
            "description": text,
        }),
        "lesson": (srv.engram_add_lesson, {
            "claim": text,
            "incident_ids": observation_ids[0],
            "scaffolding_nudge": "test nudge",
            "logical_chain": "test chain",
        }),
        "question": (srv.engram_ask, {"question": text}),
    }[node_type]
    r = json.loads(tool(payload_json=json.dumps(payload)))
    assert "error" not in r, r
    return r[f"{node_type}_id"]


@pytest.mark.parametrize("node_type", sorted(EXPECTED_SPECIAL_TYPES))
def test_each_special_type_bypasses_ranking(node_type):
    """Each special type surfaces unranked from a corpus of 20 observations."""
    srv = fresh_server()

    keyword = "fermion"
    observation_ids = [
        _add_obs(srv, f"{keyword} particle physics test observation {i:03d}")
        for i in range(20)
    ]
    node_id = _add_special(srv, node_type, keyword, observation_ids)

    result = _search(srv, keyword, use_semantic=False, top_k=5)

    got = {n["id"]: (n["type"], n["ranked"]) for n in result["results"]}
    assert got.get(node_id) == (node_type, False), (
        f"{node_type} {node_id} should surface unranked; got id -> (type, ranked): {got}"
    )


# ---------------------------------------------------------------------------
# Test 8: engram_surface routes person/definition/goal to special_nodes
# ---------------------------------------------------------------------------


def test_engram_surface_routes_person_definition_goal_to_special_nodes():
    """engram_surface integration: person/definition/goal appear in special_nodes, not top_claims.

    Tests the claim_nodes exclusion set update in engram_surface that adds
    definition, person, goal alongside the existing exclusions.
    """
    srv = fresh_server()

    keyword = "nebula"
    # Add an observation so there are top_claims candidates.
    _add_obs(srv, f"{keyword} stellar formation astronomy test observation node")

    person_id = _add_person(srv, f"Nebula Astronomer {keyword} surface routing test", role="researcher")
    definition_id = _add_definition(srv, f"{keyword} surface test unique term",
                                    f"A {keyword} is an interstellar cloud of gas and dust.")
    goal_id = _add_goal(srv, f"Map all visible {keyword} clouds in the local group surface test")

    result = json.loads(srv.engram_surface(payload_json=json.dumps({"query": keyword, "top_k": 15, "semantic": False})))

    special_ids = [n["id"] for n in result.get("special_nodes", [])]
    top_claim_ids = [n["id"] for n in result.get("top_claims", [])]

    # All three new types must land in special_nodes.
    assert person_id in special_ids, (
        f"person {person_id} missing from special_nodes; special={special_ids}"
    )
    assert definition_id in special_ids, (
        f"definition {definition_id} missing from special_nodes; special={special_ids}"
    )
    assert goal_id in special_ids, (
        f"goal {goal_id} missing from special_nodes; special={special_ids}"
    )

    # None of the new types should appear in top_claims.
    assert person_id not in top_claim_ids, (
        f"person {person_id} incorrectly appeared in top_claims"
    )
    assert definition_id not in top_claim_ids, (
        f"definition {definition_id} incorrectly appeared in top_claims"
    )
    assert goal_id not in top_claim_ids, (
        f"goal {goal_id} incorrectly appeared in top_claims"
    )


# ---------------------------------------------------------------------------
# Test 9: SPECIAL_TYPES_BYPASS constant has exactly the 8 expected types
# ---------------------------------------------------------------------------


def test_constants_have_expected_values():
    """SPECIAL_TYPES_BYPASS contains exactly the 8 expected types."""
    srv = fresh_server()

    assert hasattr(srv, "SPECIAL_TYPES_BYPASS"), (
        "SPECIAL_TYPES_BYPASS constant not found on server module"
    )
    actual = frozenset(srv.SPECIAL_TYPES_BYPASS)
    assert actual == EXPECTED_SPECIAL_TYPES, (
        f"SPECIAL_TYPES_BYPASS mismatch.\n"
        f"Expected: {sorted(EXPECTED_SPECIAL_TYPES)}\n"
        f"Actual:   {sorted(actual)}\n"
        f"Missing:  {sorted(EXPECTED_SPECIAL_TYPES - actual)}\n"
        f"Extra:    {sorted(actual - EXPECTED_SPECIAL_TYPES)}"
    )
