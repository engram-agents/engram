"""Contract tests for #5501: the automatic hints and the nightly review search every current note.

  T1  over the limit, a matching note below the floor is in the hints (keyword only; meaning only)
  T2  under the limit: ids, order and composite score are those of the code before the change
  T3  over the limit, with more matches than the keyword cap and the meaning overfetch: a note
      found the same way keeps its composite score, and two such notes keep their order
  T4  the same prompt twice gives the same hints
  T5  no hint row carries below_tier_floor; engram_query still does
  T6  reflect over the limit lists old notes and counts `queryable` as the checkpoint does;
      under the limit its report is unchanged
  T8  same-source review: sources with an observation at or above the floor come first, the rest
      follow and none is dropped; under the limit the order is that of the code before the change
  T7  an old memory.test config block is harmless and no tier_ab is returned

The PINNED_* values were recorded by running these fixtures on the code before the change
(commit 068a241bc). Meaning search is run on both backends: 384-wide vectors take the
sqlite-vec KNN path, 3-wide vectors the pure-Python loop.
"""

from __future__ import annotations

import atexit
import importlib
import json
import math
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402,F401
import engram_query  # noqa: E402

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_hints_no_floor_5501_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

_NOW = "2026-01-01T00:00:00"
QUERY = "lantern quartz harbor"


class _Embedder:
    """is_available()=True; every text embeds to the first axis of `width` dimensions."""

    def __init__(self, width):
        self.width = width

    def is_available(self):
        return True

    def embed(self, text, model_name):
        return [1.0] + [0.0] * (self.width - 1)

    @staticmethod
    def cosine_similarity(a, b):
        dot = sum(x * y for x, y in zip(a, b))
        na = sum(x * x for x in a) ** 0.5
        nb = sum(x * x for x in b) ** 0.5
        return 0.0 if na == 0 or nb == 0 else dot / (na * nb)


def _fresh(max_nodes, width=3, test_block=None):
    """A clean store with `tier2_max_nodes` in its config.json; return the modules."""
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    fresh_module(engram_query)
    core = sys.modules["engram_core"]
    qry = importlib.import_module("engram_query")
    core._configure_paths(TEST_DIR)
    core._ensure_data_dir()
    memory = {"decay_base": 1.014, "current_turn": 0, "tier2_max_nodes": max_nodes}
    if test_block is not None:
        memory["test"] = test_block
    Path(core.CONFIG_PATH).write_text(json.dumps({"memory": memory}), encoding="utf-8")
    core._embedder = _Embedder(width)
    return core, qry


def _vector(width, theta, side=1):
    """A unit vector at angle `theta` from the query axis, in the plane of axis `side`."""
    v = [0.0] * width
    v[0] = math.cos(theta)
    v[side] = math.sin(theta)
    return v


def _insert(core, conn, nid, claim, importance, *, ntype="observation_factual",
            theta=None, side=1, confidence=0.85, evidence_id=None, utility=0.0):
    vector = None if theta is None else _vector(core._embedder.width, theta, side)
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, is_current, status, confidence, "
        "importance_score, utility_score, quote_type, evidence_id, embedding, metadata) "
        "VALUES (?,?,?,?,1,NULL,?,?,?,?,?,?,?)",
        (nid, ntype, claim, _NOW, confidence, importance, utility, "hard_data", evidence_id,
         None if vector is None else json.dumps(vector), "{}"),
    )
    if vector is not None and len(vector) == 384 and core._VEC_BACKEND_AVAILABLE:
        conn.execute("INSERT INTO vec_nodes (node_id, embedding) VALUES (?, ?)",
                     (nid, core._sqlite_vec.serialize_float32(vector)))


WIDTHS = [3, pytest.param(384, id="vec", marks=pytest.mark.skipif(
    not engram_core._VEC_BACKEND_AVAILABLE, reason="sqlite-vec not loadable"))]


def _hints(qry, query=QUERY, semantic=True):
    return json.loads(qry._surface_impl(query=query, top_k=10, semantic=semantic))


def _rows(reply):
    """(id, composite score) of every hint, in the order the reply gives them."""
    return [(m["id"], m["signals"]["composite_score"]) for m in reply.get("matched_meta", [])]


def _assert_rows(got, pinned):
    assert [i for i, _ in got] == [i for i, _ in pinned]
    for (nid, score), (_, want) in zip(got, pinned):
        if want is None:
            assert score is None, nid
        else:
            assert score == pytest.approx(want, rel=1e-9), nid


# ── fixtures ────────────────────────────────────────────────────────────────

def _small_store(core):
    """Under the limit: keyword, meaning-only and special-type notes of mixed importance."""
    conn = core._get_db()
    _insert(core, conn, "n_key_a", "lantern quartz harbor lantern quartz", 4.0, theta=0.2)
    _insert(core, conn, "n_key_b", "lantern quartz harbor beacon at night", 0.3, theta=0.5)
    _insert(core, conn, "n_key_c", "quartz harbor ledger of the old port", 2.0, theta=0.9, side=2)
    _insert(core, conn, "n_key_d", "lantern festival by the river", 1.0, theta=1.0, utility=2.0)
    _insert(core, conn, "n_mean_a", "a lamp of clear crystal at the quay", 3.0, theta=0.3, side=2)
    _insert(core, conn, "n_mean_b", "ships come home after dark", 0.6, theta=0.7)
    _insert(core, conn, "n_def", "harbor lantern: the light at a port entrance", 1.5,
            ntype="definition", theta=0.4, confidence=None)
    for i in range(12):
        _insert(core, conn, f"n_other_{i:02d}", f"unrelated kitchen recipe number {i}", 1.0 + i / 10,
                theta=1.5, side=2)
    conn.commit()
    conn.close()


N_ABOVE = 400   # above the floor, besides the two anchors
N_BELOW = 1000  # below the floor
MAX_NODES_BIG = N_ABOVE + 2 + 50  # the 50 unrelated notes are above the floor too


def _big_store(core):
    """1402 notes match both ways: over the 150 keyword cap, the 900 keyword fetch and the
    300 meaning overfetch. The two anchors are the strongest matches by word and meaning."""
    conn = core._get_db()
    _insert(core, conn, "n_anchor_a", " ".join(["lantern quartz harbor"] * 4), 9.0, theta=0.05, side=2)
    _insert(core, conn, "n_anchor_b", " ".join(["lantern quartz harbor"] * 3), 6.0, theta=0.2, side=2)
    for i in range(N_ABOVE):
        _insert(core, conn, f"n_above_{i:04d}", f"lantern quartz harbor filler entry {i} with more words",
                2.0 + (i % 7) / 10, theta=0.9 + (i % 50) / 500)
    for i in range(N_BELOW):
        _insert(core, conn, f"n_below_{i:04d}", f"lantern quartz harbor old entry {i}",
                0.05 + (i % 9) / 100, theta=0.4 + (i % 100) / 500)
    for i in range(50):
        _insert(core, conn, f"n_unrelated_{i:02d}", f"kitchen recipe number {i}", 5.0, theta=1.5)
    conn.commit()
    conn.close()


# ── T1 ──────────────────────────────────────────────────────────────────────

def _floor_store(core, low_claim, low_theta):
    """Three notes above the floor (limit 3) and one matching note far below it."""
    conn = core._get_db()
    for i in range(3):
        _insert(core, conn, f"n_high_{i}", f"kitchen recipe number {i}", 5.0, theta=1.5, side=2)
    _insert(core, conn, "n_low", low_claim, 0.1, theta=low_theta)
    conn.commit()
    assert core._get_tier_threshold(conn, 2) > 0.1, "premise: the graph is over the limit"
    conn.close()


def test_t1_below_floor_note_is_a_hint_by_keyword_alone():
    core, qry = _fresh(max_nodes=3)
    _floor_store(core, "lantern quartz harbor ledger", low_theta=None)
    reply = _hints(qry, semantic=False)
    assert reply["matched_ids"] == ["n_low"], reply
    assert reply["matched_meta"][0]["signals"]["match_type"] == "keyword"


@pytest.mark.parametrize("width", WIDTHS)
def test_t1_below_floor_note_is_a_hint_by_meaning_alone(width):
    core, qry = _fresh(max_nodes=3, width=width)
    _floor_store(core, "a lamp of clear crystal at the quay", low_theta=0.2)
    reply = _hints(qry)
    assert reply["matched_ids"] == ["n_low"], reply
    assert reply["matched_meta"][0]["signals"]["match_type"] == "semantic"


# ── T2 ──────────────────────────────────────────────────────────────────────

_SMALL_ROWS = [
    ("n_key_a", 1.0666666666666667), ("n_mean_a", 1.003065), ("n_key_b", 1.005),
    ("n_mean_b", 0.772448), ("n_key_d", 0.6591659999999999), ("n_key_c", 0.6423200000000001),
    ("n_def", None),
]
PINNED_SMALL = {3: _SMALL_ROWS, 384: _SMALL_ROWS}


@pytest.mark.parametrize("width", WIDTHS)
def test_t2_under_the_limit_hints_are_those_of_the_old_code(width):
    core, qry = _fresh(max_nodes=10000, width=width)
    _small_store(core)
    _assert_rows(_rows(_hints(qry)), PINNED_SMALL[width])


# ── T3 ──────────────────────────────────────────────────────────────────────

_ANCHOR_SCORES = {"n_anchor_a": 1.0218132288474016, "n_anchor_b": 0.9953233200151509}
PINNED_ANCHORS = {3: _ANCHOR_SCORES, 384: _ANCHOR_SCORES}


@pytest.mark.parametrize("width", WIDTHS)
def test_t3_over_the_limit_a_note_found_the_same_way_keeps_score_and_order(width):
    core, qry = _fresh(max_nodes=MAX_NODES_BIG, width=width)
    _big_store(core)
    conn = core._get_db()
    assert core._get_tier_threshold(conn, 2) >= 2.0, "premise: the graph is over the limit"
    found = qry._search_nodes(conn, QUERY, return_debug=True)["debug"]
    assert found["fts_candidate_count"] == 900, "premise: more keyword matches than the fetch"
    assert found["semantic_candidate_count"] == 300, "premise: more meaning matches than the overfetch"
    conn.close()
    reply = _hints(qry)
    by_id = {m["id"]: m["signals"] for m in reply["matched_meta"]}
    anchors = [i for i in reply["matched_ids"] if i.startswith("n_anchor_")]
    assert anchors == ["n_anchor_a", "n_anchor_b"], reply["matched_ids"]
    for nid, want in PINNED_ANCHORS[width].items():
        assert by_id[nid]["match_type"] == "keyword", nid
        assert by_id[nid]["composite_score"] == pytest.approx(want, rel=1e-9), nid


# ── T4 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("width", WIDTHS)
def test_t4_the_same_prompt_twice_gives_the_same_hints(width):
    core, qry = _fresh(max_nodes=MAX_NODES_BIG, width=width)
    _big_store(core)
    first, second = _hints(qry), _hints(qry)
    assert _rows(first) == _rows(second)
    assert first["matched_ids"] == second["matched_ids"]


# ── T5 ──────────────────────────────────────────────────────────────────────

def test_t5_no_hint_carries_the_marker_and_engram_query_still_does():
    core, qry = _fresh(max_nodes=3)
    _floor_store(core, "lantern quartz harbor ledger", low_theta=0.2)
    reply = _hints(qry)
    assert "n_low" in reply["matched_ids"], reply
    assert "below_tier_floor" not in json.dumps(reply)
    conn = core._get_db()
    plain = qry._search_nodes(conn, QUERY)
    marked = qry._search_nodes(conn, QUERY, mark_below_tier_floor=True)
    conn.close()
    assert [n["id"] for n in plain["results"]] == ["n_low"]
    assert "below_tier_floor" not in plain["results"][0]
    assert marked["results"][0]["below_tier_floor"] is True
    asked = json.loads(qry._query_impl(query=QUERY, refresh_recall=False))
    assert asked["results"][0]["below_tier_floor"] is True, asked


# ── T6 ──────────────────────────────────────────────────────────────────────

def _reflect_store(core):
    """Old, weakly grounded and uncited notes under a heavier set of definitions."""
    conn = core._get_db()
    for i in range(8):
        _insert(core, conn, f"n_heavy_{i}", f"term {i}: a definition", 5.0, ntype="definition",
                confidence=None)
    _insert(core, conn, "n_old_dv", "an old weakly grounded conclusion", 0.1,
            ntype="derivation", confidence=0.3)
    _insert(core, conn, "n_old_ob", "an old observation nobody cites", 0.2)
    _insert(core, conn, "ev_old", "the one old source", 0.1, ntype="evidence", confidence=None)
    _insert(core, conn, "n_old_src_a", "first reading of one old source", 0.15, evidence_id="ev_old")
    _insert(core, conn, "n_old_src_b", "second reading of one old source", 0.12, evidence_id="ev_old")
    conn.commit()
    conn.close()


def _reflect_view(lifecycle_reply):
    """The parts of the reflect report the four scans and the counts fill."""
    return {
        "weakly_grounded": [w["id"] for w in lifecycle_reply.get("weakly_grounded", [])],
        "thin_support": [d["id"] for d in lifecycle_reply.get("thin_support_derivations", [])],
        "same_source": lifecycle_reply.get("same_source_review", []),
        "uncited": [u["id"] for u in lifecycle_reply.get("uncited_observations", [])],
        "queryable": lifecycle_reply["memory_tiers"]["tier2_queryable"],
        "total": lifecycle_reply["memory_tiers"]["tier3_total"],
    }


def _reflect(core):
    lifecycle = importlib.import_module("engram_lifecycle")
    return _reflect_view(json.loads(lifecycle._reflect_impl(5)))


PINNED_REFLECT = {
    "weakly_grounded": ["n_old_dv"],
    "thin_support": ["n_old_dv"],
    "same_source": [{"evidence_id": "ev_old", "observation_count": 2}],
    "uncited": ["n_old_ob", "n_old_src_a", "n_old_src_b"],
    "queryable": 12,
    "total": 13,
}


def test_t6_reflect_over_the_limit_lists_old_notes():
    core, _qry = _fresh(max_nodes=8)
    _reflect_store(core)
    conn = core._get_db()
    assert core._get_tier_threshold(conn, 2) > 0.2, "premise: the graph is over the limit"
    conn.close()
    view = _reflect(core)
    assert view["weakly_grounded"] == ["n_old_dv"], view
    assert view["thin_support"] == ["n_old_dv"], view
    assert view["same_source"] == [{"evidence_id": "ev_old", "observation_count": 2}], view
    assert view["uncited"] == ["n_old_ob", "n_old_src_a", "n_old_src_b"], view


def test_t6_reflect_queryable_count_is_the_checkpoints_over_the_limit():
    """One key, one meaning: reflect and the checkpoint count the same notes."""
    core, _qry = _fresh(max_nodes=8)
    _reflect_store(core)
    lifecycle = importlib.import_module("engram_lifecycle")
    reflected = _reflect(core)
    checkpoint = json.loads(lifecycle._checkpoint_internal("t", advance_turn=False))
    want = checkpoint["memory_tiers"]["tier2_queryable"]
    assert want == 8, "premise: the floor leaves four searchable notes out of the count"
    assert reflected["queryable"] == want, reflected


def test_t6_reflect_under_the_limit_is_unchanged():
    core, _qry = _fresh(max_nodes=10000)
    _reflect_store(core)
    assert _reflect(core) == PINNED_REFLECT


# ── T8 ──────────────────────────────────────────────────────────────────────

def _source(core, conn, ev, *importances):
    """One evidence node with an observation of each given importance."""
    _insert(core, conn, ev, f"source {ev}", 0.1, ntype="evidence", confidence=None)
    for i, importance in enumerate(importances):
        _insert(core, conn, f"n_{ev}_{i}", f"reading {i} of {ev}", importance, evidence_id=ev)


def _same_source_ids(monkeypatch):
    """(every evidence id of the review, in order; the ids the reply shows)."""
    lifecycle = importlib.import_module("engram_lifecycle")
    full = {}
    slim = lifecycle._slim_reflect_briefing

    def spy(report, *args, **kwargs):
        full.update(report)
        return slim(report, *args, **kwargs)

    monkeypatch.setattr(lifecycle, "_slim_reflect_briefing", spy)
    shown = json.loads(lifecycle._reflect_impl(5))["same_source_review"]
    if isinstance(shown, dict):
        shown = shown["shown"]
    return [r["evidence_id"] for r in full["same_source_review"]], [r["evidence_id"] for r in shown]


OLD_SOURCES = [f"src_{i:04d}" for i in range(12)]
RECENT_SOURCES = ["src_0100", "src_0101", "src_0102", "src_0103", "src_0104"]  # later ids than every old one


def _sources_over_the_limit(recent_importances):
    core, _qry = _fresh(max_nodes=20)
    conn = core._get_db()
    for i in range(20):
        _insert(core, conn, f"n_heavy_{i}", f"term {i}: a definition", 5.0, ntype="definition",
                confidence=None)
    for ev in OLD_SOURCES:
        _source(core, conn, ev, 0.1, 0.2)
    for ev in RECENT_SOURCES:
        _source(core, conn, ev, *recent_importances)
    conn.commit()
    assert core._get_tier_threshold(conn, 2) == 5.0, "premise: only the definitions reach the floor"
    conn.close()


@pytest.mark.parametrize("recent", [(6.0, 7.0), (6.0, 0.1), (5.0, 0.1)],
                         ids=["both-above", "one-above", "highest-at-the-floor"])
def test_t8_over_the_limit_sources_with_a_note_above_the_floor_come_first(monkeypatch, recent):
    _sources_over_the_limit(recent)
    every, shown = _same_source_ids(monkeypatch)
    assert shown == RECENT_SOURCES[: len(shown)] and shown, shown
    assert every == RECENT_SOURCES + OLD_SOURCES  # the old ones are still held, after the recent


def test_t8_over_the_limit_old_sources_stand_alone_when_no_recent_one_qualifies(monkeypatch):
    _sources_over_the_limit((0.15, 0.1))
    every, shown = _same_source_ids(monkeypatch)
    assert every == OLD_SOURCES + RECENT_SOURCES
    assert shown == OLD_SOURCES[: len(shown)] and shown, shown


# Recorded from the code before the change: plain string order, whatever the length of the id.
PINNED_SOURCE_ORDER = ["Src_3", "src_0001", "src_009", "src_10", "src_100", "src_1000", "src_11", "src_2",
                       "src_9", "src_99999", "src_a"]


def test_t8_under_the_limit_the_order_is_that_of_the_old_code(monkeypatch):
    core, _qry = _fresh(max_nodes=10000)
    conn = core._get_db()
    inserted = ["src_009", "src_100", "src_99999", "src_1000", "src_10", "src_2", "Src_3", "src_9", "src_11",
                "src_0001", "src_a"]
    for k, ev in enumerate(inserted):
        _source(core, conn, ev, 1.0 + k, 0.5 + k)
    conn.commit()
    conn.close()
    every, shown = _same_source_ids(monkeypatch)
    assert every == PINNED_SOURCE_ORDER
    assert shown == PINNED_SOURCE_ORDER[: len(shown)] and shown, shown


# ── T7 ──────────────────────────────────────────────────────────────────────

def test_t7_an_old_memory_test_block_is_harmless():
    core, qry = _fresh(max_nodes=3, test_block={"enabled": True, "tier2_max_nodes": 1})
    _floor_store(core, "lantern quartz harbor ledger", low_theta=0.2)
    reply = _hints(qry)
    assert "n_low" in reply["matched_ids"], reply
    assert "tier_ab" not in reply
    stats = importlib.import_module("engram_stats")
    diagnosed = json.loads(stats._diagnose_impl())
    assert "error" not in diagnosed, diagnosed
    summary = diagnosed["config_summary"]
    assert summary["tier2_max_nodes"] == 3
    assert not [k for k in summary if k.startswith("ab_test")], summary
    assert "error" not in json.loads(stats._stats_impl())
