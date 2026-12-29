"""The similarity helper says what it did (part of #5473).

`_similar_existing_matches` runs a keyword half and a semantic half. A caller
that asks (`outcome={}`) is told which halves ran and why one did not, so
"nothing similar" can never stand for "did not look". The return value stays a
plain list. The two write tools add `similar_existing_incomplete` to the reply
only when the search was not full.

The vector index is the real sqlite-vec one (384-dim one-hot vectors, no model).
"""

import json
import logging
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DIM = 384
MARKER = "zzmarkerquux"
LEAK = "secretdetailtext"


def vec(*pairs):
    v = [0.0] * DIM
    for i, x in pairs:
        v[i] = x
    return v


X = vec((0, 1.0))
X_NEAR = vec((0, 1.0), (1, 0.1))
Y = vec((1, 1.0))
Z = vec((2, 1.0))

CLAIM = f"granite quarry output rose {MARKER}"
KEYWORD_CLAIM = f"granite quarry output rose in spring season {MARKER}"
TYPES = {"observation_factual"}


@pytest.fixture
def server(tmp_path, monkeypatch):
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    monkeypatch.delenv("ENGRAM_NO_EMBEDDINGS", raising=False)
    monkeypatch.setenv("ENGRAM_NO_POLARITY", "1")
    import server as srv

    srv._configure_paths(tmp_path)
    srv._ensure_data_dir()
    if not srv.core._VEC_BACKEND_AVAILABLE or srv.core._sqlite_vec is None:
        pytest.skip("REAL sqlite-vec unavailable in this interpreter")
    return srv


def _insert(srv, conn, nid, claim, vector=None):
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, is_current, confidence, "
        "importance_score, quote_type, metadata, embedding) "
        "VALUES (?, 'observation_factual', ?, '2026-01-01T00:00:00', 1, 0.85, 1.0, "
        "'hard_data', '{}', ?)",
        (nid, claim, json.dumps(vector) if vector else None),
    )
    if vector:
        conn.execute(
            "INSERT INTO vec_nodes VALUES (?, ?)",
            (nid, srv.core._sqlite_vec.serialize_float32(vector)),
        )


@pytest.fixture
def graph(server):
    conn = server.core._get_db()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_nodes'").fetchone() is None:
        pytest.skip("REAL sqlite-vec store unavailable in this fixture")
    _insert(server, conn, "node_x", "ledger drifted overnight", X)
    _insert(server, conn, "node_x2", "ledger drifted again overnight", X_NEAR)
    _insert(server, conn, "node_y", "harbour crane repainted", Y)
    _insert(server, conn, "node_kw", KEYWORD_CLAIM)
    conn.commit()
    yield conn
    conn.close()


class Gate:
    """A connection that fails chosen statements and passes the rest on.

    `rule(sql, n)` gets the statement and how often it has run; it returns an
    exception to raise, another object to return, or None to pass the call on."""

    def __init__(self, conn, rule):
        self._conn = conn
        self._rule = rule
        self.seen = {}

    def execute(self, sql, *args):
        self.seen[sql] = self.seen.get(sql, 0) + 1
        out = self._rule(sql, self.seen[sql])
        if out is not None:
            if isinstance(out, BaseException):
                raise out
            return out
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def keyword_down(exc_type):
    def rule(sql, n):
        return exc_type(LEAK) if "FROM nodes_fts fts" in sql else None
    return rule


def per_match_fails_second(sql, n):
    if sql.startswith("SELECT evidence_id FROM nodes WHERE id"):
        return sqlite3.OperationalError(LEAK) if n == 2 else None
    return None


def boom(*args, **kwargs):
    raise RuntimeError(LEAK)


def run(server, conn, *, probe_vector, claim=CLAIM, **kwargs):
    outcome = {}
    matches = server._similar_existing_matches(
        conn, claim, probe_vector=probe_vector, type_filter=TYPES, outcome=outcome, **kwargs
    )
    return matches, outcome


def ids(matches, kind=None):
    return sorted(m["id"] for m in matches if kind is None or m["match_type"] == kind)


# -- the full case and the plain-list return ---------------------------------


def test_full_search_reports_full_and_returns_a_plain_list(server, graph):
    matches, outcome = run(server, graph, probe_vector=X)
    assert type(matches) is list
    assert ids(matches, "keyword") == ["node_kw"]
    assert ids(matches, "semantic") == ["node_x", "node_x2"]
    # keyword matches first, then semantic ones from the nearest on
    assert [m["id"] for m in matches] == ["node_kw", "node_x", "node_x2"]
    assert outcome == {"ran": "full", "reason": None}


def test_without_an_outcome_argument_the_list_is_the_same(server, graph):
    plain = server._similar_existing_matches(graph, CLAIM, probe_vector=X, type_filter=TYPES)
    with_outcome, _ = run(server, graph, probe_vector=X)
    assert plain == with_outcome


def test_empty_type_filter_is_a_full_search_of_nothing(server, graph):
    outcome = {}
    got = server._similar_existing_matches(
        graph, CLAIM, probe_vector=X, type_filter=set(), outcome=outcome
    )
    assert got == []
    assert outcome == {"ran": "full", "reason": None}


# -- cell 1: no usable index -------------------------------------------------


def test_cell1_no_usable_index_keeps_keywords(server, graph, monkeypatch):
    monkeypatch.setattr(server.core, "_VEC_BACKEND_AVAILABLE", False)
    with server.core.forbid_python_vector_loop() as state:
        matches, outcome = run(server, graph, probe_vector=X)
    assert state.refused
    assert ids(matches) == ["node_kw"]
    assert outcome == {"ran": "keywords", "reason": "vector_index_unavailable"}


# -- cell 2: the semantic search fails ---------------------------------------


def test_cell2_semantic_search_raises_an_ordinary_error(server, graph, monkeypatch):
    monkeypatch.setattr(server.core, "_semantic_search", boom)
    matches, outcome = run(server, graph, probe_vector=X)
    assert ids(matches) == ["node_kw"]
    assert outcome == {"ran": "keywords", "reason": "search_failed"}


def test_cell2_semantic_query_fails_inside_the_search(server, graph):
    def rule(sql, n):
        return sqlite3.DatabaseError("injected failure") if "embedding MATCH" in sql else None

    matches, outcome = run(server, Gate(graph, rule), probe_vector=X)
    assert ids(matches) == ["node_kw"]
    assert outcome == {"ran": "keywords", "reason": "search_failed"}


def test_cell2_an_empty_vector_is_a_search_that_did_not_run(server, graph):
    # The default (non-strict) search would answer [] here and look like "nothing similar".
    matches, outcome = run(server, graph, probe_vector=[])
    assert ids(matches) == ["node_kw"]
    assert outcome == {"ran": "keywords", "reason": "no_query_vector"}


# -- cell 3: the per-match SELECT fails on the second match ------------------


def test_cell3_per_match_select_fails_on_the_second_semantic_match(server, graph):
    gate = Gate(graph, per_match_fails_second)
    matches, outcome = run(server, gate, probe_vector=X, extra_columns=("evidence_id",))
    select = [s for s in gate.seen if s.startswith("SELECT evidence_id FROM nodes WHERE id")]
    assert select and gate.seen[select[0]] == 2  # the first passed, the second failed
    assert ids(matches) == ["node_kw"]
    assert outcome == {"ran": "keywords", "reason": "search_failed"}


# -- cell 4: the keyword query fails -----------------------------------------


@pytest.mark.parametrize("exc_type", [sqlite3.OperationalError, sqlite3.DatabaseError])
def test_cell4_keyword_query_raises(server, graph, exc_type):
    matches, outcome = run(server, Gate(graph, keyword_down(exc_type)), probe_vector=X)
    assert ids(matches) == ["node_x", "node_x2"]
    assert outcome == {"ran": "semantic", "reason": "keyword_search_failed"}


def test_cell4_partial_keyword_matches_of_a_failed_half_are_dropped(server, graph):
    class Row(dict):
        pass

    class BadRow(dict):
        def __getitem__(self, key):
            raise sqlite3.DatabaseError(LEAK)

    class Cursor:
        def fetchall(self):
            return [Row(id="node_kw", claim=KEYWORD_CLAIM, confidence=0.85), BadRow()]

    def rule(sql, n):
        return Cursor() if "FROM nodes_fts fts" in sql else None

    matches, outcome = run(server, Gate(graph, rule), probe_vector=X)
    assert ids(matches) == ["node_x", "node_x2"]
    assert outcome == {"ran": "semantic", "reason": "keyword_search_failed"}


# -- cell 5: both halves fail ------------------------------------------------


def test_cell5_both_fail_with_no_vector(server, graph):
    gate = Gate(graph, keyword_down(sqlite3.OperationalError))
    matches, outcome = run(server, gate, probe_vector=None)
    assert matches == []
    assert outcome == {"ran": "none", "reason": "no_query_vector"}


def test_cell5_both_fail_reason_is_the_semantic_one(server, graph, monkeypatch):
    monkeypatch.setattr(server.core, "_semantic_search", boom)
    gate = Gate(graph, keyword_down(sqlite3.DatabaseError))
    matches, outcome = run(server, gate, probe_vector=X)
    assert matches == []
    assert outcome == {"ran": "none", "reason": "search_failed"}


# -- cell 6: nothing searchable is not a failure -----------------------------


def test_cell6_a_claim_with_no_searchable_words_is_not_a_failure(server, graph):
    matches, outcome = run(server, graph, probe_vector=X, claim="   ")
    assert ids(matches) == ["node_x", "node_x2"]
    assert outcome == {"ran": "full", "reason": None}


# -- cell 7: no vector -------------------------------------------------------


def test_cell7_no_probe_vector_means_keywords_only(server, graph):
    matches, outcome = run(server, graph, probe_vector=None)
    assert ids(matches) == ["node_kw"]
    assert outcome == {"ran": "keywords", "reason": "no_query_vector"}


# -- the backstop and the closed set -----------------------------------------


def test_the_outer_backstop_says_the_search_failed(server, graph, caplog, monkeypatch):
    monkeypatch.setattr(server.core, "_sanitize_fts_query", boom)
    with caplog.at_level(logging.DEBUG):
        matches, outcome = run(server, graph, probe_vector=X)
    lines = [r.getMessage() for r in caplog.records]
    assert any("failed (RuntimeError)" in line for line in lines), lines
    assert not any(LEAK in line or MARKER in line for line in lines), lines
    assert matches == []
    assert outcome == {"ran": "none", "reason": "search_failed"}


def test_the_reasons_are_a_closed_set(server):
    reasons = server.core.SIMILAR_NOT_RUN_REASONS
    assert isinstance(reasons, frozenset)
    assert {
        "no_query_vector", "vector_index_unavailable", "search_failed",
        "keyword_search_failed", "embedder_unavailable", "nothing_to_embed",
    } <= reasons


# -- cell 9: no claim and no exception text in a new log line ----------------


@pytest.mark.parametrize("name", ["cell1", "cell2", "cell3", "cell4", "cell5"])
def test_cell9_no_log_line_holds_the_claim(server, graph, caplog, monkeypatch, name):
    conn, vector, extra = graph, X, {}
    if name == "cell1":
        monkeypatch.setattr(server.core, "_VEC_BACKEND_AVAILABLE", False)
    elif name == "cell2":
        monkeypatch.setattr(server.core, "_semantic_search", boom)
    elif name == "cell3":
        conn, extra = Gate(graph, per_match_fails_second), {"extra_columns": ("evidence_id",)}
    elif name == "cell4":
        conn = Gate(graph, keyword_down(sqlite3.DatabaseError))
    else:
        conn, vector = Gate(graph, keyword_down(sqlite3.OperationalError)), None
    with caplog.at_level(logging.DEBUG):
        if name == "cell1":
            with server.core.forbid_python_vector_loop():
                run(server, conn, probe_vector=vector, **extra)
        else:
            run(server, conn, probe_vector=vector, **extra)
    lines = [r.getMessage() for r in caplog.records]
    for line in lines:
        assert MARKER not in line, line
        assert LEAK not in line, line
    if name in ("cell4", "cell5"):
        # one line for the keyword half, with the exception's type
        failed = [m for m in lines if "keyword" in m.lower()]
        assert len(failed) == 1, lines
        assert "Error" in failed[0]


# -- cell 8: the two tools ---------------------------------------------------


class Embedder384:
    """Maps text to a 384-dim vector by marker; `available` can be switched off."""

    def __init__(self, markers=(), available=True):
        self.markers = list(markers)
        self.available = available
        self._revive_cooldown = {}

    def is_available(self):
        return self.available

    def embed(self, text, model_name):
        for marker, vector in self.markers:
            if marker in text:
                return list(vector)
        return list(Z)

    def revive(self, model_name):
        pass

    @staticmethod
    def cosine_similarity(a, b):
        return sum(x * y for x, y in zip(a, b))


EMBED_MARKERS = [("in spring season", Y), ("granite quarry output rose", X), ("ledger drifted", X)]
KEY = "similar_existing_incomplete"


def _use(server, monkeypatch, embedder):
    monkeypatch.setattr(server.core, "_embedder", embedder)
    monkeypatch.setattr(server, "_embedder", embedder, raising=False)
    return embedder


def _call(fn, **payload):
    return json.loads(fn(payload_json=json.dumps(payload)))


def _observe(server, tag, claim):
    return _call(
        server.engram_add_observation,
        url=f"https://example.com/{tag}", title=f"Source {tag}",
        quoted_text=f"{tag} verbatim quote text.", interpretation=f"{tag} interpretation text.",
        claim=claim, quote_type="hard_data",
    )


def _observation_write(server, tag, claim):
    r = _observe(server, tag, claim)
    assert r.get("status") == "created", r
    return r, r["observation_id"]


def _lesson_write(server, tag, claim):
    incident = _observe(server, "i" + tag, "an incident happened " + tag)
    assert incident.get("status") == "created", incident
    r = _call(
        server.engram_add_lesson,
        claim=claim, incident_ids=incident["observation_id"], scaffolding_nudge="Check the season.",
        logical_chain="One incident shows the pattern.",
    )
    assert r.get("status") == "created", r
    return r, r["lesson_id"]


WRITES = [(_observation_write, "similar_existing"), (_lesson_write, "similar_existing_lessons")]


def _exists(server, node):
    conn = server.core._get_db()
    try:
        return conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node,)).fetchone() is not None
    finally:
        conn.close()


@pytest.mark.parametrize("write, key", WRITES)
def test_cell8_a_full_search_adds_no_key(server, monkeypatch, write, key):
    _use(server, monkeypatch, Embedder384(EMBED_MARKERS))
    write(server, "a", "ledger drifted overnight")
    reply, node = write(server, "b", CLAIM)
    assert KEY not in reply
    assert key in reply  # the search ran to its end and found the first node
    assert _exists(server, node)


@pytest.mark.parametrize("write, key", WRITES)
def test_cell8_no_vector_says_so_and_the_node_is_created(server, monkeypatch, write, key):
    fake = _use(server, monkeypatch, Embedder384(EMBED_MARKERS))
    write(server, "a", "ledger drifted overnight")
    fake.available = False
    reply, node = write(server, "b", CLAIM)
    assert reply[KEY] == {"ran": "keywords", "reason": "no_query_vector"}
    assert _exists(server, node)


@pytest.mark.parametrize("write, key", WRITES)
def test_cell8_a_failed_search_says_so_and_the_node_is_created(server, monkeypatch, write, key):
    _use(server, monkeypatch, Embedder384(EMBED_MARKERS))
    write(server, "a", "ledger drifted overnight")
    monkeypatch.setattr(server.core, "_semantic_search", boom)
    reply, node = write(server, "b", CLAIM)
    assert reply[KEY] == {"ran": "keywords", "reason": "search_failed"}
    assert _exists(server, node)


@pytest.mark.parametrize("write, key", WRITES)
def test_cell8_embeddings_off_is_never_silent(server, monkeypatch, write, key):
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    reply, node = write(server, "a", CLAIM)
    assert reply[KEY] == {"ran": "keywords", "reason": "no_query_vector"}
    assert _exists(server, node)


@pytest.mark.parametrize("write, key", WRITES)
def test_cell8_a_broken_keyword_half_still_creates_the_node(server, monkeypatch, write, key):
    _use(server, monkeypatch, Embedder384(EMBED_MARKERS))
    write(server, "a", "ledger drifted overnight")
    monkeypatch.setattr(server.core, "_sanitize_fts_query", boom)
    reply, node = write(server, "b", CLAIM)
    assert reply[KEY] == {"ran": "none", "reason": "search_failed"}
    assert _exists(server, node)


@pytest.mark.parametrize("write, key", WRITES)
def test_cell8_a_helper_that_never_fills_the_dict_reads_as_did_not_run(
    server, monkeypatch, write, key
):
    _use(server, monkeypatch, Embedder384(EMBED_MARKERS))
    monkeypatch.setattr(server.core, "_similar_existing_matches", lambda *a, **k: [])
    reply, node = write(server, "a", CLAIM)
    assert reply[KEY] == {"ran": "none", "reason": "search_failed"}
    assert _exists(server, node)
