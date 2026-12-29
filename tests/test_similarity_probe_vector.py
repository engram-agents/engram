"""The similarity search takes its probe vector as an argument.

`_similar_existing_matches` never embeds: the caller computes the vector with
`_similarity_probe_vector` and passes it, so the search can run in a process
that has no embedder. No real model is used; the embedder is a fake that
records its calls, and vectors are 3-dimensional (the pure-Python cosine path).
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

X = [1.0, 0.0, 0.0]
Y = [0.0, 1.0, 0.0]
Z = [0.0, 0.0, 1.0]

CLAIM = "granite quarry output rose"
KEYWORD_CLAIM = "granite quarry output rose in spring season"
SUMMARY = "quarry summary line"


class FakeEmbedder:
    """Maps text to a vector by the first matching marker; records calls."""

    def __init__(self, markers=(), *, available=True, fail_on=None):
        self.markers = list(markers)
        self.available = available
        self.fail_on = fail_on
        self.calls = []
        self._revive_cooldown = {}

    def is_available(self):
        return self.available

    def embed(self, text, model_name):
        self.calls.append(("embed", text, model_name))
        if self.fail_on == text:
            raise RuntimeError("injected embed failure")
        for marker, vector in self.markers:
            if marker in text:
                return list(vector)
        return list(Z)

    def revive(self, model_name):
        pass

    @staticmethod
    def cosine_similarity(a, b):
        return sum(x * y for x, y in zip(a, b))


class ForbiddenEmbedder:
    """Every attribute access is recorded and raises."""

    def __init__(self):
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError(f"embedder.{name} must not be used here")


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
    return srv


def _use(server, monkeypatch, embedder):
    monkeypatch.setattr(server.core, "_embedder", embedder)
    monkeypatch.setattr(server, "_embedder", embedder, raising=False)
    return embedder


def _insert(conn, nid, claim, vector=None):
    conn.execute(
        "INSERT INTO nodes (id, type, claim, created_at, is_current, confidence, "
        "importance_score, quote_type, metadata, embedding) "
        "VALUES (?, 'observation_factual', ?, '2026-01-01T00:00:00', 1, 0.85, 1.0, "
        "'hard_data', '{}', ?)",
        (nid, claim, json.dumps(vector) if vector else None),
    )


@pytest.fixture
def graph(server):
    conn = server.core._get_db()
    _insert(conn, "node_x", "ledger drifted overnight", X)
    _insert(conn, "node_y", "harbour crane repainted", Y)
    _insert(conn, "node_kw", KEYWORD_CLAIM)
    conn.commit()
    yield conn
    conn.close()


def _search(server, conn, **kwargs):
    matches = server._similar_existing_matches(
        conn, CLAIM, type_filter={"observation_factual"}, **kwargs
    )
    return {(m["id"], m["match_type"]) for m in matches}


# -- the helper --------------------------------------------------------------


def test_helper_with_vector_searches_without_touching_the_embedder(
    server, graph, monkeypatch
):
    fake = _use(server, monkeypatch, ForbiddenEmbedder())
    found = _search(server, graph, probe_vector=X)
    assert found == {("node_x", "semantic"), ("node_kw", "keyword")}
    assert fake.touched == []


def test_helper_without_vector_is_keyword_only(server, graph, monkeypatch):
    fake = _use(server, monkeypatch, ForbiddenEmbedder())
    assert _search(server, graph, probe_vector=None) == {("node_kw", "keyword")}
    assert fake.touched == []


def test_helper_probe_vector_is_required(server, graph):
    with pytest.raises(TypeError):
        server._similar_existing_matches(
            graph, CLAIM, type_filter={"observation_factual"}
        )


def test_helper_searches_with_the_vector_passed(server, graph, monkeypatch):
    fake = _use(server, monkeypatch, FakeEmbedder([(CLAIM, X)]))
    found = _search(server, graph, probe_vector=Y)
    assert found == {("node_y", "semantic"), ("node_kw", "keyword")}
    assert fake.calls == []


def test_semantic_search_with_a_vector_touches_no_embedder(
    server, graph, monkeypatch
):
    fake = _use(server, monkeypatch, ForbiddenEmbedder())
    results = server._semantic_search(
        graph, CLAIM, min_similarity=0.5, query_vector=Y, strict=True
    )
    assert [r["id"] for r in results] == ["node_y"]
    assert fake.touched == []


# -- the probe function ------------------------------------------------------


def test_probe_returns_the_vector_for_exactly_the_claim(server, monkeypatch):
    fake = _use(server, monkeypatch, FakeEmbedder([(CLAIM, Y)]))
    assert server.core._similarity_probe_vector(CLAIM) == Y
    model = server.core._get_embedding_config().get(
        "model", server.core.DEFAULT_EMBEDDING_MODEL
    )
    assert fake.calls == [("embed", CLAIM, model)]


def test_probe_none_when_unavailable(server, monkeypatch):
    fake = _use(server, monkeypatch, FakeEmbedder(available=False))
    assert server.core._similarity_probe_vector(CLAIM) is None
    assert fake.calls == []


@pytest.mark.parametrize("empty", [None, []])
def test_probe_none_when_embed_returns_nothing(server, monkeypatch, empty):
    fake = _use(server, monkeypatch, FakeEmbedder())
    fake.embed = lambda text, model_name: empty
    assert server.core._similarity_probe_vector(CLAIM) is None


@pytest.mark.parametrize("where", ["embed", "is_available", "config"])
def test_probe_none_when_something_else_raises(server, monkeypatch, where):
    fake = _use(server, monkeypatch, FakeEmbedder())

    def boom(*args, **kwargs):
        raise RuntimeError("injected failure")

    if where == "config":
        monkeypatch.setattr(server.core, "_get_embedding_config", boom)
    else:
        setattr(fake, where, boom)
    assert server.core._similarity_probe_vector(CLAIM) is None


def _model(server):
    return server.core._get_embedding_config().get(
        "model", server.core.DEFAULT_EMBEDDING_MODEL
    )


def test_probe_returns_the_lent_vector(server):
    with server.core.lend_vectors({CLAIM: Y}, _model(server)):
        assert server.core._similarity_probe_vector(CLAIM) == Y


def test_probe_none_when_the_lender_has_no_embedder(server):
    with server.core.lend_vectors({}, _model(server), available=False):
        assert server.core._similarity_probe_vector(CLAIM) is None


def test_probe_raises_when_the_vector_was_not_lent(server):
    with server.core.lend_vectors({}, _model(server)):
        with pytest.raises(server.core.VectorNotLent):
            server.core._similarity_probe_vector(CLAIM)


def test_probe_raises_when_the_lent_vectors_are_of_another_model(server):
    with server.core.lend_vectors({CLAIM: Y}, "another-model"):
        with pytest.raises(server.core.LentVectorError):
            server.core._similarity_probe_vector(CLAIM)


# -- the two callers ---------------------------------------------------------


MARKERS = [
    ("in spring season", Y),  # the keyword neighbour: semantically unrelated
    (CLAIM, X),
    ("ledger drifted", X),  # the semantic-only neighbour
]


def _call(fn, **payload):
    return json.loads(fn(payload_json=json.dumps(payload)))


def _observe(server, tag, claim, **extra):
    r = _call(
        server.engram_add_observation,
        url=f"https://example.com/{tag}",
        title=f"Source {tag}",
        quoted_text=f"{tag} verbatim quote text.",
        interpretation=f"{tag} interpretation text.",
        claim=claim,
        quote_type="hard_data",
        **extra,
    )
    assert r.get("status") == "created", r
    return r


def _lesson(server, incident, claim, **extra):
    r = _call(
        server.engram_add_lesson,
        claim=claim,
        incident_ids=incident,
        scaffolding_nudge="Check the season.",
        logical_chain="One incident shows the pattern.",
        **extra,
    )
    assert r.get("status") == "created", r
    return r


def _break_is_available(fake):
    def boom():
        raise RuntimeError("injected is_available failure")

    fake.is_available = boom


def _write_observation_case(server, monkeypatch, fail_on=None, unavailable_raises=False):
    fake = _use(server, monkeypatch, FakeEmbedder(MARKERS))
    semantic = _observe(server, "a", "ledger drifted overnight")["observation_id"]
    keyword = _observe(server, "b", KEYWORD_CLAIM)["observation_id"]
    fake.calls.clear()
    fake.fail_on = fail_on
    if unavailable_raises:
        _break_is_available(fake)
    reply = _observe(server, "c", CLAIM, recall_summary=SUMMARY)
    return fake, reply, semantic, keyword


def _write_lesson_case(server, monkeypatch, fail_on=None, unavailable_raises=False):
    fake = _use(server, monkeypatch, FakeEmbedder(MARKERS))
    incident = _observe(server, "i", "an incident happened")["observation_id"]
    semantic = _lesson(server, incident, "ledger drifted overnight")["lesson_id"]
    keyword = _lesson(server, incident, KEYWORD_CLAIM)["lesson_id"]
    fake.calls.clear()
    fake.fail_on = fail_on
    if unavailable_raises:
        _break_is_available(fake)
    reply = _lesson(server, incident, CLAIM, recall_summary=SUMMARY)
    return fake, reply, semantic, keyword


# The last column is how often the claim itself is embedded in one write: an
# observation embeds it for the search and again for the stored node's vector,
# a lesson with a summary only for the search. The split must not change it.
CALLERS = [
    (_write_observation_case, "similar_existing", 2),
    (_write_lesson_case, "similar_existing_lessons", 1),
]


def _claim_embeds(fake):
    return [c for c in fake.calls if c[1] == CLAIM]


@pytest.mark.parametrize("write, key, embeds", CALLERS)
def test_caller_lists_keyword_and_semantic_matches(server, monkeypatch, write, key, embeds):
    fake, reply, semantic, keyword = write(server, monkeypatch)
    assert sorted(e["id"] for e in reply[key]) == sorted([semantic, keyword])
    assert len(_claim_embeds(fake)) == embeds


@pytest.mark.parametrize("write, key, embeds", CALLERS)
def test_caller_keeps_keyword_matches_when_the_probe_raises(
    server, monkeypatch, write, key, embeds
):
    fake, reply, _semantic, keyword = write(server, monkeypatch, fail_on=CLAIM)
    assert reply["status"] == "created"
    assert [e["id"] for e in reply[key]] == [keyword]
    assert len(_claim_embeds(fake)) == embeds


# Accepted difference from the search that embedded for itself: there a raising
# is_available() emptied the whole similar block.
@pytest.mark.parametrize("write, key, embeds", CALLERS)
def test_caller_keeps_keyword_matches_when_is_available_raises(
    server, monkeypatch, write, key, embeds
):
    _fake, reply, _semantic, keyword = write(server, monkeypatch, unavailable_raises=True)
    assert reply["status"] == "created"
    assert [e["id"] for e in reply[key]] == [keyword]
