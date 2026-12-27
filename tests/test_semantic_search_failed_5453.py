"""Cells for #5453: recall says so when semantic search FAILED.

Two states are kept apart. NOT AVAILABLE (`is_available()` is false) is a setting: ranking and replies are as they
were. FAILED (available, asked for with a non-empty text, did not run to its end) falls back to keyword ranking and
says so in the reply. A search that ran and found nothing is neither.

No real embedding model is loaded: the stand-in of the S-3b cells sits below `EmbeddingManager._load_model`.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import sys

import pytest

from test_s3b_embedding_reads_5438 import QUERY, SURFACE, EmbedEnv, standin

WORDS = "walrus lantern"
CLAIMS = ("walrus lantern harbor meadow", "walrus lantern orchard meadow")
SECRET = "zzsecretmarker"


class Env(EmbedEnv):
    """A scratch store with two nodes that match `WORDS` by keyword and by the stand-in's similarity."""

    def __init__(self):
        super().__init__(graph=False)
        self.hits = []
        for i, claim in enumerate(CLAIMS):
            reply = self.tool(
                "engram_add_observation", url=f"https://example.com/w{i}", title="Source", quoted_text=claim,
                interpretation="Test interpretation.", claim=claim, quote_type="attributed_analysis")
            self.hits.append(reply["observation_id"])
        self.embed_all()


@pytest.fixture(scope="module")
def env():
    e = Env()
    try:
        yield e
    finally:
        e.close()


@pytest.fixture
def fresh():
    """A store of the cell's own, for cells that change it or pin reply text."""
    e = Env()
    try:
        yield e
    finally:
        e.close()


# ===================================================================================== the ways it can go


class _BrokenVectorQuery:
    """A connection whose vector query (either path) raises something that is not an OperationalError."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if "embedding MATCH" in sql or "confidence, is_current, embedding," in sql:
            raise sqlite3.DatabaseError(f"broken vector query {SECRET}")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


FAILED_MODES = ("embed_none", "embed_raises", "query_raises")


@contextlib.contextmanager
def mode(env, name: str):
    with pytest.MonkeyPatch.context() as mp:
        if name == "embed_none":
            mp.setattr(env.core._embedder, "embed", lambda text, model: None)
        elif name == "embed_raises":
            def boom(text, model):
                raise RuntimeError(f"model broke {SECRET}")
            mp.setattr(env.core._embedder, "embed", boom)
        elif name == "query_raises":
            real = env.core._get_db
            mp.setattr(env.core, "_get_db", lambda: _BrokenVectorQuery(real()))
        elif name == "not_available":
            mp.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        else:
            assert name == "works", name
        yield


def ask(env, tool: str, query: str = WORDS, **extra) -> dict:
    if tool == QUERY:
        extra.setdefault("refresh_recall", False)
    return json.loads(env.call(tool, json.dumps({"query": query, **extra})))


def ids(tool: str, reply: dict) -> set:
    if tool == SURFACE:
        return set(reply.get("matched_ids", []))
    return {r["id"] for r in reply["results"]}


# ===================================================================================== points 1 to 3


@pytest.mark.parametrize("name", ("works", "not_available") + FAILED_MODES)
@pytest.mark.parametrize("tool", (SURFACE, QUERY))
def test_keyword_hits_are_answered_however_the_search_ends(env, tool, name):
    with mode(env, name):
        reply = ask(env, tool)
    assert set(env.hits) <= ids(tool, reply), reply
    assert SECRET not in json.dumps(reply)


@pytest.mark.parametrize("name", ("works", "not_available") + FAILED_MODES)
def test_surface_semantic_available_is_true_only_when_the_search_ran(env, name):
    with mode(env, name):
        reply = ask(env, SURFACE)
    assert reply["search_methods"]["semantic_available"] is (name == "works"), reply["search_methods"]


@pytest.mark.parametrize("name", FAILED_MODES)
def test_query_debug_semantic_available_is_false_when_the_search_failed(env, name):
    with mode(env, name):
        reply = ask(env, QUERY, return_debug=True)
    assert reply["search_methods"]["semantic_available"] is False, reply["search_methods"]


def _search(env, text=WORDS, **kw):
    conn = env.core._get_db()
    try:
        return env.core._semantic_search(conn, text, **kw)
    finally:
        conn.close()


def _reason_of(env, name, text):
    with mode(env, name):
        with pytest.raises(env.core.SemanticSearchNotRun) as info:
            _search(env, text, strict=True)
    assert isinstance(info.value, RuntimeError)
    assert SECRET not in str(info.value) and WORDS not in str(info.value)
    return info.value.reason


@pytest.mark.parametrize("name,text,reason", [
    ("not_available", WORDS, "embedder_unavailable"),
    ("works", "", "nothing_to_embed"),
    ("embed_none", WORDS, "no_query_vector"),
    ("embed_raises", WORDS, "search_failed"),
    ("query_raises", WORDS, "search_failed"),
])
def test_strict_raises_with_a_fixed_reason_and_default_answers_an_empty_list(env, name, text, reason):
    assert _reason_of(env, name, text) == reason
    with mode(env, name):
        assert _search(env, text) == []


def test_the_catch_all_still_logs_its_warning_in_strict_mode(env, caplog):
    with caplog.at_level(logging.WARNING), mode(env, "embed_raises"):
        with pytest.raises(env.core.SemanticSearchNotRun):
            _search(env, strict=True)
    assert "_semantic_search failed" in caplog.text


@pytest.mark.parametrize("strict", (False, True))
def test_lent_vector_errors_pass_through_in_both_modes(env, strict):
    with env.core.lend_vectors({}, env.model_name()):
        with pytest.raises(env.core.VectorNotLent):
            _search(env, strict=strict)
    with env.core.lend_vectors({WORDS: standin(WORDS)}, "another-model"):
        with pytest.raises(env.core.LentVectorError):
            _search(env, strict=strict)


def test_a_store_without_vectors_is_a_search_that_ran(fresh):
    conn = fresh.core._get_db()
    try:
        conn.execute("UPDATE nodes SET embedding=NULL")
        with contextlib.suppress(sqlite3.OperationalError):  # no vector table on this interpreter
            conn.execute("DELETE FROM vec_nodes")
        conn.commit()
    finally:
        conn.close()
    assert _search(fresh, strict=True) == []


# ===================================================================================== points 4 and 5


@pytest.mark.parametrize("tool", (SURFACE, QUERY))
def test_a_search_that_ran_and_found_nothing_still_drops_the_keyword_hits(env, tool, monkeypatch):
    far = standin("completely unrelated vocabulary elsewhere")
    monkeypatch.setattr(env.core._embedder, "embed", lambda text, model: far)
    assert _search(env, strict=True) == []
    reply = ask(env, tool)
    assert ids(tool, reply) == set(), reply
    if tool == SURFACE:
        assert reply["message"] == "No matching nodes found in the knowledge graph.", reply


def _surface_impl(env, **kw):
    return json.loads(env.srv._surface_impl(query=WORDS, **kw))


@pytest.mark.parametrize("name", ("works",) + FAILED_MODES)
def test_semantic_false_is_a_choice_and_is_unchanged(env, name):
    with mode(env, name):
        reply = _surface_impl(env, semantic=False)
    assert set(env.hits) <= set(reply["matched_ids"]), reply
    assert reply["search_methods"]["semantic_available"] is True, reply["search_methods"]
    assert "semantic_search" not in reply, reply


def test_an_explicit_empty_embed_query_answers_the_keyword_hits_and_no_field(env):
    reply = ask(env, SURFACE, embed_query="")
    assert set(env.hits) <= set(reply["matched_ids"]), reply
    assert reply["search_methods"]["semantic_available"] is False, reply
    assert "semantic_search" not in reply, reply


# ===================================================================================== NOT AVAILABLE: the base's bytes

_TIMES = (
    (re.compile(r'("(?:created_at|newest_ago|oldest_ago|created_ago|neighbor_created_at|neighbor_created_ago)": )"[^"]*"'), r'\1"T"'),
    (re.compile(r'("created_minutes_ago": )[0-9.eE+-]+'), r"\g<1>0"),
    (re.compile(r'("_surface_latency_ms": )\d+'), r"\g<1>0"),
)


def timeless(text: str) -> str:
    for pattern, repl in _TIMES:
        text = pattern.sub(repl, text)
    return text


PINNED_CALLS = {
    "surface": (SURFACE, {"query": WORDS}),
    "surface_no_match": (SURFACE, {"query": "xylophone vortex"}),
    "query": (QUERY, {"query": WORDS, "refresh_recall": False}),
    "query_debug": (QUERY, {"query": WORDS, "refresh_recall": False, "return_debug": True}),
}
# Replies of the base commit (119f60c5) on this fixture, times masked by `timeless`.
PINNED: dict = {
    "query": (
        '{"results": [{"id": "ob_0009", "confidence": 0.7, "summary": "walrus lantern harbor meadow"}, {"id":'
        ' "ob_0010", "confidence": 0.7, "summary": "walrus lantern orchard meadow"}], "query": "walrus lanter'
        'n", "total_matches": 2, "refresh_recall": false}'
    ),
    "query_debug": (
        '{"query": "walrus lantern", "results": [{"id": "ob_0009", "type": "observation_factual", "claim": "w'
        'alrus lantern harbor meadow", "created_at": "T", "evidence_id": "ev_0009", "quoted_text": "walrus la'
        'ntern harbor meadow", "interpretation": "Test interpretation.", "quote_type": "attributed_analysis",'
        ' "status": "active", "confidence": 0.7, "is_current": 1, "importance_base": 0.7, "importance_score":'
        ' 0.7, "recall_turn": 0, "recall_count": 0, "memory_status": "active", "utility_score": 0.0, "needs_t'
        'ightening": 0, "summary_missing": 1, "rank": -4.385346510532344, "match_type": "keyword", "composite'
        '_score": 0.8184655748339413, "ranked": true, "neighbors": [{"relation": "cites", "direction": "outgo'
        'ing", "neighbor_id": "ev_0009", "neighbor_type": "evidence", "neighbor_claim": null, "neighbor_confi'
        'dence": null, "neighbor_created_at": "T", "neighbor_created_ago": "T"}]}, {"id": "ob_0010", "type": '
        '"observation_factual", "claim": "walrus lantern orchard meadow", "created_at": "T", "evidence_id": "'
        'ev_0010", "quoted_text": "walrus lantern orchard meadow", "interpretation": "Test interpretation.", '
        '"quote_type": "attributed_analysis", "status": "active", "confidence": 0.7, "is_current": 1, "import'
        'ance_base": 0.7, "importance_score": 0.7, "recall_turn": 0, "recall_count": 0, "memory_status": "act'
        'ive", "utility_score": 0.0, "needs_tightening": 0, "summary_missing": 1, "rank": -4.385346510532344,'
        ' "match_type": "keyword", "composite_score": 0.8184655748339413, "ranked": true, "neighbors": [{"rel'
        'ation": "cites", "direction": "outgoing", "neighbor_id": "ev_0010", "neighbor_type": "evidence", "ne'
        'ighbor_claim": null, "neighbor_confidence": null, "neighbor_created_at": "T", "neighbor_created_ago"'
        ': "T"}]}], "count": 2, "search_methods": {"keyword_matches": 2, "semantic_matches": 0, "semantic_ava'
        'ilable": false}, "message": "Found 2 matching node(s).", "debug": {"extracted_keywords": [], "fts_qu'
        'ery_string": "\\"walrus\\" \\"lantern\\"", "fts_candidate_count": 2, "semantic_candidate_count": 0, "fts'
        '_cap_applied": null, "embed_query_used": "walrus lantern", "embed_query_overridden": false, "per_res'
        'ult": [{"id": "ob_0009", "match_type": "keyword", "bm25_raw": -4.385346510532344, "relevance_normali'
        'zed": 0.8143109272459518, "similarity": null, "composite_score": 0.8184655748339413, "utility_score"'
        ': 0.0, "importance_score": 0.7, "importance_base": 0.7, "confidence": 0.7, "surprise_score": null, "'
        'recall_turn": 0, "util_amp": 1.0, "imp_amp": 1.0051020408163265, "imp_norm_factor": 1.45772594752186'
        '58}, {"id": "ob_0010", "match_type": "keyword", "bm25_raw": -4.385346510532344, "relevance_normalize'
        'd": 0.8143109272459518, "similarity": null, "composite_score": 0.8184655748339413, "utility_score": '
        '0.0, "importance_score": 0.7, "importance_base": 0.7, "confidence": 0.7, "surprise_score": null, "re'
        'call_turn": 0, "util_amp": 1.0, "imp_amp": 1.0051020408163265, "imp_norm_factor": 1.4577259475218658'
        '}], "snapshot_turn": 0}, "refresh_recall": false}'
    ),
    "surface": (
        '{"query": "walrus lantern", "match_count": 2, "type_counts": {"observation_factual": 2}, "special_no'
        'des": [], "top_claims": [{"id": "ob_0009", "type": "observation_factual", "claim": "walrus lantern h'
        'arbor meadow", "confidence": 0.7, "created_at": "T", "created_ago": "T", "created_minutes_ago": 0, "'
        'recall_summary": null, "recall_keywords": null, "signals": {"similarity": null, "importance_score": '
        '0.7, "utility": 0.0, "composite_score": 0.8184655748339413, "match_type": "keyword", "recall_turn": '
        '0, "ranked": true}}, {"id": "ob_0010", "type": "observation_factual", "claim": "walrus lantern orcha'
        'rd meadow", "confidence": 0.7, "created_at": "T", "created_ago": "T", "created_minutes_ago": 0, "rec'
        'all_summary": null, "recall_keywords": null, "signals": {"similarity": null, "importance_score": 0.7'
        ', "utility": 0.0, "composite_score": 0.8184655748339413, "match_type": "keyword", "recall_turn": 0, '
        '"ranked": true}}], "age": {"current_turn": 0, "recall_turn_range": [0, 0], "wall_clock_range": {"new'
        'est_ago": "T", "oldest_ago": "T"}, "not_recalled_recently": []}, "issues": {}, "matched_ids": ["ob_0'
        '009", "ob_0010"], "matched_meta": [{"id": "ob_0009", "type": "observation_factual", "recall_keywords'
        '": null, "created_at": "T", "created_minutes_ago": 0, "signals": {"similarity": null, "importance_sc'
        'ore": 0.7, "utility": 0.0, "composite_score": 0.8184655748339413, "match_type": "keyword", "recall_t'
        'urn": 0, "ranked": true}}, {"id": "ob_0010", "type": "observation_factual", "recall_keywords": null,'
        ' "created_at": "T", "created_minutes_ago": 0, "signals": {"similarity": null, "importance_score": 0.'
        '7, "utility": 0.0, "composite_score": 0.8184655748339413, "match_type": "keyword", "recall_turn": 0,'
        ' "ranked": true}}], "signals_present": ["importance_score", "utility", "composite_score", "match_typ'
        'e", "recall_turn", "ranked"], "search_methods": {"keyword_matches": 2, "semantic_matches": 0, "seman'
        'tic_available": false}, "hint": "Use engram_inspect(node_id) for full detail on a specific node, or '
        'engram_get_subgraph(node_id) for full evidence chain."}'
    ),
    "surface_no_match": (
        '{"query": "xylophone vortex", "match_count": 0, "message": "No matching nodes found in the knowledge'
        ' graph."}'
    ),
}


@pytest.mark.parametrize("key", sorted(PINNED_CALLS))
def test_not_available_replies_are_byte_equal_to_the_base_commit(fresh, key):
    tool, payload = PINNED_CALLS[key]
    with mode(fresh, "not_available"):
        text = timeless(fresh.call(tool, json.dumps(payload)))
    assert text == PINNED[key]
