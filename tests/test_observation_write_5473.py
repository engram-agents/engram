"""`_observation_write` alone (part of #5473, PR A).

The write step of `engram_add_observation`: `_observation_write(conn, fields, blocks)` puts the evidence row (when the
call needs a new one), the observation, its edge, the optional prediction, the id counters and the history rows into
the caller's open transaction, and returns a closed dict. Every expected value below is written by hand.

Contract (the brief of PR A, "what write is"):
  * `fields` is a closed set of plain values (`_OBSERVATION_WRITE_FIELDS`); a missing or unknown key raises before the
    first statement.
  * It decides again under the lock: the evidence row by url, and the prediction new or existing.
  * It lends the whole set `blocks` (role -> vector block) to the stamps; a role with no block is refused by name and
    never embeds; a block for a row that is not written is ignored; a set lent from outside decides alone.
  * Refusals are raised (`PreparedVectorRefused`, `ChangedConcurrentlyRefused`); any other exception passes unchanged.
  * It does not commit, roll back, read back, open a store, read a file, call a model or a url, write the anchoring
    line, print, or emit an event.

Each cell's docstring names the ONE thing that makes it green.
"""
import contextlib
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import observation_recorder_5473 as rec  # noqa: E402
from observation_recorder_5473 import EVENT, build_env, fx_evidence, fx_prediction  # noqa: E402
from test_observation_one_transaction_5473 import CLAIM, INTERP, QUOTE, TITLE, URL  # noqa: E402

FIELD_NAMES = (
    "evidence_new", "evidence_id", "evidence_metadata", "evidence_url", "evidence_title", "evidence_domain",
    "evidence_source_date", "node_type", "confidence", "claim", "quoted_text", "interpretation", "quote_type",
    "source_class", "quote_verified", "git_sha", "content_hash", "standpoint_author_id", "standpoint_collection_id",
    "standpoint_override_tag", "standpoint_lineage", "standpoint_architecture", "fs_class", "recall_summary",
    "recall_keywords", "needs_tightening", "summary_missing", "lifetime", "evidence_type", "original_url",
    "predicted_event", "resolution_timeframe")
WRITTEN_KEYS = (
    "status", "observation_id", "evidence_id", "evidence_created", "prediction_id", "prediction_status",
    "node_type", "confidence", "evidence_source_type", "metadata_replaced", "evidence_type_conflict",
    "original_url_conflict", "observation_embedding", "evidence_embedding", "prediction_embedding")
DOMAIN = "one-txn.example.org"


@pytest.fixture
def env(tmp_path, monkeypatch):
    return build_env(tmp_path, monkeypatch)


def fields(**over) -> dict:
    """A complete, valid call for a NEW url: not predictive, nothing optional given."""
    f = dict(
        evidence_new=True, evidence_id="", evidence_metadata=None, evidence_url=URL, evidence_title=TITLE,
        evidence_domain=DOMAIN, evidence_source_date="", node_type="observation_factual", confidence=0.7, claim=CLAIM,
        quoted_text=QUOTE, interpretation=INTERP, quote_type="attributed_analysis", source_class="external",
        quote_verified=False, git_sha="", content_hash="", standpoint_author_id="", standpoint_collection_id="",
        standpoint_override_tag="", standpoint_lineage="", standpoint_architecture="", fs_class=None,
        recall_summary="", recall_keywords=None, needs_tightening=False, summary_missing=True, lifetime=None,
        evidence_type="", original_url="", predicted_event="", resolution_timeframe="")
    f.update(over)
    return f


def texts(f: dict) -> dict:
    """The text each role's vector is made from: what the row will hold."""
    core = sys.modules["engram_core"]
    keywords = json.dumps(f["recall_keywords"]) if f["recall_keywords"] else None
    out = {
        "observation": core._embedding_text_from_fields(
            f["node_type"], f["claim"], f["recall_summary"] or None, keywords),
        "evidence": core._embedding_text_from_fields("evidence", None, source_title=f["evidence_title"]),
    }
    if f["predicted_event"]:
        out["prediction"] = core._embedding_text_from_fields("prediction", None, predicted_event=f["predicted_event"])
    return out


def good_blocks(env, f: dict) -> dict:
    return {role: env.core.prepare_write_embedding(text) for role, text in texts(f).items()}


def of_another_model(block: dict) -> dict:
    return {**block, "epoch": {**block["epoch"], "model": "another-embedding-model"}}


FAILED = {"failure": {"detail": "stub embedder down", "revive_attempted_at": None, "revive_result": None,
                      "next_revive_not_before": None}}
SKIPPED = {"skipped": True}


def write(env, f, blocks=None, commit=True):
    """Call the write step on a connection of its own; commit afterwards (the write never does)."""
    blocks = good_blocks(env, f) if blocks is None else blocks
    conn = env.core._get_db()
    try:
        written = env.obs._observation_write(conn, f, blocks)
        if commit:
            conn.commit()
        return written
    finally:
        conn.close()


def rows(env, sql, params=()):
    return env.query(sql, params)


def count(env, node_type):
    return rows(env, "SELECT count(*) AS n FROM nodes WHERE type = ?", (node_type,))[0]["n"]


def metadata_of(env, node_id):
    return env.node(node_id)["metadata"]


# --- the closed contract -------------------------------------------------------------------------------------------


def test_the_set_of_fields_is_the_listed_one_and_the_result_has_the_listed_keys_in_order(env):
    """Green because the module's two constants are exactly the lists written out here, in this order."""
    assert tuple(env.obs._OBSERVATION_WRITE_FIELDS) == FIELD_NAMES
    written = write(env, fields())
    assert tuple(written) == WRITTEN_KEYS
    assert tuple(env.obs._OBSERVATION_WRITTEN_KEYS) == WRITTEN_KEYS


@pytest.mark.parametrize("change", ["missing", "unknown"])
def test_a_missing_or_unknown_field_raises_before_the_first_statement(env, change):
    """Green because the key check runs first: no statement reaches the connection and nothing is written."""
    f = fields()
    if change == "missing":
        del f["claim"]
    else:
        f["claim_text"] = "x"
    statements = []
    conn = env.core._get_db()
    conn.set_trace_callback(statements.append)
    try:
        with pytest.raises(ValueError):
            env.obs._observation_write(conn, f, good_blocks(env, fields()))
    finally:
        conn.close()
    assert statements == []
    assert count(env, "observation_factual") == 0 and count(env, "evidence") == 0


# --- row 1: the evidence row ---------------------------------------------------------------------------------------


def test_a_new_url_writes_the_evidence_row_the_observation_and_the_cites_edge(env):
    """Green because the new-url form inserts the evidence row from the `evidence_*` fields."""
    written = write(env, fields(evidence_source_date="2026-03-04"))
    assert written["status"] == "created" and written["evidence_created"] is True
    ev = env.node(written["evidence_id"])
    assert (ev["type"], ev["source_url"], ev["source_title"], ev["source_domain"], ev["source_date"]) == (
        "evidence", URL, TITLE, DOMAIN, "2026-03-04")
    assert ev["source_type"] == written["evidence_source_type"] == env.core._infer_source_type(URL)
    ob = env.node(written["observation_id"])
    assert (ob["type"], ob["evidence_id"], ob["claim"], ob["confidence"]) == ("observation_factual", ev["id"], CLAIM, 0.7)
    assert [tuple(r) for r in rows(env, "SELECT source_id, target_id, relation FROM edges")] == [
        (ob["id"], ev["id"], "cites")]
    assert written["node_type"] == "observation_factual" and written["confidence"] == 0.7
    assert written["prediction_id"] is None and written["prediction_status"] is None
    assert ev["embedding"] is not None and ob["embedding"] is not None


def test_a_url_found_by_the_plan_reuses_the_row_and_writes_no_evidence(env):
    """Green because `evidence_new` False writes no evidence row (and a block for evidence is ignored)."""
    ev_id = fx_evidence(env)
    f = fields(evidence_new=False, evidence_id=ev_id, evidence_metadata="{}")
    written = write(env, f)
    assert written["evidence_id"] == ev_id and written["evidence_created"] is False
    assert written["evidence_embedding"] is None
    assert count(env, "evidence") == 1
    assert env.node(written["observation_id"])["evidence_id"] == ev_id


def test_a_row_added_by_another_writer_after_the_plan_is_reused_not_duplicated(env):
    """Green because the url is looked up again inside the write and that answer decides (`evidence_new` is True)."""
    ev_id = fx_evidence(env)
    written = write(env, fields(evidence_new=True))
    assert written["evidence_id"] == ev_id and written["evidence_created"] is False
    assert written["evidence_embedding"] is None
    assert count(env, "evidence") == 1


def test_a_row_cited_by_id_is_never_looked_up_by_url_and_never_duplicated(env):
    """Green because `evidence_new` False writes no evidence row at all: a cited row with no url is not a reason to
    insert a row for the empty url."""
    conn = sqlite3.connect(str(env.core.DB_PATH))
    conn.execute("INSERT INTO nodes (id, type, created_at, source_title, metadata) "
                 "VALUES ('ev_7001', 'evidence', '2026-01-01T00:00:00+00:00', 'no url', '{}')")
    conn.commit()
    conn.close()
    written = write(env, fields(evidence_new=False, evidence_id="ev_7001", evidence_metadata="{}", evidence_url="",
                                quote_verified=False))
    assert written["evidence_id"] == "ev_7001" and written["evidence_created"] is False
    assert count(env, "evidence") == 1


def test_a_row_added_after_the_plan_is_merged_from_its_own_metadata_read_inside_the_write(env):
    """Green because the metadata of a `evidence_new` row is read after the insert, from the row that is there (a
    row another writer added): its own evidence_type is a conflict, not overwritten."""
    ev_id = fx_evidence(env, metadata=json.dumps({"evidence_type": "pdf"}))
    written = write(env, fields(evidence_new=True, evidence_type="web_page"))
    assert written["evidence_id"] == ev_id and written["evidence_created"] is False
    assert written["evidence_type_conflict"] == {"existing": "pdf", "attempted": "web_page"}
    assert json.loads(metadata_of(env, ev_id)) == {"evidence_type": "pdf"}


def test_the_evidence_fields_of_the_row_are_taken_from_the_call_not_looked_up(env):
    """Green because a new row holds the title, domain and date given in `fields`."""
    written = write(env, fields(evidence_title="Another title", evidence_domain="other.example.net"))
    ev = env.node(written["evidence_id"])
    assert (ev["source_title"], ev["source_domain"], ev["source_date"]) == ("Another title", "other.example.net", None)


# --- row 2: evidence metadata ---------------------------------------------------------------------------------------

STORED = {
    "none": "{}", "same_type": json.dumps({"evidence_type": "web_page"}),
    "other_type": json.dumps({"evidence_type": "pdf"}), "a_list": "[1, 2]", "sql_null": None,
    "json_null": "null", "a_text": '"just a text"',  # text that is not JSON cannot be stored: the store refuses it
    "other_keys": json.dumps({"kept": {"by": "another tool"}, "evidence_type": "pdf"}),
}


@pytest.mark.parametrize("stored, given, want_metadata, want_replaced, want_type_conflict, want_url_conflict", [
    # nothing given: the row is never touched
    ("none", {}, "{}", None, None, None),
    ("a_list", {}, "[1, 2]", None, None, None),
    # one given on an empty row
    ("none", {"evidence_type": "web_page"}, {"evidence_type": "web_page"}, None, None, None),
    ("none", {"original_url": "https://orig.example.org/a"}, {"original_url": "https://orig.example.org/a"},
     None, None, None),
    # both given
    ("none", {"evidence_type": "web_page", "original_url": "https://orig.example.org/a"},
     {"evidence_type": "web_page", "original_url": "https://orig.example.org/a"}, None, None, None),
    # the same value again: no write
    ("same_type", {"evidence_type": "web_page"}, STORED["same_type"], None, None, None),
    # a different value: first capture wins, the conflict is reported
    ("other_type", {"evidence_type": "web_page"}, STORED["other_type"], None,
     {"existing": "pdf", "attempted": "web_page"}, None),
    # a blob that is not an object is replaced, and the call says so
    ("a_list", {"evidence_type": "web_page"}, {"evidence_type": "web_page"}, "of type list", None, None),
    ("json_null", {"evidence_type": "web_page"}, {"evidence_type": "web_page"}, "of type null", None, None),
    ("a_text", {"evidence_type": "web_page"}, {"evidence_type": "web_page"}, "of type str", None, None),
    # keys this tool does not know stay in the row
    ("other_keys", {"original_url": "https://orig.example.org/a"},
     {"kept": {"by": "another tool"}, "evidence_type": "pdf", "original_url": "https://orig.example.org/a"},
     None, None, None),
    # a missing blob is replaced silently: there was nothing to lose
    ("sql_null", {"evidence_type": "web_page"}, {"evidence_type": "web_page"}, None, None, None),
])
def test_evidence_metadata_forms(env, stored, given, want_metadata, want_replaced, want_type_conflict,
                                 want_url_conflict):
    """Green because the merge keeps a value already there, reports a differing one, and replaces a non-object blob."""
    ev_id = fx_evidence(env, metadata=STORED[stored])
    raw = env.node(ev_id)["metadata"]
    written = write(env, fields(evidence_new=False, evidence_id=ev_id, evidence_metadata=raw, **given))
    after = metadata_of(env, ev_id)
    if isinstance(want_metadata, dict):
        assert json.loads(after) == want_metadata
    else:
        assert after == want_metadata
    assert written["metadata_replaced"] == want_replaced
    assert written["evidence_type_conflict"] == want_type_conflict
    assert written["original_url_conflict"] == want_url_conflict


def test_a_new_row_takes_its_type_and_url_in_the_same_transaction(env):
    """Green because the metadata of a row the call created is read inside the transaction and updated there."""
    written = write(env, fields(evidence_type="pdf", original_url="https://orig.example.org/a.pdf"))
    assert json.loads(metadata_of(env, written["evidence_id"])) == {
        "evidence_type": "pdf", "original_url": "https://orig.example.org/a.pdf"}


# --- row 3: the row changed since prepare read it -------------------------------------------------------------------


def test_a_row_changed_since_it_was_read_is_refused_by_name_with_its_id_only(env):
    """Green because the guarded update is bound to the RAW value prepare read, and a miss raises the refusal."""
    ev_id = fx_evidence(env)
    stale = env.node(ev_id)["metadata"]
    conn = sqlite3.connect(str(env.core.DB_PATH))
    conn.execute("UPDATE nodes SET metadata = ? WHERE id = ?", ('{"other_writer": "a secret-looking value"}', ev_id))
    conn.commit()
    conn.close()
    f = fields(evidence_new=False, evidence_id=ev_id, evidence_metadata=stale, evidence_type="web_page")
    with pytest.raises(env.core.ChangedConcurrentlyRefused) as caught:
        write(env, f)
    refusal = caught.value
    assert refusal.reason == "changed_concurrently"
    assert refusal.detail == (f"Evidence node '{ev_id}' changed while this call was running (another write got there "
                              "first). Nothing was changed. Re-read the node and retry.")
    assert refusal.remedy == "read the node back, then repeat the call: nothing was written"
    assert count(env, "observation_factual") == 0  # the refusal left nothing: the transaction was never committed


def test_a_changed_row_is_not_a_refusal_when_the_call_writes_no_metadata(env):
    """Control. Green because the guard exists only for the metadata update: with nothing to merge the row's
    current metadata is not looked at."""
    ev_id = fx_evidence(env)
    stale = env.node(ev_id)["metadata"]
    conn = sqlite3.connect(str(env.core.DB_PATH))
    conn.execute("UPDATE nodes SET metadata = ? WHERE id = ?", ('{"x": 1}', ev_id))
    conn.commit()
    conn.close()
    written = write(env, fields(evidence_new=False, evidence_id=ev_id, evidence_metadata=stale))
    assert written["status"] == "created"


@pytest.mark.parametrize("wants_metadata", [True, False], ids=["metadata_to_merge", "no_metadata"])
def test_a_row_deleted_since_it_was_read_raises_an_integrity_error_as_before(env, wants_metadata):
    """Pins what the code before the cut did and is NOT repaired here: a deleted evidence row is found by the foreign
    key on the cites edge. Green because the exception passes through unchanged (it is not turned into a refusal)."""
    ev_id = fx_evidence(env)
    raw = env.node(ev_id)["metadata"]
    conn = sqlite3.connect(str(env.core.DB_PATH))
    conn.execute("DELETE FROM nodes WHERE id = ?", (ev_id,))
    conn.commit()
    conn.close()
    f = fields(evidence_new=False, evidence_id=ev_id, evidence_metadata=raw,
               **({"evidence_type": "web_page"} if wants_metadata else {}))
    with pytest.raises(sqlite3.IntegrityError):
        write(env, f)


# --- the refusal's detail, on a connection the owner lent ---------------------------------------------------------------


@contextlib.contextmanager
def lent_transaction(env, blocks):
    """What the owner does around a body: one open transaction on a real connection, lent through the seam, the set of
    blocks lent beside it. An exception rolls back, a normal exit commits."""
    core = env.core
    real = core._get_db()
    real.execute("BEGIN IMMEDIATE")
    lent = core.LentConnection.for_write(real, row_factory=sqlite3.Row)
    env.arm_readback_recorder(override=lambda nid, field: (core.DURABILITY_DURABLE, {}))
    try:
        with core.lend_connection(lambda: lent), core.owner_write(), core.prepared_embeddings(blocks):
            yield lent
    except BaseException:
        real.rollback()
        raise
    else:
        real.commit()
    finally:
        real.close()


def test_the_detail_of_the_changed_concurrently_refusal_is_one_text_that_names_only_the_evidence_id(env):
    """Green because the refusal the tool raises on a lent connection carries exactly the text of the refusal, with
    the id of the changed row and no other text of that row or of the call (the id is the one the CALLER may have
    given as `evidence_id`)."""
    ev_id = fx_evidence(env, metadata='{"seen": 1}')
    real_prepare = env.obs._observation_prepare
    row_text, call_texts = "a text only the other writer wrote", (CLAIM, QUOTE, INTERP, TITLE, URL)

    def prepare_then_other_writer(**kw):
        got = real_prepare(**kw)
        lent.execute("UPDATE nodes SET metadata = ? WHERE id = ?", (json.dumps({"other": row_text}), ev_id))
        return got

    env.mp.setattr(env.obs, "_observation_prepare", prepare_then_other_writer)
    blocks = {"observation": env.core.prepare_write_embedding(CLAIM)}
    with pytest.raises(env.core.ChangedConcurrentlyRefused) as caught:
        with lent_transaction(env, blocks) as lent:
            env.obs._add_observation_impl(url=URL, title=TITLE, quoted_text=QUOTE, interpretation=INTERP, claim=CLAIM,
                                          quote_type="attributed_analysis", evidence_type="web_page")
    detail = caught.value.detail
    assert detail == (f"Evidence node '{ev_id}' changed while this call was running (another write got there first). "
                      "Nothing was changed. Re-read the node and retry.")
    assert row_text not in detail and not any(text in detail for text in call_texts)
    assert caught.value.reason == "changed_concurrently"
    assert count(env, "observation_factual") == 0


# --- row 4: the prediction -------------------------------------------------------------------------------------------


def predictive(**over):
    return fields(node_type="observation_predictive", predicted_event=EVENT, resolution_timeframe="by autumn", **over)


def test_not_predictive_writes_no_prediction_even_with_an_event(env):
    """Green because the prediction needs the predictive node type AND an event."""
    written = write(env, fields(predicted_event=EVENT))
    assert written["prediction_id"] is None and written["prediction_status"] is None
    assert count(env, "prediction") == 0 and written["prediction_embedding"] is None


def test_predictive_without_an_event_writes_no_prediction(env):
    """Green because an empty event writes no prediction and asks for no block."""
    f = fields(node_type="observation_predictive")
    written = write(env, f, {"observation": good_blocks(env, f)["observation"], "evidence": good_blocks(env, f)["evidence"]})
    assert written["prediction_id"] is None and written["prediction_status"] is None
    assert count(env, "prediction") == 0


def test_a_new_event_writes_the_prediction_its_edge_and_its_history_rows(env):
    """Green because an event with no current prediction creates one: open, no confidence, edge predicted_by."""
    written = write(env, predictive())
    pid, oid = written["prediction_id"], written["observation_id"]
    assert written["prediction_status"] == "created" and written["node_type"] == "observation_predictive"
    p = env.node(pid)
    assert (p["type"], p["predicted_event"], p["resolution_timeframe"], p["status"], p["confidence"]) == (
        "prediction", EVENT, "by autumn", "open", None)
    assert (pid, oid, "predicted_by") in [tuple(r) for r in rows(env, "SELECT source_id, target_id, relation FROM edges")]
    actions = [(r["action"], r["node_id"]) for r in rows(env, "SELECT action, node_id FROM edit_history ORDER BY id")]
    assert ("prediction_decomposed", pid) in actions and ("created", pid) in actions
    assert written["prediction_embedding"].status == "embedded" and p["embedding"] is not None


def test_the_history_of_a_new_prediction_keeps_the_first_200_characters_of_the_event(env):
    """Green because the history row cuts the event at 200 characters while the prediction itself keeps all of it."""
    event = "the quarry will close " + "x" * 300
    pid = write(env, {**predictive(), "predicted_event": event})["prediction_id"]
    (row,) = rows(env, "SELECT * FROM edit_history WHERE action = 'prediction_decomposed'")
    assert (row["node_id"], json.loads(row["details"])) == (pid, {"predicted_event": event[:200]})
    assert env.node(pid)["predicted_event"] == event


def test_an_existing_current_event_is_linked_not_duplicated(env):
    """Green because the lookup by event decides under the lock: the existing id is linked."""
    pid = fx_prediction(env)
    written = write(env, predictive())
    assert written["prediction_id"] == pid and written["prediction_status"] == "linked_to_existing"
    assert count(env, "prediction") == 1 and written["prediction_embedding"] is None
    assert (pid, written["observation_id"], "predicted_by") in [
        tuple(r) for r in rows(env, "SELECT source_id, target_id, relation FROM edges")]


def test_an_event_whose_prediction_was_superseded_makes_a_new_prediction(env):
    """Green because only is_current = 1 counts as existing."""
    old = fx_prediction(env, current=0)
    written = write(env, predictive())
    assert written["prediction_status"] == "created" and written["prediction_id"] != old
    assert count(env, "prediction") == 2


# --- rows 5 and 6: what the vector of each row can be ----------------------------------------------------------------

VECTOR_FORMS = ["good", "failed", "skipped", "other_text", "other_model"]


def make_block(env, form, text, other_text):
    good = env.core.prepare_write_embedding(text)
    return {"good": good, "failed": FAILED, "skipped": SKIPPED, "other_text": env.core.prepare_write_embedding(other_text),
            "other_model": of_another_model(good)}[form]


@pytest.mark.parametrize("event_exists", [False, True], ids=["event_new", "event_exists"])
@pytest.mark.parametrize("form", VECTOR_FORMS)
def test_the_prediction_vector(env, form, event_exists):
    """Green because the prediction's block is stored, reported or refused like the others when the prediction is
    CREATED, and not looked at at all when it already exists."""
    if event_exists:
        fx_prediction(env)
    f = predictive()
    blocks = good_blocks(env, f)
    blocks["prediction"] = make_block(env, form, texts(f)["prediction"], "some other text entirely")
    if event_exists or form in ("good", "failed", "skipped"):
        written = write(env, f, blocks)
        if event_exists:
            assert written["prediction_status"] == "linked_to_existing" and written["prediction_embedding"] is None
            return
        assert written["prediction_status"] == "created"
        assert written["prediction_embedding"].status == {"good": "embedded", "failed": "failed", "skipped": "skipped"}[form]
        assert (env.node(written["prediction_id"])["embedding"] is not None) == (form == "good")
        return
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        write(env, f, blocks)
    assert caught.value.reason == {"other_text": "recipe_changed", "other_model": "epoch_changed"}[form]
    assert count(env, "observation_predictive") == 0  # nothing committed


@pytest.mark.parametrize("role", ["observation", "evidence"])
@pytest.mark.parametrize("form", VECTOR_FORMS)
def test_the_observation_and_the_evidence_vector(env, form, role):
    """Green because each of the two blocks is stored, reported or refused by its own role."""
    f = fields()
    blocks = good_blocks(env, f)
    blocks[role] = make_block(env, form, texts(f)[role], "some other text entirely")
    if form in ("good", "failed", "skipped"):
        written = write(env, f, blocks)
        outcome = written[f"{role}_embedding"]
        assert outcome.status == {"good": "embedded", "failed": "failed", "skipped": "skipped"}[form]
        node_id = written["observation_id"] if role == "observation" else written["evidence_id"]
        assert (env.node(node_id)["embedding"] is not None) == (form == "good")
        return
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        write(env, f, blocks)
    assert caught.value.reason == {"other_text": "recipe_changed", "other_model": "epoch_changed"}[form]
    assert count(env, "observation_factual") == 0


def test_an_evidence_block_of_another_text_is_ignored_when_the_row_is_reused(env):
    """Green because a reused row is not stamped: its role's block is never looked at."""
    ev_id = fx_evidence(env)
    f = fields(evidence_new=False, evidence_id=ev_id, evidence_metadata="{}")
    blocks = good_blocks(env, f)
    blocks["evidence"] = env.core.prepare_write_embedding("some other text entirely")
    assert write(env, f, blocks)["status"] == "created"


# --- row 7: blocks by role ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["observation", "evidence"])
@pytest.mark.parametrize("how", ["absent", "null"])
def test_a_role_with_no_block_is_refused_by_name_and_never_embeds(env, role, how):
    """Green because a role the write stamps and has no block for raises `no_block_for_role` and the embedder is
    never called."""
    f = fields()
    blocks = good_blocks(env, f)
    if how == "absent":
        del blocks[role]
    else:
        blocks[role] = None
    calls = []
    real = env.core._embedder.embed
    env.mp.setattr(env.core._embedder, "embed", lambda text, model: calls.append(text) or real(text, model))
    with pytest.raises(env.core.PreparedVectorRefused) as caught:
        write(env, f, blocks)
    assert caught.value.reason == "no_block_for_role" and role in caught.value.detail
    assert calls == []


def test_a_role_this_build_does_not_know_is_refused_before_the_first_statement(env):
    """Green because the set is checked when it is lent: `unknown_role`, and no statement ran."""
    f = fields()
    blocks = {**good_blocks(env, f), "summary": SKIPPED}
    statements = []
    conn = env.core._get_db()
    conn.set_trace_callback(statements.append)
    try:
        with pytest.raises(env.core.PreparedVectorRefused) as caught:
            env.obs._observation_write(conn, f, blocks)
    finally:
        conn.close()
    assert caught.value.reason == "unknown_role"
    assert [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "BEGIN"))] == []


def test_a_block_for_a_row_that_is_not_written_is_ignored(env):
    """Green because a role with no row to stamp (here: prediction on a call with no event) is never consulted."""
    f = fields()
    blocks = {**good_blocks(env, f), "prediction": env.core.prepare_write_embedding("some other text entirely")}
    assert write(env, f, blocks)["status"] == "created"


def test_a_set_lent_from_outside_decides_alone_and_the_write_lends_nothing(env):
    """Green because `_PREPARED_BLOCKS` already holds a set: the outer set's block is the one stored, and the
    write's own (empty) set is not lent over it."""
    f = fields()
    outer = good_blocks(env, f)
    with env.core.prepared_embeddings(outer):
        assert write(env, f, {})["observation_embedding"].status == "embedded"
    f2 = fields(evidence_url="https://one-txn.example.org/other", claim="A different claim of the call.")
    bad = {**good_blocks(env, f2), "observation": env.core.prepare_write_embedding("some other text entirely")}
    with env.core.prepared_embeddings(bad):
        with pytest.raises(env.core.PreparedVectorRefused) as caught:
            write(env, f2, good_blocks(env, f2))  # its own blocks are good; the outer set is not
    assert caught.value.reason == "recipe_changed"


# --- row 8: the optional columns -----------------------------------------------------------------------------------------

OPTIONAL = [
    # field, column, empty value, (given value, stored value)
    ("standpoint_author_id", "standpoint_author_id", "", ("orcid:0000-0001", "orcid:0000-0001")),
    ("standpoint_collection_id", "standpoint_collection_id", "", ("coll-1", "coll-1")),
    ("standpoint_override_tag", "standpoint_override_tag", "", ("tag-1", "tag-1")),
    ("standpoint_lineage", "standpoint_lineage", "", ("anthropic:opus", "anthropic:opus")),
    ("standpoint_architecture", "standpoint_architecture", "", ("transformer", "transformer")),
    ("fs_class", "fs_class", "", ("frozen", "frozen")),
    ("recall_summary", "recall_summary", "", ("A short summary.", "A short summary.")),
    ("recall_keywords", "recall_keywords", [], (["alpha", "beta"], '["alpha", "beta"]')),
    ("lifetime", "lifetime", None, ("LASTING", "LASTING")),
]


@pytest.mark.parametrize("name, column, empty, given", OPTIONAL, ids=[o[0] for o in OPTIONAL])
def test_each_optional_column_absent_empty_or_given(env, name, column, empty, given):
    """Green because the column holds NULL for an absent or empty value and the value itself when given."""
    for index, (value, want) in enumerate([(None, None), (empty, None), (given[0], given[1])]):
        f = fields(evidence_url=f"https://one-txn.example.org/{name}/{index}", claim=f"{CLAIM} {name} {index}",
                   **{name: value})
        written = write(env, f)
        assert env.node(written["observation_id"])[column] == want, (name, index)


def test_an_fs_class_outside_the_two_accepted_values_is_stored_as_null(env):
    """Green because the write keeps only the two accepted fs_class values."""
    assert env.node(write(env, fields(fs_class="weird"))["observation_id"])["fs_class"] is None
    assert env.node(write(env, fields(evidence_url=URL + "/2", fs_class="re-executable",
                                      claim=CLAIM + " 2"))["observation_id"])["fs_class"] == "re-executable"


@pytest.mark.parametrize("name, column", [("needs_tightening", "needs_tightening"), ("summary_missing", "summary_missing")])
def test_the_two_flags_are_stored_as_zero_or_one(env, name, column):
    """Green because the booleans are stored as 0 / 1."""
    for index, value in enumerate((False, True)):
        f = fields(evidence_url=f"https://one-txn.example.org/{name}/{index}", claim=f"{CLAIM} {name} {index}",
                   **{name: value})
        assert env.node(write(env, f)["observation_id"])[column] == int(value)


def test_the_confidence_history_and_metadata_of_the_observation(env):
    """Green because the node's metadata and history are built from `source_class`, `quote_verified` and the
    captured file version, with the reason naming a source class other than external."""
    f = fields(source_class="user_stated", quote_verified=True, git_sha="abc123", content_hash="def456",
               evidence_url="file:///tmp/a-file-for-the-cell")
    written = write(env, f)
    ob = env.node(written["observation_id"])
    assert json.loads(ob["metadata"]) == {"source_class": "user_stated", "quote_verified": True, "git_sha": "abc123",
                                          "content_hash": "def456"}
    history = json.loads(ob["confidence_history"])
    assert [(h["value"], h["reason"]) for h in history] == [(0.7, "Initial: attributed_analysis (source_class: user_stated)")]
    for index, alone in enumerate(({"git_sha": "abc123"}, {"content_hash": "def456"})):
        f = fields(evidence_url=f"{URL}/alone/{index}", claim=f"{CLAIM} alone {index}", **alone)
        assert json.loads(env.node(write(env, f)["observation_id"])["metadata"]) == {
            "source_class": "external", "quote_verified": False, **alone}
    plain = env.node(write(env, fields(evidence_url=URL + "/2", claim=CLAIM + " 2"))["observation_id"])
    assert json.loads(plain["metadata"]) == {"source_class": "external", "quote_verified": False}
    assert json.loads(plain["confidence_history"])[0]["reason"] == "Initial: attributed_analysis"


# --- row 13: a fault at each statement -----------------------------------------------------------------------------------


ABSORBED_KINDS = {"UPDATE nodes SET embedding", "SELECT 1 FROM vec_nodes", "INSERT INTO vec_nodes",
                  "INSERT INTO edit_history"}  # best-effort by design; see test_observation_faults_5473.py


def faulted_write(tmp_path, monkeypatch, target, make_fields, setup=None):
    """A fresh store; the `target`-th statement of the write fails. Returns (error or None, the state of the fault,
    the ids of the nodes and edges and the number of history rows afterwards)."""
    env = build_env(tmp_path, monkeypatch)
    ctx = setup(env) if setup else {}
    f = make_fields(env, ctx)
    blocks = good_blocks(env, f)
    state = rec.arm_fault(env, target)
    conn = env.core._get_db()
    error = None
    try:
        try:
            env.obs._observation_write(conn, f, blocks)
        except sqlite3.OperationalError as exc:
            error = exc
    finally:
        conn.close()  # the caller's rollback: the write itself never commits
        state["done"] = True  # the reads below are not part of the write
    after = (
        [r["id"] for r in env.query("SELECT id FROM nodes ORDER BY id")],
        [tuple(r) for r in env.query("SELECT source_id, target_id FROM edges")],
        env.query("SELECT count(*) AS n FROM edit_history")[0]["n"])
    return error, state, after


FAMILIES = {
    "new_url": (lambda env, ctx: fields(), None),
    "found_url": (lambda env, ctx: fields(evidence_new=False, evidence_id=ctx["ev"], evidence_metadata="{}"),
                  lambda env: {"ev": fx_evidence(env)}),
    "predictive_new_event_with_metadata": (lambda env, ctx: predictive(evidence_type="web_page"), None),
}
# statements the write runs through `execute`, measured on the write after the cut
WRITE_COUNTS = {"new_url": 26, "found_url": 13, "predictive_new_event_with_metadata": 40}


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_a_fault_at_any_statement_raises_and_the_rollback_leaves_nothing(family, tmp_path_factory, monkeypatch):
    """Green because every statement of the write runs on the caller's connection and an exception from any of them,
    except the best-effort ones in `ABSORBED_KINDS`, passes up unchanged: the caller's rollback then leaves no row of the call."""
    make_fields, setup = FAMILIES[family]
    with monkeypatch.context() as mp:
        clean_error, state, _ = faulted_write(tmp_path_factory.mktemp("w"), mp, 0, make_fields, setup)
    total = state["n"]
    assert clean_error is None and total == WRITE_COUNTS[family], (family, total)
    for n in range(1, total + 1):
        with monkeypatch.context() as mp:
            error, state, (nodes, edges, history) = faulted_write(tmp_path_factory.mktemp(f"f{n}"), mp, n,
                                                                   make_fields, setup)
        kind = next((k for k in ABSORBED_KINDS if state["faulted"].startswith(k)), None)
        if kind:
            assert error is None, (family, n, state["faulted"])
            continue
        assert isinstance(error, sqlite3.OperationalError), (family, n, state["faulted"])
        assert not any(i.startswith(("ob_", "pr_")) for i in nodes), (family, n, nodes)
        assert not [i for i in nodes if i.startswith("ev_")] or family == "found_url", (family, n, nodes)
        assert edges == [] and history == 0, (family, n)


# --- row 15: what write must not do ----------------------------------------------------------------------------------------


def test_write_does_not_commit_open_a_store_read_a_file_call_a_model_or_a_url_or_log_or_print(env, capsys):
    """Green because the write touches only the connection it is given: the other watchers all stay at zero, and the
    second connection sees nothing until the test itself commits."""
    f = fields(evidence_type="web_page")
    blocks = good_blocks(env, f)
    seen = {"statements": [], "get_db": 0, "opened": [], "model": 0, "url": 0, "log": 0, "emit": 0, "config": 0}
    conn = env.core._get_db()
    conn.set_trace_callback(seen["statements"].append)
    core, obs = env.core, env.obs

    def counted(name, real):
        def inner(*a, **k):
            seen[name] += 1
            return real(*a, **k)
        return inner

    env.mp.setattr(core, "_get_db", counted("get_db", core._get_db))
    env.mp.setattr(sqlite3, "connect", counted("get_db", sqlite3.connect))
    env.mp.setattr(core._embedder, "embed", counted("model", core._embedder.embed))
    env.mp.setattr(core._embedder, "is_available", counted("model", core._embedder.is_available))
    import socket
    import urllib.request
    env.mp.setattr(socket, "getaddrinfo", counted("url", socket.getaddrinfo))
    env.mp.setattr(urllib.request, "urlopen", counted("url", urllib.request.urlopen))
    env.mp.setattr(obs, "_write_anchoring_log", counted("log", obs._write_anchoring_log))
    env.mp.setattr(obs, "_log_anchoring_advisory", counted("log", obs._log_anchoring_advisory))
    env.mp.setattr(obs, "emit_if_initialized", counted("emit", obs.emit_if_initialized))
    env.mp.setattr(core, "_get_thresholds_config", counted("config", core._get_thresholds_config))
    env.mp.setattr(obs, "_get_standpoint_config", counted("config", obs._get_standpoint_config))
    real_open = open

    def watched_open(path, *a, **k):
        seen["opened"].append(str(path))
        return real_open(path, *a, **k)
    env.mp.setattr("builtins.open", watched_open)

    written = obs._observation_write(conn, f, blocks)
    after = {**seen, "statements": list(seen["statements"])}  # before this test opens a connection of its own
    verbs = [s.lstrip().split(None, 1)[0].upper().rstrip(";") for s in seen["statements"] if s.strip()]
    assert "COMMIT" not in verbs and "ROLLBACK" not in verbs
    assert conn.in_transaction
    assert count(env, "observation_factual") == 0, "nothing is visible to another connection before the caller commits"
    conn.rollback()
    conn.close()
    assert after["get_db"] == 0 and after["opened"] == [] and after["model"] == 0 and after["url"] == 0
    assert after["log"] == 0 and after["emit"] == 0 and after["config"] == 0
    assert written["status"] == "created"
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_write_prints_nothing_when_it_replaces_a_non_object_blob(env, capsys):
    """Green because the replaced-blob line is the answer's to print: the write only reports the kind."""
    ev_id = fx_evidence(env, metadata="[1, 2]")
    written = write(env, fields(evidence_new=False, evidence_id=ev_id, evidence_metadata="[1, 2]",
                                evidence_type="web_page"))
    assert written["metadata_replaced"] == "of type list"
    assert capsys.readouterr().err == ""
