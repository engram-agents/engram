"""Cells for #5438 (unit S-3b of #2652): the three embedding reads run in the owner on LENT vectors.

Written BEFORE the implementation (contract-first). Cells B1 to B10 and the cells named `test_v2_*` are red
until the feature exists; the `test_control_*` cells are green before it and must stay green.

Rulings of the design seat that the cells pin:
  * "At most 3 times" means THREE owner calls of `engram_query_pattern` in all, not one call plus three retries.
  * A request without a `vectors` block, with `vectors: null`, or with a block that is not an object, is refused
    by the owner with `invalid_vectors`. The owner never falls back to an embedder of its own.
  * Lent state belongs to the one call: it ends when the call ends, also by an exception, and no other thread
    sees it.
  * When the owner REJECTS a tool request (any reason, `invalid_vectors` and `model_mismatch` included), the server
    returns that refusal in S-3a's form for a rejected owner reply. It never runs the direct body, never opens the
    store, never degrades to a keyword-only answer, never retries, and embeds nothing after the refusal.
  * A `needs_vectors` reply whose `texts` is not a list of at most 200 strings is refused by the server BEFORE it
    embeds anything (typed `rejected`, reason `invalid_texts`), never truncated. A list within the bound whose
    request is over the byte cap stays the client's `request_too_large`, passed on with this tool's remedy. The
    list rule holds for EVERY `needs_vectors` reply, a reply without the `texts` key is out of bounds, and the refusal has the same
    six keys as every refusal the agent sees.
  * Inside a lend `embed_batch` obeys it as `embed` does: the lent vectors in the order asked; `embed`'s error for
    a text that was not lent, with nothing embedded; today's unavailable answer (None) when available=False. It
    never loads a model. Outside a lend it is unchanged.

The names the cells rely on:
  * flag `engramd.embedding_reads_via_owner`, absent = OFF, read through the shared resolver;
  * `engram_core.lend_vectors({text: vector}, model, available=True)`, with `VectorNotLent` (`.text`) and
    `LentVectorError`;
  * owner methods `engram_surface`, `engram_query_pattern` (kind read) and `engram_query` (refused with
    `tool_read_write_refused` when it would write), params exactly
    {"payload_json": str, "vectors": {"model", "available", "texts", "data": [base64 of 384 LE float32]}};
  * reply {"status": "needs_vectors", "texts": [...]} (body order, no duplicates); after 3 of them the
    server answers `rejected` / `vectors_unstable`; vector refusals are `invalid_vectors` / `model_mismatch`;
  * `engram_query._pattern_texts(conn, pattern)` -> [texts], embedding patterns only (KeyError for the others),
    through `_texts_<pattern>(conn)`.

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
import os
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

import test_s3a_tool_reads_5297
from _owner_platform import requires_linux_owner
from test_s3a_tool_reads_5297 import ABSENT, Env, FakeOwner, OpenSpy, _guidance, real_owner_process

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
        """One text, or a list of them (what `embed_batch` passes); `encoded` holds the texts either way."""
        if isinstance(text, list):
            self.encoded.extend(text)
            return _Encoded([standin(t, self.full64) for t in text])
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
        self.tool("engram_resolve", target_id=self.questions["target"], resolving_node_id=resolver, coverage="full")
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

    def ask(self, owner, method, payload: str, vectors) -> dict:
        """One request straight into the owner's dispatch: the wire reply dict. `vectors=ABSENT` sends none."""
        params = {"payload_json": payload}
        if vectors is not ABSENT:
            params["vectors"] = vectors
        return owner._dispatch({
            "contract_version": self.ec.CONTRACT_VERSION, "method": method,
            "params": params, "request_id": uuid.uuid4().hex,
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
    call. The B1 cells are also v2 cell 6 (the same vector gives the same ranking on both paths): whole replies,
    ranked ids included, are compared. Mutant: in the server, send the vector of `query` instead of `embed_query or query` (or drop the lent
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
def test_b1_float32_wire_vectors_rank_as_todays_values_on_the_index_path(fx, monkeypatch):
    """B1 (float32). With a model whose values do not fit float32, the owner path (float32 wire vectors) gives the
    direct path's replies (float64 query vectors), both searching the vector index. Mutant: pack the wire
    vector with less precision (round every value to 2 decimals before packing): the similarities and the order
    in the surface and query replies change."""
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


@pytest.mark.parametrize("available", [True, False], ids=["available", "unavailable"])
def test_b2_a_lend_ends_when_its_block_raises(fx, available):
    """B2. An exception inside `lend_vectors` ends the lend: `is_available` and `embed` are today's again.
    Mutant: set the lent state, `yield`, clear it, without `try`/`finally` (or a token reset)."""
    core, name = fx.core, fx.model_name()
    before = core._embedder.embed("outside text", name), core._embedder.embed("lent text", name)
    with pytest.raises(RuntimeError, match="raised inside the lend"):
        with core.lend_vectors({"lent text": [0.25] * DIM}, name, available=available):
            raise RuntimeError("raised inside the lend")
    assert core._embedder.is_available() is True
    assert (core._embedder.embed("outside text", name), core._embedder.embed("lent text", name)) == before


@pytest.mark.parametrize("inner", ["returns", "raises", "unavailable"])
def test_b2_when_a_nested_lend_ends_the_outer_one_is_back(fx, inner):
    """B2. After an inner lend ends (by return, by exception, or one saying available=False), the outer one answers
    again, and only with its own texts. Mutant: on exit, clear the lent state instead of restoring the one that
    was set before."""
    core, name = fx.core, fx.model_name()
    outer_vector, inner_vector = [0.25] * DIM, [0.5] * DIM
    with core.lend_vectors({"outer text": outer_vector}, name):
        with contextlib.suppress(RuntimeError):
            with core.lend_vectors({"inner text": inner_vector}, name, available=inner != "unavailable"):
                if inner != "unavailable":
                    assert core._embedder.embed("inner text", name) == inner_vector
                if inner == "raises":
                    raise RuntimeError("raised inside the inner lend")
        assert core._embedder.is_available() is True
        assert core._embedder.embed("outer text", name) == outer_vector
        with pytest.raises(core.VectorNotLent):
            core._embedder.embed("inner text", name)


@pytest.mark.parametrize("available", [True, False], ids=["available", "unavailable"])
def test_b2_a_lend_is_not_seen_by_another_thread(fx, available):
    """B2. While one thread holds a lend, `is_available` and `embed` on a second thread answer as today, for the
    lent text and for one that was not lent. Mutant: keep the lent state in a module or instance attribute."""
    core, name = fx.core, fx.model_name()
    lend = core.lend_vectors
    lent = [0.25] * DIM
    today = (True, core._embedder.embed("lent text", name), core._embedder.embed("never lent", name))
    go, seen = threading.Event(), []

    def other():
        go.wait(10)
        try:
            seen.append((core._embedder.is_available(), core._embedder.embed("lent text", name),
                         core._embedder.embed("never lent", name)))
        except BaseException as exc:  # recorded, asserted on the lending thread
            seen.append(exc)

    thread = threading.Thread(target=other, daemon=True)
    thread.start()
    with lend({"lent text": lent} if available else {}, name, available=available):
        go.set()
        thread.join(10)
        assert not thread.is_alive(), "the second thread is blocked by the lend"
        assert core._embedder.is_available() is available, "the lend was not active while the other thread ran"
    assert seen == [today], seen


def test_b2_an_unavailable_lend_answers_embed_as_todays_unavailable_embedder(fx, monkeypatch):
    """B2. Inside `lend_vectors({}, model, available=False)`, `embed` returns what today's disabled embedder returns
    and never reaches the model. Mutant: `available=False` changes `is_available` only, or `embed` raises
    `VectorNotLent` there."""
    core, name = fx.core, fx.model_name()
    with monkeypatch.context() as mp:
        mp.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        todays = core._embedder.embed("x", name)
    fx.model.encoded.clear()
    with core.lend_vectors({}, name, available=False):
        assert core._embedder.embed("x", name) == todays
    assert fx.model.encoded == [], fx.model.encoded


def test_control_embed_batch_outside_a_lend_is_todays(fx):
    """Control for the three cells below: outside a lend `embed_batch` loads the model once and embeds in order."""
    name, loads = fx.model_name(), fx.model.loads
    assert fx.core._embedder.embed_batch(["beta text", "alpha text"], name) == [standin("beta text"),
                                                                               standin("alpha text")]
    assert fx.model.encoded == ["beta text", "alpha text"] and fx.model.loads == loads + 1


def test_b2_embed_batch_in_a_lend_returns_the_lent_vectors_in_the_order_asked(fx):
    """B2. All texts lent, one of them asked twice: the lent vectors in the asked order, no model; another model
    name is `LentVectorError`, as for `embed`. Mutant: `embed_batch` left as it is (it loads the model)."""
    core, name, loads = fx.core, fx.model_name(), fx.model.loads
    alpha, beta = [0.25] * DIM, [0.5] * DIM
    with core.lend_vectors({"alpha text": alpha, "beta text": beta}, name):
        assert core._embedder.embed_batch(["beta text", "alpha text", "beta text"], name) == [beta, alpha, beta]
        with pytest.raises(core.LentVectorError):
            core._embedder.embed_batch(["alpha text"], name + "-other")
    assert fx.model.encoded == [] and fx.model.loads == loads, (fx.model.encoded, fx.model.loads - loads)


def test_b2_embed_batch_in_a_lend_raises_for_a_text_that_was_not_lent(fx):
    """B2. One unlent text among lent ones: `VectorNotLent` naming it, and nothing embedded. Mutant: leave the unlent
    text out of the answer, or send it to the model."""
    core, name, loads = fx.core, fx.model_name(), fx.model.loads
    with core.lend_vectors({"alpha text": [0.25] * DIM, "beta text": [0.5] * DIM}, name):
        with pytest.raises(core.VectorNotLent) as missing:
            core._embedder.embed_batch(["alpha text", "never lent", "beta text"], name)
    assert missing.value.text == "never lent"
    assert fx.model.encoded == [] and fx.model.loads == loads, (fx.model.encoded, fx.model.loads - loads)


def test_b2_embed_batch_in_an_unavailable_lend_answers_as_todays_unavailable_embedder(fx, monkeypatch):
    """B2. `available=False`: what `embed_batch` answers today with embeddings disabled (None), no model. Mutant:
    `embed_batch` asks only `is_available` of the real embedder, or raises there."""
    core, name = fx.core, fx.model_name()
    with monkeypatch.context() as mp:
        mp.setenv("ENGRAM_NO_EMBEDDINGS", "1")
        todays = core._embedder.embed_batch(["alpha text"], name)
    assert todays is None
    fx.model.encoded.clear()
    loads = fx.model.loads
    with core.lend_vectors({}, name, available=False):
        assert core._embedder.embed_batch(["alpha text"], name) is None
    assert fx.model.encoded == [] and fx.model.loads == loads, (fx.model.encoded, fx.model.loads - loads)


def _marking_library(tmp_path, monkeypatch) -> Path:
    """Put a stand-in `sentence_transformers` on a child process's path; returns the marker it writes when imported."""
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
    return marker


@requires_linux_owner
@pytest.mark.parametrize("calls", [
    pytest.param([(SURFACE, SURFACE_PAYLOADS[0]), (QUERY, QUERY_PAYLOADS[0])], id="surface-query"),
    pytest.param([(PATTERN, pattern_payload("open_question_answerable")),
                  (PATTERN, pattern_payload("stale_load_bearing"))], id="pattern"),
])
def test_b2_a_real_owner_process_refuses_a_request_without_vectors(fx, monkeypatch, tmp_path, calls):
    """B2. Asked of a separate owner process with no `vectors` block, or `vectors: null`, each method answers the
    typed `invalid_vectors` rejection and the model library stays unimported; the same process then answers a
    request that has one. Mutant: the owner treats a missing block as "nothing lent" and uses its own embedder."""
    marker = _marking_library(tmp_path, monkeypatch)
    sock = fx.ec.socket_path_for_home(fx.home)
    with real_owner_process(fx):
        for method, payload in calls:
            for params in ({"payload_json": payload}, {"payload_json": payload, "vectors": None}):
                res = fx.ec.read(method, params, timeout=10.0, socket_path=sock)
                assert isinstance(res, fx.ec.Rejected) and res.reason == "invalid_vectors", (method, params, res)
        good = fx.ec.read(SURFACE, {"payload_json": SURFACE_PAYLOADS[0], "vectors": fx.vectors(QUERY_TEXT)},
                          timeout=10.0, socket_path=sock)
        assert isinstance(good, fx.ec.Ok), good
    assert not marker.exists(), "the owner process imported the model library"


@requires_linux_owner
def test_b2_a_real_owner_process_never_imports_the_model_library(fx, monkeypatch, tmp_path):
    """B2. A separate owner process, with an importable stand-in `sentence_transformers` that leaves a marker when
    imported, answers surface and both embedding patterns and never imports it. Mutant: in the owner, call the real
    `is_available()` (which imports the library) or load the model while handling one of the three methods."""
    marker = _marking_library(tmp_path, monkeypatch)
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


@requires_linux_owner
def test_b2_a_real_owner_process_answers_surface_without_the_model_library(fx, monkeypatch, tmp_path):
    """The surface arm of the cell above, which also needs the patterns (PR 2). Mutant: as there."""
    marker = _marking_library(tmp_path, monkeypatch)
    direct = fx.call(SURFACE, SURFACE_PAYLOADS[0])
    fx.set_flag(True)
    asked = []
    real_read = fx.ec.read

    def spy_read(method, *a, **k):
        asked.append(method)
        return real_read(method, *a, **k)

    with real_owner_process(fx):
        monkeypatch.setattr(fx.ec, "read", spy_read)
        assert normalise(fx.call(SURFACE, SURFACE_PAYLOADS[0])) == normalise(direct)
        monkeypatch.setattr(fx.ec, "read", real_read)
    assert SURFACE in asked, asked
    assert not marker.exists(), "the owner process imported the model library"


@requires_linux_owner
def test_b1_float32_surface_and_query_rank_as_todays_values_on_the_index_path(fx):
    """The surface and query arms of the float32 cell above, which also needs the patterns (PR 2). Mutant: as
    there."""
    fx.model.full64 = True
    routed = [(SURFACE, SURFACE_PAYLOADS[0]), (SURFACE, SURFACE_PAYLOADS[1])]
    off = [fx.call(*c) for c in routed]
    q_off = fx.call(QUERY, QUERY_PAYLOADS[1])
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        for call, direct in zip(routed, off):
            assert normalise(fx.call(*call)) == normalise(direct), call
        assert SURFACE in tap.served, tap.served
        reply = fx.ask(o, QUERY, QUERY_PAYLOADS[1], fx.vectors(QUERY_TEXT))
    assert reply.get("status") == "ok" and normalise(reply["result"]) == normalise(q_off), reply


# ===================================================================================== B3: the text lists


def _dedup(items):
    return list(dict.fromkeys(items))


def _listed_texts(env, name: str):
    """What the pattern's list gives under the balanced preset, or None for a pattern without a list."""
    conn = env.core._get_db()
    try:
        return env.query_mod._pattern_texts(conn, name)
    except KeyError:
        return None
    finally:
        conn.close()


@requires_linux_owner
@pytest.mark.parametrize("name", PATTERNS)
def test_b3_needs_vectors_names_exactly_the_texts_the_body_embeds(fx, name, monkeypatch):
    """B3. For every registered pattern: the texts the body passes to `embed` on the direct path equal (order,
    no repeats) what `_pattern_texts` lists for `name` and what the owner asks for; a pattern that embeds nothing has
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
    listed = _listed_texts(fx, name)
    assert (listed is not None) == bool(body_texts), (name, listed)
    if listed is not None:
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
        text = env.call(PATTERN, pattern_payload("open_question_answerable"))
    reply = json.loads(text)
    assert reply.get("status") == "rejected" and reply.get("reason") == "vectors_unstable", reply
    assert "nothing was read" not in text, text  # the owner has already read the store
    assert "results" not in reply, reply
    assert tap.served == ["ping"] + [PATTERN] * 3, tap.served
    assert [r["status"] for m, _, r in tap.calls if m == PATTERN] == ["needs_vectors"] * 3


@requires_linux_owner
@pytest.mark.parametrize("available", [True, False], ids=["embedder_available", "embedder_unavailable"])
def test_b4_the_same_text_asked_for_at_every_round_is_refused_after_three(fx, monkeypatch, available):
    """B4. An owner that keeps asking for one text, although it was lent (or nothing can be embedded), is called
    exactly 3 times and the reply is `vectors_unstable`. The stub answers `ok` from the eighth call on, so that a
    wrong build fails and does not hang. Mutant: check the bound only when there is a new text to embed."""
    monkeypatch.setattr(fx.core._embedder, "is_available", lambda: available)
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: _needs_vectors(["the same text"]) if n < 8
                           else {"status": "ok", "result": json.dumps({"canned": True})})
        tap = Tap(o)
        reply = json.loads(fx.call(PATTERN, pattern_payload("open_question_answerable")))
    assert reply.get("status") == "rejected" and reply.get("reason") == "vectors_unstable", reply
    assert tap.served == ["ping"] + [PATTERN] * 3, tap.served


# ===================================================================================== B5: bad vectors


def _bad_block(fx, case: str, text: str):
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
    elif case == "long":
        block["data"] = [encode_vector(good + [0.0])]
    elif case == "nan_last":
        block["data"] = [encode_vector(good[:-1] + [float("nan")])]
    elif case == "inf_last":
        block["data"] = [encode_vector(good[:-1] + [float("inf")])]
    elif case == "data_extra":
        block["data"] = block["data"] * 2
    elif case == "absent":
        return ABSENT
    elif case == "null":
        return None
    elif case == "non_dict":
        return [block]
    elif case == "model_missing":
        del block["model"]
    elif case == "model_not_str":
        block["model"] = 7
    else:
        raise AssertionError(case)
    return block


B5_CASES = ("short", "nan", "inf", "zero", "count", "base64", "model", "long", "nan_last", "inf_last", "data_extra",
            "absent", "null", "non_dict", "model_missing", "model_not_str")
B5_PARAMS = [(case, method) for case in B5_CASES for method in (SURFACE, PATTERN)]
B5_PARAMS += [(case, QUERY) for case in ("short", "nan_last", "model", "data_extra")]  # the query method validates too


@requires_linux_owner
@pytest.mark.parametrize("case,method", B5_PARAMS)
def test_b5_bad_vectors_are_refused_by_name_before_any_search(fx, monkeypatch, case, method):
    """B5. A wrong length (either side), a non-finite value (first or last index), a zero vector, a count mismatch
    (either side), bad base64, a block that is absent, null or not an object, a model that is missing or not a
    string (all `invalid_vectors`) or another model name (`model_mismatch`) is refused before any search runs, while
    the same request with good vectors answers. Mutant: skip the model check (the `model` case), check only
    `len < 384` (`long`) or only the first value (`nan_last`, `inf_last`), or validate after the search."""
    text = Q_CLAY[0] if method == PATTERN else QUERY_TEXT
    payload = {SURFACE: SURFACE_PAYLOADS[0], PATTERN: pattern_payload("open_question_answerable"),
               QUERY: QUERY_PAYLOADS[0]}[method]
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
        good_texts = [QUERY_TEXT] if method != PATTERN else _dedup(
            [fx.ask(o, method, payload, fx.vectors()).get("texts", [None])][0])
        good = fx.ask(o, method, payload, fx.vectors(*good_texts))
    assert good.get("status") == "ok" and searched, good


def _zero_sum_vector() -> list:
    """A unit float32 vector whose components sum to exactly zero."""
    half = _to_float32([math.sqrt(0.5)] * DIM)[0]
    return [half, -half] + [0.0] * (DIM - 2)


def test_control_the_zero_sum_vector_is_a_valid_vector(fx, monkeypatch):
    """Control for the B5 cell below: the vector has 384 finite float32 values, norm 1, component sum exactly 0, and
    today's surface searches with it."""
    vector = _zero_sum_vector()
    assert len(vector) == DIM and all(math.isfinite(x) for x in vector) and _to_float32(vector) == vector
    assert sum(vector) == 0.0 and abs(math.sqrt(sum(x * x for x in vector)) - 1.0) < 1e-6
    monkeypatch.setattr(fx.core._embedder, "embed", lambda text, model: vector)
    assert "error" not in json.loads(fx.call(SURFACE, SURFACE_PAYLOADS[0]))


@requires_linux_owner
@pytest.mark.parametrize("method", [SURFACE, PATTERN])
def test_b5_a_valid_vector_whose_components_sum_to_zero_is_accepted(fx, method):
    """B5 (positive). Vectors that are unit length with a component sum of zero are answered. Mutant: test for the
    zero vector with `sum(v) == 0`."""
    payload = SURFACE_PAYLOADS[0] if method == SURFACE else pattern_payload("open_question_answerable")
    with fx.owner() as o:
        texts = [QUERY_TEXT] if method == SURFACE else fx.ask(o, method, payload, fx.vectors()).get("texts")
        assert texts, "the owner named no texts to lend"
        block = fx.vectors(*texts, data=[encode_vector(_zero_sum_vector())] * len(texts))
        reply = fx.ask(o, method, payload, block)
    assert reply.get("status") == "ok", reply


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
    fx.model.encoded.clear()
    with fx.owner() as o:
        tap = Tap(o)
        on = fx.call(SURFACE, payload)
    assert tap.served == ["ping", SURFACE], (tap.served, on[:300])
    block = tap.calls[1][1]["params"]["vectors"]
    assert block["available"] is False
    assert block["texts"] == [] and block["data"] == [], block["texts"]
    assert normalise(on) == normalise(off)
    assert fx.model.encoded == [], fx.model.encoded


@requires_linux_owner
@pytest.mark.parametrize("name", PATTERNS)
def test_b6_query_pattern_with_the_embedder_down_equals_todays_keyword_only_reply(fx, monkeypatch, name):
    """B6. Every pattern, the server's embedder down: the owner path gives the direct keyword-only reply in ONE call
    (no `needs_vectors` round) and every request carries a block that says available=false. While the owner handles a
    request the disabling variable is removed, so only the block can tell it; no model is reached. Mutant: the
    server says available=true (or sends no block), or the owner asks its own embedder whether it is available."""
    payload = pattern_payload(name)
    up = fx.call(PATTERN, payload)
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    off = fx.call(PATTERN, payload)
    assert (normalise(off) != normalise(up)) == (name in EMBEDDING_PATTERNS), (off, up)
    fx.set_flag(True)
    fx.model.encoded.clear()
    with fx.owner() as o:
        real = o._dispatch

        def owner_side_embedder_up(request, deadline):
            with pytest.MonkeyPatch.context() as mp:
                mp.delenv("ENGRAM_NO_EMBEDDINGS", raising=False)
                return real(request, deadline)

        o._dispatch = owner_side_embedder_up
        tap = Tap(o)
        on = fx.call(PATTERN, payload)
    assert tap.served == ["ping", PATTERN], (tap.served, on[:300])
    blocks = [r["params"].get("vectors") for m, r, _ in tap.calls if m == PATTERN]
    assert [b and b.get("available") for b in blocks] == [False], blocks
    assert blocks[0]["texts"] == [] and blocks[0]["data"] == [], blocks[0]["texts"]
    assert normalise(on) == normalise(off)
    assert fx.model.encoded == [], fx.model.encoded


# ===================================================================================== B7: query and its write


PERSON_NAME = "Amber Basalt Cobalt Dune"  # the query's own words, so the person ranks among the summary results


def _add_person_with_moments(env) -> str:
    reply = json.loads(env.srv.engram_add_person(payload_json=json.dumps({"name": PERSON_NAME})))
    pid = reply["person_id"]
    for description in ("first moment", "second moment"):
        env.tool("engram_add_special_moment", person_id=pid, description=description, node_id=env.ids[0])
    env.embed_all()
    return pid


def _query_write_state(env, pid: str):
    """(the person row, its metadata parsed, {node id: recall_count})."""
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    conn.row_factory = sqlite3.Row
    try:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(nodes)") if r[1] != "embedding"]
        row = dict(conn.execute(f"SELECT {','.join(columns)} FROM nodes WHERE id=?", (pid,)).fetchone())
        counts = dict(conn.execute("SELECT id, COALESCE(recall_count,0) FROM nodes"))
    finally:
        conn.close()
    meta = json.loads(row.pop("metadata"))
    for moment in meta["special_moments"]:
        moment.pop("added_at", None)
    for stamp in ("created_at", "updated_at"):  # the two graphs were built at different instants
        row.pop(stamp, None)
    return row, meta, counts


def _query_write_change(before, after) -> dict:
    """What one call changed: person columns, person metadata keys, recall counts."""
    def changed(a, b):
        return {k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)}

    return {"row": changed(before[0], after[0]), "metadata": changed(before[1], after[1]),
            "recall_counts": changed(before[2], after[2])}


@requires_linux_owner
def test_b7_query_with_the_flag_on_touches_once_and_the_owner_refuses_a_writing_query(own_env):
    """B7. Flag ON: the server runs a default `engram_query` itself (the owner is not asked) and it writes what the
    flag-OFF call writes on an equal graph, once: each result's recall touch and the person's special-moment cursor.
    With refresh_recall=false the store is unchanged; the owner method answers that as the direct path does and
    refuses the default (writing) query with `tool_read_write_refused`, changing nothing. Mutant: route the default
    `query` to the owner, or add an owner-side or server-side step that touches or advances the cursor again (or
    drops the cursor advance) with the flag ON."""
    default = json.dumps({"query": QUERY_TEXT})

    def one_default_call(env, pid):
        before = _query_write_state(env, pid)
        reply = json.loads(env.call(QUERY, default))
        change = _query_write_change(before, _query_write_state(env, pid))
        return reply, change

    plain = own_env()
    pid = _add_person_with_moments(plain)
    direct_reply, direct_change = one_default_call(plain, pid)
    expected_ids = [r["id"] for r in direct_reply["results"]]
    assert pid in expected_ids, direct_reply
    assert direct_change["metadata"] == {"special_moment_cursor": (None, 1)}, direct_change
    assert direct_change["recall_counts"] == {i: (0, 1) for i in expected_ids}, direct_change

    env = own_env()
    assert _add_person_with_moments(env) == pid
    env.set_flag(True)
    with env.owner() as o:
        tap = Tap(o)
        reply, change = one_default_call(env, pid)
        assert [r["id"] for r in reply.get("results", [])] == expected_ids, reply
        assert tap.served == [], tap.served
        assert change == direct_change, (change, direct_change)
        unchanged = env.digest()
        assert "results" in json.loads(env.call(QUERY, QUERY_PAYLOADS[0]))
        assert env.digest() == unchanged, "refresh_recall=false wrote with the flag ON"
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
    numbers (over the cap), or drop the LIMIT 200 from the pattern's list function (the 201 case).

    Size measured by this cell against a throwaway implementation: the vectors of 200 texts are 409,600 bytes of
    base64 (about 400 KB), the full request with these longest claims 771,444 bytes (about 770 KB), under the
    1 MiB cap (1,048,576)."""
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
    listed = _listed_texts(env, name)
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
    loads = fx.model.loads
    reply = json.loads(fx.call(*call))
    assert reply.get("status") == "unavailable" and reply.get("reason") == "down", reply
    assert reply["tool"] == call[0]
    _guidance(reply)
    assert fx.model.encoded == [], fx.model.encoded
    assert fx.model.loads == loads, "the model was loaded for a call that asked the owner for nothing"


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
        loads = fx.model.loads
        reply = json.loads(fx.call(*call))
    finally:
        owner.close()
    assert reply.get("status") == "rejected" and reply.get("reason") == "owner_store_mismatch", reply
    assert owner.ops == ["ping"], owner.ops
    assert fx.model.encoded == [], fx.model.encoded
    assert fx.model.loads == loads, "the model was loaded before the store identity was checked"


# ===================================================================================== B10: the vector index


INDEX_CALLS = [(SURFACE, SURFACE_PAYLOADS[0])] + [(PATTERN, pattern_payload(n)) for n in EMBEDDING_PATTERNS]
INDEX_IDS = ["surface", *EMBEDDING_PATTERNS]
_INDEX_QUERY = re.compile(r"\bvec_nodes\b.*\bMATCH\b", re.S)


class IndexTap:
    """Traces every connection opened from now on and records (thread, connection) for each statement that queries
    the vector table. A statement SQLite cannot prepare (extension not loaded) is never traced."""

    def __init__(self, mp):
        self.hits = []
        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)

            def trace(sql):
                if _INDEX_QUERY.search(sql) and not sql.startswith("--"):
                    self.hits.append((threading.get_ident(), conn))

            conn.set_trace_callback(trace)
            return conn

        mp.setattr(sqlite3, "connect", connect)

    def here(self):
        return [c for t, c in self.hits if t == threading.get_ident()]

    def elsewhere(self):
        return [c for t, c in self.hits if t != threading.get_ident()]


@pytest.mark.parametrize("call", INDEX_CALLS, ids=INDEX_IDS)
def test_control_the_direct_path_queries_the_vector_index(fx, monkeypatch, call):
    """Control for B10: the counter sees the index query of the direct path, so a zero on the owner path means
    something."""
    index = IndexTap(monkeypatch)
    fx.call(*call)
    assert index.here(), call


@requires_linux_owner
@pytest.mark.parametrize("call", INDEX_CALLS, ids=INDEX_IDS)
def test_b10_the_owner_path_queries_the_vector_index_as_the_direct_path_does(fx, monkeypatch, call):
    """B10. Surface and both embedding patterns run at least one index query (`MATCH` on the vector table) on both
    paths, counted on the real connections. Mutant: the owner does not load the extension on its read connection
    (the search then falls back to the Python loop and the owner-side count is zero)."""
    index = IndexTap(monkeypatch)
    direct = fx.call(*call)
    assert index.here(), "no index query on the direct path"
    index.hits.clear()
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        on = fx.call(*call)
    assert call[0] in tap.served, (tap.served, on[:300])
    assert index.elsewhere(), "the owner ran no index query"
    assert index.here() == [], "the server queried the index itself"
    assert normalise(on) == normalise(direct)


def test_control_extension_loading_left_on_is_what_lets_sql_load_an_extension():
    """Control for the next cell: with loading switched on, `load_extension` through SQL works; switched off again it
    is refused as "not authorized"."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    conn = sqlite3.connect(":memory:")
    try:
        conn.enable_load_extension(True)
        conn.execute("SELECT load_extension(?)", (sqlite_vec.loadable_path(),)).fetchall()
        conn.enable_load_extension(False)
        with pytest.raises(sqlite3.OperationalError, match="not authorized"):
            conn.execute("SELECT load_extension(?)", (sqlite_vec.loadable_path(),)).fetchall()
    finally:
        conn.close()


@requires_linux_owner
def test_b10_the_owner_read_connection_refuses_load_extension_after_opening(fx, monkeypatch):
    """B10. On the owner connection that ran the index query, `load_extension` through SQL is refused. Mutant: load
    the extension and leave extension loading switched on."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    index = IndexTap(monkeypatch)
    fx.set_flag(True)
    with fx.owner():
        on = fx.call(*INDEX_CALLS[0])
        owners = index.elsewhere()
        assert owners, ("the owner ran no index query", on[:300])
        with pytest.raises(sqlite3.OperationalError, match="not authorized"):
            owners[0].execute("SELECT load_extension(?)", (sqlite_vec.loadable_path(),)).fetchall()


def _break_vector_extension(mp, fx, sqlite_vec):
    """Every later load of the extension fails, by either route (`sqlite_vec.load` or `load_extension(path)`)."""
    missing = str(fx.base / "no-such-extension")
    mp.setattr(sqlite_vec, "loadable_path", lambda: missing)
    mp.setattr(fx.core, "_VEC_BACKEND_AVAILABLE", fx.core._VEC_BACKEND_AVAILABLE)  # restored at teardown
    return missing


# what a failed load says (the path as given, the loader's words, the exception's type)
_LOAD_FAILURE_WORDS = ("no-such-extension", "cannot open shared object", "No such file", "OperationalError")


def test_control_the_broken_extension_fails_to_load(fx, monkeypatch):
    """Control for the next cell: the breakage really makes `sqlite_vec.load` fail, and its message holds the words
    that cell looks for (the type name aside)."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    missing = _break_vector_extension(monkeypatch, fx, sqlite_vec)
    conn = sqlite3.connect(":memory:")
    try:
        conn.enable_load_extension(True)
        with pytest.raises(sqlite3.OperationalError) as failed:
            sqlite_vec.load(conn)
        said = str(failed.value)
        if sys.platform.startswith("linux"):
            assert missing in said and all(w in said for w in _LOAD_FAILURE_WORDS[:3]), said
    finally:
        conn.close()


def _answer(reply: dict):
    """The part of a surface or pattern reply that says what was found."""
    return [r["id"] for r in reply["results"]] if "results" in reply else reply["match_count"]


@requires_linux_owner
@pytest.mark.parametrize("call", INDEX_CALLS, ids=INDEX_IDS)
def test_b10_an_owner_that_cannot_load_the_extension_says_so_in_the_reply(fx, monkeypatch, call):
    """B10, as changed by #5297 (U4). With loading made to fail in the owner, a call that searches by embedding is
    refused by name, `vector_index_unavailable`: recall has no measured row without the index, and the patterns need
    it. The reply holds nothing of the failure itself: not the extension path, not the exception's words or type.
    Mutant: fall back to the Python loop, or add the exception text to the reply."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    direct = json.loads(fx.call(*call))
    assert "vector_index" not in direct, direct
    fx.set_flag(True)
    missing = _break_vector_extension(monkeypatch, fx, sqlite_vec)
    with fx.owner() as o:
        tap = Tap(o)
        text = fx.call(*call)
    on = json.loads(text)
    assert call[0] in tap.served, (tap.served, on)
    assert (on.get("status"), on.get("reason")) == ("rejected", "vector_index_unavailable"), on
    assert [w for w in (missing, *_LOAD_FAILURE_WORDS) if w in text] == [], text


@requires_linux_owner
def test_b10_with_a_row_for_recall_without_the_index_the_reply_says_vector_index_unavailable(fx, monkeypatch):
    """The name and place of the field: top-level `vector_index`, value `unavailable`. A `missing` row is planted
    in the table, so recall answers by keywords."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    call = (SURFACE, json.dumps({"query": QUERY_TEXT, "top_k": 10, "semantic": True,
                                 "include_query_embedding": True}))
    fx.set_flag(True)
    monkeypatch.setattr(fx.eo, "MEASURED_LIGHT",
                        fx.eo.MEASURED_LIGHT + (fx.eo.MEASURED_LIGHT[0]._replace(index="missing"),))
    missing = _break_vector_extension(monkeypatch, fx, sqlite_vec)
    with fx.owner():
        text = fx.call(*call)
    on = json.loads(text)
    assert on.get("vector_index") == "unavailable" and on.get("match_count", 0) >= 1, on
    assert [w for w in (missing, *_LOAD_FAILURE_WORDS) if w in text] == [], text


# ===================================================================================== v2 3b: the server opens nothing


OPEN_CALLS = [(SURFACE, SURFACE_PAYLOADS[0])] + [(PATTERN, pattern_payload(n)) for n in PATTERNS]
OPEN_IDS = ["surface", *PATTERNS]


@pytest.mark.parametrize("call", OPEN_CALLS, ids=OPEN_IDS)
def test_control_the_open_counter_sees_the_flag_off_call(fx, monkeypatch, call):
    """Control for v2 3b: with the flag OFF the same counter is above zero."""
    fx.call(*call)  # one-time setup and schema bootstrap
    spy = OpenSpy(fx, monkeypatch)
    fx.call(*call)
    assert spy.attributed, call


@requires_linux_owner
@pytest.mark.parametrize("call", OPEN_CALLS, ids=OPEN_IDS)
def test_v2_3b_with_the_flag_on_the_server_opens_the_store_zero_times(fx, monkeypatch, call):
    """v2 3b. Flag ON: surface and every pattern open the store zero times on the server's side, counted at
    `sqlite3.connect` with the store's path and at `_get_db` (the schema bootstrap is S-3a's named exception).
    Mutant: the server opens the store to collect the pattern's texts, or runs any part of the body itself."""
    fx.call(*call)
    spy = OpenSpy(fx, monkeypatch)
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        spy.records.clear()  # the owner started on this thread: its start-up opens are not the server's
        reply = fx.call(*call)
        opens = [(kind, [n for _, n in stack][-4:]) for kind, _, stack in spy.attributed]
    assert call[0] in tap.served, (tap.served, reply[:300])
    assert opens == [], opens


# ===================================================================================== v2 9 and 10


@requires_linux_owner
def test_v2_9_after_a_call_that_raised_the_next_one_on_the_thread_uses_its_own_vectors(fx, monkeypatch):
    """v2 9. Two requests dispatched on ONE thread, the first raising inside the lent call. Nothing lent is left on
    the thread, and the second sees its own vector and a read lender. Mutant: set the lent vectors or the
    connection without restoring them on an exception, or keep the first call's vectors."""
    core = fx.core
    first, second = standin(QUERY_TEXT), standin("nickel opal pearl quartz")
    assert first != second
    real = fx.query_mod._search_nodes
    seen = []

    def probe(*args, **kwargs):
        conn = core._get_db()
        seen.append((core._embedder.embed(QUERY_TEXT, fx.model_name()), isinstance(conn, core.LentConnection)))
        if len(seen) == 1:
            raise RuntimeError("raised inside the lent call")
        return real(*args, **kwargs)

    monkeypatch.setattr(fx.query_mod, "_search_nodes", probe)
    with fx.owner() as o:
        raised = fx.ask(o, SURFACE, SURFACE_PAYLOADS[0], fx.vectors(QUERY_TEXT, data=[encode_vector(first)]))
        assert raised.get("reason") == "tool_read_body_failed", raised
        assert core._LENT_PROVIDER.get() is None
        assert core._embedder.embed("not lent to anyone", fx.model_name()) == standin("not lent to anyone")
        reply = fx.ask(o, SURFACE, SURFACE_PAYLOADS[0], fx.vectors(QUERY_TEXT, data=[encode_vector(second)]))
    assert reply.get("status") == "ok", reply
    assert seen[0] == (first, True), seen[0][1]
    assert seen[1:] and all(s == (second, True) for s in seen[1:]), [s[1] for s in seen]


@requires_linux_owner
def test_v2_10_a_writing_query_is_refused_at_its_write_statement(own_env):
    """v2 10 (the `engram_query` arm; S-3a's own cell covers a generic body). A default `engram_query` asked of the
    owner method issues its recall UPDATE on the read connection, is refused at that statement, and no row
    changes. Mutant: give this method a writable connection."""
    env = own_env()
    with env.owner() as o:
        digest = env.digest()
        reply = env.ask(o, QUERY, json.dumps({"query": QUERY_TEXT}), env.vectors(QUERY_TEXT))
        assert reply.get("status") == "rejected" and reply.get("reason") == "tool_read_write_refused", reply
        refused = o._heavy.lent.refused_writes
        assert refused and refused[0][0].lstrip().upper().startswith("UPDATE"), refused
    assert env.digest() == digest, "a row changed"


# ===================================================================================== C1: the owner refuses


def _stub_tool_answers(owner, answer):
    """The owner's ping stays real; its n-th tool request (from 1) is answered with `answer(n)`."""
    real = owner._dispatch
    count = []

    def dispatch(request, deadline):
        if request.get("method") == "ping":
            return real(request, deadline)
        count.append(1)
        return answer(len(count))

    owner._dispatch = dispatch


def _assert_refusal(reply: dict, tool: str, refusal: dict):
    """S-3a's form for a rejected owner reply, carrying the owner's reason, detail and remedy."""
    assert set(reply) == {"status", "tool", "reason", "error", "detail", "remedy"}, reply
    assert (reply["status"], reply["tool"]) == ("rejected", tool), reply
    assert {k: reply[k] for k in ("reason", "detail", "remedy")} == {k: refusal[k] for k in
                                                                    ("reason", "detail", "remedy")}, reply
    assert refusal["reason"] in reply["error"], reply


@requires_linux_owner
@pytest.mark.parametrize("call,reason", [
    pytest.param(call, reason, id=f"{name}-{reason}")
    for reason in ("model_mismatch", "invalid_vectors") for name, call in zip(INDEX_IDS, INDEX_CALLS)
] + [pytest.param((PATTERN, pattern_payload("stale_load_bearing")), "model_mismatch",
                  id="stale_load_bearing-model_mismatch")])  # a pattern that embeds nothing
def test_c1_a_refusal_from_the_owner_reaches_the_agent_and_nothing_else_happens(fx, monkeypatch, call, reason):
    """C1. The owner answers the tool request `rejected`: the agent gets that refusal, after ONE tool request, with
    nothing embedded after it and no store open on the server's side. Mutant: on a rejection, run the direct body,
    answer keyword-only, or ask again."""
    refusal = {"status": "rejected", "reason": reason, "detail": "the owner's detail", "remedy": "the owner's remedy"}
    spy = OpenSpy(fx, monkeypatch)
    encoded_at_refusal = []

    def refuse(_n):
        encoded_at_refusal.append(len(fx.model.encoded))
        return dict(refusal)

    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, refuse)
        tap = Tap(o)
        spy.records.clear()  # the owner started on this thread
        reply = json.loads(fx.call(*call))
        opens = [(kind, [n for _, n in stack][-4:]) for kind, _, stack in spy.attributed]
    _assert_refusal(reply, call[0], refusal)
    assert tap.served == ["ping", call[0]], tap.served
    assert encoded_at_refusal == [len(fx.model.encoded)], (encoded_at_refusal, fx.model.encoded)
    assert opens == [], opens


@requires_linux_owner
@pytest.mark.parametrize("call", INDEX_CALLS[:2], ids=INDEX_IDS[:2])
def test_c1_an_owner_configured_for_another_model_is_reported_not_worked_around(fx, monkeypatch, call):
    """C1 (real owner). A real in-process owner that reads another embedding model from `config.json` than the server
    does (the file names the other model while the owner starts and while it handles a request) refuses with
    `model_mismatch`, and the agent gets that refusal. Mutant: the server answers without the owner, or
    keyword-only."""
    config = fx.home / "config.json"
    spy = OpenSpy(fx, monkeypatch)
    fx.set_flag(True)
    servers = config.read_bytes()
    other = json.loads(servers)
    other["embedding"] = {"model": fx.model_name() + "-other"}
    owners = json.dumps(other).encode("utf-8")
    encoded_at_answer = []
    config.write_bytes(owners)
    try:
        with fx.owner() as o:
            config.write_bytes(servers)
            real = o._dispatch

            def with_the_owners_config(request, deadline):
                if request.get("method") == "ping":
                    return real(request, deadline)
                config.write_bytes(owners)
                try:
                    return real(request, deadline)
                finally:
                    config.write_bytes(servers)
                    encoded_at_answer.append(len(fx.model.encoded))

            o._dispatch = with_the_owners_config
            tap = Tap(o)
            spy.records.clear()
            reply = json.loads(fx.call(*call))
            opens = [(kind, [n for _, n in stack][-4:]) for kind, _, stack in spy.attributed]
    finally:
        config.write_bytes(servers)
    assert tap.served == ["ping", call[0]], (tap.served, reply)
    refusal = tap.calls[1][2]
    assert (refusal["status"], refusal["reason"]) == ("rejected", "model_mismatch"), refusal
    _assert_refusal(reply, call[0], refusal)
    assert encoded_at_answer == [len(fx.model.encoded)], (encoded_at_answer, fx.model.encoded)
    assert opens == [], opens


@requires_linux_owner
@pytest.mark.parametrize("reason", ["model_mismatch", "invalid_vectors"])
def test_c1_a_refusal_after_a_needs_vectors_round_reaches_the_agent(fx, monkeypatch, reason):
    """C1 (later round). The owner asks for two texts, then refuses: the agent gets that refusal after exactly two
    tool requests, the two texts embedded once each before the second and nothing after it, no store open on the
    server's side. Mutant: a rejection is passed on only from the first request; a later one runs the direct body or
    answers keyword-only."""
    refusal = {"status": "rejected", "reason": reason, "detail": "the owner's detail", "remedy": "the owner's remedy"}
    texts = ["first wanted text", "second wanted text"]
    spy = OpenSpy(fx, monkeypatch)
    encoded_at_refusal = []

    def answer(n):
        if n == 1:
            return {"status": "needs_vectors", "texts": texts}
        encoded_at_refusal.append(sorted(fx.model.encoded))
        return dict(refusal)

    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, answer)
        tap = Tap(o)
        spy.records.clear()
        reply = json.loads(fx.call(PATTERN, pattern_payload("open_question_answerable")))
        opens = [(kind, [n for _, n in stack][-4:]) for kind, _, stack in spy.attributed]
    _assert_refusal(reply, PATTERN, refusal)
    assert tap.served == ["ping", PATTERN, PATTERN], tap.served
    assert encoded_at_refusal == [sorted(texts)], encoded_at_refusal
    assert sorted(fx.model.encoded) == sorted(texts), fx.model.encoded
    assert opens == [], opens


@requires_linux_owner
def test_c1_a_request_over_the_byte_cap_is_the_clients_refusal_passed_on(fx):
    """C1. The owner lists 200 texts long enough that the request carrying them and their vectors is over the client's
    byte cap: the agent gets the client's `request_too_large` in S-3a's form, with this tool's remedy, and the owner
    sees no second tool request. Mutant: swallow that refusal and answer keyword-only, or cut the list until the request fits."""
    cap = fx.ec.MAX_REQUEST_BYTES
    vector_bytes = len(encode_vector(standin("x")))
    length = (cap - 200 * vector_bytes) // 200 + 100  # over the cap only together with the vectors
    texts = [f"{i:03d}".ljust(length, "x") for i in range(200)]
    assert sum(len(t) for t in texts) < cap < sum(len(t) for t in texts) + 200 * vector_bytes
    # the client's own refusal of an over-cap request (it is refused before any socket is opened)
    clients = fx.ec.read(PATTERN, {"padding": "x" * cap}, socket_path=fx.ec.socket_path_for_home(fx.home))
    assert isinstance(clients, fx.ec.Rejected) and clients.reason == "request_too_large", clients
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: {"status": "needs_vectors", "texts": texts} if n == 1
                           else {"status": "ok", "result": json.dumps({"canned": True})})
        tap = Tap(o)
        reply = json.loads(fx.call(PATTERN, pattern_payload("open_question_answerable")))
    said = re.fullmatch(rf"request is (\d+) bytes, over the {cap}-byte cap", str(reply.get("detail")))
    assert said and int(said.group(1)) > cap, {k: str(v)[:200] for k, v in reply.items()}
    _assert_refusal(reply, PATTERN, {"reason": clients.reason, "detail": said.group(0),
                                     "remedy": _OWN_REMEDY["request_too_large"]})
    assert "owner REFUSED" not in reply["error"], reply  # the client refused it; the owner never saw it
    assert reply["error"] == (f"[ENGRAM: the request for {PATTERN} to the engramd owner was REFUSED (reason: "
                              "request_too_large); there is no answer and the store was not read directly.]"), reply
    assert tap.served == ["ping", PATTERN], tap.served


@requires_linux_owner
def test_f_a_surface_request_over_the_byte_cap_is_not_said_to_be_refused_by_the_owner(fx):
    """`engram_surface` sends the embedded text twice, so a long enough query is over the client's byte cap. The client
    refuses before anything is sent, and the text does not say the owner refused. Mutant: keep "the owner REFUSED"."""
    query = "x" * (fx.ec.MAX_REQUEST_BYTES // 2)
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        reply = json.loads(fx.call(SURFACE, json.dumps({"query": query})))
    assert (reply.get("status"), reply.get("reason")) == ("rejected", "request_too_large"), str(reply)[:500]
    assert "owner REFUSED" not in reply["error"], reply["error"]
    assert reply["error"] == (f"[ENGRAM: the request for {SURFACE} to the engramd owner was REFUSED (reason: "
                              "request_too_large); there is no answer and the store was not read directly.]")
    assert tap.served == ["ping"], tap.served


# ===================================================================================== C3: what needs_vectors may ask


OUT_OF_BOUNDS_TEXTS = {
    "too_many": [f"wanted text {i}" for i in range(201)],
    "not_a_list": "amber basalt",
    "holds_a_non_string": ["amber basalt", 7],  # the good one first: check all before embedding any
    "missing_key": ABSENT,  # a `needs_vectors` reply with no `texts` at all
}


def _needs_vectors(texts) -> dict:
    return {"status": "needs_vectors"} if texts is ABSENT else {"status": "needs_vectors", "texts": texts}


def _assert_invalid_texts(text: str, listed):
    """The refusal in S-3a's six-key form; the wording of detail and remedy is free, no listed text is echoed."""
    reply = json.loads(text)
    assert set(reply) == {"status", "tool", "reason", "error", "detail", "remedy"}, sorted(reply)
    assert (reply["status"], reply["reason"], reply["tool"]) == ("rejected", "invalid_texts", PATTERN), reply
    assert "invalid_texts" in reply["error"], reply
    assert "nothing was read" not in text, text  # the owner has already read the store
    assert all(isinstance(reply[k], str) and reply[k].strip() for k in ("detail", "remedy")), reply
    items = [] if listed is ABSENT else [listed] if isinstance(listed, str) else listed
    assert [t for t in items if isinstance(t, str) and t in text] == [], reply


@requires_linux_owner
@pytest.mark.parametrize("case", sorted(OUT_OF_BOUNDS_TEXTS))
def test_c3_texts_out_of_bounds_are_refused_before_anything_is_embedded(fx, case):
    """C3. A `needs_vectors` reply that lists 201 texts, is not a list, holds a non-string or has no `texts`:
    `rejected` / `invalid_texts`, nothing embedded, no second request. Mutant: no bound, truncation to 200, checking
    each text as it is embedded, or reading a missing key as an empty list."""
    listed = OUT_OF_BOUNDS_TEXTS[case]
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: _needs_vectors(listed))
        tap = Tap(o)
        text = fx.call(PATTERN, pattern_payload("open_question_answerable"))
    _assert_invalid_texts(text, listed)
    assert tap.served == ["ping", PATTERN], tap.served
    assert fx.model.encoded == [], fx.model.encoded[:3]


@requires_linux_owner
@pytest.mark.parametrize("case", sorted(OUT_OF_BOUNDS_TEXTS))
def test_c3_texts_out_of_bounds_in_a_later_round_are_refused_too(fx, case):
    """C3 (later round). The first reply lists two good texts, the second is out of bounds: the same refusal after
    two tool requests, with only the first list embedded. Mutant: check the list of the first reply only."""
    listed = OUT_OF_BOUNDS_TEXTS[case]
    good = ["first good text", "second good text"]
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: _needs_vectors(good if n == 1 else listed))
        tap = Tap(o)
        text = fx.call(PATTERN, pattern_payload("open_question_answerable"))
    _assert_invalid_texts(text, listed)
    assert tap.served == ["ping", PATTERN, PATTERN], tap.served
    assert sorted(fx.model.encoded) == sorted(good), fx.model.encoded[:3]


@requires_linux_owner
def test_c3_exactly_two_hundred_texts_are_embedded_and_sent_on(fx):
    """C3 (positive). 200 listed texts are each embedded once (one `embed` call each, or a batch) and all sent with
    their vectors in the next request.
    Mutant: a bound of `< 200`, or sending only part of what was embedded."""
    texts = [f"wanted text {i}" for i in range(200)]
    canned = json.dumps({"canned": True})
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: {"status": "needs_vectors", "texts": texts} if n == 1
                           else {"status": "ok", "result": canned})
        tap = Tap(o)
        reply = fx.call(PATTERN, pattern_payload("open_question_answerable"))
    assert reply == canned, reply
    assert tap.served == ["ping", PATTERN, PATTERN], tap.served
    assert sorted(fx.model.encoded) == sorted(texts), len(fx.model.encoded)
    sent = tap.calls[2][1]["params"]["vectors"]
    assert dict(zip(sent["texts"], sent["data"])) == {t: encode_vector(standin(t)) for t in texts}
    assert len(sent["texts"]) == len(sent["data"]) == 200, len(sent["texts"])


# ===================================================================================== D: the request deadline


_SLOW_SQL = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<200000) "
             "SELECT COUNT(*) FROM c")


def _ask_with_deadline(env, owner, method, params, seconds: float) -> dict:
    """One request whose EXECUTION deadline is `seconds` from now."""
    return owner._dispatch({
        "contract_version": env.ec.CONTRACT_VERSION, "method": method,
        "params": params, "request_id": uuid.uuid4().hex,
    }, time.monotonic() + env.eo.READ_RESPONSE_RESERVE + seconds)


@requires_linux_owner
@pytest.mark.parametrize("ending", ["returns", "raises"])
def test_d_a_body_that_swallows_the_interrupt_is_answered_with_the_deadline_rejection(own_env, monkeypatch, ending):
    """D(a). A body whose statement the deadline stopped, and which swallowed the interrupt, gets the deadline
    rejection, whether it then returns a normal string or raises something else. Mutant: decide from the exception
    that reaches the owner (today's code), or only when the body returned."""
    env = own_env(graph=False)
    tool_reads = sys.modules["engram_tool_reads"]
    interrupted = []

    def swallower(payload_json="{}"):
        conn = env.core._get_db()
        time.sleep(1.2)
        try:
            conn.execute(_SLOW_SQL).fetchall()
        except sqlite3.OperationalError as exc:
            interrupted.append(str(exc))
        if ending == "raises":
            raise ValueError("after the swallowed interrupt")
        return json.dumps({"nothing": "found"})

    monkeypatch.setattr(tool_reads, "engram_list", swallower)
    with env.owner() as o:
        reply = _ask_with_deadline(env, o, "engram_list", {"payload_json": "{}"}, 1.0)
    assert interrupted == ["interrupted"], interrupted
    assert (reply.get("status"), reply.get("reason")) == ("rejected", "deadline_exceeded"), reply


@requires_linux_owner
def test_d_surface_stopped_inside_the_semantic_search_is_the_deadline_rejection(own_env, monkeypatch):
    """D(b). `engram_surface` through the real body, the deadline passing inside `_semantic_search`, which catches
    the interrupt and, in the owner (no Python loop, #5297), raises `SemanticSearchNotRun` (the body then ranks by
    keywords): the reply is the deadline
    rejection, not a keyword answer. Mutant: as D(a)."""
    env = own_env(graph=False)
    real_arm = env.eo._arm_read_deadline
    monkeypatch.setattr(env.eo, "_arm_read_deadline", lambda conn, dl, **kw: real_arm(conn, dl, **{**kw, "n": 1}))
    real = env.core._semantic_search
    answered = []

    def late(conn, *args, **kwargs):
        time.sleep(1.2)
        try:
            return real(conn, *args, **kwargs)
        except env.core.SemanticSearchNotRun as exc:
            answered.append(exc.reason)
            raise
        finally:
            # No later statement may be stopped too, or its interrupt would leave the body and hide this one.
            conn.set_progress_handler(None, 0)

    monkeypatch.setattr(env.core, "_semantic_search", late)
    with env.owner() as o:
        reply = _ask_with_deadline(
            env, o, SURFACE, {"payload_json": SURFACE_PAYLOADS[0], "vectors": env.vectors(QUERY_TEXT)}, 1.0)
    assert answered == ["vector_index_unavailable"], "the search must have been stopped and have reported that it did not run"
    assert (reply.get("status"), reply.get("reason")) == ("rejected", "deadline_exceeded"), reply


@requires_linux_owner
def test_d_control_a_body_inside_the_deadline_is_unaffected_and_so_is_the_next_call(own_env, monkeypatch):
    """D(c). A body that ends before the deadline answers normally, and after a call that was cut off the next one
    on the same connection answers normally too. Mutant: the "was stopped" mark is kept on the connection."""
    env = own_env(graph=False)
    tool_reads = sys.modules["engram_tool_reads"]
    real = tool_reads.engram_list

    def cut_off(payload_json="{}"):
        time.sleep(1.2)
        with contextlib.suppress(sqlite3.OperationalError):
            env.core._get_db().execute(_SLOW_SQL).fetchall()
        return "{}"

    params = {"payload_json": "{}"}
    with env.owner() as o:
        before = _ask_with_deadline(env, o, "engram_list", params, 20.0)
        conn = o._heavy.conn
        monkeypatch.setattr(tool_reads, "engram_list", cut_off)
        _ask_with_deadline(env, o, "engram_list", params, 1.0)
        monkeypatch.setattr(tool_reads, "engram_list", real)
        after = _ask_with_deadline(env, o, "engram_list", params, 20.0)
        assert o._heavy.conn is conn
    assert before.get("status") == "ok" and after == before, (before, after)


# ===================================================================================== E: a failed vector load


@requires_linux_owner
def test_e_a_failed_load_leaves_the_global_alone_is_logged_once_and_is_remembered(own_env, monkeypatch, caplog):
    """E (contract 5). After the owner's load of sqlite-vec failed, `_VEC_BACKEND_AVAILABLE` is what it was (embedding
    writes keep mirroring), one log line was written for two recalls, each recall is refused by name (#5297: no row
    covers recall without the index), and an S-3a tool, on the other lane, still answers. Mutant: load with
    `engram_core._load_vec_extension`."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    env = own_env(graph=False)
    _break_vector_extension(monkeypatch, env, sqlite_vec)
    assert env.core._VEC_BACKEND_AVAILABLE is True
    params = {"payload_json": SURFACE_PAYLOADS[0], "vectors": env.vectors(QUERY_TEXT)}

    def load_lines():
        return [r for r in caplog.records if "sqlite-vec" in r.getMessage()]

    with caplog.at_level("WARNING", logger="engramd_owner"), env.owner() as o:
        first = env.ask(o, SURFACE, params["payload_json"], params["vectors"])
        second = env.ask(o, SURFACE, params["payload_json"], params["vectors"])
        assert len(load_lines()) == 1, caplog.text
        other = _ask_with_deadline(env, o, "engram_list", {"payload_json": "{}"}, 20.0)
    assert env.core._VEC_BACKEND_AVAILABLE is True
    assert [r.get("reason") for r in (first, second)] == ["vector_index_unavailable"] * 2, (first, second)
    assert other.get("status") == "ok" and "vector_index" not in json.loads(other["result"]), other
    assert len(load_lines()) <= 2, caplog.text


# ===================================================================================== F: the other contract points


@pytest.mark.parametrize("what", ["unlent", "other_model"])
def test_f_a_vector_error_is_not_answered_as_an_empty_search(fx, monkeypatch, what):
    """F (contract 2). `VectorNotLent` and `LentVectorError` pass the catch-all of `_semantic_search`; any other
    error there still answers []. Mutant: leave the catch-all as it was."""
    core = fx.core
    name = fx.model_name() if what == "unlent" else fx.model_name() + "-other"
    expected = core.VectorNotLent if what == "unlent" else core.LentVectorError
    conn = core._get_db()
    try:
        with core.lend_vectors({"lent": [0.25] * DIM}, name):
            with pytest.raises(expected):
                core._semantic_search(conn, "never lent")
        monkeypatch.setattr(core._embedder, "embed", lambda text, model: 1 / 0)
        assert core._semantic_search(conn, "never lent") == []
    finally:
        conn.close()


def test_f_the_second_embed_of_surface_passes_a_vector_error_through(fx, monkeypatch):
    """F (contract 2). The query-embedding call of `_surface_impl` does not turn `VectorNotLent` into None; another
    error there still does. Mutant: leave its `except Exception` as it was."""
    core = fx.core
    errors = [core.VectorNotLent("x")]

    def raising(text, model):
        raise errors[0]

    with monkeypatch.context() as mp:
        mp.setattr(core, "_semantic_search", lambda *a, **k: [])
        mp.setattr(fx.query_mod, "_search_nodes", lambda *a, **k: {
            "results": [{"id": fx.ids[0], "type": "observation_factual"}], "keyword_matches": 1,
            "semantic_matches": 0, "semantic_available": True})
        mp.setattr(core._embedder, "embed", raising)
        with pytest.raises(core.VectorNotLent):
            fx.query_mod._surface_impl(query="q", include_query_embedding=True)
        errors[0] = RuntimeError("other")
        reply = json.loads(fx.query_mod._surface_impl(query="q", include_query_embedding=True))
    assert reply["query_embedding"] is None, reply


BAD_PAYLOADS = ["not json", "[1]", json.dumps({"query": "q", "bogus": 1}), json.dumps({"top_k": 3})]


@requires_linux_owner
def test_f_a_payload_the_body_refuses_gets_the_same_reply_and_nothing_is_embedded(fx):
    """F (contract 6). Bad JSON, a non-object, an unknown field, no `query`: the flag-ON reply is
    the flag-OFF reply and no text is embedded. Mutant: embed before looking at the payload."""
    off = [fx.call(SURFACE, p) for p in BAD_PAYLOADS]
    assert all("error" in json.loads(r) for r in off), off
    fx.set_flag(True)
    fx.model.encoded.clear()
    with fx.owner() as o:
        tap = Tap(o)
        for payload, direct in zip(BAD_PAYLOADS, off):
            assert fx.call(SURFACE, payload) == direct, payload
    assert fx.model.encoded == [], fx.model.encoded
    assert SURFACE in tap.served


@requires_linux_owner
@pytest.mark.parametrize("payload,embedded", [
    ({"query": QUERY_TEXT, "semantic": False}, []),
    ({"query": QUERY_TEXT, "semantic": False, "include_query_embedding": True}, [QUERY_TEXT]),
    ({"query": QUERY_TEXT, "embed_query": "nickel opal"}, ["nickel opal"]),
    ({"query": ""}, []),
])
def test_f_surface_embeds_only_what_the_body_will_need(fx, payload, embedded):
    """F (contract 6). The server embeds `embed_query` if given else `query`, and only if `semantic` or
    `include_query_embedding` is truthy; the reply equals the direct one. Mutant: always embed `query`."""
    text = json.dumps(payload)
    direct = fx.call(SURFACE, text)
    fx.set_flag(True)
    fx.model.encoded.clear()
    with fx.owner() as o:
        tap = Tap(o)
        on = fx.call(SURFACE, text)
    assert normalise(on) == normalise(direct), (on, direct)
    assert fx.model.encoded == embedded, fx.model.encoded
    assert tap.served == ["ping", SURFACE], tap.served


NOT_A_STRING = [
    pytest.param({"query": QUERY_TEXT, "embed_query": 5}, id="embed_query-int"),
    pytest.param({"query": QUERY_TEXT, "embed_query": ["a"]}, id="embed_query-list"),
    pytest.param({"query": QUERY_TEXT, "embed_query": {"a": 1}}, id="embed_query-dict"),
    pytest.param({"query": 5}, id="query-int"),
    pytest.param({"query": ["a"]}, id="query-list"),
]


@requires_linux_owner
@pytest.mark.parametrize("payload", NOT_A_STRING)
def test_f_a_text_that_is_not_a_string_is_refused_and_nothing_is_embedded(fx, payload):
    """F. A truthy `query` or `embed_query` that is not a string is never answered as an empty search: the owner's
    body fails and nothing is embedded. Mutant: drop the type check of the lent seam (a list or dict then raises
    TypeError, which `_semantic_search` answers with [])."""
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        reply = fx.call(SURFACE, json.dumps(payload))
    parsed = json.loads(reply)
    assert (parsed.get("status"), parsed.get("reason")) == ("rejected", "tool_read_body_failed"), reply
    assert EMBED_FLAG in reply, reply
    assert fx.model.encoded == [], fx.model.encoded
    assert tap.served == ["ping", SURFACE], tap.served


def test_f_a_lend_refuses_a_text_that_is_not_a_string(fx):
    """F. Inside a lend, `embed` and every item of `embed_batch` must be strings: LentVectorError, never the
    TypeError of an unhashable lookup. Mutant: as above."""
    core = fx.core
    name = fx.model_name()
    with core.lend_vectors({"lent": [0.25] * DIM}, name):
        with pytest.raises(core.LentVectorError):
            core._embedder.embed(["a"], name)
        with pytest.raises(core.LentVectorError):
            core._embedder.embed_batch(["lent", ["a"]], name)


@requires_linux_owner
def test_f_a_model_that_fails_to_load_lends_an_unavailable_block(fx, monkeypatch):
    """F (contract 6). `embed` returns None for a non-empty text: the block says available=false with empty lists.
    Mutant: send available=true with an empty list (the owner then refuses the unlent text)."""
    fx.set_flag(True)
    monkeypatch.setattr(fx.core._embedder, "embed", lambda text, model: None)
    with fx.owner() as o:
        tap = Tap(o)
        reply = json.loads(fx.call(SURFACE, SURFACE_PAYLOADS[0]))
    assert "match_count" in reply, reply
    assert reply["match_count"] >= 1, reply  # the keyword hits are answered
    block = tap.calls[1][1]["params"]["vectors"]
    assert (block["available"], block["texts"], block["data"]) == (False, [], []), block


@requires_linux_owner
def test_f_the_refusals_of_the_new_tools_name_their_own_flag(fx, monkeypatch):
    """F (contract 8). The `unavailable` reply, the unknown-operation remedy and the owner's body-failed remedy of
    `engram_surface` name `engramd.embedding_reads_via_owner`; those of an S-3a tool still name its flag. Mutant:
    reuse S-3a's texts unchanged."""
    fx.set_flag(True)
    down = fx.call(SURFACE, SURFACE_PAYLOADS[0])
    assert EMBED_FLAG in down and "tool_reads_via_owner" not in down, down
    monkeypatch.setattr(fx.query_mod, "_search_nodes", lambda *a, **k: 1 / 0)
    with fx.owner() as o:
        failed = fx.call(SURFACE, SURFACE_PAYLOADS[0])
        assert json.loads(failed)["reason"] == "tool_read_body_failed", failed
        assert EMBED_FLAG in failed and "tool_reads_via_owner" not in failed, failed
        del o._methods[SURFACE]
        unknown = fx.call(SURFACE, SURFACE_PAYLOADS[0])
    assert json.loads(unknown)["reason"] == "unknown_operation", unknown
    assert EMBED_FLAG in unknown and "tool_reads_via_owner" not in unknown, unknown
    old = fx.srv._tool_read_unavailable("engram_stats", "down", "d", [], [])
    assert "engramd.tool_reads_via_owner" in old and EMBED_FLAG not in old, old


@requires_linux_owner
def test_f_the_two_flags_are_independent(fx):
    """F (contract 9). With only S-3a's flag ON, surface runs in this process; with only the new flag ON, an S-3a
    tool does. Mutant: one reader for both."""
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        fx.call("engram_stats", "{}")
        assert tap.served == [], tap.served
        fx.set_flag(ABSENT)
        cfg_path = fx.home / "config.json"
        cfg = json.loads(cfg_path.read_text())
        cfg.setdefault("engramd", {})["tool_reads_via_owner"] = True
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        try:
            fx.call(SURFACE, SURFACE_PAYLOADS[0])
            assert tap.served == [], tap.served
        finally:
            del cfg["engramd"]["tool_reads_via_owner"]
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")


@requires_linux_owner
@pytest.mark.parametrize("case", ["extra_param", "extra_block_key", "duplicate_texts", "available_not_bool"])
def test_f_a_request_with_other_shapes_is_refused(fx, case):
    """F (contract 4). Params are exactly the two names and the block exactly its four keys. Mutant: ignore extras."""
    block = fx.vectors(QUERY_TEXT)
    params = {"payload_json": SURFACE_PAYLOADS[0], "vectors": block}
    if case == "extra_param":
        params["extra"] = 1
    elif case == "extra_block_key":
        block["extra"] = 1
    elif case == "duplicate_texts":
        block["texts"] = block["texts"] * 2
        block["data"] = block["data"] * 2
    else:
        block["available"] = 1
    with fx.owner() as o:
        reply = o._dispatch({"contract_version": fx.ec.CONTRACT_VERSION, "method": SURFACE, "params": params,
                             "request_id": uuid.uuid4().hex}, time.monotonic() + 30)
    reason = "invalid_params" if case == "extra_param" else "invalid_vectors"
    assert (reply.get("status"), reply.get("reason")) == ("rejected", reason), reply
    assert QUERY_TEXT not in json.dumps(reply), reply


# ===================================================================================== G: engram_query_pattern


OQA, ECHO, STALE = "open_question_answerable", "recent_resolution_echo", "stale_load_bearing"


def _refused(reply: dict, reason: str) -> bool:
    return (reply.get("status"), reply.get("reason")) == ("rejected", reason)


def _calibration_lines(env) -> list:
    path = Path(env.core.DATA_DIR) / "pattern_query_telemetry.jsonl"
    return path.read_text().splitlines() if path.exists() else []


@requires_linux_owner
@pytest.mark.parametrize("listed", [[], ["some other text"]], ids=["empty", "lacks_the_asked_text"])
def test_g_a_list_that_disagrees_with_the_body_is_a_body_failure(fx, monkeypatch, caplog, listed):
    """G (contract 2). The body asks for a text that the pattern's list does not give: `tool_read_body_failed`,
    logged, never a `needs_vectors`. Mutant: answer `needs_vectors` with whatever the list gave."""
    monkeypatch.setattr(fx.query_mod, "_texts_open_question_answerable", lambda conn: list(listed))
    with caplog.at_level("WARNING", logger="engramd_owner"), fx.owner() as o:
        reply = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())
    assert _refused(reply, "tool_read_body_failed"), reply
    assert "texts" not in reply, reply
    assert [r for r in caplog.records if "the body raised" in r.getMessage()], caplog.text


PATTERN_REFUSED = ["not json", "[1]", json.dumps({"preset": "balanced"}),
                   json.dumps({"pattern_name": OQA, "bogus": 1}), json.dumps({"pattern_name": "nope"}),
                   json.dumps({"pattern_name": OQA, "preset": "nope"})]


@requires_linux_owner
def test_g_a_pattern_payload_the_body_refuses_gets_the_same_reply_in_one_call(fx):
    """G (contract 2). Bad JSON, an unknown field, pattern or preset: the flag-ON reply is the flag-OFF reply, in one
    tool call, and nothing is embedded. Mutant: ask for the texts before running the body."""
    off = [fx.call(PATTERN, p) for p in PATTERN_REFUSED]
    assert all("error" in json.loads(r) for r in off), off
    fx.set_flag(True)
    fx.model.encoded.clear()
    with fx.owner() as o:
        tap = Tap(o)
        for payload, direct in zip(PATTERN_REFUSED, off):
            assert fx.call(PATTERN, payload) == direct, payload
    assert tap.served == ["ping", PATTERN] * len(PATTERN_REFUSED), tap.served
    assert fx.model.encoded == [], fx.model.encoded


@requires_linux_owner
@pytest.mark.parametrize("ending", ["raises", "swallows"])
def test_g_the_deadline_covers_the_list_query(fx, monkeypatch, ending):
    """G (contract 3). A request stopped in the pattern's list query is the deadline rejection. Mutant: run the list
    query outside the armed connection (after the handler is cleared)."""
    stopped = []
    real = fx.query_mod._texts_open_question_answerable

    def late(conn):
        time.sleep(1.2)
        try:
            conn.execute(_SLOW_SQL).fetchall()
        except sqlite3.OperationalError as exc:
            stopped.append(str(exc))
            if ending == "raises":
                raise
        return real(conn)

    monkeypatch.setattr(fx.query_mod, "_texts_open_question_answerable", late)
    with fx.owner() as o:
        reply = _ask_with_deadline(
            fx, o, PATTERN, {"payload_json": pattern_payload(OQA), "vectors": fx.vectors()}, 1.0)
    assert stopped == ["interrupted"], stopped
    assert _refused(reply, "deadline_exceeded"), reply


@requires_linux_owner
def test_g_a_needs_vectors_reply_obeys_the_byte_limit_of_an_answer(fx, monkeypatch):
    """G (contract 4). At the limit the reply goes out; one byte over it is the typed `result_too_large`. Mutant: the
    limit is applied to answers only."""
    with fx.owner() as o:
        reply = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())
        assert reply.get("status") == "needs_vectors", reply
        size = len(json.dumps(reply).encode("utf-8"))
        monkeypatch.setattr(fx.eo, "MAX_READ_RESPONSE_BYTES", size)
        at = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())
        monkeypatch.setattr(fx.eo, "MAX_READ_RESPONSE_BYTES", size - 1)
        over = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())
    assert at == reply, at
    assert _refused(over, "result_too_large") and "texts" not in over, over


@requires_linux_owner
def test_g_only_the_pattern_method_can_receive_needs_vectors(fx):
    """G (contract 5). The client types `needs_vectors` for `engram_query_pattern` alone; for any other method it is
    an unrecognized status, `Unavailable(protocol)`. Mutant: type the status whatever the method."""
    sock = fx.ec.socket_path_for_home(fx.home)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: {"status": "needs_vectors", "texts": ["wanted"]})
        pattern = fx.ec.read(PATTERN, {}, timeout=10.0, socket_path=sock)
        others = [fx.ec.read(m, {}, timeout=10.0, socket_path=sock) for m in (SURFACE, QUERY, "engram_list")]
        fx.set_flag(True)
        surface = json.loads(fx.call(SURFACE, SURFACE_PAYLOADS[0]))
    assert isinstance(pattern, fx.ec.NeedsVectors) and pattern.texts == ["wanted"], pattern
    for other in others:
        assert isinstance(other, fx.ec.Unavailable) and other.reason == "protocol", other
        assert "unrecognized status" in other.detail, other
    assert (surface.get("status"), surface.get("reason")) == ("unavailable", "protocol"), surface


def _batch_returns_none(texts, model):
    return None


def _batch_raises(texts, model):
    raise RuntimeError("the model broke on zzmarkerword")


@requires_linux_owner
@pytest.mark.parametrize("batch,type_name", [(_batch_returns_none, "EmbedderReturnedNothing"),
                                             (_batch_raises, "RuntimeError")], ids=["returns_none", "raises"])
def test_g_a_model_that_fails_between_the_calls_is_refused_and_asks_no_more(fx, monkeypatch, capsys, batch,
                                                                            type_name):
    """G (contract 7). `embed_batch` returns None or raises after the owner named its texts: `unavailable` /
    `vectors_not_prepared`, one tool request in all, no usage event, without the error's text. Mutant: ask once more
    without vectors (an empty result reads as "no such nodes"), treat None as an empty list, or count the call."""
    events, outcomes, _ = _usage_spy(fx, monkeypatch)
    fx.set_flag(True)
    monkeypatch.setattr(fx.core._embedder, "embed_batch", batch)
    with fx.owner() as o:
        tap = Tap(o)
        capsys.readouterr()  # the owner's start
        text = fx.call(PATTERN, pattern_payload(OQA))
        err = capsys.readouterr().err
    _assert_not_prepared(text, f"preparing the vectors for this request failed in this server process ({type_name}); "
                               "the owner had asked for them, and no further request was sent",
                         "there is no answer", err, type_name)
    assert tap.served == ["ping", PATTERN], (tap.served, text[:300])
    assert (events, outcomes) == ([], [])


_OWN_REMEDY = {
    "request_too_large": ("no argument of this tool makes the request smaller: the texts come from the store; set "
                          f"engramd.{EMBED_FLAG} to false in $ENGRAM_HOME/config.json to run it in the server "
                          "process"),
    "deadline_exceeded": ("the call did not finish inside the owner's deadline: this pattern is slow on this store, "
                          "or it waited behind another read. Retry once; if it is refused again, set "
                          f"engramd.{EMBED_FLAG} to false in $ENGRAM_HOME/config.json to run it in the server "
                          "process"),
}


@requires_linux_owner
@pytest.mark.parametrize("call", [INDEX_CALLS[1], INDEX_CALLS[0]], ids=["query_pattern", "surface"])
@pytest.mark.parametrize("reason", sorted(_OWN_REMEDY))
def test_g_the_pattern_tool_names_a_remedy_its_caller_can_use(fx, reason, call):
    """G. A `request_too_large` or `deadline_exceeded` refusal of `engram_query_pattern` carries a remedy that names
    the setting; reason and detail are the refusal's. `engram_surface` (control) keeps the refusal's own remedy.
    Mutant: replace the remedy for every tool, or for neither reason."""
    tool = call[0]
    refusal = {"status": "rejected", "reason": reason, "detail": "the owner's detail", "remedy": "the owner's remedy"}
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: dict(refusal))
        reply = json.loads(fx.call(*call))
    expected = dict(refusal, remedy=_OWN_REMEDY[reason]) if tool == PATTERN else refusal
    _assert_refusal(reply, tool, expected)


@requires_linux_owner
@pytest.mark.parametrize("count", [1, 3], ids=["fewer", "more"])
def test_g_a_wrong_number_of_vectors_is_refused(fx, monkeypatch, count):
    """G (contract 7). `embed_batch` returns another number of vectors than texts: a typed refusal and no further
    request. Mutant: zip the two, which drops the rest."""
    fx.set_flag(True)
    monkeypatch.setattr(fx.core._embedder, "embed_batch", lambda texts, model: [standin("x")] * count)
    with fx.owner() as o:
        _stub_tool_answers(o, lambda n: {"status": "needs_vectors", "texts": ["one", "two"]})
        tap = Tap(o)
        text = fx.call(PATTERN, pattern_payload(OQA))
    reply = json.loads(text)
    assert _refused(reply, "vector_count_mismatch"), reply
    assert reply["status"] == "rejected" and "nothing was read" not in text, text
    assert set(reply) == {"status", "tool", "reason", "error", "detail", "remedy"}, reply
    assert tap.served == ["ping", PATTERN], tap.served


def _usage_spy(fx, mp):
    """(usage events, outcome records, `reached` records), each with the thread that wrote it."""
    events, outcomes, reached = [], [], []

    def emit(**kw):
        events.append((threading.get_ident(), kw))
        return "uid"

    def outcome(**kw):
        if kw.get("event_type") == "engram.tool.engram_call":
            outcomes.append((threading.get_ident(), kw))
        return True

    mp.setattr(fx.query_mod, "emit_if_initialized", emit)
    mp.setattr(fx.query_mod, "write_telemetry_record", outcome)
    mp.setattr(fx.srv, "write_telemetry_record", lambda **kw: reached.append(kw))
    return events, outcomes, reached


@requires_linux_owner
@pytest.mark.parametrize("name", [OQA, ECHO, STALE])
def test_g_one_usage_event_per_call_from_the_server_with_the_same_fields(fx, monkeypatch, name):
    """G (contracts 8 and 10). Direct and owner path: one `engram_call` event, one outcome record and one `reached`
    record per agent call, written on the caller's thread, with equal fields. Mutant: leave the event in the body
    (the owner emits it, or nobody does), or emit once per owner call."""
    events, outcomes, reached = _usage_spy(fx, monkeypatch)
    payload = pattern_payload(name)
    direct = json.loads(fx.call(PATTERN, payload))
    off = [list(events), list(outcomes), list(reached)]
    for log in (events, outcomes, reached):
        log.clear()
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        fx.call(PATTERN, payload)
    assert len(tap.served) == (3 if name in EMBEDDING_PATTERNS else 2), tap.served
    assert [len(x) for x in off] == [1, 1, 1], off
    assert [events, outcomes, reached] == off
    assert events[0][0] == threading.get_ident()
    assert events[0][1]["data"]["result_count"] == direct["total_matches"]


@requires_linux_owner
def test_g_no_usage_event_after_a_refusal_or_an_error_reply(fx, monkeypatch):
    """G (contract 8). A reply that holds `error` emits nothing: owner down, `vectors_unstable`, a refused payload.
    Mutant: emit after every owner exchange."""
    events, outcomes, _ = _usage_spy(fx, monkeypatch)
    fx.set_flag(True)
    down = json.loads(fx.call(PATTERN, pattern_payload(OQA)))
    with fx.owner() as o:
        bad = json.loads(fx.call(PATTERN, json.dumps({"pattern_name": OQA, "preset": "nope"})))
        _stub_tool_answers(o, lambda n: {"status": "needs_vectors", "texts": [f"round {n}"]})
        unstable = json.loads(fx.call(PATTERN, pattern_payload(OQA)))
    assert down["status"] == "unavailable" and "error" in bad and unstable["reason"] == "vectors_unstable"
    assert (events, outcomes) == ([], [])


@requires_linux_owner
def test_g_the_calibration_file_gains_one_line_per_answered_call_from_the_owner(fx, monkeypatch):
    """G (contract 9). The line is written by the owner, in the same data directory and with the same fields as on the
    direct path; a `needs_vectors` round writes none. Mutant: write a line in the round that asks for texts, or
    write it from the server."""
    writers = []
    real = fx.query_mod._pattern_telemetry_log
    monkeypatch.setattr(fx.query_mod, "_pattern_telemetry_log",
                        lambda *a: writers.append(threading.get_ident()) or real(*a))

    def entry(line):
        return {k: v for k, v in json.loads(line).items() if k != "timestamp"}

    base = len(_calibration_lines(fx))
    fx.call(PATTERN, pattern_payload(OQA))
    direct = _calibration_lines(fx)[base:]
    writers.clear()
    fx.set_flag(True)
    with fx.owner() as o:
        asked = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())
        assert asked.get("status") == "needs_vectors" and len(_calibration_lines(fx)) == base + 1, asked
        fx.call(PATTERN, pattern_payload(OQA))
    new = _calibration_lines(fx)[base + 1:]
    assert len(direct) == len(new) == 1 and entry(new[0]) == entry(direct[0]), (direct, new)
    assert len(writers) == 1 and writers[0] != threading.get_ident(), writers


@requires_linux_owner
def test_g_a_call_the_deadline_refused_leaves_no_calibration_line(fx, monkeypatch):
    """G (contract 9, "one line per ANSWERED call"). The searches are stopped and swallow it, so the body runs to its
    end and logs (the stub swallows the owner's refusal of the Python loop, #5297); the owner refuses the call. Mutant: write the line as soon as the body logs it."""
    real_arm = fx.eo._arm_read_deadline
    real = fx.core._semantic_search
    answered = []
    not_run = []

    def late(conn, *args, **kwargs):
        if not answered:
            time.sleep(1.2)
        try:
            answered.append(real(conn, *args, **kwargs))
        except fx.core.SemanticSearchNotRun as exc:
            not_run.append(exc.reason)
            answered.append([])
        return answered[-1]

    with fx.owner() as o:
        texts = fx.ask(o, PATTERN, pattern_payload(OQA), fx.vectors())["texts"]
        monkeypatch.setattr(fx.eo, "_arm_read_deadline",
                            lambda conn, dl, **kw: real_arm(conn, dl, **{**kw, "n": 1}))
        monkeypatch.setattr(fx.core, "_semantic_search", late)
        base = len(_calibration_lines(fx))
        reply = _ask_with_deadline(
            fx, o, PATTERN, {"payload_json": pattern_payload(OQA), "vectors": fx.vectors(*texts)}, 1.0)
    assert answered and all(a == [] for a in answered), answered
    assert not_run, "no search was stopped"
    assert _refused(reply, "deadline_exceeded"), reply
    assert len(_calibration_lines(fx)) == base


@requires_linux_owner
@pytest.mark.parametrize("value", [ABSENT, False], ids=["absent", "false"])
def test_g_flag_absent_or_false_takes_the_direct_path(fx, value):
    """G (contract 11, control). The owner is asked nothing, this process embeds, the reply is what the tool's body
    gives, and the refusals are byte for byte the ones the tool gave before it had an owner route. Mutant: route
    when the key is written at all."""
    fx.set_flag(value)
    with fx.owner() as o:
        tap = Tap(o)
        for name in PATTERNS:
            body = fx.query_mod._query_pattern_impl(pattern_name=name)
            assert normalise(fx.call(PATTERN, pattern_payload(name))) == normalise(body), name
        unknown = fx.call(PATTERN, json.dumps({"pattern_name": OQA, "bogus": 1}))
        missing = fx.call(PATTERN, "{}")
    assert unknown == json.dumps({"error": "Unknown fields in payload_json: ['bogus']. Allowed: "
                                           "['cosine_threshold_override', 'min_confidence_override', 'pattern_name', "
                                           "'preset', 'summary_top_k', 'top_k_override']"}), unknown
    assert missing == json.dumps({"error": "payload_json must include required field 'pattern_name'"}), missing
    assert tap.served == [] and fx.model.encoded, (tap.served, fx.model.encoded)


@requires_linux_owner
def test_g_nothing_but_the_written_boolean_turns_the_route_on(fx, monkeypatch):
    """G (contract 12, control). Neither a value that is not the boolean `true`, nor every other owner setting, nor an
    environment variable routes the call. Mutant: read the key as truthy, or let another setting imply it."""
    path = fx.home / "config.json"
    before = path.read_bytes()
    named = set()
    for source in SRC.rglob("*.py"):
        named |= set(re.findall(r"\b\w+_via_owner\b", source.read_text(encoding="utf-8")))
    others = {k: True for k in named - {EMBED_FLAG} if not k.startswith("_")}
    assert "tool_reads_via_owner" in others, others
    for env_name in ("ENGRAM_EMBEDDING_READS_VIA_OWNER", "ENGRAMD_EMBEDDING_READS_VIA_OWNER",
                     "ENGRAM_ENGRAMD_EMBEDDING_READS_VIA_OWNER", "EMBEDDING_READS_VIA_OWNER"):
        monkeypatch.setenv(env_name, "1")
    try:
        with fx.owner() as o:
            tap = Tap(o)
            for value in (ABSENT, "true", 1, "yes", [True], {"on": True}, None):
                cfg = json.loads(before)
                cfg["engramd"] = {**cfg.get("engramd", {}), **others}
                if value is not ABSENT:
                    cfg["engramd"][EMBED_FLAG] = value
                path.write_text(json.dumps(cfg), encoding="utf-8")
                assert "results" in json.loads(fx.call(PATTERN, pattern_payload(OQA))), value
    finally:
        path.write_bytes(before)
    assert PATTERN not in tap.served, tap.served


def test_g_no_shipped_step_writes_or_defaults_the_setting():
    """G (contract 12, control). Only the server, the owner and the tool-body module read the setting; three more files
    name it once each, in a message that says when sqlite-vec is off. It is not on the default-ON list: no install or
    upgrade step, template or script can turn it on by name. Mutant: an installer or upgrade step that writes it, a
    second naming line in a message-only file, or a `DEFAULT_ON` entry."""
    repo = SRC.parent.parent
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=repo, capture_output=True, check=True).stdout
    naming = []
    for rel in listed.decode("utf-8").split("\0"):
        if not rel or rel.startswith(("tests/", "docs/")) or not (repo / rel).is_file():
            continue
        if EMBED_FLAG.encode() in (repo / rel).read_bytes():
            naming.append(rel)
    message_only = ["src/engram/engram_core.py", "src/engram/hooks/claude/engram-session-start-hook.py",
                    "src/engram/skills/claude/engram-health-exam/SKILL.md"]
    assert sorted(naming) == sorted(message_only + ["src/engram/engram_tool_reads.py", "src/engram/engramd_owner.py",
                                                    "src/engram/server.py"]), naming
    for rel in message_only:
        assert (repo / rel).read_bytes().count(EMBED_FLAG.encode()) == 1, rel
    sys.path.insert(0, str(SRC))
    try:
        import engramd_owner_flags
    finally:
        sys.path.remove(str(SRC))
    assert EMBED_FLAG not in engramd_owner_flags.DEFAULT_ON


@requires_linux_owner
def test_g_an_owner_without_the_vector_index_says_so_only_where_a_lent_vector_was_used(fx, monkeypatch):
    """G (contract 18), as changed by #5297 (U4). The embedding pattern is refused in ONE request, with no
    `needs_vectors` round, and a pattern that embeds nothing answers without the field. Mutant: ask for the vectors
    first, or add the field to every pattern reply of such an owner."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    fx.set_flag(True)
    _break_vector_extension(monkeypatch, fx, sqlite_vec)
    with fx.owner() as o:
        tap = Tap(o)
        embedding = json.loads(fx.call(PATTERN, pattern_payload(ECHO)))
        asked = [r for m, _, r in tap.calls if m == PATTERN]
        plain = json.loads(fx.call(PATTERN, pattern_payload(STALE)))
    assert len(asked) == 1 and asked[0].get("reason") == "vector_index_unavailable", asked
    assert embedding.get("reason") == "vector_index_unavailable", embedding
    assert "vector_index" not in plain and "results" in plain, plain


@requires_linux_owner
def test_g_a_request_that_the_stores_texts_push_over_the_cap_is_refused_before_it_is_sent(own_env):
    """G (contract 20). 200 open questions too long to be lent in one request: the client's `request_too_large`
    reaches the agent after one tool request; nothing is split or dropped. Mutant: cut the texts to fit."""
    env = own_env(graph=False)
    env.tool("engram_ask", question=_long_claim(0))
    for i in range(1, 200):
        env.add_question(f"longquestion{i:03d} " + "amber basalt " * 310)
    env.embed_all()
    assert "results" in json.loads(env.call(PATTERN, pattern_payload(OQA)))
    env.set_flag(True)
    env.model.encoded.clear()
    with env.owner() as o:
        tap = Tap(o)
        reply = json.loads(env.call(PATTERN, pattern_payload(OQA)))
    assert _refused(reply, "request_too_large"), {k: str(v)[:200] for k, v in reply.items()}
    assert tap.served == ["ping", PATTERN], tap.served
    assert len(env.model.encoded) == 200, len(env.model.encoded)


# ===================================================================================== preparing the vectors fails


def _unavailable_error(headline: str, flag: str = EMBED_FLAG) -> str:
    return (f"[ENGRAM UNAVAILABLE: {headline}. "
            f"engramd.{flag} is ON, so this server never reads the store directly.]")


@requires_linux_owner
@pytest.mark.parametrize("broken,error_type", [("_get_embedding_config", RuntimeError), ("is_available", KeyError)])
def test_f_a_failure_while_preparing_the_vector_is_not_reported_as_a_client_bug(fx, monkeypatch, capsys, broken,
                                                                              error_type):
    """An error raised while the request's vectors are prepared in this process: `unavailable` /
    `vectors_not_prepared`, naming the error's type and this call's flag, never its text, with no tool request sent to
    the owner and no store open here. The headline does not blame the owner, and stderr gets one line with the type
    and the innermost frame. Mutant: leave `params()` under the `client_raised` handler, or put the message
    into the detail or the stderr line, or narrow the handler to one error type."""
    marker = "zzmarkerword"

    def boom(*args, **kwargs):
        raise error_type(f"broken while preparing {marker}")

    real = fx.srv._surface_vectors

    def prepare(payload_json, no_vector=None):
        with monkeypatch.context() as mp:  # broken only while the vectors are prepared
            target = fx.core if broken == "_get_embedding_config" else fx.core._embedder
            mp.setattr(target, broken, boom)
            return real(payload_json)

    monkeypatch.setattr(fx.srv, "_surface_vectors", prepare)
    spy = OpenSpy(fx, monkeypatch)
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        spy.records.clear()  # the owner started on this thread
        capsys.readouterr()
        text = fx.call(SURFACE, SURFACE_PAYLOADS[0])
        err = capsys.readouterr().err
        opens = [(kind, [n for _, n in stack][-4:]) for kind, _, stack in spy.attributed]
    reply = json.loads(text)
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "vectors_not_prepared"), reply
    assert reply["tool"] == SURFACE, reply
    assert reply["detail"] == ("preparing the vectors for this request failed in this server process "
                               f"({error_type.__name__}); the owner was not asked"), reply
    assert "could not be prepared in this server" in reply["error"], reply
    assert "did not answer" not in reply["error"], reply
    assert reply["error"] == _unavailable_error(
        f"the vectors for {SURFACE} could not be prepared in this server, so nothing was read"), reply
    assert reply["human_steps"][0] == ("Report the Detail line and the '[engram tool-reads]' line in the MCP "
                                       "server's stderr."), reply
    lines = [line for line in err.splitlines() if "preparing the vectors failed" in line]
    where = f"{Path(__file__).name}:{boom.__code__.co_firstlineno + 1} in boom"
    assert lines == [f"[engram tool-reads] preparing the vectors failed: {error_type.__name__} at {where}"], err
    assert marker not in err and json.loads(SURFACE_PAYLOADS[0])["query"] not in err, err
    assert marker not in text, text
    assert f"engramd.{EMBED_FLAG}" in text and "tool_reads_via_owner" not in text, text
    assert tap.served == ["ping"], tap.served
    assert opens == [], opens
    assert fx.model.encoded == [], fx.model.encoded


@requires_linux_owner
def test_control_the_owner_client_raising_on_the_tool_call_is_client_raised(fx, monkeypatch):
    """Control. The vectors are prepared and then `ec.read` itself raises on the tool request: still `client_raised`.
    Mutant: widen the preparation's handler to cover the tool request."""
    real = fx.ec.read

    def read(method, *args, **kwargs):
        if method == "ping":
            return real(method, *args, **kwargs)
        raise RuntimeError("the client broke")

    fx.set_flag(True)
    with fx.owner():
        monkeypatch.setattr(fx.ec, "read", read)
        reply = json.loads(fx.call(SURFACE, SURFACE_PAYLOADS[0]))
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "client_raised"), reply
    assert reply["detail"] == "the owner client raised RuntimeError", reply
    assert "did not answer" not in reply["error"], reply
    assert reply["error"] == _unavailable_error(
        f"the engramd owner's client failed in this server during {SURFACE}, so there is no answer"), reply


@requires_linux_owner
def test_f_a_client_that_cannot_be_loaded_is_not_reported_as_an_owner_that_did_not_answer(fx, monkeypatch):
    """The client's import fails: `unavailable` / `client_unavailable`, and the headline says the owner was not asked.
    Mutant: keep the owner-did-not-answer headline."""
    fx.set_flag(True)
    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "engramd_client", None)  # `import engramd_client` raises
        reply = json.loads(fx.call(SURFACE, SURFACE_PAYLOADS[0]))
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "client_unavailable"), reply
    assert "did not answer" not in reply["error"], reply
    assert reply["error"] == _unavailable_error(
        f"the engramd owner's client could not be loaded in this server, so {SURFACE} was not asked for and "
        "nothing was read"), reply


@requires_linux_owner
def test_control_an_owner_that_is_down_keeps_the_owner_did_not_answer_headline(fx):
    """Control. Nothing listening: the headline is the one that blames the owner, whole. Mutant: use a new headline
    for every `unavailable` reply."""
    fx.set_flag(True)
    reply = json.loads(fx.call(SURFACE, SURFACE_PAYLOADS[0]))
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "down"), reply
    assert reply["error"] == _unavailable_error(
        f"the engramd owner did not answer {SURFACE}"), reply


@requires_linux_owner
def test_an_owner_that_does_not_answer_the_second_call_is_not_said_to_have_read_nothing(fx, monkeypatch):
    """The owner answers the first tool request with `needs_vectors` and never answers the second: `unavailable` /
    `timeout`. It has read the store by then, so the reply does not say that nothing was read. Mutant: keep
    "so nothing was read" in the default headline."""
    released, asked = threading.Event(), []

    def answer(n):
        asked.append(n)
        if n == 1:
            return _needs_vectors(["one", "two"])
        released.wait(30)
        return {"status": "ok", "result": "{}"}

    monkeypatch.setattr(fx.srv, "TOOL_READ_OWNER_TIMEOUT_S", 3.0)
    fx.set_flag(True)
    with fx.owner() as o:
        _stub_tool_answers(o, answer)
        try:
            text = fx.call(PATTERN, pattern_payload(OQA))
        finally:
            released.set()
    reply = json.loads(text)
    assert asked == [1, 2], asked
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "timeout"), reply
    assert "nothing was read" not in text, text


@requires_linux_owner
def test_the_client_raising_on_the_second_call_is_not_said_to_have_read_nothing(fx, monkeypatch):
    """The first tool request is answered by the owner (`needs_vectors`) and `ec.read` raises on the second:
    `unavailable` / `client_raised`, and no claim that nothing was read. Mutant: keep "so nothing was read" in the
    `client_raised` headline."""
    real = fx.ec.read
    answers = []

    def read(method, *args, **kwargs):
        if method != "ping" and answers:
            raise RuntimeError("the client broke")
        answer = real(method, *args, **kwargs)
        if method != "ping":
            answers.append(answer)
        return answer

    fx.set_flag(True)
    with fx.owner():
        monkeypatch.setattr(fx.ec, "read", read)
        text = fx.call(PATTERN, pattern_payload(OQA))
    reply = json.loads(text)
    assert len(answers) == 1 and isinstance(answers[0], fx.ec.NeedsVectors), answers
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "client_raised"), reply
    assert "nothing was read" not in text, text


@requires_linux_owner
def test_b10_an_owner_that_cannot_load_the_extension_says_nothing_when_no_vector_was_used(fx, monkeypatch):
    """B10. Loading fails in the owner, but the call searches by keywords only (`semantic: false`), so no lent vector
    is used: no `vector_index` key, and the reply is the direct path's. Mutant: add the token whenever vectors were
    lent."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    payload = json.dumps({"query": QUERY_TEXT, "semantic": False})
    direct = fx.call(SURFACE, payload)
    assert json.loads(direct)["match_count"] >= 1, direct
    fx.set_flag(True)
    _break_vector_extension(monkeypatch, fx, sqlite_vec)
    with fx.owner() as o:
        tap = Tap(o)
        on = fx.call(SURFACE, payload)
        assert o._heavy.vec_failed is True, "the owner never tried to load the extension"
    assert tap.served == ["ping", SURFACE], tap.served
    assert "vector_index" not in json.loads(on), on
    assert normalise(on) == normalise(direct), (on, direct)


# ===================================================================================== G: the lists, by pattern


def test_g_the_patterns_with_a_list_are_the_patterns_that_embed(fx, monkeypatch):
    """G (contract 1). The names `_pattern_texts` answers for are the names whose body asks the embedder for a text.
    Mutant: drop one branch, or add a pattern that embeds without one."""
    real = fx.core._embedder.embed
    embed, listed = set(), set()
    for name in PATTERNS:
        asked = []
        with monkeypatch.context() as mp:
            mp.setattr(fx.core._embedder, "embed", lambda text, model: asked.append(text) or real(text, model))
            fx.call(PATTERN, pattern_payload(name))
        if asked:
            embed.add(name)
        if _listed_texts(fx, name) is not None:
            listed.add(name)
    assert embed and listed == embed, (sorted(listed), sorted(embed))


# ===================================================================================== G: the skills folder

# Built, not written out: no node id appears in a committed file.
CITED_BESIDE, CITED_BY_VARIABLE = "ob" + "_900001", "ob" + "_900002"


def _skill_file(root: Path, text: str) -> Path:
    path = root / "skills" / "some-skill" / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _flat_plugin(tmp_path, cited: str) -> Path:
    """The modules laid out as in the installed plugin (at its root, `skills/` beside them), with one skill file."""
    root = tmp_path / "plugin"
    shutil.copytree(SRC, root, ignore=shutil.ignore_patterns("skills", "__pycache__"))
    _skill_file(root, f"See `{cited}`.\n")
    return root


def _cited_in_a_fresh_process(root: Path, tmp_path, plugin_root=None) -> list:
    """The ids the protection scan reads as cited, by the copy of `engram_query` in `root`."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environ = {k: v for k, v in os.environ.items() if k != "CLAUDE_PLUGIN_ROOT"}
    environ.update(HOME=str(home), ENGRAM_HOME=str(home / "data"), ENGRAM_CLAUDE_MD_PATH=str(home / "none.md"))
    if plugin_root is not None:
        environ["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    code = ("import json, engram_query as q; "
            "print(json.dumps([q.__file__, sorted(q._load_protection_surfaces()[0])]))")
    out = subprocess.run([sys.executable, "-c", code], cwd=root, env=environ, capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    loaded, cited = json.loads(out.stdout.splitlines()[-1])
    assert Path(loaded).resolve().parent == root.resolve(), loaded
    return cited


def test_g_without_the_plugin_root_variable_the_skills_beside_the_module_protect(tmp_path):
    """G (contract 2a). Installed layout, `CLAUDE_PLUGIN_ROOT` unset: an id named in a skill file is cited. Mutant:
    read the skills only under the variable."""
    root = _flat_plugin(tmp_path, CITED_BESIDE)
    assert _cited_in_a_fresh_process(root, tmp_path) == [CITED_BESIDE]


def test_g_the_plugin_root_variables_skills_folder_wins(tmp_path):
    """G (contract 2b, control). The variable names a root with a `skills` folder: that folder is read, and the one
    beside the module is not. Mutant: prefer the folder beside the module, or read both."""
    root = _flat_plugin(tmp_path, CITED_BESIDE)
    other = tmp_path / "other"
    _skill_file(other, f"See `{CITED_BY_VARIABLE}`.\n")
    assert _cited_in_a_fresh_process(root, tmp_path, plugin_root=other) == [CITED_BY_VARIABLE]


def test_g_a_plugin_root_without_a_skills_folder_leaves_the_folder_beside_the_module(tmp_path):
    """G (contract 2). The variable is set but holds no `skills` directory: the folder beside the module is read.
    Mutant: take the variable's path whenever the variable is set."""
    root = _flat_plugin(tmp_path, CITED_BESIDE)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _cited_in_a_fresh_process(root, tmp_path, plugin_root=empty) == [CITED_BESIDE]


@requires_linux_owner
def test_g_an_owner_started_without_the_plugin_root_protects_what_the_server_does(own_env, monkeypatch, tmp_path):
    """G (contract 2c). A real owner process started WITHOUT `CLAUDE_PLUGIN_ROOT` and a direct call WITH it give the
    same `stale_load_bearing` reply, on a store where a skill file protects one node. Mutant: the owner reads no skill
    file without the variable."""
    env = own_env()
    monkeypatch.setenv("ENGRAM_CLAUDE_MD_PATH", str(tmp_path / "none.md"))
    root = _flat_plugin(tmp_path, "nothing")
    payload = pattern_payload(STALE)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    unprotected = [r["id"] for r in json.loads(env.call(PATTERN, payload))["results"]]
    assert unprotected, "the store must give the pattern something to protect"
    cited = unprotected[0]
    _skill_file(root, f"See `{cited}`.\n")
    direct = env.call(PATTERN, payload)
    assert cited not in [r["id"] for r in json.loads(direct)["results"]], direct
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT")
    env.set_flag(True)
    monkeypatch.setattr(test_s3a_tool_reads_5297, "SRC", root)  # the owner process runs the installed layout
    asked = []
    real_read = env.ec.read

    def spy_read(method, *a, **k):
        asked.append(method)
        return real_read(method, *a, **k)

    with real_owner_process(env):
        monkeypatch.setattr(env.ec, "read", spy_read)
        owned = env.call(PATTERN, payload)
        monkeypatch.setattr(env.ec, "read", real_read)
    assert asked == ["ping", PATTERN], asked
    assert normalise(owned) == normalise(direct)


# ===================================================================================== G: preparing the vectors fails


def _assert_not_prepared(text: str, detail: str, ending: str, err: str, type_name: str):
    reply = json.loads(text)
    assert (reply.get("status"), reply.get("reason")) == ("unavailable", "vectors_not_prepared"), reply
    assert reply["tool"] == PATTERN, reply
    assert reply["detail"] == detail, reply
    assert reply["error"] == _unavailable_error(
        f"the vectors for {PATTERN} could not be prepared in this server, so {ending}"), reply
    lines = [line for line in err.splitlines() if "preparing the vectors failed" in line]
    assert len(lines) == 1 and lines[0].startswith(
        f"[engram tool-reads] preparing the vectors failed: {type_name} at "), err
    assert "zzmarkerword" not in err, err
    assert reply["agent_steps"][0] == "Do not retry in a loop: the failure is in this server, not in the owner.", reply
    assert "zzmarkerword" not in text, text
    assert f"engramd.{EMBED_FLAG}" in text and "tool_reads_via_owner" not in text, text


@requires_linux_owner
def test_g_a_failure_before_the_first_pattern_call_says_the_owner_was_not_asked(fx, monkeypatch, capsys):
    """G (contract 3). `is_available` raises: `vectors_not_prepared`, never `client_raised`, and no tool request.
    Mutant: leave the step before the loop outside `_preparing_vectors`."""
    def boom(*args, **kwargs):
        raise RuntimeError("broken while preparing zzmarkerword")

    monkeypatch.setattr(fx.core._embedder, "is_available", boom)
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        capsys.readouterr()  # the owner's start
        text = fx.call(PATTERN, pattern_payload(OQA))
        err = capsys.readouterr().err
    _assert_not_prepared(text, "preparing the vectors for this request failed in this server process (RuntimeError); "
                               "the owner was not asked", "nothing was read", err, "RuntimeError")
    assert tap.served == ["ping"], tap.served


class _UnreadableVector(list):
    def __iter__(self):
        raise RuntimeError("broken while packing zzmarkerword")


@requires_linux_owner
@pytest.mark.parametrize("vector,type_name", [
    pytest.param(["zzmarkerword"], "error", id="holds_a_string"),
    pytest.param(_UnreadableVector([0.0]), "RuntimeError", id="cannot_be_read"),
])
def test_g_a_failure_in_a_later_round_says_the_owner_had_asked(fx, monkeypatch, capsys, vector, type_name):
    """G (contract 3). The packing fails after a `needs_vectors` answer: the same reason, and the detail says the
    owner had asked; one tool request in all. Mutant: the later round uses the default (not asked)."""
    monkeypatch.setattr(fx.core._embedder, "embed_batch", lambda texts, model: [vector] * len(texts))
    fx.set_flag(True)
    with fx.owner() as o:
        tap = Tap(o)
        capsys.readouterr()  # the owner's start
        text = fx.call(PATTERN, pattern_payload(OQA))
        err = capsys.readouterr().err
    _assert_not_prepared(text, f"preparing the vectors for this request failed in this server process ({type_name}); "
                               "the owner had asked for them, and no further request was sent",
                         "there is no answer", err, type_name)
    assert tap.served == ["ping", PATTERN], tap.served
