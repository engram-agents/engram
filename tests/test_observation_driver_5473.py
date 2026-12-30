"""What the driver of `engram_add_observation` does around the write (part of #5473, PR A).

`_add_observation_impl` prepares, writes, builds the answer, commits, and only then tells the batch whether the evidence
row is new. The recordings (test_observation_recorded_5473.py) hold the ordinary calls; the cells here are inputs that
no recording has. Every expected value is written by hand, and each cell's docstring names the ONE thing that makes it
green.
"""
import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from observation_recorder_5473 import (  # noqa: E402
    P, _match, arm_recorder, build_env, fx_evidence, fx_session, s_similar, snapshot)
from test_observation_one_transaction_5473 import CLAIM, INTERP, QUOTE, TITLE, URL  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    built = build_env(tmp_path, monkeypatch)
    arm_recorder(built)
    return built


@pytest.mark.parametrize("commit_fails", [False, True])
def test_the_batch_learns_that_the_evidence_row_is_new_only_after_the_commit(env, commit_fails):
    """Green because the flag is set after the commit: a commit that fails leaves the flag unset and no row."""
    before = snapshot(env)
    real_connect = sqlite3.connect
    failed = []

    class NoCommit(sqlite3.Connection):
        def commit(self):
            if commit_fails and self.in_transaction:
                failed.append(True)
                raise sqlite3.OperationalError("planted: the commit failed")
            return super().commit()

    env.mp.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, **{**k, "factory": NoCommit}))
    flag = {}
    if not commit_fails:
        assert json.loads(env.obs._add_observation_impl(**P(), _evidence_created_out=flag))["status"] == "created"
        assert flag == {"created": True}
        return
    with pytest.raises(sqlite3.OperationalError, match="planted: the commit failed"):
        env.obs._add_observation_impl(**P(), _evidence_created_out=flag)
    assert failed == [True]
    assert flag == {}
    assert snapshot(env) == before


@pytest.mark.parametrize("source_type, severity, word", [
    (None, "duplicate", "document"),
    ("document", "duplicate", "document"),
    ("file", "distinct_from_same_source", "file"),
])
def test_an_evidence_row_without_a_source_type_is_graded_as_a_document(env, source_type, severity, word):
    """Green because a missing source type counts as a document: at similarity 0.88 the same document is a duplicate,
    the same file is not."""
    ev_id = fx_evidence(env)
    conn = sqlite3.connect(str(env.core.DB_PATH))
    conn.execute("UPDATE nodes SET source_type = ? WHERE id = ?", (source_type, ev_id))
    conn.commit()
    conn.close()
    s_similar(lambda e, ctx: [_match(e, 1, 0.88, ev_id)])(env, {})
    (match,) = json.loads(env.obs._add_observation_impl(**P()))["similar_existing"]
    assert match["severity"] == severity
    assert f"same {word}" in match["action_hint"]


@pytest.mark.parametrize("given, want", [
    ({}, ("personal_communication", "user_stated")),
    ({"quote_type": "hard_data"}, ("hard_data", "user_stated")),
    ({"source_class": "introspective"}, ("personal_communication", "introspective")),
    ({"quote_type": "hard_data", "source_class": "external"}, ("hard_data", "external")),
])
def test_a_session_citation_fills_quote_type_and_source_class_each_on_its_own(env, given, want):
    """Green because each default depends only on its own field being left out."""
    reply = json.loads(env.obs._add_observation_impl(
        quoted_text=QUOTE, interpretation=INTERP, claim=CLAIM, session_id=fx_session(env), **given))
    node = env.node(reply["observation_id"])
    assert (node["quote_type"], json.loads(node["metadata"])["source_class"]) == want


def test_every_value_the_caller_gives_reaches_its_own_column(env):
    """Green because no value is lost or swapped between the checks and the write: each value given is
    different, and each is read back from the row it belongs to. The four values the call works out itself
    (needs_tightening, summary_missing, git_sha, content_hash) are not told apart here; other files do that."""
    reply = json.loads(env.obs._add_observation_impl(
        url=URL, title=TITLE, domain="given.example.net", source_date="2026-03-04", quoted_text=QUOTE,
        interpretation=INTERP, claim=CLAIM, quote_type="official_statement", source_class="introspective",
        standpoint_author_id="orcid:0000-0002-1825-0097", standpoint_collection_id="a collection",
        standpoint_override_tag="a tag", standpoint_lineage="anthropic:opus", standpoint_architecture="transformer",
        fs_class="frozen", lifetime="LASTING", recall_summary="A short summary.", recall_keywords=["alpha", "beta"],
        evidence_type="web_page", original_url="https://orig.example.org/a",
        is_predictive=True, predicted_event="the ferry will run again", resolution_timeframe="by december"))
    evidence, observation, prediction = (
        env.node(reply[key]) for key in ("evidence_id", "observation_id", "prediction_id"))
    assert {k: evidence[k] for k in ("source_url", "source_title", "source_domain", "source_date")} == {
        "source_url": URL, "source_title": TITLE, "source_domain": "given.example.net", "source_date": "2026-03-04"}
    assert json.loads(evidence["metadata"]) == {
        "evidence_type": "web_page", "original_url": "https://orig.example.org/a"}
    want = {
        "type": "observation_predictive", "claim": CLAIM, "quoted_text": QUOTE, "interpretation": INTERP,
        "quote_type": "official_statement", "standpoint_author_id": "orcid:0000-0002-1825-0097",
        "standpoint_collection_id": "a collection", "standpoint_override_tag": "a tag",
        "standpoint_lineage": "anthropic:opus", "standpoint_architecture": "transformer", "fs_class": "frozen",
        "lifetime": "LASTING", "recall_summary": "A short summary.", "recall_keywords": '["alpha", "beta"]',
        "confidence": reply["confidence"], "needs_tightening": 0, "summary_missing": 0}
    assert {k: observation[k] for k in want} == want
    assert json.loads(observation["metadata"]) == {"source_class": "introspective", "quote_verified": False}
    assert (prediction["predicted_event"], prediction["resolution_timeframe"]) == (
        "the ferry will run again", "by december")
