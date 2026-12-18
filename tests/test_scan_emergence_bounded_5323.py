"""Contract tests for engram_scan_emergence bounds (issue #5323).

C1 one limit for every scope, C2 which nodes survive the cap, C3 the response
says when it capped, C4 numpy and pure-Python similarity paths give the same
answer as the per-pair cosine formula.

Fixtures are written straight into a throwaway data dir (never a real
~/.engram), the same fresh_server() pattern as test_scan_emergence_payload.py.
"""

import atexit
import json
import os
import random
import shutil
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_scan_emergence_bounded_5323_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

SELF_ID = "pn_0001"
DIM = 8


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


def _axis(i, scale=1.0):
    v = [0.0] * DIM
    v[i % DIM] = scale
    return v


def _insert_node(conn, nid, vec, importance, ntype="observation_factual", about_self=False):
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, embedding, importance_score, is_current) "
        "VALUES (?, ?, ?, '2026-01-01T00:00:00Z', ?, ?, 1)",
        (nid, ntype, f"claim {nid}", json.dumps(vec), importance),
    )
    if about_self:
        conn.execute(
            "INSERT INTO edges (source_id, target_id, relation, created_at) "
            "VALUES (?, ?, 'about', '2026-01-01T00:00:00Z')",
            (nid, SELF_ID),
        )


def _seed(server, nodes):
    """nodes: list of (id, vec, importance, about_self). Adds the self-anchor."""
    conn = server.core._get_db()
    try:
        conn.execute(
            "INSERT INTO nodes (id, type, claim, created_at, metadata, is_current) "
            "VALUES (?, 'person', 'me', '2026-01-01T00:00:00Z', '{\"is_self\": 1}', 1)",
            (SELF_ID,),
        )
        for nid, vec, imp, about in nodes:
            _insert_node(conn, nid, vec, imp, about_self=about)
        conn.commit()
    finally:
        conn.close()


def _set_limit(monkeypatch, limit):
    import engram_epistemic
    monkeypatch.setattr(engram_epistemic, "SCAN_EMERGENCE_POOL_LIMIT", limit, raising=False)


def _scan(server, **kw):
    return json.loads(server._scan_emergence_impl(**kw))


# ── C1 ─────────────────────────────────────────────────────────────────────

def test_c1_one_limit_for_every_scope(monkeypatch):
    server = fresh_server()
    nodes = [(f"ob_{i:04d}", _axis(i), 0.5, True) for i in range(1, 9)]
    nodes += [(f"ob_{i:04d}", _axis(i), 0.5, False) for i in range(9, 17)]
    _seed(server, nodes)
    _set_limit(monkeypatch, 5)
    assert _scan(server, focus="self", min_cluster_size=3)["pool_size"] == 5
    assert _scan(server, focus="all", min_cluster_size=3)["pool_size"] == 5
    assert _scan(server, focus=f"person:{SELF_ID}", min_cluster_size=3)["pool_size"] == 5


def test_c1_constant_default_is_500():
    fresh_server()
    import engram_epistemic
    assert getattr(engram_epistemic, "SCAN_EMERGENCE_POOL_LIMIT", None) == 500


# ── C2 ─────────────────────────────────────────────────────────────────────

def _c2_nodes():
    # Top-3 importance: mutually similar (all near axis 0). The rest sit on
    # distinct other axes, so they are dissimilar to everything.
    nodes = [
        ("ob_0001", [1.0, 0.05, 0, 0, 0, 0, 0, 0], 0.9, True),
        ("ob_0002", [1.0, 0.10, 0, 0, 0, 0, 0, 0], 0.8, True),
        ("ob_0003", [1.0, 0.15, 0, 0, 0, 0, 0, 0], 0.7, True),
    ]
    for k in range(4, 8):
        nodes.append((f"ob_{k:04d}", _axis(k - 3), 0.6 - 0.05 * k, True))
    return nodes


def test_c2_highest_importance_survive_scoped(monkeypatch):
    server = fresh_server()
    _seed(server, _c2_nodes())
    _set_limit(monkeypatch, 3)
    r = _scan(server, focus="self", min_cluster_size=3)
    assert r["pool_size"] == 3
    assert [set(c["member_ids"]) for c in r["clusters"]] == [{"ob_0001", "ob_0002", "ob_0003"}]


def test_c2_highest_importance_survive_all(monkeypatch):
    server = fresh_server()
    _seed(server, _c2_nodes())
    _set_limit(monkeypatch, 3)
    r = _scan(server, focus="all", min_cluster_size=3)
    assert r["pool_size"] == 3
    assert [set(c["member_ids"]) for c in r["clusters"]] == [{"ob_0001", "ob_0002", "ob_0003"}]


# ── C3 ─────────────────────────────────────────────────────────────────────

def _count_nodes(n):
    return [(f"ob_{i:04d}", _axis(i), 0.5, True) for i in range(1, n + 1)]


def test_c3_pool_capped_flag_scoped_and_all(monkeypatch):
    for focus in ("self", "all"):
        server = fresh_server()
        _seed(server, _count_nodes(6))
        _set_limit(monkeypatch, 5)
        r = _scan(server, focus=focus, min_cluster_size=3)
        assert r["pool_limit"] == 5 and r["pool_capped"] is True and r["pool_size"] == 5, (focus, r)
        server = fresh_server()
        _seed(server, _count_nodes(5))
        _set_limit(monkeypatch, 5)  # fresh_server() reloads the module
        r = _scan(server, focus=focus, min_cluster_size=3)
        assert r["pool_limit"] == 5 and r["pool_capped"] is False and r["pool_size"] == 5, (focus, r)


def test_c3_fields_on_early_small_pool_return(monkeypatch):
    server = fresh_server()
    _seed(server, _count_nodes(6))
    _set_limit(monkeypatch, 5)
    r = _scan(server, focus="self", min_cluster_size=9)
    assert "Pool size" in r["note"]
    assert r["pool_limit"] == 5 and r["pool_capped"] is True, r
    server = fresh_server()
    _seed(server, _count_nodes(4))
    _set_limit(monkeypatch, 5)  # fresh_server() reloads the module
    r = _scan(server, focus="self", min_cluster_size=9)
    assert r["pool_limit"] == 5 and r["pool_capped"] is False, r


# ── C4 ─────────────────────────────────────────────────────────────────────

def _c4_vectors():
    rng = random.Random(5323)
    dim = 16
    bases = [[rng.gauss(0, 1) for _ in range(dim)] for _ in range(4)]
    vecs = []
    for b in range(4):
        for _ in range(7):
            vecs.append([x + rng.gauss(0, 0.25) for x in bases[b]])
    vecs.append([0.0] * dim)  # zero vector: similarity 0 with everything
    vecs.append([rng.gauss(0, 1) for _ in range(dim)])  # loner
    return vecs  # 30 vectors


def _reference_clusters(vecs, threshold, min_size, cosine):
    """Today's per-pair formula, union-find, centroid and mean as in the impl."""
    n = len(vecs)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    sim = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            s = cosine(vecs[i], vecs[j])
            sim[i][j] = sim[j][i] = s
            if s >= threshold:
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[ra] = rb
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out = {}
    for idxs in groups.values():
        if len(idxs) < min_size:
            continue
        best, cidx = -1.0, idxs[0]
        for i in idxs:
            m = sum(sim[i][j] for j in idxs if j != i) / max(1, len(idxs) - 1)
            if m > best:
                best, cidx = m, i
        out[frozenset(f"ob_{i + 1:04d}" for i in idxs)] = (f"ob_{cidx + 1:04d}", round(best, 4))
    return out


def _cosine_today(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _run_c4(force_pure, monkeypatch):
    server = fresh_server()
    vecs = _c4_vectors()
    _seed(server, [(f"ob_{i + 1:04d}", v, 0.5, True) for i, v in enumerate(vecs)])
    if force_pure:
        # sys.modules["numpy"] = None makes `import numpy` raise ImportError.
        monkeypatch.setitem(sys.modules, "numpy", None)
    r = _scan(server, focus="all", min_cluster_size=3, similarity_threshold=0.55)
    assert r["pool_size"] == 30
    return {
        frozenset(c["member_ids"]): (c["centroid_id"], c["mean_centroid_similarity"])
        for c in r["clusters"]
    }, vecs


def _assert_same(got, ref):
    assert set(got) == set(ref)
    for k in ref:
        assert got[k][0] == ref[k][0], k
        assert abs(got[k][1] - ref[k][1]) <= 1e-4, k


def test_c4_numpy_path_matches_per_pair_formula(monkeypatch):
    got, vecs = _run_c4(False, monkeypatch)
    ref = _reference_clusters(vecs, 0.55, 3, _cosine_today)
    assert len(ref) >= 3  # the fixture really clusters
    _assert_same(got, ref)


def test_c4_pure_path_matches_per_pair_formula(monkeypatch):
    got, vecs = _run_c4(True, monkeypatch)
    ref = _reference_clusters(vecs, 0.55, 3, _cosine_today)
    _assert_same(got, ref)


def test_c4_both_paths_agree_to_four_dp(monkeypatch):
    got_np, _ = _run_c4(False, monkeypatch)
    got_py, _ = _run_c4(True, monkeypatch)
    assert got_np.keys() == got_py.keys()
    for k in got_np:
        assert got_np[k][0] == got_py[k][0]
        assert round(got_np[k][1], 4) == round(got_py[k][1], 4)


def test_c4_zero_vector_never_clusters(monkeypatch):
    for pure in (False, True):
        got, _ = _run_c4(pure, monkeypatch)
        assert all("ob_0029" not in k for k in got)  # index 28 is the zero vector


# ── C1/C3 (read bound): the limit is in the SQL, not only a Python slice ─────

def test_c1_every_candidate_query_carries_limit_plus_one(monkeypatch):
    """A Python slice after an unbounded fetch still gives the right response,
    so the response cannot tell the two apart; the executed SQL can. The trace
    callback reports statements with bound parameters expanded."""
    for focus in ("self", "all", f"person:{SELF_ID}"):
        server = fresh_server()
        nodes = [(f"ob_{i:04d}", _axis(i), 0.5, True) for i in range(1, 9)]
        _seed(server, nodes)
        _set_limit(monkeypatch, 5)
        seen = []
        real_get_db = server.core._get_db

        def traced():
            conn = real_get_db()
            conn.set_trace_callback(seen.append)
            return conn

        monkeypatch.setattr(server.core, "_get_db", traced)
        _scan(server, focus=focus, min_cluster_size=3)
        pool_sql = [s for s in seen if "embedding IS NOT NULL" in s]
        assert len(pool_sql) == 1, (focus, pool_sql)
        assert pool_sql[0].rstrip().endswith("LIMIT 6"), (focus, pool_sql[0])


# ── C2 (round 1): the cut is by importance, then ascending id ────────────────

def _scopes():
    return ("all", "self")


def _kept_ids(r):
    """Every cluster member is a kept pool node; the fixtures below put all
    kept nodes in one tight cluster, so the members ARE the kept pool."""
    assert len(r["clusters"]) == 1, r
    return set(r["clusters"][0]["member_ids"])


def _near_axis0(k):
    return [1.0, 0.01 * k, 0, 0, 0, 0, 0, 0]


def test_c2_order_disagrees_with_insertion_both_scopes(monkeypatch):
    """The high-importance nodes are inserted LAST, so rowid order and
    importance order disagree; only an ORDER BY importance DESC keeps them."""
    for focus in _scopes():
        server = fresh_server()
        nodes = [(f"ob_{k:04d}", _axis(k), 0.1, True) for k in range(1, 5)]
        nodes += [(f"ob_{k:04d}", _near_axis0(k), 0.9 - 0.01 * k, True) for k in range(5, 8)]
        _seed(server, nodes)
        _set_limit(monkeypatch, 3)
        r = _scan(server, focus=focus, min_cluster_size=3)
        assert r["pool_size"] == 3 and r["pool_capped"] is True, (focus, r)
        assert _kept_ids(r) == {"ob_0005", "ob_0006", "ob_0007"}, focus


def test_c2_ties_across_the_cut_keep_lowest_ids_both_scopes(monkeypatch):
    """Equal importance across the cut. Rows are inserted in DESCENDING id
    order, so insertion order is the opposite of the contract (ascending id)."""
    for focus in _scopes():
        server = fresh_server()
        nodes = [(f"ob_{k:04d}", _near_axis0(k), 0.5, True) for k in range(8, 0, -1)]
        _seed(server, nodes)
        _set_limit(monkeypatch, 3)
        r = _scan(server, focus=focus, min_cluster_size=3)
        assert r["pool_size"] == 3 and r["pool_capped"] is True, (focus, r)
        assert _kept_ids(r) == {"ob_0001", "ob_0002", "ob_0003"}, focus


def test_c2_cut_is_the_same_set_on_every_call(monkeypatch):
    server = fresh_server()
    nodes = [(f"ob_{k:04d}", _near_axis0(k), 0.5, True) for k in range(8, 0, -1)]
    _seed(server, nodes)
    _set_limit(monkeypatch, 3)
    for focus in _scopes():
        first = _kept_ids(_scan(server, focus=focus, min_cluster_size=3))
        for _ in range(3):
            assert _kept_ids(_scan(server, focus=focus, min_cluster_size=3)) == first


# ── C4 (round 1): unequal-length vectors take the pure path ─────────────────

def _ragged_vectors():
    vecs = [[1.0, 0.1 * k, 0.2, 0.0, 0.3, 0.0, 0.1, 0.0] for k in range(1, 6)]
    vecs.append([1.0, 0.3, 0.2, 0.1, 0.0])  # one shorter vector
    return vecs


def _no_numpy_module():
    """A stand-in numpy: importing it works, any use fails the test."""
    import types

    def boom(*a, **k):
        raise AssertionError("numpy used for a pool of unequal-length vectors")

    mod = types.ModuleType("numpy")
    mod.asarray = boom
    mod.array = boom
    mod.linalg = types.SimpleNamespace(norm=boom)
    return mod


def test_c4_unequal_length_pool_uses_pure_path_and_matches_per_pair(monkeypatch):
    server = fresh_server()
    import engram_epistemic
    vecs = _ragged_vectors()
    monkeypatch.setitem(sys.modules, "numpy", _no_numpy_module())
    got = engram_epistemic._scan_similarity_matrix(vecs)
    for i in range(len(vecs)):
        for j in range(len(vecs)):
            if i == j:
                continue
            assert abs(got[i][j] - _cosine_today(vecs[i], vecs[j])) <= 1e-12, (i, j)


def test_c4_unequal_length_pool_through_the_tool_matches_reference(monkeypatch):
    server = fresh_server()
    vecs = _ragged_vectors()
    _seed(server, [(f"ob_{i + 1:04d}", v, 0.5, True) for i, v in enumerate(vecs)])
    monkeypatch.setitem(sys.modules, "numpy", _no_numpy_module())
    r = _scan(server, focus="all", min_cluster_size=3, similarity_threshold=0.9)
    got = {
        frozenset(c["member_ids"]): (c["centroid_id"], c["mean_centroid_similarity"])
        for c in r["clusters"]
    }
    ref = _reference_clusters(vecs, 0.9, 3, _cosine_today)
    assert len(ref) >= 1
    _assert_same(got, ref)


# ── C4 (round 2): equal-length vectors take the numpy path ──────────────────

def test_c4_equal_length_pool_uses_numpy_path(monkeypatch):
    """With numpy importable and one vector length, the matrix is computed
    through numpy. Observed by wrapping numpy.asarray for the one call, not by
    timing: the pure path never calls it, so a numpy path that is switched
    off or deleted leaves the spy uncalled."""
    np = pytest.importorskip("numpy")
    server = fresh_server()
    import engram_epistemic
    vecs = [[1.0, 0.1 * k, 0.2, 0.0, 0.3, 0.0, 0.1, 0.0] for k in range(1, 6)]
    calls = []
    real_asarray = np.asarray

    def spy(a, *args, **kwargs):
        calls.append(a)
        return real_asarray(a, *args, **kwargs)

    monkeypatch.setattr(np, "asarray", spy)
    got = engram_epistemic._scan_similarity_matrix(vecs)
    assert len(calls) == 1 and calls[0] is vecs, "numpy.asarray not called on the pool"
    for i in range(len(vecs)):
        for j in range(len(vecs)):
            if i == j:
                continue
            assert abs(got[i][j] - _cosine_today(vecs[i], vecs[j])) <= 1e-12, (i, j)
