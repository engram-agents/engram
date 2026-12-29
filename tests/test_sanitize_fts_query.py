"""Tests for the _sanitize_fts_query rewrite (alpha #177 area 1).

Five tests covering the bi-gram OR-of-AND-pairs variant + fallback paths:

  1. Legacy path with conn=None — returns AND-of-quoted-tokens (unchanged).
  2. Bi-gram OR-of-AND-pairs with ≥2 keywords (`("k1" AND "k2") OR ...`).
  2b. Single-keyword case → bare quoted term, no AND-pair structure.
  3. Fallback when extract_keywords returns empty → legacy AND form.
  4. Fallback on engram_idf ImportError → legacy AND form.

Bi-gram structure locked 2026-05-18 PM after 7-variant harness comparison;
+0.061 MRR vs baseline. See PR #197 description for full empirical data.

Import-pattern contract (#948 wave C — R1):
    This file imports engram_core directly and contains no ``import server``.
    _sanitize_fts_query and _sanitize_fts_query_legacy are defined in
    engram_core; server.py wraps them via thin forwarding functions.
"""

from __future__ import annotations

import sqlite3
import string
import sys
import os
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from conftest import fresh_module  # noqa: E402

import engram_core  # noqa: E402 — must follow sys.path setup
import engram_query  # noqa: E402
from engram_core import _sanitize_fts_query, _sanitize_fts_query_legacy  # noqa: E402
from engram_idf import ensure_vocab_table  # noqa: E402


# ---------------------------------------------------------------------------
# Helper: minimal in-memory DB with FTS and vocab
# ---------------------------------------------------------------------------

def _make_minimal_db(docs: list[str]) -> sqlite3.Connection:
    """Build an in-memory DB with nodes table + FTS index + fts5vocab.

    Mirrors the pattern from test_engram_idf.py so tests are self-contained.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    conn.execute("""
        CREATE TABLE nodes (
            rowid       INTEGER PRIMARY KEY AUTOINCREMENT,
            id          TEXT NOT NULL,
            claim       TEXT,
            quoted_text TEXT,
            interpretation TEXT,
            is_current  INTEGER DEFAULT 1
        )
    """)

    conn.execute("""
        CREATE VIRTUAL TABLE nodes_fts USING fts5(
            claim, quoted_text, interpretation,
            content='nodes', content_rowid='rowid'
        )
    """)

    for i, claim in enumerate(docs):
        node_id = f"ob_{i:04d}"
        conn.execute(
            "INSERT INTO nodes (id, claim, is_current) VALUES (?, ?, 1)",
            (node_id, claim),
        )
        conn.execute(
            "INSERT INTO nodes_fts(rowid, claim, quoted_text, interpretation) "
            "VALUES (last_insert_rowid(), ?, NULL, NULL)",
            (claim,),
        )

    ensure_vocab_table(conn)
    conn.commit()
    return conn


# A small corpus where "formula" and "ranking" appear rarely (high IDF),
# while stopwords and common function words are plentiful.
_CORPUS = [
    "the recall ranking formula is used to score nodes",
    "confidence scores capture uncertainty in each claim",
    "evidence nodes anchor factual observations to sources",
    "axiom nodes encode foundational principles",
    "derivation nodes record logical inferences",
    "the graph maintains provenance for every edge",
    "retraction cascades fire when a node is superseded",
    "semantic similarity is computed using cosine distance",
    "embedding vectors are generated at insertion time",
    "the surface budget limits how many nodes are returned",
    "focus mode pins high-priority nodes into context",
    "lesson nodes encode experience-based reminders",
    "cornerstone nodes define long-term identity claims",
    "goals drive the direction of knowledge accumulation",
    "the honesty axiom requires provenance for every claim",
    "trust pool thresholds gate citation validity",
    "the drowsiness meter tracks context window utilization",
    "warm briefing summarizes relational context on wakeup",
    "compaction preserves focused nodes across resets",
    "auto-surface fires on each session prompt automatically",
    "structured memory differs from narrative identity",
    "epistemic identity requires provenance and retraction",
    "the fts index is rebuilt from the content table",
    "virtual table operations require sqlite fts5 extension",
    "idf scores reflect inverse document frequency",
    "stopwords filter common english tokens before scoring",
    "discourse markers capture conversational filler words",
    "keyword extraction returns the highest idf tokens",
    "the tokenizer preserves underscore separated node ids",
    "recall measurement benchmarks surface quality over time",
]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestSanitizeFtsQuery:
    def test_legacy_path_with_no_conn(self):
        """Spec test 1: conn=None falls through to legacy AND-of-quoted-tokens."""
        result = _sanitize_fts_query("the formula is great", conn=None)
        # Legacy behavior: every whitespace token quoted and AND-joined.
        assert result is not None
        # Each token should appear quoted in the output.
        assert '"the"' in result
        assert '"formula"' in result
        assert '"is"' in result
        assert '"great"' in result
        # Should be space-joined (AND semantics), not " OR "-joined.
        assert " OR " not in result

    def test_bigram_pairs_with_high_idf_prompt(self):
        """Spec test 2 (bi-gram variant): conn present + extract_keywords
        returns 2+ keywords → produces OR-of-AND-pairs structure.

        Bi-gram variant locked in 2026-05-18 PM after 7-variant harness
        comparison; +0.061 MRR vs baseline. Format is
        `("k1" AND "k2") OR ("k1" AND "k3") OR ...`.

        Patches extract_keywords to isolate the bi-gram structure logic from
        corpus IDF calibration (the 30-doc test fixture can't support
        production's min_idf=4.0; max achievable idf is log(30)=3.4).
        """
        conn = _make_minimal_db(_CORPUS)
        # Patch extract_keywords inside the server module to return known
        # keywords so the test exercises the bi-gram path deterministically.
        with patch("engram_idf.extract_keywords") as mock_extract:
            mock_extract.return_value = [
                ("formula", 4.52),
                ("ranking", 4.78),
                ("final", 4.26),
            ]
            result = _sanitize_fts_query("the formula and ranking are correct", conn=conn)
        assert result is not None, f"Expected non-None FTS query, got {result!r}"
        # Bi-gram structure: 3 keywords → C(3,2) = 3 pairs OR-joined
        # Expected shape: '("formula" AND "ranking") OR ("formula" AND "final") OR ("ranking" AND "final")'
        assert " OR " in result, f"Expected OR-joined pairs, got: {result!r}"
        assert " AND " in result, f"Expected AND-pairs, got: {result!r}"
        # Each pair should be paren-wrapped.
        import re as _re
        pair_matches = _re.findall(r"\(\"[^\"]+\"\s+AND\s+\"[^\"]+\"\)", result)
        assert len(pair_matches) == 3, (
            f"Expected exactly 3 AND-pairs from 3 keywords, got {len(pair_matches)}: {result!r}"
        )
        # All 3 keywords should appear at least once.
        tokens_in_result = _re.findall(r'"([^"]+)"', result)
        for kw in ("formula", "ranking", "final"):
            assert kw in tokens_in_result, f"Expected {kw!r} in result: {result!r}"

    def test_bigram_single_keyword_returns_bare_term(self):
        """Spec test 2b: when only one keyword survives IDF filter, the
        bi-gram path returns a single quoted term (no AND-pair structure)."""
        conn = _make_minimal_db(_CORPUS)
        with patch("engram_idf.extract_keywords") as mock_extract:
            mock_extract.return_value = [("formula", 4.52)]
            result = _sanitize_fts_query("some prompt with one keyword", conn=conn)
        assert result == '"formula"', f"Expected bare quoted term, got: {result!r}"

    def test_fallback_when_no_high_idf_tokens(self):
        """Spec test 3: if extract_keywords returns empty, fallback to legacy."""
        # The passed text is "great beautiful ok thanks please" — every token
        # is in DISCOURSE_MARKERS or STANDARD_STOPWORDS, so they all get
        # filtered at the stopword stage BEFORE any IDF lookup happens.
        # extract_keywords returns [] for the stopword reason; the IDF check
        # is never reached for any token in this query. (Defense-in-depth
        # note: the 30-doc test corpus also caps achievable IDF at
        # log(30) ≈ 3.40 < min_idf=4.0, so even non-stopword tokens couldn't
        # clear the threshold here — but that's a backstop, not what fires.)
        conn = _make_minimal_db(_CORPUS)
        result = _sanitize_fts_query("great beautiful ok thanks please", conn=conn)
        # Legacy fallback: returns AND-of-quoted-tokens (all tokens quoted, space-joined).
        assert result is not None
        assert " OR " not in result, (
            f"Expected legacy AND fallback, not OR-match; got: {result!r}"
        )
        # The tokens should still be quoted individually (legacy behavior).
        assert '"great"' in result

    def test_fallback_on_import_error(self):
        """Spec test 4: if engram_idf raises (import error or runtime error), fallback to legacy.

        The function's except-Exception catch covers both ImportError and any
        runtime failure from extract_keywords. We simulate the failure by patching
        extract_keywords to raise ImportError — the except block must return the
        legacy form.
        """
        conn = _make_minimal_db(_CORPUS)
        # Patch engram_idf.extract_keywords to raise ImportError.
        # The except Exception block in _sanitize_fts_query catches this and
        # falls back to _sanitize_fts_query_legacy.
        with patch("engram_idf.extract_keywords", side_effect=ImportError("mocked import failure")):
            result = _sanitize_fts_query("the formula and ranking", conn=conn)

        # Should have fallen back to legacy form (no OR, tokens quoted).
        assert result is not None
        assert " OR " not in result, (
            f"Expected legacy fallback on ImportError, got: {result!r}"
        )


# ---------------------------------------------------------------------------
# The keyword fallback: each word once, and a ceiling (part of #5477)
# ---------------------------------------------------------------------------


def _old_expression(text: str) -> str:
    """The fallback as it was: every token quoted, repeats kept."""
    cleaned = (t.replace('"', '') for t in text.split())
    return ' '.join(f'"{c}"' for c in cleaned if c)


def _distinct_words(n: int) -> str:
    return " ".join(f"w{i:05d}" for i in range(n))


def _rowids(conn: sqlite3.Connection, expr: str) -> set[int]:
    return {r[0] for r in conn.execute(
        "SELECT rowid FROM nodes_fts WHERE nodes_fts MATCH ?", (expr,))}


class TestFallbackEachWordOnce:
    def test_repeats_give_each_word_once_in_first_seen_order(self):
        result = _sanitize_fts_query_legacy("zeta alpha mu beta " * 200)
        assert result == '"zeta" "alpha" "mu" "beta"'

    @pytest.mark.parametrize("text, expected", [
        ("Word word, (word) WORD", '"Word"'),
        ("word, Word", '"word,"'),
        ('say"so SaySo', '"sayso"'),
        ("a-b a.b", '"a-b" "a.b"'),
        ("... -- x", '"..." "x"'),
    ])
    def test_key_rule(self, text, expected):
        assert _sanitize_fts_query_legacy(text) == expected

    def test_finds_the_same_rows_as_every_token_did(self):
        conn = _make_minimal_db(_CORPUS + [
            "Recall, RECALL (recall): the a-b and a.b tokens",
        ])
        texts = [
            "the the THE recall, recall (recall) Recall",
            "Provenance provenance, PROVENANCE. claim claim",
            "nodes Nodes NODES (nodes) encode encode",
            "a-b a-b A-B a.b recall recall",
            "recall ... -- ... recall --",
            "the formula formula zebra zebra",
        ]
        found_any = False
        for text in texts:
            new = _sanitize_fts_query_legacy(text)
            assert new != _old_expression(text), text
            expected = _rowids(conn, _old_expression(text))
            assert _rowids(conn, new) == expected, text
            found_any = found_any or bool(expected)
        assert found_any

    def test_ceiling_counts_distinct_words(self):
        assert engram_core.FTS_FALLBACK_MAX_TERMS == 2000
        at_ceiling = _sanitize_fts_query_legacy(_distinct_words(2000))
        assert at_ceiling is not None
        assert len(at_ceiling.split()) == 2000
        assert _sanitize_fts_query_legacy(_distinct_words(2001)) is None
        many_tokens = " ".join(f"w{i % 10}" for i in range(2001))
        result = _sanitize_fts_query_legacy(many_tokens)
        assert result is not None
        assert len(result.split()) == 10

    def test_no_repeats_is_the_exact_old_string(self):
        text = 'the  Formula, is\n"great" (x) ...'
        assert _sanitize_fts_query_legacy(text) == '"the" "Formula," "is" "great" "(x)" "..."'
        assert _sanitize_fts_query_legacy("") is None
        assert _sanitize_fts_query_legacy('"" """') is None

    def test_no_distinctive_keyword_gives_the_deduplicated_form(self):
        conn = _make_minimal_db(_CORPUS)
        result = _sanitize_fts_query("great great GREAT ok ok", conn=conn)
        assert result == '"great" "ok"'

    def test_distinctive_keywords_are_not_subject_to_the_ceiling(self):
        conn = _make_minimal_db(_CORPUS)
        with patch("engram_idf.extract_keywords") as mock_extract:
            mock_extract.return_value = [("formula", 4.52), ("ranking", 4.78)]
            result = _sanitize_fts_query(_distinct_words(3000), conn=conn)
        assert result == '("formula" AND "ranking")'


# The named non-ASCII marks that are stripped from a word's ends beside
# string.punctuation: curly and angle quotes, dashes, ellipsis, bullet, the
# inverted ! and ?.
_NAMED_MARKS = (
    "\u201c\u201d\u201e\u2018\u2019\u201a\u00ab\u00bb\u2039\u203a"
    "\u2013\u2014\u2026\u2022\u00a1\u00bf"
)

_GEORGIAN = "\u10e5\u10d0\u10e0\u10d7\u10e3\u10da\u10d8"

# Pairs that a careless key would call equal and FTS5 unicode61 may not: through
# Python's case methods, or, for the fullwidth pair, through compatibility folding.
_CASE_PAIRS = [
    (_GEORGIAN, _GEORGIAN.upper()),
    ("\u13a0", "\uab70"),
    ("\u13a1", "\uab71"),
    ("\u052f", "\u052e"),
    ("stra\u00dfe", "STRASSE"),
    ("\uff21\uff22", "AB"),
    ("x\u052f", "x\u052e"),
]


def _lower_everything_expression(text: str) -> str:
    """The fallback with lower() as the key of every word."""
    terms: dict[str, str] = {}
    for token in text.split():
        terms.setdefault(token.lower(), f'"{token}"')
    return " ".join(terms.values())


class TestFallbackWordKey:
    @pytest.mark.parametrize("text, expected", [
        ("\u201cword\u201d word\u2026 \u2014word Word word", '"\u201cword\u201d"'),
        ("\u201cWord\u201d word", '"\u201cWord\u201d"'),
        ("\u00bfWord? \u2022word", '"\u00bfWord?"'),
        ("\u00dcber \u00fcber", '"\u00dcber" "\u00fcber"'),
        ("word\U0001f642 word", '"word\U0001f642" "word"'),
    ])
    def test_key_rule_beyond_ascii(self, text, expected):
        assert _sanitize_fts_query_legacy(text) == expected

    def test_case_variants_find_the_same_rows_as_every_token_did(self):
        docs = []
        for first, second in _CASE_PAIRS:
            docs += [first, second, f"{first} {second}"]
        conn = _make_minimal_db(docs)

        georgian = " ".join(_CASE_PAIRS[0])
        every_token = _rowids(conn, _old_expression(georgian))
        assert every_token
        assert _rowids(conn, _lower_everything_expression(georgian)) != every_token, (
            "this SQLite folds the Georgian pair, so the cell proves nothing")

        for first, second in _CASE_PAIRS:
            text = f"{first} {second}"
            expected = _rowids(conn, _old_expression(text))
            assert expected, ascii(text)
            assert _rowids(conn, _sanitize_fts_query_legacy(text)) == expected, ascii(text)

    def test_every_stripped_character_is_a_separator_for_fts5(self):
        chars = engram_core.FTS_WORD_EDGE_CHARS
        assert set(chars) == set(string.punctuation) | set(_NAMED_MARKS)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        conn.executemany("INSERT INTO t(x) VALUES (?)", [(f"a{c}b",) for c in chars])
        conn.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')")
        terms = [r[0] for r in conn.execute("SELECT term FROM v")]
        assert set(terms) == {"a", "b"}
        assert len(terms) == 2 * len(chars)


# ---------------------------------------------------------------------------
# Both callers, with a text over the ceiling: no keyword search, an answer
# ---------------------------------------------------------------------------

_OVER_CEILING = "zorblax " + _distinct_words(2000)


class _AvailableEmbedder:
    def is_available(self):
        return True


def _caller_db(tmp_path, monkeypatch):
    """A fresh module family on a full-schema DB with one node, the semantic
    search stubbed to return that node, and every SQL statement recorded."""
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    qry = fresh_module(engram_query)
    core = qry.core
    core._configure_paths(tmp_path)
    core._ensure_data_dir()
    conn = core._get_db()
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, is_current, "
        "confidence, importance_score, quote_type, metadata) "
        "VALUES ('node_a', 'observation_factual', 'zorblax lantern', "
        "'2026-01-01T00:00:00', 1, 0.85, 1.0, 'hard_data', '{}')")
    conn.commit()
    core._embedder = _AvailableEmbedder()
    core._semantic_search = lambda *a, **k: [{
        "id": "node_a", "type": "observation_factual", "claim": "zorblax lantern",
        "confidence": 0.85, "similarity": 0.9,
    }]
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    return core, qry, conn, seen


def _fts_statements(seen: list[str]) -> list[str]:
    return [s for s in seen if "nodes_fts MATCH" in s]


class TestFallbackCallersOverCeiling:
    def test_search_nodes_answers_without_the_keyword_statement(self, tmp_path, monkeypatch):
        _, qry, conn, seen = _caller_db(tmp_path, monkeypatch)
        try:
            qry._search_nodes(conn, "zorblax")
            assert _fts_statements(seen), "the spy does not see the keyword statement"
            seen.clear()
            result = qry._search_nodes(conn, _OVER_CEILING)
            assert _fts_statements(seen) == []
            assert [n["id"] for n in result["results"]] == ["node_a"]
            assert result["keyword_matches"] == 0
        finally:
            conn.close()

    def test_similar_existing_answers_without_the_keyword_statement(self, tmp_path, monkeypatch):
        core, _, conn, seen = _caller_db(tmp_path, monkeypatch)
        kinds = {"observation_factual"}
        try:
            core._similar_existing_matches(conn, "zorblax", probe_vector=[1.0], type_filter=kinds)
            assert _fts_statements(seen), "the spy does not see the keyword statement"
            seen.clear()
            matches = core._similar_existing_matches(
                conn, _OVER_CEILING, probe_vector=[1.0], type_filter=kinds)
            assert _fts_statements(seen) == []
            assert [(m["id"], m["match_type"]) for m in matches] == [("node_a", "semantic")]
        finally:
            conn.close()
