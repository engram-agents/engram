"""Cells for the owner's read op `engram_add_lesson_read` (step 6 of #5473): the similar lessons, in one read.

What it shares with `engram_add_observation_read` (the lane, the search's own deadline, the size limit) has its cells in
that op's file; here is what differs: the parameters, the kind of node searched, and the reply.
"""
from __future__ import annotations

import json
import sys
import time
import uuid

import pytest

from _owner_platform import requires_linux_owner
from test_s3b_embedding_reads_5438 import standin
from test_s43_add_observation_read_owner_5473 import CLAIM, FILLERS, ReadEnv
from test_s43_add_observation_read_owner_5473 import OP as OBSERVATION_OP

pytestmark = requires_linux_owner
OP = "engram_add_lesson_read"
MARK = "zebra5473lesson"


class LessonEnv(ReadEnv):
    """`ReadEnv` (three observations near CLAIM) plus three lessons near CLAIM, and one that is not current."""

    def _lesson(self, claim: str, nudge: str) -> str:
        reply = json.loads(self.srv.engram_add_lesson(payload_json=json.dumps({
            "claim": claim, "incident_ids": self.ids[0], "scaffolding_nudge": nudge, "logical_chain": "Fixture."})))
        assert reply.get("status") == "created", reply
        return reply["lesson_id"]

    def _plant(self):
        super()._plant()
        self.l_both = self._lesson(CLAIM, "nudge of both")
        self.l_word = self._lesson(f"{CLAIM} {FILLERS}", "nudge of word")  # keyword only
        self.l_sem = self._lesson("amber basalt cobalt dune", "nudge of sem")  # semantic only
        old = self._lesson(f"{CLAIM} dormant", "nudge of old")
        self.sql("UPDATE nodes SET is_current = 0 WHERE id = ?", (old,))
        self.embed_all()


@pytest.fixture(scope="module")
def fx():
    env = LessonEnv()
    try:
        yield env
    finally:
        env.close()


def params(env, claim=CLAIM, **change) -> dict:
    p = {"claim": claim, "vectors": env.vectors(claim)}  # `change` may hold a claim that is no text
    p.update(change)
    return p


def ask(env, owner, p, op=OP) -> dict:
    return owner._dispatch({"contract_version": env.ec.CONTRACT_VERSION, "method": op, "params": p,
                            "request_id": uuid.uuid4().hex}, time.monotonic() + env.eo.READ_RESPONSE_RESERVE + 20.0)


def body(reply: dict) -> dict:
    assert reply.get("status") == "ok", reply
    return json.loads(reply["result"])


def direct_list(env, claim: str) -> list:
    """What the helper says for a lesson, with the arguments written out here on purpose."""
    conn = env.core._get_db()
    try:
        return env.core._similar_existing_matches(conn, claim, probe_vector=standin(claim), type_filter={"lesson"},
                                                  extra_metadata_keys=("scaffolding_nudge",))
    finally:
        conn.close()


def test_the_reply_is_the_similar_lessons_with_their_nudges_and_nothing_else(fx):
    """Wrong build: the observation's search constant. It would find the three observations, or fail silently."""
    with fx.owner() as o:
        got = body(ask(fx, o, params(fx)))
    assert got == {"similar": {"ran": "full", "reason": None, "matches": json.loads(json.dumps(direct_list(fx, CLAIM)))}}
    assert {m["id"]: m["scaffolding_nudge"] for m in got["similar"]["matches"]} == {
        fx.l_both: "nudge of both", fx.l_word: "nudge of word", fx.l_sem: "nudge of sem"}


def test_the_observation_read_still_finds_observations_only(fx):
    with fx.owner() as o:
        got = body(ask(fx, o, {**params(fx), "author_id": None, "evidence": {"id": fx.ev}}, OBSERVATION_OP))
    assert {m["id"] for m in got["similar"]["matches"]} == {fx.both, fx.filler, fx.sem}


def test_the_write_uses_the_same_search(fx, monkeypatch):
    """The direct write passes the one constant the read passes."""
    epistemic, seen = sys.modules["engram_epistemic"], []
    real = fx.core._similar_existing_matches
    monkeypatch.setattr(fx.core, "_similar_existing_matches", lambda *a, **k: (seen.append(k), real(*a, **k))[1])
    before = fx.sql("SELECT MAX(rowid) FROM nodes")[0][0]
    reply = json.loads(fx.srv.engram_add_lesson(payload_json=json.dumps({
        "claim": "quartz violet", "incident_ids": fx.ids[0], "scaffolding_nudge": "n", "logical_chain": "c"})))
    fx.sql("UPDATE nodes SET is_current = 0 WHERE rowid > ?", (before,))
    assert reply["status"] == "created" and len(seen) == 1
    assert {k: seen[0][k] for k in ("type_filter", "extra_metadata_keys")} == dict(epistemic.SIMILAR_LESSON_SEARCH)
    assert dict(epistemic.SIMILAR_LESSON_SEARCH) == {
        "type_filter": {"lesson"}, "extra_metadata_keys": ("scaffolding_nudge",)}


@pytest.mark.parametrize("change,says", [
    ({"author_id": None}, "unknown: author_id"), ({"evidence": {"id": "x"}}, "unknown: evidence"),
    ({"claim": ""}, "wrong type or value: claim"), ({"claim": 5}, "wrong type or value: claim"),
    ({"claim": None}, "wrong type or value: claim")], ids=["author", "evidence", "empty", "number", "null"])
def test_a_wrong_parameter_is_refused_by_name(fx, change, says):
    with fx.owner() as o:
        reply = ask(fx, o, {**params(fx), **change})
    assert reply["reason"] == "invalid_params" and says in reply["detail"], reply
    assert reply["detail"].startswith(f"{OP} takes exactly claim and vectors")


@pytest.mark.parametrize("missing", ["claim", "vectors"])
def test_a_missing_parameter_is_refused_by_name(fx, missing):
    p = params(fx)
    del p[missing]
    with fx.owner() as o:
        reply = ask(fx, o, p)
        no_object = ask(fx, o, [1])
    assert reply["reason"] == "invalid_params" and f"missing: {missing}" in reply["detail"], reply
    assert no_object["reason"] == "invalid_params" and "missing: claim, vectors" in no_object["detail"], no_object


def test_a_refusal_never_repeats_a_value(fx):
    with fx.owner() as o:
        reply = ask(fx, o, {**params(fx), "claim": [MARK], "other": MARK})
    assert reply["reason"] == "invalid_params" and MARK not in json.dumps(reply), reply


def test_the_vectors_must_be_of_the_claim(fx):
    with fx.owner() as o:
        reply = ask(fx, o, params(fx, vectors=fx.vectors("another text")))
        down = body(ask(fx, o, params(fx, vectors=fx.vectors(available=False))))
    assert reply["reason"] == "invalid_vectors", reply
    assert (down["similar"]["ran"], down["similar"]["reason"]) == ("keywords", "no_query_vector")
    assert {m["id"] for m in down["similar"]["matches"]} == {fx.l_both, fx.l_word}


def test_every_internal_read_has_its_own_check_and_its_own_arguments(fx):
    eo = fx.eo
    assert set(eo.INTERNAL_READ_ARGS) == eo.INTERNAL_READ_METHODS
    for name, keys in eo.INTERNAL_READ_ARGS.items():  # each check names its own keys as missing, and no other
        detail = eo._internal_read_param_refusal(name, {})["detail"]
        assert detail.endswith(f"(missing: {', '.join((*keys, 'vectors'))})"), detail
    with pytest.raises(KeyError):
        eo._internal_read_param_refusal("engram_no_such_read", {})
    with pytest.raises(KeyError):
        fx.tool_reads().run_internal_body("engram_a_third_read", ("x",), None, 1)


def test_a_list_that_does_not_fit_says_too_large(fx, monkeypatch):
    with fx.owner() as o:
        whole = len(ask(fx, o, params(fx))["result"].encode())
        monkeypatch.setattr(fx.eo, "MAX_READ_RESPONSE_BYTES", whole - 1)
        got = body(ask(fx, o, params(fx)))
    assert got == {"similar": {"ran": "none", "reason": "too_large", "matches": []}}


def test_a_search_out_of_time_says_deadline(fx, monkeypatch):
    monkeypatch.setattr(fx.eo, "SIMILAR_SEARCH_DEADLINE_S", 0.0)
    with fx.owner() as o:
        got = body(ask(fx, o, params(fx)))
    assert got == {"similar": {"ran": "none", "reason": "deadline", "matches": []}}


def test_a_failed_search_logs_no_word_of_the_claim(fx, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError(MARK)

    monkeypatch.setattr(fx.core, "_similar_existing_matches", boom)
    with fx.owner() as o:
        got = body(ask(fx, o, params(fx, claim=f"{CLAIM} {MARK}")))
    assert got == {"similar": {"ran": "none", "reason": "search_failed", "matches": []}} and MARK not in caplog.text


def test_it_is_a_read_on_the_heavy_lane_and_writes_nothing(fx):
    before = fx.digest()
    with fx.owner() as o:
        body(ask(fx, o, params(fx)))
        assert o._method_kinds[OP] == "read" and o._light.conn is None
    assert OP not in fx.eo.TOOL_READ_METHODS and OP not in fx.eo.WRITE_METHODS and fx.digest() == before


def test_through_the_servers_caller(fx):
    """The whole: the vector made once in the server, the socket, the owner, the parsed answer."""
    p = {"claim": CLAIM, "vectors": fx.srv._lent_block(CLAIM, fx.core._similarity_probe_vector(CLAIM))}
    with fx.owner():
        answer, failure = fx.srv._internal_read_via_owner(OP, p)
    assert failure is None and answer == {
        "similar": {"ran": "full", "reason": None, "matches": json.loads(json.dumps(direct_list(fx, CLAIM)))}}
