"""Cells for #5453: recall says so when semantic search FAILED.

Two states are kept apart. NOT AVAILABLE (`is_available()` is false) is a setting: ranking and replies are as they
were. FAILED (available, asked for with a non-empty text, did not run to its end) falls back to keyword ranking and
says so in the reply. A search that ran and found nothing is neither.

No real embedding model is loaded: the stand-in of the S-3b cells sits below `EmbeddingManager._load_model`.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import logging
import re
import socket
import sqlite3
import sys

import pytest

from _owner_platform import requires_linux_owner
from test_engram_surface_hook_critical_warning import (
    PROJECT_ROOT, _context_of, _load_hook_module, _make_hook_input,
)
from test_in_turn_recall import (  # noqa: F401 -- _clean_stub_idf is an autouse fixture
    PAYLOAD, _clean_stub_idf, _daemon_result, _enable, _load_hook, _read_ledger, _stub_idf,
)
from test_s3b_embedding_reads_5438 import QUERY, SURFACE, EmbedEnv, standin

WORDS = "walrus lantern"
CLAIMS = ("walrus lantern harbor meadow", "walrus lantern orchard meadow")
SECRET = "zzsecretmarker"
NOTE = "failed; only keywords were searched"
HOOK_LINE = "\u26a0\ufe0f Semantic search failed for this prompt; only keywords were searched."
NO_MATCH = "xylophone vortex"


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
    assert "semantic_search" not in reply, reply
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


# ===================================================================================== NOT AVAILABLE: the base's text

_TIMES = (
    (re.compile(r'("(?:created_at|newest_ago|oldest_ago|created_ago|neighbor_created_at|neighbor_created_ago)": )"[^"]*"'), r'\1"T"'),
    (re.compile(r'("created_minutes_ago": )[0-9.eE+-]+'), r"\g<1>0"),
    (re.compile(r'("_surface_latency_ms": )\d+'), r"\g<1>0"),
)


_FIXTURE_ID = re.compile(r"\b([a-z]{2})_(\d{4})\b")
_LONG_FLOAT = re.compile(r"-?\d+\.\d{10,}(?:[eE][+-]?\d+)?")


def timeless(text: str) -> str:
    """The reply text with its times masked and every float of more than 9 decimals rounded to 9: the last digits
    come from SQLite's log() and Python's math, which can differ between platforms."""
    for pattern, repl in _TIMES:
        text = pattern.sub(repl, text)
    return _LONG_FLOAT.sub(lambda m: repr(round(float(m.group()), 9)), text)


PINNED_CALLS = {
    "surface": (SURFACE, {"query": WORDS}),
    "surface_no_match": (SURFACE, {"query": "xylophone vortex"}),
    "query": (QUERY, {"query": WORDS, "refresh_recall": False}),
    "query_debug": (QUERY, {"query": WORDS, "refresh_recall": False, "return_debug": True}),
}
# Replies of the base commit (119f60c5) on this fixture, times masked and floats rounded by `timeless`.
PINNED: dict = {
    "query": (
        '{"results": [{"id": "ob#0009", "confidence": 0.7, "summary": "walrus lantern harbor meadow"}, {"id":'
        ' "ob#0010", "confidence": 0.7, "summary": "walrus lantern orchard meadow"}], "query": "walrus lanter'
        'n", "total_matches": 2, "refresh_recall": false}'
    ),
    "query_debug": (
        '{"query": "walrus lantern", "results": [{"id": "ob#0009", "type": "observation_factual", "claim": "w'
        'alrus lantern harbor meadow", "created_at": "T", "evidence_id": "ev#0009", "quoted_text": "walrus la'
        'ntern harbor meadow", "interpretation": "Test interpretation.", "quote_type": "attributed_analysis",'
        ' "status": "active", "confidence": 0.7, "is_current": 1, "importance_base": 0.7, "importance_score":'
        ' 0.7, "recall_turn": 0, "recall_count": 0, "memory_status": "active", "utility_score": 0.0, "needs_t'
        'ightening": 0, "summary_missing": 1, "rank": -4.385346511, "match_type": "keyword", "composite_score'
        '": 0.818465575, "ranked": true, "neighbors": [{"relation": "cites", "direction": "outgoing", "neighb'
        'or_id": "ev#0009", "neighbor_type": "evidence", "neighbor_claim": null, "neighbor_confidence": null,'
        ' "neighbor_created_at": "T", "neighbor_created_ago": "T"}]}, {"id": "ob#0010", "type": "observation_'
        'factual", "claim": "walrus lantern orchard meadow", "created_at": "T", "evidence_id": "ev#0010", "qu'
        'oted_text": "walrus lantern orchard meadow", "interpretation": "Test interpretation.", "quote_type":'
        ' "attributed_analysis", "status": "active", "confidence": 0.7, "is_current": 1, "importance_base": 0'
        '.7, "importance_score": 0.7, "recall_turn": 0, "recall_count": 0, "memory_status": "active", "utilit'
        'y_score": 0.0, "needs_tightening": 0, "summary_missing": 1, "rank": -4.385346511, "match_type": "key'
        'word", "composite_score": 0.818465575, "ranked": true, "neighbors": [{"relation": "cites", "directio'
        'n": "outgoing", "neighbor_id": "ev#0010", "neighbor_type": "evidence", "neighbor_claim": null, "neig'
        'hbor_confidence": null, "neighbor_created_at": "T", "neighbor_created_ago": "T"}]}], "count": 2, "se'
        'arch_methods": {"keyword_matches": 2, "semantic_matches": 0, "semantic_available": false}, "message"'
        ': "Found 2 matching node(s).", "debug": {"extracted_keywords": [], "fts_query_string": "\\"walrus\\" \\'
        '"lantern\\"", "fts_candidate_count": 2, "semantic_candidate_count": 0, "fts_cap_applied": null, "embe'
        'd_query_used": "walrus lantern", "embed_query_overridden": false, "per_result": [{"id": "ob#0009", "'
        'match_type": "keyword", "bm25_raw": -4.385346511, "relevance_normalized": 0.814310927, "similarity":'
        ' null, "composite_score": 0.818465575, "utility_score": 0.0, "importance_score": 0.7, "importance_ba'
        'se": 0.7, "confidence": 0.7, "surprise_score": null, "recall_turn": 0, "util_amp": 1.0, "imp_amp": 1'
        '.005102041, "imp_norm_factor": 1.457725948}, {"id": "ob#0010", "match_type": "keyword", "bm25_raw": '
        '-4.385346511, "relevance_normalized": 0.814310927, "similarity": null, "composite_score": 0.81846557'
        '5, "utility_score": 0.0, "importance_score": 0.7, "importance_base": 0.7, "confidence": 0.7, "surpri'
        'se_score": null, "recall_turn": 0, "util_amp": 1.0, "imp_amp": 1.005102041, "imp_norm_factor": 1.457'
        '725948}], "snapshot_turn": 0}, "refresh_recall": false}'
    ),
    "surface": (
        '{"query": "walrus lantern", "match_count": 2, "type_counts": {"observation_factual": 2}, "special_no'
        'des": [], "top_claims": [{"id": "ob#0009", "type": "observation_factual", "claim": "walrus lantern h'
        'arbor meadow", "confidence": 0.7, "created_at": "T", "created_ago": "T", "created_minutes_ago": 0, "'
        'recall_summary": null, "recall_keywords": null, "signals": {"similarity": null, "importance_score": '
        '0.7, "utility": 0.0, "composite_score": 0.818465575, "match_type": "keyword", "recall_turn": 0, "ran'
        'ked": true}}, {"id": "ob#0010", "type": "observation_factual", "claim": "walrus lantern orchard mead'
        'ow", "confidence": 0.7, "created_at": "T", "created_ago": "T", "created_minutes_ago": 0, "recall_sum'
        'mary": null, "recall_keywords": null, "signals": {"similarity": null, "importance_score": 0.7, "util'
        'ity": 0.0, "composite_score": 0.818465575, "match_type": "keyword", "recall_turn": 0, "ranked": true'
        '}}], "age": {"current_turn": 0, "recall_turn_range": [0, 0], "wall_clock_range": {"newest_ago": "T",'
        ' "oldest_ago": "T"}, "not_recalled_recently": []}, "issues": {}, "matched_ids": ["ob#0009", "ob#0010'
        '"], "matched_meta": [{"id": "ob#0009", "type": "observation_factual", "recall_keywords": null, "crea'
        'ted_at": "T", "created_minutes_ago": 0, "signals": {"similarity": null, "importance_score": 0.7, "ut'
        'ility": 0.0, "composite_score": 0.818465575, "match_type": "keyword", "recall_turn": 0, "ranked": tr'
        'ue}}, {"id": "ob#0010", "type": "observation_factual", "recall_keywords": null, "created_at": "T", "'
        'created_minutes_ago": 0, "signals": {"similarity": null, "importance_score": 0.7, "utility": 0.0, "c'
        'omposite_score": 0.818465575, "match_type": "keyword", "recall_turn": 0, "ranked": true}}], "signals'
        '_present": ["importance_score", "utility", "composite_score", "match_type", "recall_turn", "ranked"]'
        ', "search_methods": {"keyword_matches": 2, "semantic_matches": 0, "semantic_available": false}, "hin'
        't": "Use engram_inspect(node_id) for full detail on a specific node, or engram_get_subgraph(node_id)'
        ' for full evidence chain."}'
    ),
    "surface_no_match": (
        '{"query": "xylophone vortex", "match_count": 0, "message": "No matching nodes found in the knowledge'
        ' graph."}'
    ),
}


@pytest.mark.parametrize("key", sorted(PINNED_CALLS))
def test_not_available_replies_equal_the_base_text_with_times_masked_and_floats_rounded(fresh, key):
    tool, payload = PINNED_CALLS[key]
    with mode(fresh, "not_available"):
        text = timeless(fresh.call(tool, json.dumps(payload)))
    # The pins write the fixture's ids with `#` for `_` (one to one), so none looks like a shipped node id.
    assert _FIXTURE_ID.sub(r"\1#\2", text) == PINNED[key]


# ===================================================================================== point 6: the field


SHAPES = {
    "surface": (SURFACE, {"query": WORDS}),
    "surface_no_match": (SURFACE, {"query": NO_MATCH}),
    "query_tiered": (QUERY, {"query": WORDS, "refresh_recall": False}),
    "query_tiered_empty": (QUERY, {"query": NO_MATCH, "refresh_recall": False}),
    "query_debug": (QUERY, {"query": WORDS, "refresh_recall": False, "return_debug": True}),
    "query_debug_empty": (QUERY, {"query": NO_MATCH, "refresh_recall": False, "return_debug": True}),
}


def _reply(env, shape: str, name: str, **extra) -> dict:
    tool, payload = SHAPES[shape]
    with mode(env, name):
        return json.loads(timeless(env.call(tool, json.dumps({**payload, **extra}))))


@pytest.mark.parametrize("name", FAILED_MODES)
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_a_failed_search_is_said_in_every_reply_shape_and_nothing_else_changes(env, shape, name):
    """The failed reply is the not-available reply plus the one field: same ranking, same texts, no reason code."""
    failed = _reply(env, shape, name)
    assert failed.pop("semantic_search", None) == NOTE, failed
    assert failed == _reply(env, shape, "not_available")


def test_the_note_is_the_one_constant_of_engram_core(env):
    assert env.core.SEMANTIC_SEARCH_FAILED_NOTE == NOTE


@pytest.mark.parametrize("name", ("works", "not_available"))
@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_no_field_when_the_search_ran_or_is_switched_off(env, shape, name):
    assert "semantic_search" not in _reply(env, shape, name)


# ===================================================================================== point 7: the owner path


def _both_paths(env, payload: dict, name: str):
    """-> (direct reply, owner reply), parsed, times masked."""
    replies = []
    for flag in (False, True):
        env.set_flag(flag)
        with env.owner() if flag else contextlib.nullcontext(), mode(env, name):
            replies.append(json.loads(timeless(env.call(SURFACE, json.dumps(payload)))))
    return replies


@requires_linux_owner
@pytest.mark.parametrize("payload", [{"query": WORDS}, {"query": NO_MATCH}, {"query": WORDS, "semantic": True}])
@pytest.mark.parametrize("name", ("embed_none", "embed_raises"))
def test_owner_path_says_the_search_failed_as_the_direct_path_does(fresh, name, payload):
    direct, owned = _both_paths(fresh, payload, name)
    assert owned.get("semantic_search") == NOTE, owned
    assert owned == direct


@requires_linux_owner
@pytest.mark.parametrize("name", ("works", "not_available"))
def test_owner_path_adds_no_field_when_nothing_failed(fresh, name):
    direct, owned = _both_paths(fresh, {"query": WORDS}, name)
    assert "semantic_search" not in owned and "semantic_search" not in direct, (direct, owned)
    assert set(fresh.hits) <= set(owned["matched_ids"]), owned


@requires_linux_owner
def test_owner_path_semantic_false_with_a_failing_embedder_has_no_field(fresh):
    payload = {"query": WORDS, "semantic": False, "include_query_embedding": True}
    direct, owned = _both_paths(fresh, payload, "embed_raises")
    assert "semantic_search" not in owned and "semantic_search" not in direct, (direct, owned)


@requires_linux_owner
def test_owner_path_a_search_that_fails_inside_the_owner_is_said(fresh, monkeypatch):
    """The vector arrives, the owner's search raises: the body itself says so."""
    def boom(*args, **kwargs):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(fresh.core._embedder, "cosine_similarity", boom)
    if fresh.core._sqlite_vec is not None:
        monkeypatch.setattr(fresh.core._sqlite_vec, "serialize_float32", boom)
    fresh.set_flag(True)
    with fresh.owner():
        reply = ask(fresh, SURFACE)
    assert reply.get("semantic_search") == NOTE, reply
    assert reply["search_methods"]["semantic_available"] is False, reply


@requires_linux_owner
def test_owner_path_a_refused_request_is_returned_unchanged(fresh, monkeypatch):
    def refused(payload_json):
        raise ValueError("body failed")

    monkeypatch.setattr(sys.modules["engram_tool_reads"], "engram_surface", refused)
    fresh.set_flag(True)
    with fresh.owner(), mode(fresh, "embed_none"):
        reply = ask(fresh, SURFACE)
    assert reply["status"] == "rejected", reply
    assert "semantic_search" not in reply, reply


@requires_linux_owner
@pytest.mark.parametrize("answer", ['{"error": "a body error"}', "not json"])
def test_owner_path_an_answer_that_is_not_the_surface_reply_is_returned_unchanged(fresh, monkeypatch, answer):
    monkeypatch.setattr(sys.modules["engram_tool_reads"], "engram_surface", lambda payload_json: answer)
    fresh.set_flag(True)
    with fresh.owner(), mode(fresh, "embed_none"):
        text = fresh.call(SURFACE, json.dumps({"query": WORDS}))
    assert text == answer


# ===================================================================================== point 8: hook and daemon


def _hook_context(tmp_path, monkeypatch, daemon_result, fallback=None) -> str:
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    hook = _load_hook_module(str(tmp_path))
    if daemon_result is None:
        monkeypatch.setattr(hook, "query_fts_fallback", lambda *a, **k: fallback)
        monkeypatch.setattr(hook, "_spawn_daemon_relaunch", lambda script: None)
        monkeypatch.setattr(hook, "query_daemon", lambda *a, **k: None)
    else:
        monkeypatch.setattr(hook, "query_daemon", lambda *a, **k: daemon_result)
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(_make_hook_input("walrus lantern question")))
    monkeypatch.setattr(sys, "stdout", out)
    with contextlib.suppress(SystemExit):
        hook.main()
    monkeypatch.undo()
    return _context_of(out.getvalue()) if out.getvalue().strip() not in ("", "{}") else ""


def _zero_matches(**extra):
    return {"query": "q", "match_count": 0, "message": "No matching nodes found in the knowledge graph.", **extra}


@pytest.mark.usefixtures("isolate_hook_loads")
@pytest.mark.parametrize("result", [
    _zero_matches(semantic_search=NOTE),
    {"match_count": 1, "matched_ids": ["x"], "semantic_search": NOTE},
], ids=["zero_matches", "with_matches"])
def test_hook_says_the_search_failed(tmp_path, monkeypatch, result):
    assert HOOK_LINE in _hook_context(tmp_path, monkeypatch, result).splitlines()


@pytest.mark.usefixtures("isolate_hook_loads")
def test_hook_says_nothing_without_the_field(tmp_path, monkeypatch):
    assert "Semantic search failed" not in _hook_context(tmp_path, monkeypatch, _zero_matches())


@pytest.mark.usefixtures("isolate_hook_loads")
def test_hook_says_nothing_when_the_daemon_did_not_answer(tmp_path, monkeypatch):
    context = _hook_context(tmp_path, monkeypatch, None, fallback=_zero_matches(semantic_search=NOTE))
    assert "Semantic search failed" not in context


def test_the_daemon_passes_the_field_on(env, tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    path = PROJECT_ROOT / "src" / "engram" / "hooks" / "claude" / "engram-surface-daemon.py"
    spec = importlib.util.spec_from_file_location("surface_daemon_5453", path)
    daemon = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(daemon)

    class Client:
        def call(self, tool, args):
            return json.loads(env.call(tool, json.dumps(args)))

    monkeypatch.setattr(daemon, "_client", Client(), raising=False)
    here, there = socket.socketpair()
    with here, mode(env, "embed_none"):
        here.sendall((json.dumps({"query": WORDS}) + "\n").encode())
        daemon.handle_client(there, None)
        with here.makefile("r", encoding="utf-8") as fh:
            response = json.loads(fh.readline())
    assert response["result"]["semantic_search"] == NOTE, response


# ===================================================================================== recall during tool use

TOOL_TERMS = ["replay", "harness"]
PLAIN_HEADING = "[ENGRAM in-turn recall \u2014 novel terms: replay, harness]\n"
MARKED_HEADING = ("[ENGRAM in-turn recall \u2014 novel terms: replay, harness; "
                  "semantic search failed, only keywords were searched]\n")
TOOL_LINES = "  - [ob_1] `kw` \u2014 summary of ob_1\n  - [ob_2] `kw` \u2014 summary of ob_2"
TOOL_FOOTER = "\n  (ambient action-moment recall; engram_inspect(id) for detail)"


def _failed(ids_: list) -> dict:
    return {**_daemon_result(ids_), "semantic_search": NOTE}


def _in_turn(tmp_path, monkeypatch, daemon_reply, **kw):
    """One gate-passing fire on a fresh mind: (what it shows, its one ledger entry without the time)."""
    hook = _load_hook(str(tmp_path))
    _enable(hook, str(tmp_path))
    _stub_idf([TOOL_TERMS])
    monkeypatch.setattr(hook, "_query_recall_daemon", lambda q, top_k=5: daemon_reply)
    shown = hook.check_in_turn_recall("Bash replay harness run", PAYLOAD, **kw)
    (entry,) = _read_ledger(hook)
    entry.pop("ts")
    return shown, entry


def _entry(outcome: str, match_count: int, rendered: list) -> str:
    """The ledger line of a fire that says nothing about semantic search, as text (key order counts)."""
    return json.dumps({
        "session_id": "sess-1", "transcript_path": None, "tool_name": None, "novel_terms": TOOL_TERMS,
        "terms": TOOL_TERMS, "effective_min_idf": 0.0, "match_count": match_count, "rendered_ids": rendered,
        "skipped_recent": 0, "cooldown_seconds": 0, "outcome": outcome})


@pytest.mark.usefixtures("isolate_hook_loads")
def test_tool_recall_heading_says_the_search_failed(tmp_path, monkeypatch):
    shown, entry = _in_turn(tmp_path, monkeypatch, _failed(["ob_1", "ob_2"]))
    assert shown == MARKED_HEADING + TOOL_LINES + TOOL_FOOTER
    assert entry["semantic_search_failed"] is True and entry["outcome"] == "rendered"


@pytest.mark.usefixtures("isolate_hook_loads")
def test_tool_recall_records_a_failed_search_that_matched_nothing_and_shows_nothing(tmp_path, monkeypatch):
    shown, entry = _in_turn(tmp_path, monkeypatch, _failed([]))
    assert shown == ""
    assert entry["semantic_search_failed"] is True and entry["outcome"] == "no_matches"


@pytest.mark.usefixtures("isolate_hook_loads")
@pytest.mark.parametrize("daemon_reply, shown, outcome, match_count, rendered", [
    (_daemon_result(["ob_1", "ob_2"]), PLAIN_HEADING + TOOL_LINES + TOOL_FOOTER, "rendered", 2, ["ob_1", "ob_2"]),
    (_daemon_result([]), "", "no_matches", 0, []),
    (None, "", "no_matches", 0, []),
], ids=["rendered", "no-matches", "no-reply"])
def test_tool_recall_without_the_field_is_as_it_was(tmp_path, monkeypatch, daemon_reply, shown, outcome,
                                                    match_count, rendered):
    got_shown, entry = _in_turn(tmp_path, monkeypatch, daemon_reply)
    assert got_shown == shown
    assert json.dumps(entry) == _entry(outcome, match_count, rendered)


@pytest.mark.usefixtures("isolate_hook_loads")
@pytest.mark.parametrize("short_by, kept", [(0, ["ob_1", "ob_2"]), (1, ["ob_1"])], ids=["at-limit", "one-under"])
def test_tool_recall_budget_measures_the_marked_heading(tmp_path, monkeypatch, short_by, kept):
    limit = len(MARKED_HEADING + TOOL_LINES + TOOL_FOOTER) - short_by
    shown, entry = _in_turn(tmp_path, monkeypatch, _failed(["ob_1", "ob_2"]), max_chars=limit)
    assert len(shown) <= limit, shown
    assert shown.startswith(MARKED_HEADING)
    assert entry["rendered_ids"] == kept
