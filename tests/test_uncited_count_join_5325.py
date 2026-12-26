"""#5325 -- the uncited-observations queries (engram_diagnose's count in
engram_stats.py, engram_reflect's LIMIT 15 list in engram_lifecycle.py) test
"is any derivation or theory citing this observation" with a JOIN on the node
primary key, built by ONE shared helper in engram_core
(``no_citing_derivation_sql``), instead of ``e.source_id IN (SELECT id FROM
nodes WHERE type IN (...))``. On a 20k-node store the id-list form was planned
as a correlated LIST SUBQUERY walk and took ~3 s; the join takes ~20 ms.

This file pins three things:

1. SAME ANSWER. The pre-change SQL is kept below as a literal (OLD_*). Each
   fixture graph is run through the OLD literal and through the REAL
   production code (``_diagnose_impl`` and ``_reflect_impl``); the count must
   be equal, and for reflect the ids must be equal and in the same order.
2. THE PLAN. On a fresh database with no ANALYZE, the new statement's
   EXPLAIN QUERY PLAN has no LIST SUBQUERY step and probes ``edges`` through
   an index whose first column is ``target_id`` (plan, not timing -- the model
   is test_evidence_uncited_query_plan_2559.py).
3. THE SHAPE. Both sites call the shared helper and neither carries the old
   id-list text any more.

The graphs are built through the real production schema path
(``core._get_db()`` on a temp home), no hand-written DDL.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ENGRAM = REPO_ROOT / "src" / "engram"
if str(SRC_ENGRAM) not in sys.path:
    sys.path.append(str(SRC_ENGRAM))

_CITED_BY = ("derivation", "theory")

# ── the pre-change SQL, verbatim except that {PH}/{PRED} are filled in ────────
OLD_STATS_SQL = """
            SELECT COUNT(*) as c FROM nodes n
            WHERE n.type IN ('observation_factual', 'observation_predictive')
              AND n.is_current = 1
              AND NOT EXISTS (
                  SELECT 1 FROM edges e
                  WHERE e.target_id = n.id
                    AND e.relation IN ({PH})
                    AND e.source_id IN (SELECT id FROM nodes WHERE type IN ('derivation', 'theory'))
              )
              AND {PRED}
        """

OLD_REFLECT_SQL = """SELECT n.id, n.claim, n.recall_summary, n.recall_keywords,
                      n.confidence, COALESCE(n.importance_score, 0) AS imp
               FROM nodes n
               WHERE n.type IN ('observation_factual', 'observation_predictive')
               AND n.is_current = 1
               AND COALESCE(n.importance_score, 0) >= ?
               AND NOT EXISTS (
                   SELECT 1 FROM edges e
                   WHERE e.target_id = n.id AND e.relation IN ({PH})
                   AND e.source_id IN (SELECT id FROM nodes WHERE type IN ('derivation', 'theory'))
               )
               AND {PRED}
               ORDER BY imp DESC, n.id ASC
               LIMIT 15"""

TS = "2026-01-01T00:00:00Z"


@pytest.fixture
def env():
    tmp = Path(tempfile.mkdtemp(prefix="engram_test_5325_"))
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    os.environ["ENGRAM_NO_DB_GUARDS"] = "1"
    import engram_core as core
    import engram_lifecycle as lifecycle
    import engram_stats as stats

    core._configure_paths(tmp)
    core._ensure_data_dir()
    conn = core._get_db()
    yield core, stats, lifecycle, conn
    conn.close()
    shutil.rmtree(tmp, ignore_errors=True)


# ── fixture builders (rows go straight into the real-schema tables) ──────────


def _node(conn, nid, ntype="observation_factual", *, imp=0.5, current=1):
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, confidence, is_current, "
        "importance_score) VALUES (?, ?, ?, ?, 0.9, ?, ?)",
        (nid, ntype, f"claim {nid}", TS, current, imp),
    )


def _edge(conn, src, tgt, relation):
    conn.execute(
        "INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, ?, ?)",
        (src, tgt, relation, TS),
    )


def _dangling_edge(conn, src, tgt, relation):
    """An edge whose source names no node. The schema declares a foreign key,
    so enforcement is switched off for this one insert (old stores hold such
    rows; the count must treat them as 'no citation')."""
    conn.commit()  # the pragma is a no-op inside an open transaction
    conn.execute("PRAGMA foreign_keys = OFF")
    _edge(conn, src, tgt, relation)
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")


# ── old vs new, through the real code paths ──────────────────────────────────


def _old_count(core, conn) -> int:
    rels = sorted(core.CITATION_SUPPORT_RELATIONS)
    pred_sql, pred_params = core.prediction_pairing_exemption_sql("n.id")
    sql = OLD_STATS_SQL.format(PH=",".join("?" * len(rels)), PRED=pred_sql)
    return conn.execute(sql, tuple(rels) + pred_params).fetchone()["c"]


def _old_reflect_ids(core, conn, floor) -> list[str]:
    rels = sorted(core.CITATION_SUPPORT_RELATIONS)
    pred_sql, pred_params = core.prediction_pairing_exemption_sql("n.id")
    sql = OLD_REFLECT_SQL.format(PH=",".join("?" * len(rels)), PRED=pred_sql)
    rows = conn.execute(sql, (floor, *rels, *pred_params)).fetchall()
    return [r["id"] for r in rows]


def _new_count(stats) -> int:
    return json.loads(stats._diagnose_impl())["epistemic"]["uncited_observations"]


def _new_reflect_ids(lifecycle, monkeypatch) -> list[str]:
    """The ids ``_reflect_impl`` fetched, in fetch order. The tool's return value
    is slimmed to the top 3 per list, so the full report is captured on its way
    into ``_slim_reflect_briefing`` (the production function still runs)."""
    seen: dict = {}
    real_slim = lifecycle._slim_reflect_briefing

    def spy(report, *a, **k):
        seen["report"] = report
        return real_slim(report, *a, **k)

    monkeypatch.setattr(lifecycle, "_slim_reflect_briefing", spy)
    lifecycle._reflect_impl(15)
    return [u["id"] for u in seen["report"]["uncited_observations"]]


def _check(env, expected_uncited: set[str], monkeypatch, *, floor: float = 0.0):
    """Old literal == new production code, and both equal the case table."""
    core, stats, lifecycle, conn = env
    conn.commit()
    monkeypatch.setattr(core, "_get_tier_threshold", lambda *_a, **_k: floor)
    old_n = _old_count(core, conn)
    new_n = _new_count(stats)
    old_ids = _old_reflect_ids(core, conn, floor)
    new_ids = _new_reflect_ids(lifecycle, monkeypatch)
    assert new_n == old_n, f"count: new {new_n} != old {old_n}"
    assert new_ids == old_ids, f"reflect ids/order: new {new_ids} != old {old_ids}"
    assert set(new_ids) == expected_uncited
    assert new_n == len(expected_uncited)
    return new_ids


# ── 1. same answer on every case ─────────────────────────────────────────────


def test_every_citation_relation_cites_case_A(env, monkeypatch):
    core, _s, _l, conn = env
    _node(conn, "n_deriv_cur", "derivation")
    for rel in sorted(core.CITATION_SUPPORT_RELATIONS):
        _node(conn, f"n_cited_via_{rel}")
        _edge(conn, "n_deriv_cur", f"n_cited_via_{rel}", rel)
    _node(conn, "n_plain_uncited")
    _check(env, {"n_plain_uncited"}, monkeypatch)


def test_relation_outside_the_set_does_not_cite_case_B(env, monkeypatch):
    core, _s, _l, conn = env
    _node(conn, "n_deriv_cur", "derivation")
    _node(conn, "n_wrong_rel")
    outside = "contradicts"
    assert outside not in core.CITATION_SUPPORT_RELATIONS
    _edge(conn, "n_deriv_cur", "n_wrong_rel", outside)
    _check(env, {"n_wrong_rel"}, monkeypatch)


def test_non_derivation_sources_do_not_cite_case_C(env, monkeypatch):
    _core, _s, _l, conn = env
    for i, stype in enumerate(("observation_factual", "question", "conjecture")):
        _node(conn, f"n_src_{i}", stype)
        _node(conn, f"n_tgt_{i}")
        _edge(conn, f"n_src_{i}", f"n_tgt_{i}", "derives_from")
    expected = {f"n_tgt_{i}" for i in range(3)} | {"n_src_0"}  # n_src_0 is itself an uncited observation
    _check(env, expected, monkeypatch)


def test_theory_cites_case_D(env, monkeypatch):
    _core, _s, _l, conn = env
    _node(conn, "n_theory", "theory")
    _node(conn, "n_cited_by_theory")
    _edge(conn, "n_theory", "n_cited_by_theory", "derives_from")
    _check(env, set(), monkeypatch)


def test_superseded_derivation_still_cites_case_E(env, monkeypatch):
    _core, _s, _l, conn = env
    _node(conn, "n_old_deriv", "derivation", current=0)
    _node(conn, "n_cited_by_old")
    _edge(conn, "n_old_deriv", "n_cited_by_old", "supported_by")
    _check(env, set(), monkeypatch)


def test_dangling_source_does_not_cite_case_F(env, monkeypatch):
    _core, _s, _l, conn = env
    _node(conn, "n_dangling_tgt")
    _dangling_edge(conn, "n_ghost_source", "n_dangling_tgt", "derives_from")
    _check(env, {"n_dangling_tgt"}, monkeypatch)


def test_prediction_pairing_exempts_case_G(env, monkeypatch):
    core, _s, _l, conn = env
    rel = sorted(core.PREDICTION_PAIRING_RELATIONS)[0]
    _node(conn, "n_pred", "prediction")
    _node(conn, "n_paired", "observation_predictive")
    _edge(conn, "n_pred", "n_paired", rel)
    _node(conn, "n_unpaired", "observation_predictive")
    _check(env, {"n_unpaired"}, monkeypatch)


def test_type_and_currency_scope_case_H(env, monkeypatch):
    _core, _s, _l, conn = env
    _node(conn, "n_factual")
    _node(conn, "n_predictive", "observation_predictive")
    _node(conn, "n_noncurrent_obs", current=0)
    for i, other in enumerate(("derivation", "theory", "question", "conjecture", "evidence")):
        _node(conn, f"n_other_{i}", other)
    _check(env, {"n_factual", "n_predictive"}, monkeypatch)


def test_ties_order_by_id_limit_and_floor_case_I(env, monkeypatch):
    _core, _s, _l, conn = env
    for i in range(20):
        _node(conn, f"n_tie_{i:02d}", imp=0.7)
    _node(conn, "n_top", imp=0.95)
    _node(conn, "n_below_a", imp=0.1)
    _node(conn, "n_below_b", imp=0.49)
    ids = _check_with_limit(env, monkeypatch)
    assert ids[0] == "n_top"
    assert ids[1:] == [f"n_tie_{i:02d}" for i in range(14)]
    assert len(ids) == 15
    assert "n_below_a" not in ids and "n_below_b" not in ids


def _check_with_limit(env, monkeypatch):
    """Case I: 22 uncited observations, floor 0.5 drops two, LIMIT 15 cuts to 15."""
    core, stats, lifecycle, conn = env
    conn.commit()
    monkeypatch.setattr(core, "_get_tier_threshold", lambda *_a, **_k: 0.5)
    old_ids = _old_reflect_ids(core, conn, 0.5)
    new_ids = _new_reflect_ids(lifecycle, monkeypatch)
    assert new_ids == old_ids
    # the count has no floor and no LIMIT: all 23 current uncited observations
    assert _new_count(stats) == _old_count(core, conn) == 23
    return new_ids


# ── 2. the plan cell (case J) ────────────────────────────────────────────────


def test_plan_has_no_list_subquery_and_probes_edges_by_target_case_J(env):
    core, _s, _l, conn = env
    assert not conn.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE 'sqlite_stat%'"
    ).fetchall(), "premise: fresh database, no ANALYZE ever run"

    rels = sorted(core.CITATION_SUPPORT_RELATIONS)
    cited_sql, cited_params = core.no_citing_derivation_sql("n.id")
    # The plan is read for the statement WITHOUT the prediction-pairing clause:
    # that separate helper (untouched by #5325) still carries an id-list
    # subquery of its own, which is a different clause and not under test here.
    stmt = f"""
        SELECT COUNT(*) as c FROM nodes n
        WHERE n.type IN ('observation_factual', 'observation_predictive')
          AND n.is_current = 1
          AND {cited_sql}
    """
    assert cited_params == tuple(rels)
    rows = conn.execute("EXPLAIN QUERY PLAN" + stmt, cited_params).fetchall()
    plan = [r["detail"] for r in rows]

    assert not any("LIST SUBQUERY" in line for line in plan), plan

    probes = [
        line for line in plan
        if line.lstrip().startswith("SEARCH e ") and " USING " in line and "INDEX" in line
    ]
    assert probes, f"no indexed SEARCH of the citing edge table in plan: {plan}"
    index_names = {re.search(r"INDEX (\w+)", line).group(1) for line in probes}
    first_cols = set()
    for name in index_names:
        cols = conn.execute(f"PRAGMA index_info({name})").fetchall()
        if cols:
            first_cols.add(cols[0]["name"])
    assert "target_id" in first_cols, (
        f"edges must be probed through an index led by target_id; got {index_names} "
        f"with first columns {first_cols}; plan: {plan}"
    )


# ── 3. the shape: one shared helper, called from both sites ──────────────────


def test_both_sites_use_the_shared_helper_and_not_the_id_list():
    for fname in ("engram_stats.py", "engram_lifecycle.py"):
        src = (SRC_ENGRAM / fname).read_text()
        assert "no_citing_derivation_sql(" in src, f"{fname} must call the shared helper"
        assert "SELECT id FROM nodes WHERE type IN ('derivation', 'theory')" not in src, (
            f"{fname} still carries the id-list subquery"
        )


def test_helper_is_not_null_unsafe_and_checks_its_column_argument(env):
    core, _s, _l, _c = env
    sql, params = core.no_citing_derivation_sql("n.id")
    assert "NOT EXISTS" in sql and "NOT IN" not in sql.upper().replace("NOT EXISTS", "")
    assert params == tuple(sorted(core.CITATION_SUPPORT_RELATIONS))
    with pytest.raises(ValueError):
        core.no_citing_derivation_sql("n.id; DROP TABLE nodes")
