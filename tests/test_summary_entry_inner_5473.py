"""Contract cells for the one-entry summary write and its owner-side preparation (#5473, F1 piece 2, part 1).

No behaviour change: the batch reply is what it was, and the rest only prepares a later owner op. The cells:

A. the batch reply for two mixed batches (both also pass on the commit before the change: they pin today's reply)
B. `write_summary_entry` refuses a missing or superseded node by reason, writes nothing, opens no savepoint
C. every savepoint statement `publish_embedding` issues is one of the three long forms
D. `write_summary_entry` works on a real write lender inside an open transaction, also when its store step fails
E. `mark_refresh_pending` takes only the reasons the module can produce, and keeps the other metadata keys
F. the owner asks the vector question of `VECTOR_WRITE_OPS`, which holds every create op
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

TEST_DIR = Path(tempfile.mkdtemp(prefix="engram_test_summary_entry_inner_5473_"))

SAVEPOINT = "recall_summary_vector_refresh"
LONG_FORMS = {f"SAVEPOINT {SAVEPOINT}", f"RELEASE SAVEPOINT {SAVEPOINT}", f"ROLLBACK TO SAVEPOINT {SAVEPOINT}"}
OLD_VECTOR_KEYWORDS = ["old-one", "old-two", "old-three"]
GOOD_KEYWORDS = ["one", "two", "three"]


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


def entry(node_id, summary, keywords):
    return {"node_id": node_id, "recall_summary": summary, "recall_keywords": keywords}


class FakeEmbedder:
    def is_available(self):
        return True

    def embed(self, text, _model):
        return [float(len(text)) + i / 1000 for i in range(384)]


def install_fake_encoder(monkeypatch, srv):
    core = srv._recall_summaries_mod.core
    monkeypatch.setattr(core, "_embedder", FakeEmbedder())
    return core


def supersede(srv, node_id):
    conn = srv._get_db()
    try:
        conn.execute("UPDATE nodes SET is_current = 0 WHERE id = ?", (node_id,))
        conn.commit()
    finally:
        conn.close()


def node_row(srv, node_id):
    conn = srv._get_db()
    try:
        return conn.execute(
            "SELECT recall_summary, recall_keywords, embedding, metadata, is_current FROM nodes WHERE id = ?",
            (node_id,)).fetchone()
    finally:
        conn.close()


def vec_row(srv, node_id):
    conn = srv._get_db()
    try:
        row = conn.execute("SELECT embedding FROM vec_nodes WHERE node_id = ?", (node_id,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def require_real_vec(srv, core):
    if not core._VEC_BACKEND_AVAILABLE or core._sqlite_vec is None:
        pytest.skip("REAL sqlite-vec unavailable in this interpreter")
    conn = srv._get_db()
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'vec_nodes'").fetchone() is None:
            pytest.skip("REAL sqlite-vec store unavailable in this isolated fixture")
    finally:
        conn.close()


def seed_vector_pair(srv, core, node_id, vector, *, summary="old summary", metadata=None):
    conn = srv._get_db()
    try:
        conn.execute("DELETE FROM vec_nodes WHERE node_id = ?", (node_id,))
        conn.execute("INSERT INTO vec_nodes VALUES (?, ?)", (node_id, core._sqlite_vec.serialize_float32(vector)))
        conn.execute(
            "UPDATE nodes SET recall_summary = ?, recall_keywords = ?, embedding = ?, metadata = ? WHERE id = ?",
            (summary, json.dumps(OLD_VECTOR_KEYWORDS), json.dumps(vector), json.dumps(metadata or {}), node_id))
        conn.commit()
    finally:
        conn.close()


def savepoint_statements(statements):
    """The traced statements that open, release or roll back a savepoint (any spelling)."""
    found = []
    for text in statements:
        words = text.split()
        head = [word.upper() for word in words[:2]]
        if head[:1] == ["SAVEPOINT"] or head[:1] == ["RELEASE"] or head == ["ROLLBACK", "TO"]:
            found.append(text)
    return found


# --- A: the batch reply, pinned ---------------------------------------------------------------------------------


def test_a_mixed_batch_reply_is_this_literal_reply(monkeypatch):
    srv = fresh_server()
    install_fake_encoder(monkeypatch, srv)
    old = add_obs(srv, "superseded node")
    good = add_obs(srv, "good node")
    bad = add_obs(srv, "node of the invalid entry")
    supersede(srv, old)
    missing = "no-such-node-anywhere"
    payload = {"summaries": [
        entry(missing, "summary for a missing node", GOOD_KEYWORDS),
        entry(old, "summary for a superseded node", GOOD_KEYWORDS),
        entry(good, "summary for a good node", GOOD_KEYWORDS),
        entry(bad, "", GOOD_KEYWORDS),
    ]}
    reply = json.loads(srv.engram_set_recall_summaries(payload_json=json.dumps(payload)))
    assert reply == {
        "ok": [{"node_id": good, "embedding_refresh": "refreshed"}],
        "errors": [
            {"node_id": bad, "error": "recall_summary must be a non-empty string", "field": "recall_summary"},
            {"node_id": missing, "error": "node not found"},
            {"node_id": old, "error": "node is not current (superseded)"},
        ],
        "applied": 1,
        "failed": 3,
        "pre_flight_failures": [],
        "needs_reembed": [],
    }
    assert node_row(srv, good)["recall_summary"] == "summary for a good node"
    assert node_row(srv, old)["recall_summary"] != "summary for a superseded node"
    assert node_row(srv, bad)["recall_summary"] != ""


def test_a_failing_entries_keep_their_place_words_and_debt(monkeypatch):
    """The other ways through the loop: a pending vector, a pending vector with a warning, a database error, and a
    refusal after them. The good entry at the end is still applied."""
    srv = fresh_server()
    core = install_fake_encoder(monkeypatch, srv)
    pending = add_obs(srv, "first node without a vector")
    warned = add_obs(srv, "second node without a vector")
    raising = add_obs(srv, "node whose update fails")
    old = add_obs(srv, "superseded node")
    good = add_obs(srv, "good node")
    supersede(srv, old)
    conn = srv._get_db()
    try:
        conn.execute("UPDATE nodes SET metadata = '[1]' WHERE id = ?", (warned,))
        conn.execute(
            "CREATE TRIGGER refuse_one BEFORE UPDATE OF recall_summary ON nodes "
            f"WHEN NEW.id = '{raising}' BEGIN SELECT RAISE(ABORT, 'this row refuses'); END")
        conn.commit()
    finally:
        conn.close()
    real_store = core._compute_and_store_embedding

    def store(conn, node_id, *args, **kwargs):
        if node_id in (pending, warned):
            raise RuntimeError("store step failed")
        return real_store(conn, node_id, *args, **kwargs)

    monkeypatch.setattr(core, "_compute_and_store_embedding", store)
    reply = json.loads(srv.engram_set_recall_summaries(payload_json=json.dumps({"summaries": [
        entry(node_id, f"new summary {place}", GOOD_KEYWORDS)
        for place, node_id in enumerate((pending, warned, raising, old, good))
    ]})))
    warnings = reply.pop("warnings")
    assert reply == {
        "ok": [
            {"node_id": pending, "embedding_refresh": "pending", "embedding_refresh_reason": "embedding"},
            {"node_id": warned, "embedding_refresh": "pending", "embedding_refresh_reason": "embedding"},
            {"node_id": good, "embedding_refresh": "refreshed"},
        ],
        "errors": [
            {"node_id": raising, "error": "this row refuses"},
            {"node_id": old, "error": "node is not current (superseded)"},
        ],
        "applied": 3,
        "failed": 2,
        "pre_flight_failures": [],
        "needs_reembed": [pending, warned],
    }
    assert len(warnings) == 1 and warned in warnings[0]
    assert node_row(srv, good)["recall_summary"] == "new summary 4"
    assert node_row(srv, raising)["recall_summary"] != "new summary 2"


def test_a_every_refusal_reason_has_words():
    srv = fresh_server()
    mod = srv._recall_summaries_mod
    words = {reason: mod._refusal_error_text(reason) for reason in mod.SummaryEntryRefused.REASONS}
    assert words == {"not_found": "node not found", "not_current": "node is not current (superseded)"}


# --- B: the refusals of the one-entry write -----------------------------------------------------------------------


@pytest.mark.parametrize("kind,reason", [("missing", "not_found"), ("superseded", "not_current")])
def test_b_a_refused_entry_is_named_writes_nothing_and_opens_no_savepoint(monkeypatch, kind, reason):
    srv = fresh_server()
    install_fake_encoder(monkeypatch, srv)
    mod = srv._recall_summaries_mod
    node_id = add_obs(srv, "node to refuse")
    if kind == "superseded":
        supersede(srv, node_id)
    else:
        node_id = "no-such-node-anywhere"
    before = node_row(srv, node_id) if kind == "superseded" else None
    statements = []
    conn = srv._get_db()
    try:
        conn.set_trace_callback(statements.append)
        changes = conn.total_changes
        with pytest.raises(mod.SummaryEntryRefused) as caught:
            mod.write_summary_entry(conn, node_id, "must not land", GOOD_KEYWORDS)
        assert caught.value.reason == reason
        assert str(caught.value) == reason
        assert conn.total_changes == changes
        conn.set_trace_callback(None)
    finally:
        conn.close()
    assert savepoint_statements(statements) == []
    assert not any(text.split()[0].upper() in {"UPDATE", "INSERT", "DELETE", "COMMIT"} for text in statements)
    if before is not None:
        assert tuple(node_row(srv, node_id)) == tuple(before)


# --- C: the savepoint spellings of the publish primitive ------------------------------------------------------------


def run_publish_traced(srv, node_id):
    import engram_embedding_publish as publish
    statements = []
    conn = srv._get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.set_trace_callback(statements.append)
        result = publish.publish_embedding(conn, node_id)
        conn.set_trace_callback(None)
        conn.commit()
    finally:
        conn.close()
    return result, statements


def test_c_success_uses_only_long_form_savepoint_statements(monkeypatch):
    srv = fresh_server()
    install_fake_encoder(monkeypatch, srv)
    node_id = add_obs(srv, "publish success")
    result, statements = run_publish_traced(srv, node_id)
    assert result.status == "refreshed"
    found = savepoint_statements(statements)
    assert found == [f"SAVEPOINT {SAVEPOINT}", f"RELEASE SAVEPOINT {SAVEPOINT}"], found


def test_c_failure_uses_only_long_form_savepoint_statements(monkeypatch):
    srv = fresh_server()
    core = install_fake_encoder(monkeypatch, srv)
    node_id = add_obs(srv, "publish failure")

    def boom(_conn, _node_id):
        raise RuntimeError("store step failed")

    monkeypatch.setattr(core, "_compute_and_store_embedding", boom)
    result, statements = run_publish_traced(srv, node_id)
    assert result.status == "pending" and result.reason == "embedding"
    found = savepoint_statements(statements)
    assert found == [f"SAVEPOINT {SAVEPOINT}", f"ROLLBACK TO SAVEPOINT {SAVEPOINT}",
                     f"RELEASE SAVEPOINT {SAVEPOINT}"], found
    assert set(found) <= LONG_FORMS


# --- D: a real write lender ------------------------------------------------------------------------------------------


def lent_inside_transaction(conn):
    import engram_core as core
    conn.execute("BEGIN IMMEDIATE")
    return core.LentConnection.for_write(conn, savepoints=(SAVEPOINT,), row_factory=sqlite3.Row)


def test_d_a_good_node_is_written_through_a_lent_connection(monkeypatch):
    srv = fresh_server()
    core = install_fake_encoder(monkeypatch, srv)
    node_id = add_obs(srv, "good node on a lender")
    require_real_vec(srv, core)
    mod = srv._recall_summaries_mod
    conn = srv._get_db()
    try:
        lent = lent_inside_transaction(conn)
        item, warning = mod.write_summary_entry(lent, node_id, "new summary on a lender", GOOD_KEYWORDS)
        assert lent.refused_writes == []
        conn.commit()
    finally:
        conn.close()
    assert item == {"node_id": node_id, "embedding_refresh": "refreshed"}
    assert warning is None
    row = node_row(srv, node_id)
    assert row["recall_summary"] == "new summary on a lender"
    assert json.loads(row["recall_keywords"]) == GOOD_KEYWORDS
    assert vec_row(srv, node_id) == core._sqlite_vec.serialize_float32(json.loads(row["embedding"]))


def test_d_a_failing_store_step_keeps_the_summary_the_old_vector_and_sets_the_mark(monkeypatch):
    srv = fresh_server()
    core = install_fake_encoder(monkeypatch, srv)
    node_id = add_obs(srv, "failing store on a lender")
    require_real_vec(srv, core)
    old_vector = [7.0 + i / 1000 for i in range(384)]
    seed_vector_pair(srv, core, node_id, old_vector, metadata={"unrelated": "keep"})
    old_json = node_row(srv, node_id)["embedding"]
    old_mirror = vec_row(srv, node_id)
    mod = srv._recall_summaries_mod
    conn = srv._get_db()
    try:
        conn.set_authorizer(lambda action, arg1, _a2, _db, _src: (
            sqlite3.SQLITE_DENY if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) and arg1 == "vec_nodes"
            else sqlite3.SQLITE_OK))
        lent = lent_inside_transaction(conn)
        item, _warning = mod.write_summary_entry(lent, node_id, "summary that stays", GOOD_KEYWORDS)
        assert lent.refused_writes == []
        conn.commit()
        conn.set_authorizer(None)
    finally:
        conn.close()
    assert item == {"node_id": node_id, "embedding_refresh": "pending", "embedding_refresh_reason": "mirror"}
    row = node_row(srv, node_id)
    assert row["recall_summary"] == "summary that stays"
    assert row["embedding"] == old_json
    assert vec_row(srv, node_id) == old_mirror
    metadata = json.loads(row["metadata"])
    assert metadata["unrelated"] == "keep"
    assert metadata["embedding_refresh_pending"]["reason"] == "mirror"


# --- E: the node's own mark --------------------------------------------------------------------------------------------

KNOWN_REASONS = ["unavailable", "text", "embed", "store", "embedding", "mirror", "canonical"]


@pytest.mark.parametrize("reason", ["", "deferred", "not_current", "Mirror", "other", None, 3])
def test_e_an_unknown_reason_raises_before_any_write(monkeypatch, reason):
    srv = fresh_server()
    import engram_embedding_publish as publish
    node_id = add_obs(srv, "mark refused")
    conn = srv._get_db()
    try:
        changes = conn.total_changes
        before = tuple(conn.execute("SELECT metadata FROM nodes WHERE id = ?", (node_id,)).fetchone())
        with pytest.raises(ValueError):
            publish.mark_refresh_pending(conn, node_id, reason=reason)
        assert conn.total_changes == changes
        assert tuple(conn.execute("SELECT metadata FROM nodes WHERE id = ?", (node_id,)).fetchone()) == before
    finally:
        conn.close()


@pytest.mark.parametrize("reason", KNOWN_REASONS)
def test_e_a_known_reason_sets_the_mark_and_keeps_the_other_keys(monkeypatch, reason):
    srv = fresh_server()
    import engram_embedding_publish as publish
    node_id = add_obs(srv, "mark set")
    conn = srv._get_db()
    try:
        conn.execute("UPDATE nodes SET metadata = ? WHERE id = ?",
                     (json.dumps({"unrelated": "keep", "other": [1, 2]}), node_id))
        conn.commit()
        result = publish.mark_refresh_pending(conn, node_id, reason=reason)
        conn.commit()
        metadata = json.loads(conn.execute("SELECT metadata FROM nodes WHERE id = ?", (node_id,)).fetchone()[0])
    finally:
        conn.close()
    assert result == publish.PublishResult(
        node_id=node_id, status="pending", reason=reason, vector_changed=None, mirror_changed=None,
        debt_cleared=False, warning=None)
    assert metadata["unrelated"] == "keep" and metadata["other"] == [1, 2]
    assert metadata["embedding_refresh_pending"]["reason"] == reason
    assert metadata["embedding_refresh_pending"]["stage"] == "strict_refresh"


# --- F: the vector question ----------------------------------------------------------------------------------------------


def test_f_every_create_op_is_a_vector_op():
    import engramd_ledger as lg
    assert lg.CREATE_WRITE_OPS <= lg.VECTOR_WRITE_OPS


def test_f_the_owner_asks_for_the_vector_block_of_a_vector_op(monkeypatch):
    """The param check runs before the handler touches `self`, so the unbound method is called with no owner."""
    import engramd_owner as eo
    tool = "engram_update_task"
    assert tool not in eo.lg.VECTOR_WRITE_OPS
    params = {"payload_json": "{}", "request_id": "r-1"}
    monkeypatch.setattr(eo.lg, "VECTOR_WRITE_OPS", eo.lg.VECTOR_WRITE_OPS | {tool})
    refusal = eo.EngramdOwner._handle_tool_write(None, tool, params, 0.0)
    assert refusal["status"] == "rejected" and refusal["reason"] == "invalid_params"
    assert "embedding" in refusal["detail"]
