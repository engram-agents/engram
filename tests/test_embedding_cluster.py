"""Tests for engram_embedding_cluster (issue #1154).

Coverage:
  1. Empty input — returns empty result cleanly.
  2. All unembedded — all nodes land in unembedded list.
  3. Two similar nodes cluster — cosine >= threshold.
  4. Two dissimilar nodes stay separate — cosine < threshold.
  5. Transitive closure — A~B, B~C but A!~C → {A,B,C} in one cluster.
  6. min_cluster_size=1 — singletons promoted to clusters.
  7. threshold validation — out-of-range rejected.
  8. Unknown fields rejected.
  9. Missing node_ids rejected.
  10. node_ids not a list rejected.
  11. Too many node_ids (>500) rejected.
  12. Same output as the old per-pair loop, with and without numpy (#5297):
      pairs on the threshold, zero vectors, unequal lengths.
"""

import atexit
import json
import math
import os
import random
import shutil
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


TEST_DIR = tempfile.mkdtemp(prefix="engram_test_emb_cluster_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def _make_unit_vec(dim: int, hot_index: int) -> list[float]:
    """Return a unit vector with 1.0 at hot_index and 0.0 elsewhere."""
    v = [0.0] * dim
    v[hot_index] = 1.0
    return v


def _make_mixed_vec(dim: int, i: int, j: int) -> list[float]:
    """Return a normalised vector with 0.5 at positions i and j."""
    v = [0.0] * dim
    v[i] = 1.0
    v[j] = 1.0
    norm = math.sqrt(2)
    return [x / norm for x in v]


def _seed_observation(server, claim: str) -> str:
    """Add a minimal observation and return its node_id."""
    result = json.loads(server.engram_add_observation(json.dumps({
        "url": "https://example.com/test",
        "title": "Test",
        "quoted_text": claim + " in the cited source",
        "interpretation": claim,
        "claim": claim,
        "quote_type": "editorial",
    })))
    return result["observation_id"]


def _store_embedding(server, node_id: str, vec: list[float]) -> None:
    """Directly store an embedding vector in the nodes table."""
    conn = server._get_db()
    conn.execute(
        "UPDATE nodes SET embedding = ? WHERE id = ?",
        (json.dumps(vec), node_id),
    )
    conn.commit()


# ── 1. Empty input ──────────────────────────────────────────────────────────

def test_empty_node_ids():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(json.dumps({"node_ids": []})))
    assert result["clusters"] == []
    assert result["singletons"] == []
    assert result["unembedded"] == []
    assert result["pair_count"] == 0


# ── 2. All unembedded ───────────────────────────────────────────────────────

def test_all_unembedded():
    server = fresh_server()
    ob1 = _seed_observation(server, "alpha claim")
    ob2 = _seed_observation(server, "beta claim")
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [ob1, ob2]})
    ))
    assert result["clusters"] == []
    assert result["singletons"] == []
    assert set(result["unembedded"]) == {ob1, ob2}


# ── 3. Two similar nodes cluster ────────────────────────────────────────────

def test_similar_nodes_cluster():
    server = fresh_server()
    ob1 = _seed_observation(server, "alpha claim")
    ob2 = _seed_observation(server, "beta claim")
    # Both point in dimension 0 → cosine = 1.0
    _store_embedding(server, ob1, _make_unit_vec(4, 0))
    _store_embedding(server, ob2, _make_unit_vec(4, 0))
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [ob1, ob2], "threshold": 0.55})
    ))
    assert len(result["clusters"]) == 1
    assert set(result["clusters"][0]) == {ob1, ob2}
    assert result["singletons"] == []
    assert result["pair_count"] == 1


# ── 4. Dissimilar nodes stay separate ───────────────────────────────────────

def test_dissimilar_nodes_separate():
    server = fresh_server()
    ob1 = _seed_observation(server, "alpha claim")
    ob2 = _seed_observation(server, "beta claim")
    # Orthogonal vectors → cosine = 0.0
    _store_embedding(server, ob1, _make_unit_vec(4, 0))
    _store_embedding(server, ob2, _make_unit_vec(4, 1))
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [ob1, ob2], "threshold": 0.55})
    ))
    assert result["clusters"] == []
    assert set(result["singletons"]) == {ob1, ob2}


# ── 5. Transitive closure ────────────────────────────────────────────────────

def test_transitive_closure():
    server = fresh_server()
    ob_a = _seed_observation(server, "A claim")
    ob_b = _seed_observation(server, "B claim")
    ob_c = _seed_observation(server, "C claim")
    # A and B share dims 0+1; B and C share dims 1+2; A and C share dim 0 only.
    # With 3 dims, cosines: A·B = cos(45°)≈0.707, B·C ≈ 0.707, A·C = 0.5
    # threshold=0.6 → A~B and B~C but not A~C directly;
    # transitive closure should put all 3 in one cluster.
    _store_embedding(server, ob_a, _make_mixed_vec(4, 0, 1))
    _store_embedding(server, ob_b, _make_mixed_vec(4, 1, 2))
    _store_embedding(server, ob_c, _make_mixed_vec(4, 0, 2))
    # A·B: dims 1 shared, norm each = 1 → dot = 0.5*0.5 + 0.5*0.5 = 0.5
    # A·C: dims 0 shared → dot = 0.5
    # B·C: dims 2 shared → dot = 0.5
    # All cosines = 0.5 — none reach threshold 0.6; all singletons.
    # Use threshold 0.4 to force all to cluster.
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [ob_a, ob_b, ob_c], "threshold": 0.4})
    ))
    assert len(result["clusters"]) == 1
    assert set(result["clusters"][0]) == {ob_a, ob_b, ob_c}


# ── 6. min_cluster_size=1 promotes singletons ───────────────────────────────

def test_min_cluster_size_one():
    server = fresh_server()
    ob1 = _seed_observation(server, "alpha claim")
    _store_embedding(server, ob1, _make_unit_vec(4, 0))
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [ob1], "threshold": 0.55, "min_cluster_size": 1})
    ))
    assert len(result["clusters"]) == 1
    assert result["clusters"][0] == [ob1]
    assert result["singletons"] == []


# ── 7. threshold out of range ────────────────────────────────────────────────

def test_threshold_out_of_range():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [], "threshold": 1.5})
    ))
    assert "error" in result


def test_threshold_negative():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [], "threshold": -0.1})
    ))
    assert "error" in result


# ── 8. Unknown fields rejected ───────────────────────────────────────────────

def test_unknown_field_rejected():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [], "bogus_param": True})
    ))
    assert "error" in result


# ── 9. Missing node_ids ──────────────────────────────────────────────────────

def test_missing_node_ids():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"threshold": 0.5})
    ))
    assert "error" in result


# ── 10. node_ids not a list ──────────────────────────────────────────────────

def test_node_ids_not_list():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": "not-a-list"})
    ))
    assert "error" in result


# ── 11. Too many node_ids ────────────────────────────────────────────────────

def test_too_many_node_ids():
    server = fresh_server()
    result = json.loads(server.engram_embedding_cluster(
        json.dumps({"node_ids": [f"ob_{i:04d}" for i in range(501)]})
    ))
    assert "error" in result


# ── 12. One-pass similarity matrix: same output as the pairwise loop (#5297) ─

def _set_numpy(monkeypatch, use_numpy: bool) -> None:
    if use_numpy:
        pytest.importorskip("numpy")
    else:
        # A None entry makes `import numpy` raise ImportError.
        monkeypatch.setitem(sys.modules, "numpy", None)


def _seed_vectors(server, vecs: list[list[float]]) -> list[str]:
    ids = []
    for k, vec in enumerate(vecs):
        nid = _seed_observation(server, f"vector claim {k}")
        _store_embedding(server, nid, vec)
        ids.append(nid)
    return ids


def _cluster(server, ids, threshold, min_cluster_size=2) -> dict:
    return json.loads(server.engram_embedding_cluster(json.dumps({
        "node_ids": ids, "threshold": threshold, "min_cluster_size": min_cluster_size,
    })))


def _reference_cluster(server, ids, threshold, min_cluster_size=2) -> dict:
    """The tool's clustering as it was: one cosine_similarity call per pair."""
    cosine = server.core.EmbeddingManager.cosine_similarity
    marks = ",".join("?" * len(ids)) if ids else "NULL"
    rows = server._get_db().execute(
        f"SELECT id, embedding FROM nodes WHERE id IN ({marks})", ids
    ).fetchall() if ids else []
    vecs = {r["id"]: json.loads(r["embedding"]) for r in rows if r["embedding"] is not None}
    order = list(vecs)
    parent = {nid: nid for nid in order}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pairs = 0
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            pairs += 1
            if cosine(vecs[a], vecs[b]) >= threshold:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra
    groups = {}
    for nid in order:
        groups.setdefault(find(nid), []).append(nid)
    return {
        "clusters": sorted(
            [g for g in groups.values() if len(g) >= min_cluster_size], key=lambda g: -len(g)
        ),
        "singletons": [n for n in order if len(groups[find(n)]) < min_cluster_size],
        "unembedded": [n for n in ids if n not in vecs],
        "pair_count": pairs,
        "embedding_model": server.core.DEFAULT_EMBEDDING_MODEL,
    }


def _adversarial_vectors() -> list[list[float]]:
    rng = random.Random(5297)
    dim = 8
    vecs = [[rng.uniform(-1, 1) for _ in range(dim)] for _ in range(8)]
    vecs += [[rng.uniform(0, 1) for _ in range(dim)] for _ in range(4)]
    base = vecs[0]
    vecs += [
        list(base),                       # identical
        [3.0 * x for x in base],          # parallel
        [0.1 * x for x in base],          # parallel
        [-x for x in base],               # opposite
        [x + 1e-12 for x in base],        # nearly identical
        [1e6 * x for x in vecs[1]],       # large magnitude
        _make_unit_vec(dim, 0),           # orthogonal to the next
        _make_unit_vec(dim, 1),
        [0.0] * dim,                      # zero
        [0.0] * dim,
        [0.1, 0.2, 0.3] + [0.0] * (dim - 3),
        [0.1, 0.2, 0.3] + [0.0] * (dim - 3),
    ]
    return vecs


@pytest.mark.parametrize("use_numpy", [True, False])
def test_parity_with_pairwise_loop(monkeypatch, use_numpy):
    server = fresh_server()
    vecs = _adversarial_vectors()
    ids = _seed_vectors(server, vecs)
    _set_numpy(monkeypatch, use_numpy)
    cosine = server.core.EmbeddingManager.cosine_similarity
    actual = sorted({
        s for i, a in enumerate(vecs) for b in vecs[i + 1:]
        if 0.0 <= (s := cosine(a, b)) <= 1.0
    })
    thresholds = {0.0, 1e-12, 0.3, 0.55, 0.9, 1.0 - 1e-12, 1.0}
    for s in actual:
        thresholds.update({s, max(0.0, math.nextafter(s, -1.0)), min(1.0, math.nextafter(s, 2.0))})
    for threshold in sorted(thresholds):
        for size in (1, 2):
            assert _cluster(server, ids, threshold, size) == _reference_cluster(
                server, ids, threshold, size
            ), f"threshold={threshold!r} min_cluster_size={size}"
    # A few small subsets, so transitive closure cannot hide a single wrong edge.
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            s = cosine(vecs[i], vecs[j])
            for threshold in (0.0, 1.0, s):
                if 0.0 <= threshold <= 1.0:
                    pair = [ids[i], ids[j]]
                    assert _cluster(server, pair, threshold) == _reference_cluster(
                        server, pair, threshold
                    ), f"pair=({i}, {j}) threshold={threshold!r}"


@pytest.mark.parametrize("use_numpy", [True, False])
def test_pair_exactly_on_threshold_survives_matrix_rounding(monkeypatch, use_numpy):
    """Threshold = a pair's own cosine_similarity, for pairs whose matrix value
    is a few ulps BELOW it: deciding from the matrix alone would drop them."""
    server = fresh_server()
    _set_numpy(monkeypatch, use_numpy)
    matrix = sys.modules["engram_epistemic"]._scan_similarity_matrix
    cosine = server.core.EmbeddingManager.cosine_similarity
    rng = random.Random(1154)
    found = []
    for _ in range(2000):
        a = [rng.uniform(0, 1) for _ in range(6)]
        b = [rng.uniform(0, 1) for _ in range(6)]
        exact = cosine(a, b)
        if matrix([a, b])[0][1] < exact <= 1.0:
            found.append((a, b, exact))
            if len(found) == 3:
                break
    assert found, "no pair where the matrix rounds below cosine_similarity"
    for a, b, exact in found:
        ids = _seed_vectors(server, [a, b])
        assert _cluster(server, ids, exact)["clusters"] == [_reference_cluster(
            server, ids, exact)["clusters"][0]]


@pytest.mark.parametrize("use_numpy", [True, False])
def test_zero_vectors(monkeypatch, use_numpy):
    server = fresh_server()
    ids = _seed_vectors(server, [[0.0] * 4, _make_unit_vec(4, 0), [0.0] * 4])
    _set_numpy(monkeypatch, use_numpy)
    at_zero = _cluster(server, ids, 0.0)
    assert at_zero == _reference_cluster(server, ids, 0.0)
    assert [set(c) for c in at_zero["clusters"]] == [set(ids)]
    above = _cluster(server, ids, 0.5)
    assert above["clusters"] == []
    assert set(above["singletons"]) == set(ids)
    assert above["pair_count"] == 3


@pytest.mark.parametrize("use_numpy", [True, False])
def test_unequal_length_vectors(monkeypatch, use_numpy):
    """Dot product over the shared prefix, each norm over the full vector."""
    server = fresh_server()
    ids = _seed_vectors(server, [[1.0, 0.0], [1.0, 0.0, 5.0]])
    _set_numpy(monkeypatch, use_numpy)
    exact = 1.0 / math.sqrt(26.0)
    for threshold, joined in ((exact, True), (exact - 0.01, True), (exact + 0.01, False), (1.0, False)):
        result = _cluster(server, ids, threshold)
        assert result == _reference_cluster(server, ids, threshold)
        assert bool(result["clusters"]) is joined, threshold
        assert result["pair_count"] == 1


def test_pairs_away_from_threshold_are_decided_by_the_matrix(monkeypatch):
    server = fresh_server()
    ids = _seed_vectors(server, [_make_unit_vec(4, 0), _make_unit_vec(4, 0), _make_unit_vec(4, 1)])

    def _no_pairwise(a, b):
        raise AssertionError("per-pair cosine_similarity called away from the threshold")

    monkeypatch.setattr(server.core.EmbeddingManager, "cosine_similarity", staticmethod(_no_pairwise))
    result = _cluster(server, ids, 0.55)
    assert [set(c) for c in result["clusters"]] == [set(ids[:2])]
    assert result["pair_count"] == 3
