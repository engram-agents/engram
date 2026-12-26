"""Cells for #5438 (unit S-3b of #2652): the three embedding reads run in the owner on LENT vectors.

Written BEFORE the implementation (contract-first). Cells B1 to B9 are red until the feature exists; the
`test_control_*` cells are green before it and must stay green.

The names the cells rely on:
  * flag `engramd.embedding_reads_via_owner`, absent = OFF, read through the shared resolver;
  * `engram_core.lend_vectors({text: vector}, model, available=True)`, with `VectorNotLent` (`.text`) and
    `LentVectorError`;
  * owner methods `engram_surface`, `engram_query_pattern` (kind read) and `engram_query` (refused with
    `tool_read_write_refused` when it would write), params exactly
    {"payload_json": str, "vectors": {"model", "available", "texts", "data": [base64 of 384 LE float32]}};
  * reply {"status": "needs_vectors", "texts": [...]} (body order, no duplicates); after 3 of them the
    server answers `rejected` / `vectors_unstable`; vector refusals are `invalid_vectors` / `model_mismatch`;
  * `engram_query.PATTERN_TEXTS` = {pattern: function(conn, params) -> [texts]}, embedding patterns only.

No real embedding model is ever loaded: a deterministic bag-of-words stand-in (each word a hashed 384-float
vector, the text's vector their normalised sum) sits BELOW `EmbeddingManager.embed` / `is_available` (at
`_load_model`), so those two methods, where lending is expected to live, stay the real ones.
"""
from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import json
import math
import random
import re
import sqlite3
import struct
import subprocess
import sys
import time
import types
import uuid
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner
from test_s3a_tool_reads_5297 import ABSENT, Env, FakeOwner, _guidance, real_owner_process

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"
EMBED_FLAG = "embedding_reads_via_owner"
DIM = 384
SURFACE, PATTERN, QUERY = "engram_surface", "engram_query_pattern", "engram_query"


def _registry_names() -> list:
    """The pattern names, read from the source at collection time, so a pattern added later gets its own cells."""
    tree = ast.parse((SRC / "engram_query.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "PATTERN_QUERY_REGISTRY":
            return sorted(ast.literal_eval(k) for k in node.value.keys)
    raise AssertionError("PATTERN_QUERY_REGISTRY not found")


PATTERNS = _registry_names()
EMBEDDING_PATTERNS = ("open_question_answerable", "recent_resolution_echo")  # the two the fixture graph feeds


# ===================================================================================== the stand-in model

_WORD_CACHE: dict = {}


def _word_vector(word: str) -> list:
    if word not in _WORD_CACHE:
        rng = random.Random(int.from_bytes(hashlib.sha256(word.encode()).digest()[:8], "big"))
        _WORD_CACHE[word] = [rng.gauss(0.0, 1.0) for _ in range(DIM)]
    return _WORD_CACHE[word]


def _to_float32(vector: list) -> list:
    return list(struct.unpack(f"<{DIM}f", struct.pack(f"<{DIM}f", *vector)))


def standin(text: str, full64: bool = False) -> list:
    """Unit vector of `text`; texts that share words are close. float32-exact by default (a model's output is
    float32), so a float32 wire round trip is lossless unless `full64`."""
    words = re.findall(r"\w+", text.lower()) or [""]
    total = [0.0] * DIM
    for w in words:
        for i, x in enumerate(_word_vector(w)):
            total[i] += x
    norm = math.sqrt(sum(x * x for x in total))
    unit = [x / norm for x in total]
    return unit if full64 else _to_float32(unit)


class _Encoded(list):
    def tolist(self):
        return list(self)


class FakeModel:
    def __init__(self):
        self.encoded = []
        self.loads = 0
        self.full64 = False

    def encode(self, text, convert_to_numpy=True):
        self.encoded.append(text)
        return _Encoded(standin(text, self.full64))


# ===================================================================================== the fixture graph

QUERY_TEXT = "amber basalt cobalt dune"

# (claim, recall_summary or None). The summaries pull the STORED vector (claim + summary) away from the
# claim-only vector, so a pattern that searched with the stored vector would rank differently.
Q_CLAY = ("amber basalt cobalt dune ember", "xylem yarrow zephyr quill raven")
Q_GARNET = ("garnet harbor iris juniper kelp", "lichen moss")
Q_TARGET = ("willow yew zinnia aster briar", None)
Q_ECHO_A = ("nickel opal pearl quartz violet", None)
Q_ECHO_B = ("nickel opal pearl sage thyme", None)

DERIVATIONS = [
    ("amber basalt cobalt dune flint", None),
    ("garnet harbor iris lichen moss", None),
]
RESOLVER = ("nickel opal pearl quartz ruby", "sage thyme")


class EmbedEnv(Env):
    """`Env` with the stand-in embedder up and, with `graph=True`, the questions, derivations and resolution the
    two embedding patterns need."""

    def __init__(self, graph: bool = True):
        super().__init__(n_obs=8)
        try:
            self._setup(graph)
        except BaseException:
            self.close()
            raise

    def _setup(self, graph: bool):
        self.model = FakeModel()
        self.mp.delenv("ENGRAM_NO_EMBEDDINGS")
        fake = types.ModuleType("sentence_transformers")
        self.mp.setitem(sys.modules, "sentence_transformers", fake)
        env = self

        def load_model(manager, model_name):
            env.model.loads += 1
            manager._model = env.model
            manager._model_name = model_name

        self.mp.setattr(self.core.EmbeddingManager, "_load_model", load_model)
        self.query_mod = sys.modules["engram_query"]
        if graph:
            self._build_graph()
        self.embed_all()
        if graph:
            self._assert_stored_vectors_would_rank_differently()

    # -- flag -----------------------------------------------------------------------------------
    def set_flag(self, value):
        path = self.home / "config.json"
        cfg = json.loads(path.read_text()) if path.exists() else {}
        section = cfg.setdefault("engramd", {})
        if value is ABSENT:
            section.pop(EMBED_FLAG, None)
        else:
            section[EMBED_FLAG] = value
        path.write_text(json.dumps(cfg), encoding="utf-8")

    # -- graph ----------------------------------------------------------------------------------
    def tool(self, name, **payload):
        reply = json.loads(getattr(self.srv, name)(payload_json=json.dumps(payload)))
        assert "error" not in reply, (name, reply)
        return reply

    def _build_graph(self):
        self.questions = {}
        for key, (claim, summary) in (("clay", Q_CLAY), ("garnet", Q_GARNET), ("target", Q_TARGET),
                                      ("echo_a", Q_ECHO_A), ("echo_b", Q_ECHO_B)):
            before = self._ids("question")
            self.tool("engram_ask", question=claim)
            (qid,) = self._ids("question") - before
            self.questions[key] = qid
            if summary:
                self._sql("UPDATE nodes SET recall_summary=? WHERE id=?", (summary, qid))
        for claim, summary in DERIVATIONS + [RESOLVER]:
            before = self._ids("derivation")
            self.tool("engram_derive", claim=claim, supporting_ids=self.ids[:2],
                      logical_chain="Fixture chain.", reasoning_type="deductive_modus_ponens")
            (did,) = self._ids("derivation") - before
            if summary:
                self._sql("UPDATE nodes SET recall_summary=? WHERE id=?", (summary, did))
        resolver = self._sql("SELECT id FROM nodes WHERE claim=?", (RESOLVER[0],))[0][0]
        self.tool("engram_resolve", target_id=self.questions["target"], resolving_node_id=resolver)
        # a second open question with the same claim as one above: the text list must not repeat it
        self.add_question(Q_GARNET[0])

    def _sql(self, sql, args=()):
        conn = sqlite3.connect(str(self.home / "knowledge.db"))
        try:
            rows = conn.execute(sql, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def _ids(self, node_type):
        return {r[0] for r in self._sql("SELECT id FROM nodes WHERE type=?", (node_type,))}

    def add_question(self, claim: str) -> str:
        """Clone an open question row under a new, high id (so it sorts first in the pattern's `ORDER BY id DESC`)."""
        conn = sqlite3.connect(str(self.home / "knowledge.db"))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM nodes WHERE type='question' AND status='open' LIMIT 1").fetchone()
            values = dict(row)
            taken = conn.execute("SELECT COUNT(*) FROM nodes WHERE type='question'").fetchone()[0]
            values.update(id=f"qu_{9000 + taken}", claim=claim, status="open", recall_summary=None,
                          recall_keywords=None, embedding=json.dumps(standin(claim)))
            conn.execute(f"INSERT INTO nodes ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                         list(values.values()))
            conn.commit()
            return values["id"]
        finally:
            conn.close()

    def embed_all(self):
        """Give every node the vector of its embedding text (claim plus recall summary), as a write would."""
        conn = self.core._get_db()
        try:
            for (nid,) in [tuple(r) for r in conn.execute("SELECT id FROM nodes").fetchall()]:
                text = self.core._embedding_text_for_node(conn, nid)
                if text:
                    outcome = self.core._store_embedding_vector(conn, nid, standin(text))
                    assert outcome.status == "embedded" and outcome.vec_mirror_ok, outcome
            conn.commit()
        finally:
            conn.close()

    def _assert_stored_vectors_would_rank_differently(self):
        """B1's mutant (the owner searches with a node's STORED vector) must be able to go red: for both embedding
        patterns the ranking of what clears the balanced threshold (0.55) differs between the claim-only vector
        and the stored one. Computed here from the vectors alone, so no change to a pattern body can move it."""
        def rows(where):
            return self._sql(f"SELECT claim, embedding FROM nodes WHERE {where} ORDER BY id")

        def cosine(a, b):
            return sum(x * y for x, y in zip(a, b))

        derivations = [json.loads(v) for _, v in rows("type='derivation'")]
        questions = rows("type='question' AND status='open'")

        def answerable(use_stored):
            best = {}
            for claim, stored in questions:
                vec = json.loads(stored) if use_stored else standin(claim)
                top = max(cosine(vec, d) for d in derivations)
                if top >= 0.55:
                    best[claim] = top
            return sorted(best, key=best.get, reverse=True)

        def echo(use_stored):
            ((claim, stored),) = self._sql("SELECT claim, embedding FROM nodes WHERE claim=?", (RESOLVER[0],))
            vec = json.loads(stored) if use_stored else standin(claim)
            sims = {c: cosine(vec, json.loads(v)) for c, v in questions}
            return sorted((c for c in sims if sims[c] >= 0.55), key=sims.get, reverse=True)

        for ranking in (answerable, echo):
            assert len(ranking(False)) >= 2 and ranking(False) != ranking(True), (
                ranking.__name__, ranking(False), ranking(True))

    # -- the wire -------------------------------------------------------------------------------
    def model_name(self) -> str:
        return self.core._get_embedding_config().get("model", self.core.DEFAULT_EMBEDDING_MODEL)

    def vectors(self, *texts, **override):
        block = {"model": self.model_name(), "available": True, "texts": list(texts),
                 "data": [encode_vector(standin(t, self.model.full64)) for t in texts]}
        block.update(override)
        return block

    def ask(self, owner, method, payload: str, vectors: dict) -> dict:
        """One request straight into the owner's dispatch: the wire reply dict."""
        return owner._dispatch({
            "contract_version": self.ec.CONTRACT_VERSION, "method": method,
            "params": {"payload_json": payload, "vectors": vectors}, "request_id": uuid.uuid4().hex,
        }, time.monotonic() + 30)


def encode_vector(vector: list) -> str:
    return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode("ascii")


def pattern_payload(name: str, **extra) -> str:
    return json.dumps({"pattern_name": name, **extra})


class Tap:
    """Records (method, params, reply) of every request an owner dispatches. `after` runs before the reply leaves."""

    def __init__(self, owner, after=None):
        self.calls = []
        real = owner._dispatch

        def dispatch(request, deadline):
            reply = real(request, deadline)
            self.calls.append((request.get("method"), request, reply))
            if after is not None:
                after(request.get("method"), reply)
            return reply

        owner._dispatch = dispatch

    @property
    def served(self):
        return [c[0] for c in self.calls]


_ELAPSED = {"_surface_latency_ms", "_surface_warning"}  # and every `*_ago` key (created_ago, newest_ago, ...)


def normalise(text: str):
    """The reply without its elapsed-time fields."""
    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k not in _ELAPSED and not k.endswith("_ago")}
        return [strip(v) for v in x] if isinstance(x, list) else x

    return json.dumps(strip(json.loads(text)))


@pytest.fixture(scope="module")
def fx():
    env = EmbedEnv()
    try:
        yield env
    finally:
        env.close()


@pytest.fixture
def own_env():
    """A store of the cell's own, for cells that write to it."""
    envs = []

    def make(**kw):
        envs.append(EmbedEnv(**kw))
        return envs[-1]

    try:
        yield make
    finally:
        for env in reversed(envs):
            env.close()


@pytest.fixture(autouse=True)
def _flag_absent_between_cells(request):
    if "fx" in request.fixturenames:
        env = request.getfixturevalue("fx")
        env.set_flag(ABSENT)
        env.model.full64 = False
        env.model.encoded.clear()
    yield


SURFACE_PAYLOADS = [
    json.dumps({"query": QUERY_TEXT}),
    json.dumps({"query": QUERY_TEXT, "embed_query": "nickel opal pearl quartz"}),
    json.dumps({"query": QUERY_TEXT, "include_query_embedding": True}),
    json.dumps({"query": "xylophone vortex nothing"}),
]
QUERY_PAYLOADS = [
    json.dumps({"query": QUERY_TEXT, "refresh_recall": False}),
    json.dumps({"query": QUERY_TEXT, "refresh_recall": False, "return_debug": True}),
]


# ===================================================================================== green controls


def test_control_flag_absent_surface_and_query_pattern_and_query_answer_as_today_and_ask_no_owner(own_env):
    """Control. Flag absent (and written false): each tool answers from this process with the embedder used here,
    the owner is asked nothing, and two runs of one payload differ only in the elapsed-time fields."""
    env = own_env()
    calls = [(SURFACE, p) for p in SURFACE_PAYLOADS] + [(QUERY, p) for p in QUERY_PAYLOADS]
    calls += [(PATTERN, pattern_payload(n)) for n in PATTERNS]
    first = {c: env.call(*c) for c in calls}
    assert env.model.encoded, "the direct path embeds in this process"
    assert json.loads(first[(PATTERN, pattern_payload("open_question_answerable"))])["results"]
    assert json.loads(first[(QUERY, QUERY_PAYLOADS[0])])["results"]
    time.sleep(1.1)
    env.set_flag(False)
    owner_ctx = env.owner() if sys.platform.startswith("linux") else contextlib.nullcontext()
    with owner_ctx as o:
        tap = Tap(o) if o is not None else None
        for call in calls:
            assert normalise(env.call(*call)) == normalise(first[call]), call
        default = json.loads(env.call(QUERY, json.dumps({"query": QUERY_TEXT})))
        assert default["results"], default
    assert tap is None or tap.served == [], tap.served


def test_control_the_pattern_names_read_from_source_are_the_registry(fx):
    """Control. The parametrisation source (the AST read) is the live registry, so no pattern escapes its cells."""
    assert PATTERNS == sorted(fx.query_mod.PATTERN_QUERY_REGISTRY)


# ===================================================================================== B1: equal replies


@requires_linux_owner
def test_b1_surface_reply_is_equal_on_both_paths(fx):
    """B1. `engram_surface` through the owner equals the direct reply apart from elapsed-time fields, in one owner
    call. Mutant: in the server, send the vector of `query` instead of `embed_query or query` (or drop the lent
    vector's use in the body): the embed_query payload turns this red."""
    off = [fx.call(SURFACE, p) for p in SURFACE_PAYLOADS]
    assert "query_embedding" in json.loads(off[2]) and json.loads(off[3]).get("match_count") == 0, off[2:]
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        for payload, direct in zip(SURFACE_PAYLOADS, off):
            assert normalise(fx.call(SURFACE, payload)) == normalise(direct), payload
    assert tap.served == ["ping", SURFACE] * len(SURFACE_PAYLOADS), tap.served


@requires_linux_owner
@pytest.mark.parametrize("name", PATTERNS)
def test_b1_query_pattern_reply_is_equal_on_both_paths(fx, name):
    """B1. Every pattern through the owner equals the direct reply; the two embedding patterns take two calls
    (ask for texts, then answer), the others one. Mutant: in the OWNER path only (e.g. when vectors are lent),
    search with the question's / resolution's STORED vector (the `embedding` column) instead of the claim's lent
    one: only the two embedding patterns turn red (the fixture asserts the two vectors rank differently). The same
    change made to the direct path too would keep the replies equal and is not what this cell pins."""
    off = fx.call(PATTERN, pattern_payload(name))
    assert "error" not in json.loads(off), off
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        on = fx.call(PATTERN, pattern_payload(name))
    assert normalise(on) == normalise(off), name
    asks = 2 if name in EMBEDDING_PATTERNS else 1
    assert tap.served == ["ping"] + [PATTERN] * asks, tap.served


@requires_linux_owner
def test_b1_query_without_refresh_is_equal_on_the_owner_method(fx):
    """B1. `engram_query` with refresh_recall=false, asked of the owner's method with the query's vector, returns
    the direct reply (the server does not route `query` in this unit). Mutant: in the owner method, ignore the lent
    vectors (answer keyword-only, available=False): the debug payload's similarities turn this red."""
    off = [fx.call(QUERY, p) for p in QUERY_PAYLOADS]
    assert json.loads(off[1])["search_methods"]["semantic_available"] is True
    with fx.owner() as o:
        for payload, direct in zip(QUERY_PAYLOADS, off):
            reply = fx.ask(o, QUERY, payload, fx.vectors(QUERY_TEXT))
            assert reply.get("status") == "ok", reply
            assert normalise(reply["result"]) == normalise(direct), payload


@requires_linux_owner
def test_b1_float32_wire_vectors_rank_as_todays_values_on_the_python_fallback(fx, monkeypatch):
    """B1 (float32). With sqlite-vec off (pure-Python cosine) and a model whose values do not fit float32, the owner
    path (float32 wire vectors) gives the direct path's replies (float64 query vectors). Mutant: pack the wire
    vector with less precision (round every value to 2 decimals before packing): the similarities and the order
    in the surface and query replies change."""
    monkeypatch.setattr(fx.core, "_VEC_BACKEND_AVAILABLE", False)
    fx.model.full64 = True
    assert standin(QUERY_TEXT, True) != standin(QUERY_TEXT), "the stand-in must have values float32 cannot hold"
    routed = [(SURFACE, SURFACE_PAYLOADS[0]), (SURFACE, SURFACE_PAYLOADS[1])]
    routed += [(PATTERN, pattern_payload(n)) for n in EMBEDDING_PATTERNS]
    off = [fx.call(*c) for c in routed]
    q_off = fx.call(QUERY, QUERY_PAYLOADS[1])
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        for call, direct in zip(routed, off):
            assert normalise(fx.call(*call)) == normalise(direct), call
        assert SURFACE in tap.served and PATTERN in tap.served, tap.served
        reply = fx.ask(o, QUERY, QUERY_PAYLOADS[1], fx.vectors(QUERY_TEXT))
    assert reply.get("status") == "ok" and normalise(reply["result"]) == normalise(q_off), reply


# ===================================================================================== B2: no model in the owner


def test_b2_lend_vectors_answers_only_what_was_lent(fx):
    """B2. Inside `lend_vectors`, `embed` returns the lent vector for exactly the lent text, raises VectorNotLent
    (with `.text`) for any other and LentVectorError for another model, and never reaches the model; outside, the
    embedder is today's. Mutant: in `embed`, fall through to the real model for an unlent text."""
    core = fx.core
    lent = [0.25] * DIM
    name = fx.model_name()
    before = core._embedder.embed("outside text", name)
    fx.model.encoded.clear()
    with core.lend_vectors({"lent text": lent}, name):
        assert core._embedder.is_available() is True
        assert core._embedder.embed("lent text", name) == lent
        with pytest.raises(core.VectorNotLent) as missing:
            core._embedder.embed("lent text ", name)
        assert missing.value.text == "lent text "
        with pytest.raises(core.LentVectorError):
            core._embedder.embed("lent text", name + "-other")
    with core.lend_vectors({}, name, available=False):
        assert core._embedder.is_available() is False
    assert fx.model.encoded == [], fx.model.encoded
    assert core._embedder.is_available() is True
    assert core._embedder.embed("outside text", name) == before


@requires_linux_owner
def test_b2_a_real_owner_process_never_imports_the_model_library(fx, monkeypatch, tmp_path):
    """B2. A separate owner process, with an importable stand-in `sentence_transformers` that leaves a marker when
    imported, answers surface and both embedding patterns and never imports it. Mutant: in the owner, call the real
    `is_available()` (which imports the library) or load the model while handling one of the three methods."""
    marker = tmp_path / "imported"
    package = tmp_path / "lib" / "sentence_transformers"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        f"open({str(marker)!r}, 'a').write('x')\n"
        "class SentenceTransformer:\n"
        "    def __init__(self, *a, **k):\n"
        "        raise RuntimeError('the stand-in library was asked to load a model')\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    subprocess.run([sys.executable, "-c", "import sentence_transformers"], check=True)
    assert marker.exists(), "the marker mechanism must work, or its absence proves nothing"
    marker.unlink()
    calls = [(SURFACE, SURFACE_PAYLOADS[0])] + [(PATTERN, pattern_payload(n)) for n in EMBEDDING_PATTERNS]
    off = [fx.call(*c) for c in calls]
    fx.set_flag(True)
    asked = []
    real_read = fx.ec.read

    def spy_read(method, *a, **k):
        asked.append(method)
        return real_read(method, *a, **k)

    with real_owner_process(fx):
        monkeypatch.setattr(fx.ec, "read", spy_read)
        for call, direct in zip(calls, off):
            assert normalise(fx.call(*call)) == normalise(direct), call
        monkeypatch.setattr(fx.ec, "read", real_read)
    assert SURFACE in asked and PATTERN in asked, asked
    assert not marker.exists(), "the owner process imported the model library"


# ===================================================================================== B3: the text lists


def _dedup(items):
    return list(dict.fromkeys(items))


@requires_linux_owner
@pytest.mark.parametrize("name", PATTERNS)
def test_b3_needs_vectors_names_exactly_the_texts_the_body_embeds(fx, name, monkeypatch):
    """B3. For every registered pattern: the texts the body passes to `embed` on the direct path equal (order,
    no repeats) what `PATTERN_TEXTS[name]` lists and what the owner asks for; a pattern that embeds nothing has
    no list and answers at once. Mutant: change one list function (another ORDER BY), drop the de-duplication
    in the reply, or add a pattern that embeds without a list."""
    asked = []
    real = fx.core._embedder.embed
    with monkeypatch.context() as mp:
        mp.setattr(fx.core._embedder, "embed", lambda text, model: asked.append(text) or real(text, model))
        fx.call(PATTERN, pattern_payload(name))
    body_texts = _dedup(asked)
    assert bool(body_texts) == (name in EMBEDDING_PATTERNS), (
        f"{name}: the fixture graph does not match the pattern's embedding use", body_texts)
    lists = fx.query_mod.PATTERN_TEXTS
    assert (name in lists) == bool(body_texts), (name, sorted(lists))
    if name in lists:
        conn = fx.core._get_db()
        try:
            listed = lists[name](conn, dict(fx.query_mod.PATTERN_QUERY_PRESETS["balanced"]))
        finally:
            conn.close()
        assert _dedup(listed) == body_texts, name
    with fx.owner() as o:
        reply = fx.ask(o, PATTERN, pattern_payload(name), fx.vectors())
    if body_texts:
        assert reply == {"status": "needs_vectors", "texts": body_texts}, reply
    else:
        assert reply.get("status") == "ok", reply


# ===================================================================================== B4: the store moves


@requires_linux_owner
def test_b4_a_question_added_between_the_calls_is_asked_for_and_answered(own_env):
    """B4. A question added after the first `needs_vectors` makes the second reply ask for that claim alone, and
    the third call answers, equal to the direct path. Mutant: the server sends on the second call only the newest
    texts (not all it holds), or the owner answers from the vectors it has and skips the missing text."""
    env = own_env()
    new_claim = "amber basalt cobalt dune flint walnut"
    env.set_flag(True)
    with env.owner() as o:
        added = []

        def add_once(method, reply):
            if method == PATTERN and reply.get("status") == "needs_vectors" and not added:
                added.append(env.add_question(new_claim))

        tap = Tap(o, after=add_once)
        on = env.call(PATTERN, pattern_payload("open_question_answerable", summary_top_k=20))
    replies = [r for m, _, r in tap.calls if m == PATTERN]
    assert tap.served == ["ping", PATTERN, PATTERN, PATTERN], (tap.served, on[:300])
    assert replies[1] == {"status": "needs_vectors", "texts": [new_claim]}, replies[1]
    env.set_flag(ABSENT)
    direct = env.call(PATTERN, pattern_payload("open_question_answerable", summary_top_k=20))
    assert added[0] in [r["id"] for r in json.loads(direct)["results"]], "the new question must be in the answer"
    assert normalise(on) == normalise(direct)


@requires_linux_owner
def test_b4_a_question_added_at_every_round_is_refused_after_three(own_env):
    """B4. When every round finds a new text, the server stops after 3 `needs_vectors` answers with the typed
    `rejected` / `vectors_unstable` reply and no results. Mutant: loop without a bound, raise the bound, or return
    the partial answer."""
    env = own_env()
    env.set_flag(True)
    with env.owner() as o:
        added = []

        def add_every_time(method, reply):
            if method == PATTERN and len(added) < 10:
                added.append(env.add_question(f"moving target number {len(added)}"))

        tap = Tap(o, after=add_every_time)
        reply = json.loads(env.call(PATTERN, pattern_payload("open_question_answerable")))
    assert reply.get("status") == "rejected" and reply.get("reason") == "vectors_unstable", reply
    assert "results" not in reply, reply
    assert tap.served == ["ping"] + [PATTERN] * 3, tap.served
    assert [r["status"] for m, _, r in tap.calls if m == PATTERN] == ["needs_vectors"] * 3


# ===================================================================================== B5: bad vectors


def _bad_block(fx, case: str, text: str) -> dict:
    good = standin(text)
    block = fx.vectors(text)
    if case == "short":
        block["data"] = [encode_vector(good[:-1])]
    elif case == "nan":
        block["data"] = [encode_vector([float("nan")] + good[1:])]
    elif case == "inf":
        block["data"] = [encode_vector([float("inf")] + good[1:])]
    elif case == "zero":
        block["data"] = [encode_vector([0.0] * DIM)]
    elif case == "count":
        block["texts"] = [text, text + " again"]
    elif case == "base64":
        block["data"] = ["!!!not base64!!!"]
    elif case == "model":
        block["model"] = block["model"] + "-other"
    else:
        raise AssertionError(case)
    return block


@requires_linux_owner
@pytest.mark.parametrize("method", [SURFACE, PATTERN])
@pytest.mark.parametrize("case", ["short", "nan", "inf", "zero", "count", "base64", "model"])
def test_b5_bad_vectors_are_refused_by_name_before_any_search(fx, monkeypatch, case, method):
    """B5. A wrong length, a non-finite value, a zero vector, a count mismatch, bad base64 (all `invalid_vectors`)
    or another model name (`model_mismatch`) is refused before any search runs, while the same request with good
    vectors answers. Mutant: skip the model check (the `model` case), or validate after the search."""
    text = QUERY_TEXT if method == SURFACE else Q_CLAY[0]
    payload = SURFACE_PAYLOADS[0] if method == SURFACE else pattern_payload("open_question_answerable")
    searched = []

    def recording(real):
        return lambda *a, **k: searched.append(1) or real(*a, **k)

    monkeypatch.setattr(fx.query_mod, "_search_nodes", recording(fx.query_mod._search_nodes))
    monkeypatch.setattr(fx.core, "_semantic_search", recording(fx.core._semantic_search))
    with fx.owner() as o:
        reply = fx.ask(o, method, payload, _bad_block(fx, case, text))
        assert searched == [], (case, reply)
        expected = "model_mismatch" if case == "model" else "invalid_vectors"
        assert reply.get("status") == "rejected" and reply.get("reason") == expected, (case, reply)
        good_texts = [QUERY_TEXT] if method == SURFACE else _dedup(
            [fx.ask(o, method, payload, fx.vectors()).get("texts", [None])][0])
        good = fx.ask(o, method, payload, fx.vectors(*good_texts))
    assert good.get("status") == "ok" and searched, good


# ===================================================================================== B6: embedder down


@requires_linux_owner
@pytest.mark.parametrize("query", [QUERY_TEXT, "xylophone vortex nothing"], ids=["results", "no-results"])
def test_b6_surface_with_the_embedder_down_equals_todays_keyword_only_reply(fx, monkeypatch, query):
    """B6. With the server's embedder down, the request says available=false and the owner's surface reply equals
    today's keyword-only reply, with and without results. Mutant: `lend_vectors` (or the owner) reports
    available=True whatever the server said."""
    payload = json.dumps({"query": query})
    up = fx.call(SURFACE, payload)
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    off = fx.call(SURFACE, payload)
    parsed = json.loads(off)
    if query == QUERY_TEXT:
        assert parsed.get("match_count", 0) > 0 and normalise(off) != normalise(up), (off, up)
    else:
        assert parsed["match_count"] == 0, off
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        on = fx.call(SURFACE, payload)
    assert tap.served == ["ping", SURFACE], (tap.served, on[:300])
    assert tap.calls[1][1]["params"]["vectors"]["available"] is False
    assert normalise(on) == normalise(off)


# ===================================================================================== B7: query and its write


@requires_linux_owner
def test_b7_query_with_the_flag_on_touches_once_and_the_owner_refuses_a_writing_query(own_env):
    """B7. Flag ON: the server runs a default `engram_query` itself (the owner is not asked) and each result is
    touched exactly once; the owner method answers refresh_recall=false as the direct path does and refuses the
    default (writing) query with `tool_read_write_refused`, changing nothing. Mutant: route the default `query` to
    the owner (refused there: the server assertions turn red)."""
    env = own_env()
    default = json.dumps({"query": QUERY_TEXT})

    def recall_counts(ids):
        return {i: env._sql("SELECT COALESCE(recall_count,0) FROM nodes WHERE id=?", (i,))[0][0] for i in ids}

    expected_ids = [r["id"] for r in json.loads(env.call(QUERY, QUERY_PAYLOADS[0]))["results"]]
    assert expected_ids
    before = recall_counts(expected_ids)
    env.set_flag(True)
    with env.owner() as o:
        tap = Tap(o)
        reply = json.loads(env.call(QUERY, default))
        assert [r["id"] for r in reply.get("results", [])] == expected_ids, reply
        assert tap.served == [], tap.served
        assert recall_counts(expected_ids) == {i: n + 1 for i, n in before.items()}
        env.set_flag(ABSENT)
        direct = env.call(QUERY, QUERY_PAYLOADS[0])
        digest = env.digest()
        ok = env.ask(o, QUERY, QUERY_PAYLOADS[0], env.vectors(QUERY_TEXT))
        refused = env.ask(o, QUERY, default, env.vectors(QUERY_TEXT))
    assert ok.get("status") == "ok" and normalise(ok["result"]) == normalise(direct), ok
    assert refused.get("status") == "rejected" and refused.get("reason") == "tool_read_write_refused", refused
    assert env.digest() == digest, "the owner wrote"


# ===================================================================================== B8: the largest request


def _long_claim(i: int) -> str:
    words = ("amber", "basalt", "cobalt", "dune", "ember", "flint")
    body = " ".join(words[(i + j) % len(words)] for j in range(300))
    return f"longquestion{i:03d} {body}"[:1800]


@requires_linux_owner
@pytest.mark.parametrize("count", [200, 201])
def test_b8_two_hundred_long_questions_fit_under_the_request_cap(own_env, count):
    """B8. With 200 open questions of 1800-character claims the request that carries all the vectors is under the
    1 MiB cap and is answered; with 201 the pattern's own limit of 200 holds. Mutant: send the vectors as JSON
    numbers (over the cap), or drop the LIMIT 200 from the pattern's list function (the 201 case)."""
    env = own_env(graph=False)
    env.tool("engram_ask", question=_long_claim(0))
    env.tool("engram_derive", claim="amber basalt cobalt dune ember flint", supporting_ids=env.ids[:2],
             logical_chain="Fixture chain.", reasoning_type="deductive_modus_ponens")
    for i in range(1, count):
        env.add_question(_long_claim(i))
    env.embed_all()
    name = "open_question_answerable"
    off = env.call(PATTERN, pattern_payload(name))
    env.set_flag(True)
    with env.owner() as o:
        tap = Tap(o)
        on = env.call(PATTERN, pattern_payload(name))
    requests = [r for m, r, _ in tap.calls if m == PATTERN]
    assert len(requests) == 2, (tap.served, on[:300])
    sent = requests[-1]["params"]["vectors"]
    assert len(sent["texts"]) == 200 and len(sent["data"]) == 200, len(sent["texts"])
    size = len(json.dumps(requests[-1]).encode("utf-8")) + 1
    assert 700_000 < size < env.ec.MAX_REQUEST_BYTES, size
    assert normalise(on) == normalise(off)
    conn = env.core._get_db()
    try:
        listed = env.query_mod.PATTERN_TEXTS[name](conn, dict(env.query_mod.PATTERN_QUERY_PRESETS["balanced"]))
    finally:
        conn.close()
    assert len(listed) == 200, len(listed)


# ===================================================================================== B9: no owner, wrong owner


B9_CALLS = [(SURFACE, SURFACE_PAYLOADS[0]), (PATTERN, pattern_payload("open_question_answerable")),
            (PATTERN, pattern_payload("stale_load_bearing"))]


@requires_linux_owner
@pytest.mark.parametrize("call", B9_CALLS, ids=["surface", "pattern-embedding", "pattern-plain"])
def test_b9_owner_down_is_unavailable_and_nothing_is_embedded(fx, call):
    """B9. Flag ON and nothing listening: S-3a's typed `unavailable` (reason `down`, both guidance fields), never
    a direct read, and the server embeds nothing. Mutant: embed before the ping, or fall back to the direct body."""
    fx.set_flag(True)
    fx.model.encoded.clear()
    reply = json.loads(fx.call(*call))
    assert reply.get("status") == "unavailable" and reply.get("reason") == "down", reply
    assert reply["tool"] == call[0]
    _guidance(reply)
    assert fx.model.encoded == [], fx.model.encoded


@requires_linux_owner
@pytest.mark.parametrize("call", B9_CALLS, ids=["surface", "pattern-embedding", "pattern-plain"])
def test_b9_an_owner_serving_another_store_is_rejected_and_nothing_is_embedded(fx, call):
    """B9. An owner whose ping names another store: `rejected` / `owner_store_mismatch`, no tool op sent and no
    text embedded. Mutant: embed before the identity check, or skip the check for these tools."""
    other = str(fx.base / "elsewhere" / "knowledge.db")
    owner = FakeOwner(fx.home, fx.ec, {"contract_version": "1.5", "store_path": other},
                      tool_answer=json.dumps({"canned": True}))
    try:
        fx.set_flag(True)
        fx.model.encoded.clear()
        reply = json.loads(fx.call(*call))
    finally:
        owner.close()
    assert reply.get("status") == "rejected" and reply.get("reason") == "owner_store_mismatch", reply
    assert owner.ops == ["ping"], owner.ops
    assert fx.model.encoded == [], fx.model.encoded
