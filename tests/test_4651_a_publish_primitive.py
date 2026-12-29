"""Contract cells for the #4651 part A shared strict embedding-publication primitive.

Written BEFORE the implementation (contract-first). A controlled encoder is used
and no model is fetched. Real sqlite-vec must RUN: a missing vec store is a hard
failure here, never a skip.
"""
from __future__ import annotations

import dataclasses
import hashlib
import importlib
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

TEST_DIR = Path(tempfile.mkdtemp(prefix="engram_test_4651_a_publish_"))

GOOD = [0.5 + i / 1000 for i in range(384)]
OTHER = [2.5 + i / 1000 for i in range(384)]
OLD = [7.0 + i / 1000 for i in range(384)]
MARKER = "embedding_refresh_pending"


def fresh_server():
    if TEST_DIR.exists():
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    os.environ["ENGRAM_NO_POLARITY"] = "1"
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    return server


def add_obs(srv, claim: str) -> str:
    result = json.loads(srv.engram_add_observation(payload_json=json.dumps({
        "quoted_text": "test quote", "interpretation": "test interpretation",
        "claim": claim, "quote_type": "personal_communication",
        "url": "https://example.com/test", "title": "Test",
    })))
    assert "error" not in result, result
    return result["observation_id"]


class FakeEmbedder:
    def __init__(self, available=True, vector=None):
        self.available = available
        self.vector = vector
        self.texts: list[str] = []

    def is_available(self):
        return self.available

    def embed(self, text, _model):
        self.texts.append(text)
        if self.vector is not None:
            return list(self.vector)
        value = float(len(text))
        return [value + i / 1000 for i in range(384)]


class ExplodingEmbedder:
    def is_available(self):
        raise AssertionError("prepared mode must not probe the embedder")

    def embed(self, *_a, **_k):
        raise AssertionError("prepared mode must not encode")


class Ctx:
    """One fresh server + the publish module + helpers."""

    def __init__(self, monkeypatch):
        self.srv = fresh_server()
        self.core = self.srv._recall_summaries_mod.core
        self.pub = importlib.import_module("engram_embedding_publish")
        self.mp = monkeypatch
        conn = self.srv._get_db()
        try:
            has_vec = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'vec_nodes'"
            ).fetchone() is not None
        finally:
            conn.close()
        assert self.core._VEC_BACKEND_AVAILABLE and self.core._sqlite_vec is not None, (
            "REAL sqlite-vec is required; these cells must run, not skip")
        assert has_vec, "REAL vec_nodes store is required in the fixture"

    # -- db helpers
    def db(self):
        return self.srv._get_db()

    def fvec(self, vector):
        return self.core._sqlite_vec.serialize_float32(vector)

    def node(self, claim="a claim", *, summary=None, keywords=None, metadata=None,
             seed=None):
        nid = add_obs(self.srv, claim)
        conn = self.db()
        try:
            if summary is not None or keywords is not None:
                conn.execute(
                    "UPDATE nodes SET recall_summary = ?, recall_keywords = ? WHERE id = ?",
                    (summary, None if keywords is None else json.dumps(keywords), nid))
            if metadata is not None:
                try:
                    json.loads(metadata)
                except ValueError:
                    # A legacy damaged row: the write guard (#3425) refuses new
                    # invalid JSON, so the fixture lifts it for this one test DB.
                    conn.execute("DROP TRIGGER IF EXISTS nodes_metadata_json_guard_update")
                conn.execute("UPDATE nodes SET metadata = ? WHERE id = ?", (metadata, nid))
            if seed is not None:
                conn.execute("DELETE FROM vec_nodes WHERE node_id = ?", (nid,))
                conn.execute("INSERT INTO vec_nodes VALUES (?, ?)", (nid, self.fvec(seed)))
                conn.execute("UPDATE nodes SET embedding = ? WHERE id = ?",
                             (json.dumps(seed), nid))
            conn.commit()
        finally:
            conn.close()
        return nid

    def sql(self, statement, params=()):
        conn = self.db()
        try:
            conn.execute(statement, params)
            conn.commit()
        finally:
            conn.close()

    def snap(self, nid):
        conn = self.db()
        try:
            row = conn.execute(
                "SELECT embedding, metadata, recall_summary, is_current FROM nodes WHERE id = ?",
                (nid,)).fetchone()
            vec = conn.execute(
                "SELECT embedding FROM vec_nodes WHERE node_id = ?", (nid,)).fetchone()
            return (None if row is None else tuple(row), None if vec is None else bytes(vec[0]))
        finally:
            conn.close()

    # -- prepared helpers
    def prep(self, nid, vector=GOOD, **override):
        conn = self.db()
        try:
            text, digest = self.pub.current_recipe(conn, nid)
        finally:
            conn.close()
        fields = dict(vector=vector, text_sha256=digest, epoch=self.pub.current_epoch())
        fields.update(override)
        return self.pub.PreparedVector(**fields)

    def publish(self, nid, prepared=None):
        conn = self.db()
        try:
            result = self.pub.publish_embedding(conn, nid, prepared=prepared)
            conn.commit()
            return result
        finally:
            conn.close()

    def install_encoder(self, available=True, vector=None):
        fake = FakeEmbedder(available, vector)
        self.mp.setattr(self.core, "_embedder", fake)
        return fake

    def marker(self, nid):
        raw = self.snap(nid)[0][1]
        return None if raw is None else json.loads(raw)


@pytest.fixture
def ctx(monkeypatch):
    return Ctx(monkeypatch)


def assert_deferred(result, nid, reason):
    assert result.node_id == nid
    assert result.status == "deferred", result
    assert result.reason == reason, result
    assert result.vector_changed is None
    assert result.mirror_changed is None
    assert result.debt_cleared is False


# --------------------------------------------------------------------- C1
def test_c1_prepared_never_encodes(ctx):
    nid = ctx.node("c1 claim")
    ctx.mp.setattr(ctx.core, "_embedder", ExplodingEmbedder())

    def boom(*_a, **_k):
        raise AssertionError("prepared mode must not call the compute path")

    ctx.mp.setattr(ctx.core, "_compute_and_store_embedding", boom)
    result = ctx.publish(nid, ctx.prep(nid))
    assert result.status == "refreshed", result


# --------------------------------------------------------------------- C2
def test_c2_not_current_and_missing_defer_without_writes(ctx):
    nid = ctx.node("c2 claim", seed=OLD, metadata=json.dumps({"keep": 1}))
    prepared = ctx.prep(nid)
    ctx.sql("UPDATE nodes SET is_current = 0 WHERE id = ?", (nid,))
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "not_current")
    assert ctx.snap(nid) == before
    missing = ctx.publish("nd_missing_4651", prepared)
    assert_deferred(missing, "nd_missing_4651", "not_current")
    assert ctx.snap("nd_missing_4651") == (None, None)


# --------------------------------------------------------------------- C3
def test_c3_empty_text_defers_and_empty_hash_never_matches(ctx):
    nid = ctx.node("c3 claim", seed=OLD)
    ctx.sql("UPDATE nodes SET claim = '', recall_summary = NULL, recall_keywords = NULL "
            "WHERE id = ?", (nid,))
    assert ctx.core._embedding_text_for_node(ctx.db(), nid) == ""
    before = ctx.snap(nid)
    wrong = ctx.pub.PreparedVector(GOOD, "0" * 64, ctx.pub.current_epoch())
    assert_deferred(ctx.publish(nid, wrong), nid, "empty_text")
    control = ctx.pub.PreparedVector(
        GOOD, ctx.pub.text_sha256(""), ctx.pub.current_epoch())
    assert_deferred(ctx.publish(nid, control), nid, "empty_text")
    assert ctx.snap(nid) == before


# --------------------------------------------------------------------- C4
def test_c4_recipe_changed_defers_and_unchanged_refreshes(ctx):
    nid = ctx.node("c4 claim", summary="first", keywords=["a", "b", "c"], seed=OLD,
                   metadata=json.dumps({MARKER: {"reason": "x"}}))
    prepared = ctx.prep(nid)
    ctx.sql("UPDATE nodes SET recall_summary = 'second' WHERE id = ?", (nid,))
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "recipe_changed")
    assert ctx.snap(nid) == before
    assert MARKER in ctx.marker(nid)
    control = ctx.publish(nid, ctx.prep(nid))
    assert control.status == "refreshed", control


# --------------------------------------------------------------------- C5
@pytest.mark.parametrize("field", ["model", "dimension", "normalisation"])
def test_c5_epoch_changed_each_field_alone(ctx, field):
    nid = ctx.node("c5 claim", seed=OLD, metadata=json.dumps({MARKER: {"reason": "x"}}))
    epoch = ctx.pub.current_epoch()
    changed = {"model": "other-model", "dimension": 768, "normalisation": "unit"}[field]
    prepared = ctx.prep(nid, epoch=dataclasses.replace(epoch, **{field: changed}))
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "epoch_changed")
    assert ctx.snap(nid) == before


# --------------------------------------------------------------------- C6
def _bad_vectors():
    return {
        "short": [0.1] * 383,
        "long": [0.1] * 385,
        "nan": [0.1] * 383 + [float("nan")],
        "inf": [0.1] * 383 + [float("inf")],
        "neg_inf": [0.1] * 383 + [float("-inf")],
        "bool": [0.1] * 383 + [True],
        "not_a_list": "x" * 384,
        "tuple": tuple([0.1] * 384),
        "strings": ["0.1"] * 384,
        "none": None,
    }


@pytest.mark.parametrize("kind", sorted(_bad_vectors()))
def test_c6_invalid_vector_defers_without_writes(ctx, kind):
    nid = ctx.node("c6 claim", seed=OLD, metadata=json.dumps({MARKER: {"reason": "x"}}))
    prepared = ctx.prep(nid, vector=_bad_vectors()[kind])
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "invalid_vector")
    assert ctx.snap(nid) == before


# --------------------------------------------------------------------- C7
def test_c7_order_not_current_before_invalid_vector(ctx):
    nid = ctx.node("c7a")
    prepared = ctx.prep(nid, vector=[0.1, 0.2])
    ctx.sql("UPDATE nodes SET is_current = 0 WHERE id = ?", (nid,))
    assert_deferred(ctx.publish(nid, prepared), nid, "not_current")


def test_c7_order_empty_text_before_recipe_changed(ctx):
    nid = ctx.node("c7b")
    ctx.sql("UPDATE nodes SET claim = '' WHERE id = ?", (nid,))
    prepared = ctx.pub.PreparedVector(GOOD, "f" * 64, ctx.pub.current_epoch())
    assert_deferred(ctx.publish(nid, prepared), nid, "empty_text")


def test_c7_order_recipe_changed_before_epoch_changed(ctx):
    nid = ctx.node("c7c", summary="one", keywords=["a", "b", "c"])
    epoch = dataclasses.replace(ctx.pub.current_epoch(), model="other-model")
    prepared = ctx.prep(nid, epoch=epoch)
    ctx.sql("UPDATE nodes SET recall_summary = 'two' WHERE id = ?", (nid,))
    assert_deferred(ctx.publish(nid, prepared), nid, "recipe_changed")


def test_c7_order_epoch_changed_before_invalid_vector(ctx):
    nid = ctx.node("c7d")
    epoch = dataclasses.replace(ctx.pub.current_epoch(), model="other-model")
    assert_deferred(ctx.publish(nid, ctx.prep(nid, vector=[1.0], epoch=epoch)),
                    nid, "epoch_changed")


def test_c7_order_invalid_vector_before_malformed_metadata(ctx):
    nid = ctx.node("c7e", metadata="[1, 2]")
    assert_deferred(ctx.publish(nid, ctx.prep(nid, vector=[1.0])), nid, "invalid_vector")


# --------------------------------------------------------------------- C8
@pytest.mark.parametrize("raw", ["[1, 2]", '"x"', "5", "{not json"])
def test_c8_malformed_metadata_defers_without_writes(ctx, raw):
    nid = ctx.node("c8 claim", seed=OLD, metadata=raw)
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, ctx.prep(nid)), nid, "malformed_metadata")
    assert ctx.snap(nid) == before


def _reject_metadata_updates(ctx, nid):
    ctx.sql(
        "CREATE TRIGGER reject_meta BEFORE UPDATE OF metadata ON nodes "
        "WHEN NEW.id = '%s' BEGIN SELECT RAISE(FAIL, 'metadata write'); END" % nid)


def test_c8_sql_null_metadata_refreshes_and_stays_null(ctx):
    nid = ctx.node("c8 null claim")
    ctx.sql("UPDATE nodes SET metadata = NULL WHERE id = ?", (nid,))
    _reject_metadata_updates(ctx, nid)
    result = ctx.publish(nid, ctx.prep(nid))
    assert result.status == "refreshed", result
    assert ctx.snap(nid)[0][1] is None


def test_c8_raw_object_metadata_keeps_exact_bytes(ctx):
    raw = '{"z":1,"a":{"nested":[3,2]}}'
    nid = ctx.node("c8 raw claim", metadata=raw)
    _reject_metadata_updates(ctx, nid)
    result = ctx.publish(nid, ctx.prep(nid))
    assert result.status == "refreshed", result
    assert ctx.snap(nid)[0][1] == raw


# --------------------------------------------------------------------- C9
def test_c9_success_writes_both_stores(ctx):
    nid = ctx.node("c9 claim")
    result = ctx.publish(nid, ctx.prep(nid, vector=GOOD))
    assert result.status == "refreshed" and result.reason is None, result
    snap = ctx.snap(nid)
    assert snap[0][0] == json.dumps(GOOD)
    assert snap[1] == ctx.fvec(GOOD)


# -------------------------------------------------------------------- C10
def test_c10_prepared_and_compute_paths_leave_identical_bytes(ctx):
    a = ctx.node("c10 same text")
    b = ctx.node("c10 same text")
    ctx.install_encoder(vector=GOOD)
    assert ctx.publish(a, ctx.prep(a, vector=GOOD)).status == "refreshed"
    assert ctx.publish(b).status == "refreshed"
    sa, sb = ctx.snap(a), ctx.snap(b)
    assert sa[0][0] == sb[0][0] == json.dumps(GOOD)
    assert sa[1] == sb[1] == ctx.fvec(GOOD)


# -------------------------------------------------------------------- C11
def _fake_store(ctx, mode):
    """A store step that leaves the stores in a deliberately wrong state while
    reporting success, so only the primitive's own verification can catch it."""
    real = ctx.core._store_embedding_vector

    def store(conn, node_id, vector):
        if mode == "mirror_absent":
            conn.execute("UPDATE nodes SET embedding = ? WHERE id = ?",
                         (json.dumps(vector), node_id))
            conn.execute("DELETE FROM vec_nodes WHERE node_id = ?", (node_id,))
        elif mode == "mirror_other_bytes":
            conn.execute("UPDATE nodes SET embedding = ? WHERE id = ?",
                         (json.dumps(vector), node_id))
            conn.execute("DELETE FROM vec_nodes WHERE node_id = ?", (node_id,))
            conn.execute("INSERT INTO vec_nodes VALUES (?, ?)",
                         (node_id, ctx.fvec(OTHER)))
        elif mode == "canonical_mismatch":
            conn.execute("UPDATE nodes SET embedding = ? WHERE id = ?",
                         (json.dumps(OTHER), node_id))
            conn.execute("DELETE FROM vec_nodes WHERE node_id = ?", (node_id,))
            conn.execute("INSERT INTO vec_nodes VALUES (?, ?)",
                         (node_id, ctx.fvec(vector)))
        else:  # pragma: no cover
            raise AssertionError(mode)
        return ctx.core.EmbeddingOutcome(status="embedded", node_id=node_id,
                                         vec_mirror_ok=True)

    ctx.mp.setattr(ctx.core, "_store_embedding_vector", store)
    return real


@pytest.mark.parametrize("mode,reason", [
    ("mirror_absent", "mirror"),
    ("mirror_other_bytes", "mirror"),
    ("canonical_mismatch", "canonical"),
])
def test_c11_verifier_catches_a_lying_store(ctx, mode, reason):
    nid = ctx.node("c11 claim", seed=OLD, metadata=json.dumps({"keep": "k"}))
    prepared = ctx.prep(nid)
    before = ctx.snap(nid)
    _fake_store(ctx, mode)
    result = ctx.publish(nid, prepared)
    assert result.status == "pending" and result.reason == reason, result
    assert result.vector_changed is None
    after = ctx.snap(nid)
    assert after[0][0] == before[0][0] and after[1] == before[1]
    meta = ctx.marker(nid)
    assert meta["keep"] == "k" and meta[MARKER]["reason"] == reason


@pytest.mark.parametrize("how", ["update_denied", "fails_after_the_write"])
def test_c11_a_real_mirror_failure_restores_both_stores(ctx, how):
    """The real helper fails in two ways. `update_denied`: the authorizer refuses the UPDATE of `vec_nodes`, so the
    mirror never changed. `fails_after_the_write`: the helper RUNS and then raises, so the mirror has really changed
    before the failure and the savepoint must bring the old bytes back (the strong one)."""
    nid = ctx.node("c11 real", seed=OLD, metadata=json.dumps({"keep": "k"}))
    prepared = ctx.prep(nid)
    before = ctx.snap(nid)
    wrote = []
    if how == "fails_after_the_write":
        real = ctx.core._put_vec_row

        def put_then_fail(conn, node_id, serialized):
            real(conn, node_id, serialized)
            wrote.append(conn.execute("SELECT embedding FROM vec_nodes WHERE node_id = ?", (node_id,)).fetchone()[0])
            raise sqlite3.OperationalError("disk I/O error after the write")

        ctx.mp.setattr(ctx.core, "_put_vec_row", put_then_fail)
    conn = ctx.db()
    if how == "update_denied":
        conn.set_authorizer(lambda action, arg1, _a2, _db, _src: (
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and arg1 == "vec_nodes"
            else sqlite3.SQLITE_OK))
    try:
        result = ctx.pub.publish_embedding(conn, nid, prepared=prepared)
        conn.commit()
    finally:
        conn.close()
    if how == "fails_after_the_write":
        assert wrote and bytes(wrote[0]) != ctx.fvec(OLD), "the mirror must have changed before the failure"
    assert result.status == "pending" and result.reason == "mirror", result
    after = ctx.snap(nid)
    assert after[0][0] == before[0][0]
    assert after[1] == before[1] == ctx.fvec(OLD)
    assert ctx.marker(nid)[MARKER]["reason"] == "mirror"


# -------------------------------------------------------------------- C12
def test_c12_per_node_isolation_on_one_connection(ctx):
    a = ctx.node("c12 a", seed=OLD)
    b = ctx.node("c12 b", seed=OLD, metadata=json.dumps({"keep": "kb"}))
    c = ctx.node("c12 c", seed=OLD)
    pa, pb, pc = ctx.prep(a), ctx.prep(b), ctx.prep(c)
    before_b = ctx.snap(b)
    real = ctx.core._store_embedding_vector

    def store(conn, node_id, vector):
        if node_id == b:
            conn.execute("UPDATE nodes SET embedding = ? WHERE id = ?",
                         (json.dumps(OTHER), node_id))
            return ctx.core.EmbeddingOutcome(status="failed", node_id=node_id,
                                             detail="boom", stage="store")
        return real(conn, node_id, vector)

    ctx.mp.setattr(ctx.core, "_store_embedding_vector", store)
    conn = ctx.db()
    try:
        ra = ctx.pub.publish_embedding(conn, a, prepared=pa)
        rb = ctx.pub.publish_embedding(conn, b, prepared=pb)
        rc = ctx.pub.publish_embedding(conn, c, prepared=pc)
        conn.commit()
    finally:
        conn.close()
    assert (ra.status, rc.status) == ("refreshed", "refreshed")
    assert rb.status == "pending" and rb.reason == "store", rb
    assert ctx.snap(a)[0][0] == json.dumps(GOOD) and ctx.snap(a)[1] == ctx.fvec(GOOD)
    assert ctx.snap(c)[0][0] == json.dumps(GOOD) and ctx.snap(c)[1] == ctx.fvec(GOOD)
    after_b = ctx.snap(b)
    assert after_b[0][0] == before_b[0][0] and after_b[1] == before_b[1]
    meta = ctx.marker(b)
    assert meta["keep"] == "kb" and meta[MARKER]["reason"] == "store"


# -------------------------------------------------------------------- C13
@pytest.mark.parametrize("value", [{"reason": "x", "at": "t"}, None, False, 0])
def test_c13_present_marker_removed_after_verified_success(ctx, value):
    nid = ctx.node("c13 claim", metadata=json.dumps(
        {"keep": {"n": [1, 0]}, "zero": 0, MARKER: value}))
    result = ctx.publish(nid, ctx.prep(nid))
    assert result.status == "refreshed" and result.debt_cleared is True, result
    assert ctx.marker(nid) == {"keep": {"n": [1, 0]}, "zero": 0}


def test_c13_no_marker_success_does_not_claim_debt_cleared(ctx):
    nid = ctx.node("c13 none", metadata=json.dumps({"keep": 1}))
    result = ctx.publish(nid, ctx.prep(nid))
    assert result.status == "refreshed" and result.debt_cleared is False, result


def test_c13_failure_sets_marker_and_keeps_unrelated_keys(ctx):
    nid = ctx.node("c13 fail", seed=OLD, metadata=json.dumps({"keep": {"n": [1, 0]}}))
    prepared = ctx.prep(nid)
    _fake_store(ctx, "mirror_absent")
    result = ctx.publish(nid, prepared)
    assert result.status == "pending" and result.debt_cleared is False, result
    meta = ctx.marker(nid)
    assert meta["keep"] == {"n": [1, 0]}
    assert meta[MARKER]["reason"] == "mirror" and meta[MARKER]["stage"] == "strict_refresh"


def test_c13_failure_never_clears_an_existing_marker(ctx):
    nid = ctx.node("c13 stay", seed=OLD, metadata=json.dumps({MARKER: {"reason": "old"}}))
    prepared = ctx.prep(nid)
    _fake_store(ctx, "mirror_absent")
    result = ctx.publish(nid, prepared)
    assert result.status == "pending" and result.debt_cleared is False, result
    assert MARKER in ctx.marker(nid)


# -------------------------------------------------------------------- C14
def test_c14_vector_changed_reports_byte_change(ctx):
    nid = ctx.node("c14 claim", seed=GOOD)
    same = ctx.publish(nid, ctx.prep(nid, vector=GOOD))
    assert same.status == "refreshed" and same.vector_changed is False, same
    differ = ctx.publish(nid, ctx.prep(nid, vector=OTHER))
    assert differ.status == "refreshed" and differ.vector_changed is True, differ


@pytest.mark.parametrize("before_column,before_mirror,vector_changed,mirror_changed", [
    (GOOD, GOOD, False, False),
    (GOOD, OLD, False, True),
    (OLD, GOOD, True, False),
    (OLD, OLD, True, True),
])
def test_c14_vector_and_mirror_changed_are_independent_real_store_bytes(
        ctx, before_column, before_mirror, vector_changed, mirror_changed):
    """Each result compares the actual canonical column and vec mirror bytes independently, not one collective flag."""
    nid = ctx.node("c14 claim")
    ctx.sql("UPDATE nodes SET embedding = ? WHERE id = ?", (json.dumps(before_column), nid))
    ctx.sql("DELETE FROM vec_nodes WHERE node_id = ?", (nid,))
    ctx.sql("INSERT INTO vec_nodes VALUES (?, ?)", (nid, ctx.fvec(before_mirror)))
    result = ctx.publish(nid, ctx.prep(nid, vector=GOOD))
    assert result.status == "refreshed", result
    assert (result.vector_changed, result.mirror_changed) == (vector_changed, mirror_changed), result
    embedding, _metadata, _summary, _current = ctx.snap(nid)[0]
    assert embedding == json.dumps(GOOD)
    assert ctx.snap(nid)[1] == ctx.fvec(GOOD)


def test_c14_missing_mirror_becoming_present_is_mirror_change(ctx):
    nid = ctx.node("c14 mirror presence")
    ctx.sql("UPDATE nodes SET embedding = ? WHERE id = ?", (json.dumps(GOOD), nid))
    ctx.sql("DELETE FROM vec_nodes WHERE node_id = ?", (nid,))
    result = ctx.publish(nid, ctx.prep(nid, vector=GOOD))
    assert result.status == "refreshed", result
    assert (result.vector_changed, result.mirror_changed) == (False, True), result
    assert ctx.snap(nid)[0][0] == json.dumps(GOOD)
    assert ctx.snap(nid)[1] == ctx.fvec(GOOD)


def test_c14_no_vec_store_reports_no_mirror_change_and_creates_no_mirror(ctx):
    """A legitimate no-vec-store context still refreshes the canonical column without inventing a mirror."""
    nid = ctx.node("c14 no vec", seed=OLD)
    prepared = ctx.prep(nid, vector=GOOD)
    conn = ctx.db()
    try:
        conn.execute("DROP TABLE vec_nodes")
        ctx.mp.setattr(ctx.core, "_VEC_BACKEND_AVAILABLE", False)
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_nodes'"
        ).fetchone() is None
        result = ctx.pub.publish_embedding(conn, nid, prepared=prepared)
        conn.commit()
        stored = conn.execute("SELECT embedding FROM nodes WHERE id = ?", (nid,)).fetchone()[0]
        assert result.status == "refreshed", result
        assert (result.vector_changed, result.mirror_changed) == (True, False), result
        assert stored == json.dumps(GOOD)
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_nodes'"
        ).fetchone() is None
    finally:
        conn.close()


def test_c14_vector_changed_none_for_deferred_and_pending(ctx):
    nid = ctx.node("c14 other", seed=OLD)
    deferred = ctx.publish(nid, ctx.prep(nid, vector=[1.0]))
    assert deferred.status == "deferred" and deferred.vector_changed is None and deferred.mirror_changed is None
    prepared = ctx.prep(nid)
    _fake_store(ctx, "mirror_absent")
    pending = ctx.publish(nid, prepared)
    assert pending.status == "pending" and pending.vector_changed is None and pending.mirror_changed is None


# -------------------------------------------------------------------- C15
def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_c15_recipe_helpers_agree_across_node_types(ctx):
    nodes = {
        "evidence": ctx.node("e claim"),
        "prediction": ctx.node("p claim"),
        "feeling": ctx.node("I reported feeling: calm"),
        "summary_only": ctx.node("s claim", summary="only a summary"),
        "keywords_only": ctx.node("k claim", keywords=["kw1", "kw2", "kw3"]),
        "non_ascii": ctx.node("café 北京", summary="résumé 东京"),
    }
    ctx.sql("UPDATE nodes SET type = 'evidence', source_title = 'Title é' WHERE id = ?",
            (nodes["evidence"],))
    ctx.sql("UPDATE nodes SET type = 'prediction', predicted_event = 'it rains' WHERE id = ?",
            (nodes["prediction"],))
    ctx.sql("UPDATE nodes SET type = 'feeling_report' WHERE id = ?", (nodes["feeling"],))
    conn = ctx.db()
    try:
        for label, nid in nodes.items():
            expected = ctx.core._embedding_text_for_node(conn, nid)
            assert expected, label
            text, digest = ctx.pub.current_recipe(conn, nid)
            assert text == expected, label
            assert digest == _sha(expected) == ctx.pub.text_sha256(expected), label
            claim = conn.execute("SELECT claim FROM nodes WHERE id = ?", (nid,)).fetchone()[0]
            if label != "non_ascii":
                assert digest != _sha(claim) or expected == claim, label
        assert ctx.pub.current_recipe(conn, nodes["feeling"])[0] == "calm"
        assert ctx.pub.current_recipe(conn, nodes["non_ascii"])[0].startswith("café 北京")
    finally:
        conn.close()
    assert ctx.pub.text_sha256("café 北京") == _sha("café 北京")
    assert ctx.pub.text_sha256("café 北京") != hashlib.sha256(
        "café 北京".encode("utf-16")).hexdigest()


# -------------------------------------------------------------------- C16
def test_c16_current_epoch(ctx):
    epoch = ctx.pub.current_epoch()
    assert (epoch.model, epoch.dimension, epoch.normalisation) == (
        ctx.core._get_embedding_config().get("model", ctx.core.DEFAULT_EMBEDDING_MODEL),
        384, "model-default")
    assert ctx.pub.EMBED_DIMENSION == 384 and ctx.pub.EMBED_NORMALISATION == "model-default"
    ctx.mp.setattr(ctx.core, "_get_embedding_config", lambda: {"model": "cfg-model"})
    assert ctx.pub.current_epoch().model == "cfg-model"
    ctx.mp.setattr(ctx.core, "_get_embedding_config", lambda: {})
    assert ctx.pub.current_epoch().model == ctx.core.DEFAULT_EMBEDDING_MODEL


# -------------------------------------------------------------------- C16b
def test_c16b_embed_dimension_is_the_dimension_the_real_vec0_schema_declares(ctx):
    """Contract (#4651 A3): `EMBED_DIMENSION` equals the N in `embedding float[N]` of the vec0 table the REAL store
    creates (parsed from sqlite_master, not a copy of 384 here), and the owner's duplicated literal
    `FILL_EMBEDDINGS_DIM` equals it, and the owner's publish op takes its dimension from `pub.EMBED_DIMENSION`
    (pinned by identity: the handler's source passes that attribute, no literal). This pins existing behaviour, so
    it passes at once; it exists so a model change that edits one number and not the others fails loudly.
    The `ctx` fixture asserts a real sqlite-vec store, so without vec0 this errors loudly rather than passing."""
    import inspect
    import re

    import engramd_owner

    conn = ctx.db()
    try:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'vec_nodes'").fetchone()
    finally:
        conn.close()
    assert row is not None and row[0], "the real store must carry the vec_nodes vec0 table"
    found = re.findall(r"embedding\s+float\[(\d+)\]", row[0])
    assert len(found) == 1, row[0]
    schema_dim = int(found[0])
    assert ctx.pub.EMBED_DIMENSION == schema_dim
    assert engramd_owner.FILL_EMBEDDINGS_DIM == schema_dim
    handler_src = inspect.getsource(engramd_owner.EngramdOwner._handle_publish_prepared_embeddings)
    assert "_publish_prepared_param_refusal(params, pub.EMBED_DIMENSION)" in handler_src


# -------------------------------------------------------------------- C17
def test_c17_compute_mode_through_the_new_function_keeps_the_old_shape(ctx):
    nid = ctx.node("c17 claim", summary="s", keywords=["a", "b", "c"])
    ctx.install_encoder()
    conn = ctx.db()
    try:
        out = ctx.srv._recall_summaries_mod._strict_refresh_embedding(conn, nid, None)
        conn.commit()
    finally:
        conn.close()
    assert out == ({"embedding_refresh": "refreshed"}, None)
    direct = ctx.publish(nid)
    assert direct.status == "refreshed" and direct.reason is None, direct

    other = ctx.node("c17 unavailable", seed=OLD)
    ctx.install_encoder(available=False)
    conn = ctx.db()
    try:
        out = ctx.srv._recall_summaries_mod._strict_refresh_embedding(conn, other, None)
        conn.commit()
    finally:
        conn.close()
    assert out == ({"embedding_refresh": "pending",
                    "embedding_refresh_reason": "unavailable"}, None)
    assert ctx.snap(other)[0][0] == json.dumps(OLD)
    again = ctx.publish(other)
    assert again.status == "pending" and again.reason == "unavailable", again


def test_c17_compute_mode_does_not_apply_the_prepared_checks(ctx):
    # Compute mode is today's refresh: no is_current gate, no metadata gate.
    nid = ctx.node("c17 legacy", metadata="[1, 2]")
    ctx.install_encoder()
    result = ctx.publish(nid)
    assert result.status == "refreshed", result


# -------------------------------------------------------------------- C18
def test_c18_tier_entry_is_essential_like_recall_summaries():
    tiers = json.loads((PROJECT_ROOT / "src" / "build" / "packaging" / "tiers.json").read_text())

    def walk(node):
        if isinstance(node, dict):
            if "path" in node and "tier" in node:
                yield node["path"], node["tier"]
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)

    found = {}
    for path, tier in walk(tiers):
        found.setdefault(path, []).append(tier)
    assert found.get("engram_embedding_publish.py") == ["essential"]
    assert found.get("engram_recall_summaries.py") == ["essential"]
    assert (PROJECT_ROOT / "src" / "engram" / "engram_embedding_publish.py").is_file()


# ---- A1 delta cells (verifier survivors) ---------------------------------
# -------------------------------------------------------------------- D1
def test_d1_integer_valued_vector_is_a_valid_prepared_vector(ctx):
    for vector in ([1] * 384, [1, 2.5] * 192):
        nid = ctx.node("d1 claim", seed=OLD)
        result = ctx.publish(nid, ctx.prep(nid, vector=vector))
        assert result.status == "refreshed" and result.reason is None, result
        snap = ctx.snap(nid)
        assert snap[0][0] == json.dumps(vector)
        assert snap[0][0].startswith("[1, ")
        assert snap[1] == ctx.fvec(vector)


# -------------------------------------------------------------------- D2
def test_d2_vec_backend_flag_off_with_a_real_vec_table_is_pending_mirror(ctx):
    nid = ctx.node("d2 claim", seed=OLD, metadata=json.dumps({"keep": "k"}))
    prepared = ctx.prep(nid)
    before = ctx.snap(nid)
    ctx.mp.setattr(ctx.core, "_VEC_BACKEND_AVAILABLE", False)
    result = ctx.publish(nid, prepared)
    # Restore the flag before reading back: snap() opens a connection, and a
    # connection opened with the flag off cannot load the vec0 module.
    ctx.mp.setattr(ctx.core, "_VEC_BACKEND_AVAILABLE", True)
    assert result.status == "pending" and result.reason == "mirror", result
    assert result.vector_changed is None and result.mirror_changed is None
    after = ctx.snap(nid)
    assert after[0][0] == before[0][0] and after[1] == before[1]
    meta = ctx.marker(nid)
    assert meta["keep"] == "k" and meta[MARKER]["reason"] == "mirror"


# -------------------------------------------------------------------- D3
def test_d3_a_raising_store_step_is_reported_not_propagated(ctx):
    nid = ctx.node("d3 claim", seed=OLD, metadata=json.dumps({"keep": "k"}))
    prepared = ctx.prep(nid)
    before = ctx.snap(nid)

    def store(_conn, _node_id, _vector):
        raise RuntimeError("boom")

    ctx.mp.setattr(ctx.core, "_store_embedding_vector", store)
    result = ctx.publish(nid, prepared)
    assert result.status == "pending" and result.reason == "embedding", result
    assert result.vector_changed is None
    after = ctx.snap(nid)
    assert after[0][0] == before[0][0] and after[1] == before[1]
    meta = ctx.marker(nid)
    assert meta["keep"] == "k" and meta[MARKER]["reason"] == "embedding"


# ---- A1 delta 2 cells (reviewer findings) --------------------------------
F32_MAX = 3.4028234663852886e38


# -------------------------------------------------------------------- D4
@pytest.mark.parametrize("big", [10**400, -(10**400)], ids=["pos", "neg"])
def test_d4_int_too_large_for_float_is_invalid_vector_and_never_raises(ctx, big):
    assert ctx.pub._valid_vector([big] * 384) is False
    nid = ctx.node("d4 claim", seed=OLD, metadata=json.dumps({MARKER: {"reason": "x"}}))
    prepared = ctx.prep(nid, vector=[0.1] * 383 + [big])
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "invalid_vector")
    assert ctx.snap(nid) == before


# -------------------------------------------------------------------- D5
@pytest.mark.parametrize("index", [0, 383])
@pytest.mark.parametrize("bad", [1e39, -1e39, 1e300])
def test_d5_float_outside_float32_range_is_invalid_vector(ctx, bad, index):
    vector = [0.1] * 384
    vector[index] = bad
    nid = ctx.node("d5 claim", seed=OLD, metadata=json.dumps({MARKER: {"reason": "x"}}))
    prepared = ctx.prep(nid, vector=vector)
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "invalid_vector")
    assert ctx.snap(nid) == before


# A4: a lone +-F32_MAX element used to be accepted here ("max" and "min"). Its float64 squared norm (1.2e77) exceeds the
# float32 maximum, so since A4 it defers as invalid_vector (see the E3 cells); only the tiny value is still accepted.
@pytest.mark.parametrize("edge", [1e-320], ids=["tiny"])
def test_d5_boundary_values_are_accepted(ctx, edge):
    vector = [0.1] * 383 + [edge]
    nid = ctx.node("d5b claim", seed=OLD)
    result = ctx.publish(nid, ctx.prep(nid, vector=vector))
    assert result.status == "refreshed" and result.reason is None, result
    assert ctx.snap(nid)[1] == ctx.fvec(vector)


# -------------------------------------------------------------------- D6
def test_d6_without_a_caller_transaction_the_savepoint_commits(ctx):
    # Documented precondition, not a feature: the caller must hold an open
    # write transaction. With none, the SAVEPOINT is outermost and RELEASE
    # commits, so a later rollback() does not undo the publish.
    new = [0.3] * 384
    nid = ctx.node("d6 claim", seed=OLD)
    conn = ctx.db()
    try:
        assert not conn.in_transaction
        result = ctx.pub.publish_embedding(conn, nid, prepared=ctx.prep(nid, vector=new))
        assert result.status == "refreshed", result
        conn.rollback()
    finally:
        conn.close()
    snap = ctx.snap(nid)
    assert snap[0][0] == json.dumps(new)
    assert snap[1] == ctx.fvec(new)


# ---- A4 cells (the posted reviewer round: suggestions 1 to 3) --------------
def _knn_distance(ctx, probe, target):
    """The cosine distance vec0 reports for `target` when queried with `probe` (None when the row has none)."""
    conn = ctx.db()
    try:
        rows = conn.execute(
            "SELECT node_id, distance FROM vec_nodes WHERE embedding MATCH ? AND k = 50 ORDER BY distance",
            (ctx.fvec(probe),)).fetchall()
    finally:
        conn.close()
    return {node_id: distance for node_id, distance in rows}.get(target)


def _break_config(ctx):
    """The reviewer's repro: the config's `embedding` key is a string, so current_epoch() raises AttributeError."""
    ctx.core.CONFIG_PATH.write_text(json.dumps({"embedding": "not-an-object"}), encoding="utf-8")


# -------------------------------------------------------------------- E1 (S1: a failing check is a typed deferral)
def test_e1_an_exception_inside_a_prepared_check_defers_as_check_failed_and_writes_nothing(ctx):
    nid = ctx.node("e1 claim", seed=OLD, metadata=json.dumps({MARKER: {"reason": "x"}, "keep": 1}))
    prepared = ctx.prep(nid)  # the epoch is taken while the config is still good
    _break_config(ctx)
    with pytest.raises(AttributeError):
        ctx.pub.current_epoch()  # the repro really breaks the epoch read
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "check_failed")
    assert ctx.snap(nid) == before  # both stores and the metadata (marker included) byte for byte


def test_e1_an_exception_in_the_text_check_is_also_check_failed(ctx):
    nid = ctx.node("e1b claim", seed=OLD)
    prepared = ctx.prep(nid)

    def boom(*_a, **_k):
        raise RuntimeError("text read exploded")

    ctx.mp.setattr(ctx.core, "_embedding_text_for_node", boom)
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "check_failed")
    assert ctx.snap(nid) == before


def test_e1_a_failing_check_does_not_break_the_next_item_on_the_same_connection(ctx):
    bad = ctx.node("e1c bad", seed=OLD)
    good = ctx.node("e1c good", seed=OLD)
    bad_prepared, good_prepared = ctx.prep(bad), ctx.prep(good)
    real = ctx.core._embedding_text_for_node

    def flaky(conn, node_id):
        if node_id == bad:
            raise RuntimeError("only this node")
        return real(conn, node_id)

    ctx.mp.setattr(ctx.core, "_embedding_text_for_node", flaky)
    conn = ctx.db()
    try:
        first = ctx.pub.publish_embedding(conn, bad, prepared=bad_prepared)
        second = ctx.pub.publish_embedding(conn, good, prepared=good_prepared)
        conn.commit()
    finally:
        conn.close()
    assert_deferred(first, bad, "check_failed")
    assert second.status == "refreshed", second


# -------------------------------------------------------------------- E2 (S1: the epoch can be read once by the caller)
def test_e2_a_precomputed_epoch_is_used_and_current_epoch_is_not_read(ctx):
    nid = ctx.node("e2 claim", seed=OLD)
    calls = []
    real = ctx.pub.current_epoch
    ctx.mp.setattr(ctx.pub, "current_epoch", lambda: calls.append(1) or real())
    prepared = ctx.prep(nid)  # prep reads the epoch once itself
    calls.clear()
    conn = ctx.db()
    try:
        result = ctx.pub.publish_embedding(conn, nid, prepared=prepared, epoch=real())
        conn.commit()
    finally:
        conn.close()
    assert result.status == "refreshed", result
    assert calls == [], "a supplied epoch must not be re-read"


def test_e2_the_supplied_epoch_is_what_the_prepared_epoch_is_compared_with(ctx):
    nid = ctx.node("e2b claim", seed=OLD)
    live = ctx.pub.current_epoch()
    other = dataclasses.replace(live, model="supplied-other-model")
    before = ctx.snap(nid)
    conn = ctx.db()
    try:
        # prepared under the live epoch, compared with a supplied different one: epoch_changed
        mismatch = ctx.pub.publish_embedding(conn, nid, prepared=ctx.prep(nid), epoch=other)
        assert_deferred(mismatch, nid, "epoch_changed")
        assert ctx.snap(nid) == before
        # prepared under the supplied epoch although the live one differs: it publishes
        match = ctx.pub.publish_embedding(conn, nid, prepared=ctx.prep(nid, epoch=other), epoch=other)
        conn.commit()
    finally:
        conn.close()
    assert match.status == "refreshed", match


def test_e2_without_a_supplied_epoch_it_is_read_from_the_store(ctx):
    nid = ctx.node("e2c claim", seed=OLD)
    prepared = ctx.prep(nid, epoch=dataclasses.replace(ctx.pub.current_epoch(), model="elsewhere"))
    assert_deferred(ctx.publish(nid, prepared), nid, "epoch_changed")


# -------------------------------------------------------------------- E3 (S2: degenerate vectors defer)
def _squared_norm(vector):
    return math.fsum(float(x) * float(x) for x in vector)


def _boundary_pair():
    """Two single-element vectors `[x] + [0.0]*383`: `below` has the largest float64 x whose float64 square is <= the
    float32 maximum; `above` is the next float64 up, whose square exceeds it. Built with math.nextafter, asserted exact."""
    below = math.sqrt(F32_MAX)
    while below * below > F32_MAX:
        below = math.nextafter(below, 0.0)
    while math.nextafter(below, math.inf) ** 2 <= F32_MAX:
        below = math.nextafter(below, math.inf)
    above = math.nextafter(below, math.inf)
    return [below] + [0.0] * 383, [above] + [0.0] * 383


def test_e3_the_boundary_pair_straddles_the_float32_maximum_exactly():
    below, above = _boundary_pair()
    assert _squared_norm(below) <= F32_MAX < _squared_norm(above)
    assert below[0] != above[0] and math.nextafter(below[0], math.inf) == above[0]


@pytest.mark.parametrize("name,vector", [
    ("all_zero", [0.0] * 384),
    ("all_zero_ints", [0] * 384),
    ("all_overflow_3e38", [3.0e38] * 384),
    ("one_overflow_element_last", [1.0] + [0.0] * 382 + [3.0e38]),
    ("underflow_norm", [1e-320] * 384),
])
def test_e3_degenerate_vectors_defer_as_invalid_vector_and_write_nothing(ctx, name, vector):
    assert ctx.pub._valid_vector(vector) is False
    nid = ctx.node("e3 claim", seed=OLD, metadata=json.dumps({MARKER: {"reason": "x"}}))
    prepared = ctx.prep(nid, vector=vector)
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, prepared), nid, "invalid_vector")
    assert ctx.snap(nid) == before


def test_e3_the_boundary_pair_squared_norm_just_below_publishes_and_just_above_defers(ctx):
    below, above = _boundary_pair()
    assert ctx.pub._valid_vector(below) is True and ctx.pub._valid_vector(above) is False
    nid = ctx.node("e3b claim", seed=OLD)
    result = ctx.publish(nid, ctx.prep(nid, vector=below))
    assert result.status == "refreshed" and result.reason is None, result
    assert ctx.snap(nid)[1] == ctx.fvec(below)
    other = ctx.node("e3b other", seed=OLD)
    before = ctx.snap(other)
    assert_deferred(ctx.publish(other, ctx.prep(other, vector=above)), other, "invalid_vector")
    assert ctx.snap(other) == before


@pytest.mark.parametrize("name,vector", [
    ("zero_first_element", [0.0] * 383 + [1.0]),
    ("one_nonzero_in_the_middle", [0.0] * 100 + [2.5] + [0.0] * 283),
])
def test_e3_a_non_zero_norm_vector_with_zeros_in_it_still_publishes(ctx, name, vector):
    assert ctx.pub._valid_vector(vector) is True
    nid = ctx.node("e3c claim", seed=OLD)
    result = ctx.publish(nid, ctx.prep(nid, vector=vector))
    assert result.status == "refreshed", result


def test_e3_a_normal_unit_norm_vector_publishes_and_vec0_returns_a_distance_for_it(ctx):
    unit = [1.0 / math.sqrt(384)] * 384
    nid = ctx.node("e3d claim", seed=OLD)
    result = ctx.publish(nid, ctx.prep(nid, vector=unit))
    assert result.status == "refreshed", result
    distance = _knn_distance(ctx, unit, nid)
    assert distance is not None and abs(distance) < 1e-3, distance


def test_e3_the_degenerate_vectors_are_the_ones_vec0_gives_no_distance_for(ctx):
    """Why the rule exists: the reviewer's two repros store fine and then have no KNN distance. Written directly into
    vec_nodes (the primitive now refuses them), so the premise of the rule is itself pinned."""
    nid = ctx.node("e3e claim", seed=OLD)
    for vector in ([0.0] * 384, [3.0e38] * 384):
        ctx.sql("DELETE FROM vec_nodes WHERE node_id = ?", (nid,))
        ctx.sql("INSERT INTO vec_nodes VALUES (?, ?)", (nid, ctx.fvec(vector)))
        assert _knn_distance(ctx, [1.0 / math.sqrt(384)] * 384, nid) is None


def test_e3_the_valid_vector_docstring_says_what_valid_means():
    import inspect
    doc = " ".join(inspect.getdoc(importlib.import_module("engram_embedding_publish")._valid_vector).split())
    for phrase in ("finite", "float32 range", "non-zero norm", "overflow"):
        assert phrase in doc, phrase


# -------------------------------------------------------------------- E4 (S3c: the prepared hash is compared exactly)
def test_e4_an_uppercase_hex_hash_is_recipe_changed_even_when_the_digest_is_right(ctx):
    nid = ctx.node("e4 claim", seed=OLD)
    good = ctx.prep(nid)
    upper = good.text_sha256.upper()
    assert upper != good.text_sha256, "pick a node whose digest has a hex letter"
    assert upper.lower() == good.text_sha256
    before = ctx.snap(nid)
    assert_deferred(ctx.publish(nid, ctx.prep(nid, text_sha256=upper)), nid, "recipe_changed")
    assert ctx.snap(nid) == before
    assert ctx.publish(nid, good).status == "refreshed"  # the lowercase hash of the same text publishes


def test_e4_the_docstring_says_the_hash_is_compared_exactly():
    import inspect
    doc = " ".join(inspect.getdoc(importlib.import_module("engram_embedding_publish").publish_embedding).split())
    assert "lowercase hex" in doc and "exactly" in doc
