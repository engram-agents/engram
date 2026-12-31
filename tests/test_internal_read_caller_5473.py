"""Cells for the server's one caller of the owner's own reads (`server._internal_read_via_owner`, part of #5473).

It returns `(answer, failure)` and decides nothing: a lesson can go on without its similar list, an observation can
refuse because its facts are missing. The read used here is `engram_add_observation_read`, on a real owner.
"""
from __future__ import annotations

import json
import sys
import threading

import pytest

from _owner_platform import requires_linux_owner
from test_s3a_tool_reads_5297 import RecordingOwner
from test_s3b_embedding_reads_5438 import standin
from test_s43_add_observation_read_owner_5473 import CLAIM, OP, ReadEnv

MARK = "zebra5473caller"
GOOD = {"ran": "full", "reason": None, "matches": []}


@pytest.fixture(scope="module")
def fx():
    env = ReadEnv()
    try:
        env.core._get_db().close()  # the schema bootstrap of this process is over before a cell counts opens
        yield env
    finally:
        env.close()


@pytest.fixture(autouse=True)
def opens(fx, monkeypatch):
    """Opens of the store by this server on the calling thread while the caller runs. Every cell ends with none."""
    seen, active = [], []
    real_db, real_call = fx.core._get_db, fx.srv._internal_read_via_owner
    me = threading.get_ident()

    def counting(*a, **k):
        if active and threading.get_ident() == me:
            seen.append(1)
        return real_db(*a, **k)

    def call(method, params):
        active.append(1)
        try:
            return real_call(method, params)
        finally:
            active.pop()

    monkeypatch.setattr(fx.core, "_get_db", counting)
    monkeypatch.setattr(fx.srv, "_internal_read_via_owner", call)
    yield seen
    assert seen == [], "the caller opened the store itself"


def request(env, claim=CLAIM, vector="standin", **change) -> dict:
    params = {"claim": claim, "author_id": env.person, "evidence": {"id": env.ev},
              "vectors": env.srv._lent_block(claim, standin(claim) if vector == "standin" else vector)}
    params.update(change)
    return params


def failed(env, word, cause, method=OP, params=None):
    answer, failure = env.srv._internal_read_via_owner(method, request(env) if params is None else params)
    assert answer is None and failure == (word, cause), (answer, failure)
    assert word in env.srv.INTERNAL_READ_FAILURES


# ------------------------------------------------------------------------------------------------ an answer


@requires_linux_owner
def test_the_answer_is_the_owners_whole_answer(fx):
    with fx.owner() as o:
        served = RecordingOwner(o).served
        answer, failure = fx.srv._internal_read_via_owner(OP, request(fx))
    assert failure is None and served == ["ping", OP]
    assert answer["author"] == {"shape_ok": True, "current": True, "hint": None}
    assert answer["evidence"]["id"] == fx.ev
    assert answer["similar"] == {"ran": "full", "reason": None, "matches": fx.direct_matches(CLAIM)}
    assert {m["id"] for m in answer["similar"]["matches"]} == {fx.both, fx.filler, fx.sem}


@requires_linux_owner
def test_the_model_runs_once_over_one_whole_call(fx):
    """The tool makes the claim's vector once and lends it; neither the caller nor the owner runs the model again."""
    claim = f"{CLAIM} counted once"  # in no cache: no other cell embeds it
    with fx.owner():
        before = len(fx.model.encoded)
        vector = fx.core._similarity_probe_vector(claim)
        assert fx.model.encoded[before:] == [claim]
        answer, failure = fx.srv._internal_read_via_owner(OP, request(fx, claim=claim, vector=vector))
    assert failure is None and answer["similar"]["ran"] == "full"
    assert fx.model.encoded[before:] == [claim]


@requires_linux_owner
def test_a_search_that_fails_alone_is_an_answer_with_its_facts(fx, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError(MARK)

    with fx.owner():
        monkeypatch.setattr(fx.core, "_similar_existing_matches", boom)
        answer, failure = fx.srv._internal_read_via_owner(OP, request(fx))
    assert failure is None
    assert answer["similar"] == {"ran": "none", "reason": "search_failed", "matches": []}
    assert answer["author"]["current"] is True and answer["evidence"]["id"] == fx.ev


@requires_linux_owner
@pytest.mark.parametrize("vector", [None, [], ["x"] * 384, [1e300] * 384], ids=["none", "empty", "text", "too_big"])
def test_without_a_usable_vector_the_search_runs_on_keywords(fx, vector):
    with fx.owner():
        answer, failure = fx.srv._internal_read_via_owner(OP, request(fx, vector=vector))
    assert failure is None
    assert (answer["similar"]["ran"], answer["similar"]["reason"]) == ("keywords", "no_query_vector")
    assert {m["id"] for m in answer["similar"]["matches"]} == {fx.both, fx.filler}


def test_the_lent_block_is_the_wire_form_the_owner_reads(fx):
    assert fx.srv._lent_block(CLAIM, standin(CLAIM)) == fx.vectors(CLAIM)
    assert fx.srv._lent_block(CLAIM, None) == {
        "model": fx.model_name(), "available": False, "texts": [], "data": []}


# ------------------------------------------------------------------------------------------------ no answer


def test_no_owner(fx):
    failed(fx, "owner_unavailable", "down")


@requires_linux_owner
@pytest.mark.parametrize("ping,cause", [({"store_path": "/nowhere/knowledge.db"}, "different"), ({}, "unnamed")])
def test_an_owner_of_another_store_is_never_sent_the_read(fx, ping, cause):
    with fx.owner() as o:
        served = RecordingOwner(o).served
        o._methods["ping"] = lambda params, deadline: {"status": "ok", "result": ping}
        failed(fx, "owner_store_mismatch", cause)
    assert served == ["ping"]


@requires_linux_owner
def test_a_refusal_carries_the_owners_reason(fx):
    with fx.owner():
        failed(fx, "owner_refused", "invalid_params", params=request(fx, extra=1))
        failed(fx, "owner_refused", "invalid_vectors", params=request(fx, vectors={}))


@requires_linux_owner
def test_an_owner_that_does_not_know_the_read(fx):
    with fx.owner():
        failed(fx, "owner_refused", "unknown_operation", method="engram_no_such_read")


@requires_linux_owner
def test_a_reason_that_is_not_a_code_is_dropped(fx, capfd):
    with fx.owner() as o:
        o._methods[OP] = lambda params, deadline: {
            "status": "rejected", "reason": f"no: {MARK}", "detail": MARK, "remedy": MARK}
        failed(fx, "owner_refused", "")
    assert MARK not in capfd.readouterr().err


BAD = {
    "a_dict_not_text": {"similar": GOOD},
    "no_json": "{",
    "deep": "[" * 200000,
    "a_list": json.dumps([GOOD]),
    "no_similar": json.dumps({"author": None}),
    "similar_null": json.dumps({"similar": None}),
    "extra_key": json.dumps({"similar": {**GOOD, "more": 1}}),
    "missing_key": json.dumps({"similar": {"ran": "full", "matches": []}}),
    "unknown_ran": json.dumps({"similar": {"ran": "half", "reason": "deadline", "matches": []}}),
    "ran_a_list": json.dumps({"similar": {"ran": ["full"], "reason": None, "matches": []}}),
    "full_with_reason": json.dumps({"similar": {**GOOD, "reason": "deadline"}}),
    "part_without_reason": json.dumps({"similar": {**GOOD, "ran": "keywords"}}),
    "unknown_reason": json.dumps({"similar": {"ran": "none", "reason": MARK, "matches": []}}),
    "reason_a_list": json.dumps({"similar": {"ran": "none", "reason": ["deadline"], "matches": []}}),
    "matches_null": json.dumps({"similar": {**GOOD, "matches": None}}),
    "matches_a_dict": json.dumps({"similar": {**GOOD, "matches": {}}}),
    "match_a_string": json.dumps({"similar": {**GOOD, "matches": [{}, "ob_1"]}}),
}


@requires_linux_owner
@pytest.mark.parametrize("case", BAD)
def test_an_answer_of_another_shape_is_a_failure(fx, case, capfd):
    with fx.owner() as o:
        o._methods[OP] = lambda params, deadline: {"status": "ok", "result": BAD[case]}
        failed(fx, "answer_unusable", "")
    assert MARK not in capfd.readouterr().err


@requires_linux_owner
def test_every_word_the_owner_may_say_is_accepted_and_other_keys_pass_through(fx):
    reasons = sorted(fx.core.SIMILAR_NOT_RUN_REASONS | fx.core.SIMILAR_READ_ONLY_REASONS)
    assert {"deadline", "too_large", "no_query_vector"} <= set(reasons)
    parts = [GOOD] + [{"ran": ran, "reason": reason, "matches": [{"id": "x"}]}
                      for ran in ("keywords", "semantic", "none") for reason in reasons]
    with fx.owner() as o:
        for part in parts:
            body = {"similar": part, "a_later_fact": {"n": 1}}
            o._methods[OP] = lambda params, deadline: {"status": "ok", "result": json.dumps(body)}
            assert fx.srv._internal_read_via_owner(OP, request(fx)) == (body, None)


@pytest.mark.parametrize("at", ["ping", OP])
def test_a_client_that_raises(fx, monkeypatch, capfd, at):
    def read(method, params, **k):
        if method == at:
            raise RuntimeError(MARK)
        return fx.ec.Ok({"store_path": str(fx.core.DB_PATH)})

    monkeypatch.setattr(fx.ec, "read", read)
    failed(fx, "client_raised", "RuntimeError")
    assert MARK not in capfd.readouterr().err


def test_a_client_that_cannot_be_loaded(fx, monkeypatch):
    monkeypatch.setitem(sys.modules, "engramd_client", None)
    failed(fx, "client_unavailable", "ModuleNotFoundError")


def test_each_failure_is_one_line_on_stderr_without_a_value_of_the_request(fx, capfd):
    failed(fx, "owner_unavailable", "down", params=request(fx, claim=f"{CLAIM} {MARK}"))
    lines = [x for x in capfd.readouterr().err.splitlines() if "internal-read" in x]
    assert lines == [f"[engram internal-read] {OP}: owner_unavailable (down)"]
