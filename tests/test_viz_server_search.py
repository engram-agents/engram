"""Tests for viz.server /api/search endpoint and viz.data.graph's
search_nodes helper (engram-alpha#2555 PR A retarget -- was viz_server).

Covers:
1. search_nodes returns a dict with 'results' and 'query' keys on success.
2. search_nodes returns the nodes whose claim holds every word of the query.
3. search_nodes returns empty results (not an error) when nothing matches.
4. search_nodes returns an error key when the DB doesn't exist.
5. search_nodes returns an error key when query is empty.
6. /api/search HTTP route returns 200 + valid JSON with expected shape.
7. /api/search with missing q param returns error.
8. /api/search with unknown agent returns error.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

sys.path.append(str(Path(__file__).resolve().parent.parent / "src" / "engram"))
sys.path.append(str(Path(__file__).resolve().parent))

from viz import agents as viz_agents
from viz import server as viz_server
from viz.data import graph as viz_graph_data
import viz_snapshot_fixtures as fx


_TS = "2026-05-01T00:00:00Z"


def _search_rows() -> list:
    """A handful of nodes for the search tests (published as an own view through the real writer)."""
    def node(i, t, claim, conf, status, cur):
        return {"id": i, "type": t, "claim": claim, "created_at": _TS, "confidence": conf,
                "status": status or "active", "is_current": cur}
    return [
        node("ob_001", "observation_factual", "calibration matters for epistemic integrity", 0.85, None, 1),
        node("dv_001", "derivation",          "uncertainty propagates through derivation chains", 0.75, None, 1),
        node("ls_001", "lesson",              "always verify before claiming success", 0.90, None, 1),
        node("gl_001", "goal",                "develop genuine epistemic humility", None, "open", 1),
        # Retracted: must not appear
        node("ob_ret", "observation_factual", "calibration error in retracted node", 0.99, "retracted", 1),
        # Not current: must not appear
        node("ob_old", "observation_factual", "calibration old node", 0.40, None, 0),
    ]


class TestSearchNodesDirect(unittest.TestCase):
    """Unit tests for the search_nodes() Python function."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="engram_search_test_")
        self.snap = fx.open_own_snapshot(Path(self.tmpdir), _search_rows())

    def tearDown(self):
        import shutil
        self.snap.close()
        self.snap.store.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_returns_results_and_query_keys(self):
        result = viz_graph_data.search_nodes(self.snap, "calibration")
        self.assertIn("results", result)
        self.assertIn("query", result)
        self.assertNotIn("error", result)

    def test_query_is_echoed_back(self):
        result = viz_graph_data.search_nodes(self.snap, "calibration")
        self.assertEqual(result["query"], "calibration")

    def test_one_word_returns_matching_nodes(self):
        result = viz_graph_data.search_nodes(self.snap, "calibration")
        ids = [r["id"] for r in result["results"]]
        # ob_001 contains "calibration" — must be in results
        self.assertIn("ob_001", ids, f"Expected ob_001 in results: {ids}")

    def test_retracted_nodes_excluded(self):
        """ob_ret is retracted — must not appear even though its claim matches."""
        result = viz_graph_data.search_nodes(self.snap, "calibration")
        ids = [r["id"] for r in result["results"]]
        self.assertNotIn("ob_ret", ids, "Retracted node must not appear in search results")

    def test_non_current_nodes_excluded(self):
        """ob_old is not current — must not appear."""
        result = viz_graph_data.search_nodes(self.snap, "calibration")
        ids = [r["id"] for r in result["results"]]
        self.assertNotIn("ob_old", ids, "Non-current node must not appear in search results")

    def test_result_shape_has_required_fields(self):
        result = viz_graph_data.search_nodes(self.snap, "calibration")
        self.assertGreater(len(result["results"]), 0)
        for r in result["results"]:
            for field in ("id", "type", "claim"):
                self.assertIn(field, r, f"Result missing field '{field}': {r}")

    def test_no_match_returns_empty_results_not_error(self):
        result = viz_graph_data.search_nodes(self.snap, "xyzzy_no_such_term_zyxyz")
        self.assertNotIn("error", result)
        self.assertEqual(result["results"], [])

    def test_empty_query_returns_error(self):
        result = viz_graph_data.search_nodes(self.snap, "")
        self.assertIn("error", result)

    def test_a_query_of_signs_only_finds_nothing(self):
        result = viz_graph_data.search_nodes(self.snap, "!@#$")
        self.assertEqual(result, {"results": [], "query": "!@#$"})


class TestSearchNodesWords(unittest.TestCase):
    """Every word must be in the claim, in any order; a word is searched as typed (#5447)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="engram_search_words_test_")
        rows = [
            {"id": i, "type": "observation_factual", "claim": claim, "created_at": ts, "confidence": 0.9,
             "status": "active", "is_current": 1}
            for i, claim, ts in [
                ("ob_apart", "the merge of a scratch folder", "2026-05-01T00:00:00Z"),
                ("ob_phrase", "a scratch merge", "2026-05-02T00:00:00Z"),
                ("ob_newest", "Merge into the SCRATCH store", "2026-05-03T00:00:00Z"),
                ("ob_one", "a merge only", "2026-05-04T00:00:00Z"),
                ("ob_under", "the content_hash is stored", "2026-05-01T00:00:00Z"),
                ("ob_nounder", "the contentXhash and contenthash", "2026-05-01T00:00:00Z"),
                ("ob_percent", "about 40% of them", "2026-05-01T00:00:00Z"),
                ("ob_backslash", "a path C:\\temp on disk", "2026-05-01T00:00:00Z"),
                ("ob_noclaim", None, "2026-05-05T00:00:00Z"),
            ]
        ]
        self.snap = fx.open_own_snapshot(Path(self.tmpdir), rows)

    def tearDown(self):
        import shutil
        self.snap.close()
        self.snap.store.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _ids(self, query, **kw):
        result = viz_graph_data.search_nodes(self.snap, query, **kw)
        self.assertEqual(set(result), {"results", "query"}, result)
        return [r["id"] for r in result["results"]]

    def test_a_published_view_has_no_text_index(self):
        """Why the search is a scan. If a view ever carries the index, search_nodes can use it."""
        names = {r[0] for r in self.snap.conn.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn("nodes_fts", names)

    def test_words_apart_and_in_any_order(self):
        self.assertEqual(self._ids("merge scratch"), ["ob_newest", "ob_phrase", "ob_apart"])

    def test_every_word_counts_not_only_the_first_two(self):
        self.assertEqual(self._ids("merge scratch folder"), ["ob_apart"])
        self.assertEqual(self._ids("merge scratch nowhere"), [])

    def test_any_white_space_parts_the_words(self):
        self.assertEqual(self._ids("folder\tmerge\u00a0scratch"), ["ob_apart"])

    def test_a_repeated_word_is_looked_up_once(self):
        seen = []
        self.snap.conn.set_trace_callback(seen.append)
        try:
            self._ids("merge " * 50)
        finally:
            self.snap.conn.set_trace_callback(None)
        self.assertEqual(sum(s.count('["%merge%"]') for s in seen), 1, seen)

    def test_the_whole_query_as_typed_comes_first(self):
        self.assertEqual(self._ids("  scratch merge "), ["ob_phrase", "ob_newest", "ob_apart"])

    def test_the_limit_keeps_the_first(self):
        self.assertEqual(self._ids("scratch merge", limit=1), ["ob_phrase"])

    def test_underscore_percent_and_backslash_are_searched_as_typed(self):
        self.assertEqual(self._ids("content_hash"), ["ob_under"])
        self.assertEqual(self._ids("%"), ["ob_percent"])
        self.assertEqual(self._ids("C:\\temp"), ["ob_backslash"])

    def test_a_very_long_query_is_answered(self):
        self.assertEqual(self._ids("merge " * 3000), ["ob_one", "ob_newest", "ob_phrase", "ob_apart"])

    def test_many_different_words_are_answered(self):
        """One SQL clause per word would fail from about 1,000 different words on."""
        self.assertEqual(self._ids("merge " + " ".join(f"w{i}" for i in range(1100))), [])


class TestSearchNodesWholeAnswer(unittest.TestCase):
    """The whole answer for one graph: the fields, the order, the default limit, the echoed query."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="engram_search_answer_test_")
        def node(i, claim, ts, **kw):
            return {"id": i, "type": "observation_factual", "claim": claim, "created_at": ts, "confidence": 0.9,
                    "status": "active", "is_current": 1, **kw}
        rows = [node(f"ob_many{n:02}", "many of these", f"2026-05-01T00:00:{n:02}Z") for n in range(25)]
        rows += [
            node("ob_exact", "the content_hash field", "2026-05-01T00:00:00Z"),
            node("ob_alike", "the contentXhash field, not content_hash", "2026-05-02T00:00:00Z"),
            node("ob_nostatus", "a node without status", "2026-05-01T00:00:00Z", status=None, confidence=None),
            node("gl_open", "a goal still open", "2026-05-01T00:00:00Z", type="goal", status="open"),
            node("cj_refuted", "a guess found wrong", "2026-05-01T00:00:00Z", type="conjecture", status="refuted"),
            node("qu_resolved", "a question now answered", "2026-05-01T00:00:00Z", type="question", status="resolved"),
            node("ob_sure", "dated claim, the older one", "2026-05-01T00:00:00Z", confidence=0.99),
            node("ob_unsure", "dated claim, the newer one", "2026-05-02T00:00:00Z", confidence=0.10),
            node("ob_capital", "Plain Words in the older claim", "2026-05-01T00:00:00Z"),
            node("ob_turned", "words that are plain", "2026-05-02T00:00:00Z"),
        ]
        self.snap = fx.open_own_snapshot(Path(self.tmpdir), rows)

    tearDown = TestSearchNodesWords.tearDown

    def test_a_result_has_exactly_these_fields(self):
        self.assertEqual(viz_graph_data.search_nodes(self.snap, "content_hash field", limit=1), {
            "results": [{"id": "ob_exact", "type": "observation_factual", "claim": "the content_hash field",
                         "confidence": 0.9, "status": "active"}],
            "query": "content_hash field"})

    def test_a_node_without_status_or_confidence_is_found(self):
        row = self.snap.conn.execute("SELECT status FROM nodes WHERE id = 'ob_nostatus'").fetchone()
        self.assertIsNone(row[0], "the view must really hold a node without status")
        result = viz_graph_data.search_nodes(self.snap, "without status")
        self.assertEqual([(r["id"], r["confidence"], r["status"]) for r in result["results"]],
                         [("ob_nostatus", None, None)])

    def test_an_underscore_in_the_whole_query_is_no_wildcard_for_the_order(self):
        """Both claims hold both words. Only the older one holds the query as typed."""
        result = viz_graph_data.search_nodes(self.snap, "content_hash field")
        self.assertEqual([r["id"] for r in result["results"]], ["ob_exact", "ob_alike"])

    def _ids(self, query):
        return [r["id"] for r in viz_graph_data.search_nodes(self.snap, query)["results"]]

    def test_only_a_retracted_status_hides_a_node(self):
        self.assertEqual(self._ids("goal still open"), ["gl_open"])
        self.assertEqual(self._ids("guess found wrong"), ["cj_refuted"])
        self.assertEqual(self._ids("question now answered"), ["qu_resolved"])

    def test_the_fourth_word_counts(self):
        self.assertEqual(self._ids("a node without status"), ["ob_nostatus"])
        self.assertEqual(self._ids("a node without nowhere"), [])

    def test_the_newer_claim_comes_before_the_surer_one(self):
        self.assertEqual(self._ids("dated claim"), ["ob_unsure", "ob_sure"])

    def test_the_whole_query_is_found_in_capitals_too(self):
        self.assertEqual(self._ids("plain words"), ["ob_capital", "ob_turned"])

    def test_a_query_of_white_space_only_is_no_query(self):
        for query in (" ", " \t\n", "\u00a0"):
            self.assertEqual(viz_graph_data.search_nodes(self.snap, query), {"results": [], "error": "query is required"})

    def test_twenty_results_unless_asked_for_another_number(self):
        def found(**kw):
            return [r["id"] for r in viz_graph_data.search_nodes(self.snap, "many", **kw)["results"]]
        self.assertEqual(found(), [f"ob_many{n:02}" for n in range(24, 4, -1)])
        self.assertEqual(len(found(limit=30)), 25)

    def test_the_query_comes_back_as_typed(self):
        self.assertEqual(viz_graph_data.search_nodes(self.snap, "  Many  of ")["query"], "  Many  of ")


class TestSearchEndpointHTTP(unittest.TestCase):
    """Verify /api/search HTTP route returns 200 + valid JSON with expected shape."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="engram_search_http_test_")
        _seat, cls._undo = fx.wire_own(Path(cls.tmpdir), _search_rows())

        cls.server = HTTPServer(("127.0.0.1", 0), viz_server.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls._undo()
        import shutil
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _get(self, path: str):
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urlopen(url, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as e:
            return e.code, json.loads(e.read())

    def test_search_returns_200(self):
        status, body = self._get("/api/search?agent=test_agent&q=calibration")
        self.assertEqual(status, 200)

    def test_search_returns_results_and_query_keys(self):
        status, body = self._get("/api/search?agent=test_agent&q=calibration")
        self.assertEqual(status, 200)
        self.assertIn("results", body)
        self.assertIn("query", body)
        self.assertNotIn("error", body, f"Unexpected error: {body.get('error')}")

    def test_search_returns_matching_results(self):
        _, body = self._get("/api/search?agent=test_agent&q=calibration")
        ids = [r["id"] for r in body["results"]]
        self.assertIn("ob_001", ids, f"ob_001 must be in search results: {ids}")

    def test_search_missing_q_returns_error(self):
        status, body = self._get("/api/search?agent=test_agent")
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_search_unknown_agent_returns_error(self):
        status, body = self._get("/api/search?agent=no_such_agent&q=calibration")
        self.assertEqual(status, 404)
        self.assertIn("error", body)

    def test_search_unknown_agent_status_404_and_error_message(self):
        """Confirm GET error response carries non-200 status + meaningful error body."""
        status, body = self._get("/api/search?agent=no_such_agent&q=calibration")
        self.assertEqual(status, 404)
        self.assertTrue(
            body["error"].startswith("Unknown agent"),
            f"Expected 'Unknown agent' prefix, got: {body['error']!r}",
        )

    def test_search_result_items_have_required_fields(self):
        _, body = self._get("/api/search?agent=test_agent&q=calibration")
        for r in body["results"]:
            for field in ("id", "type", "claim"):
                self.assertIn(field, r, f"Result item missing '{field}': {r}")

    def test_search_agent_field_in_response(self):
        _, body = self._get("/api/search?agent=test_agent&q=calibration")
        self.assertIn("agent", body)
        self.assertEqual(body["agent"], "test_agent")


if __name__ == "__main__":
    unittest.main()
