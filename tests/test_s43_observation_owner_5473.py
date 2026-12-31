"""The owner's `engram_add_observation` op, on the wire (#5473, part of #2652; leg 1: the owner side only).

Written BEFORE the implementation. Every cell sends a request straight to the owner's socket, as the server will.
Each docstring names the ONE thing that makes the cell green. Where a cell has a wrong version, the version is named
and was seen red on the intended assertion (see the handoff table).
"""
from __future__ import annotations

import ast
import json
import logging
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from _owner_platform import requires_linux_owner
from _s41_harness import execute, integrity_ok, ledger_rows, query, store_rows, tool_writes
from _s43_harness import PLANT, env  # noqa: F401  (the module fixture)
from _s43_observation_harness import (
    BLOCKS_KEY, EVENT, FACTUAL, ID_KEY, OBS, OWN_REFUSALS, OWNER_FAULTS, PREDICTIVE, ROLES, URL_FOUND, URL_NEW,
    blocks_for, by_id, count, counts, edit_turns, evidence_id_of, failing, fake_vector, metadata_of, payload,
    params, predictive, reply_of, rows_of, send, sequences, set_config, set_metadata, text_of, vector_blocks)
from test_s41_owner_5437 import with_fault

__all__ = ["env"]  # the module fixture, from the harness

SRC = Path(__file__).resolve().parent.parent / "src" / "engram"


def nothing_written(env, before, seq) -> None:
    """No row of any ordinary table, no ledger row, and no id used."""
    assert store_rows(env.home) == before and ledger_rows(env.home, OBS) == []
    assert sequences(env.home) == seq


@pytest.fixture
def armed(env, monkeypatch):
    """A fresh arm with the deterministic embedder installed; (env, before-rows, before-sequences)."""
    env.arm()
    env.embedder(monkeypatch)
    return env, store_rows(env.home), sequences(env.home)


# --- the registries and the closed lists ------------------------------------------------------------------------


def test_the_tool_is_in_every_registry(env):
    """GREEN BECAUSE the op is named in each list a create op has a duty in. Wrong build: one list forgotten (the
    run found each of these missing on an earlier piece)."""
    tw, lg = tool_writes(), env.lg
    assert OBS in lg.CREATE_WRITE_OPS and OBS in lg.VECTOR_WRITE_OPS and OBS in lg.BLOCKS_WRITE_OPS
    assert lg.BLOCKS_WRITE_OPS == {OBS}
    assert OBS in tw.CREATE_WRITES and OBS in env.eo.WRITE_METHODS and OBS in lg.RECORDING_OPS | lg.TOOL_WRITE_OPS | lg.CREATE_WRITE_OPS
    assert tw.CREATED_ID_KEYS[OBS] == ID_KEY
    assert tw.MENTIONED_ID_KEYS[OBS] == ("evidence_id", "prediction_id")
    assert tw.retry_class(OBS, payload()) == "appends" and tw.READ_TOOLS[OBS] == "engram_inspect"
    assert "claim" in tw.search_step(OBS)
    assert OBS in env.eo.TOOL_WRITE_ALLOWS and OBS in tw.REPLY_FIELDS
    assert OBS not in tw.POST_COMMIT_TOOLS
    assert OBS in lg.MINIMAL_FORMS
    assert tw.OBSERVATION_FLAG_KEY == "observation_single_via_owner"


def test_the_payload_is_the_closed_fields_of_the_write_without_what_the_owner_works_out(env):
    """GREEN BECAUSE the constant is derived by hand here: the write's fields, less `confidence`, `quote_verified`,
    `evidence_metadata` and `evidence_new`, plus the form of the evidence and the search outcome. Wrong build: a
    field the owner works out left on the wire; a field of the write left out."""
    obs = __import__("engram_observation")
    works_out = {"confidence", "quote_verified", "evidence_metadata", "evidence_new"}
    assert set(obs.OBSERVATION_OP_FIELDS) == (set(obs._OBSERVATION_WRITE_FIELDS) - works_out) | {
        "evidence_form", "similar_outcome"}
    assert set(payload()) == set(obs.OBSERVATION_OP_FIELDS)


def test_the_refusal_words_do_not_overlap_the_owners_fault_names(env):
    """GREEN BECAUSE the op's own words are a closed set that shares nothing with the owner's fault names, and each
    fault name used here is really one the owner source gives (so the list cannot rot). Wrong build: a refusal named
    like a fault."""
    obs = __import__("engram_observation")
    assert set(obs.OBSERVATION_REFUSALS) == OWN_REFUSALS
    assert OWN_REFUSALS.isdisjoint(OWNER_FAULTS)
    source = (SRC / "engramd_owner.py").read_text()
    for name in OWNER_FAULTS - {f"{OBS}_write_failed"}:
        assert f'"{name}"' in source, name
    assert 'f"{tool}_write_failed"' in source
    tree = ast.parse((SRC / "engram_observation.py").read_text())
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value in OWNER_FAULTS]


# --- a good call -------------------------------------------------------------------------------------------------


@requires_linux_owner
def test_a_new_url_with_a_new_prediction_writes_three_rows_with_their_own_vectors(armed):
    """GREEN BECAUSE the one op writes the observation, its evidence row and its prediction in one transaction, each
    stamped with the vector of its OWN role, and answers every id it made. Wrong build: one vector for all roles."""
    env, before, seq = armed
    p = predictive()
    blocks = blocks_for(env, p)
    assert set(blocks) == set(ROLES)
    evidence_before = counts(env.home)["evidence"]
    with env.owner() as o:
        answer = send(env, o, p, "cell-good", blocks=blocks)
    reply = reply_of(answer)
    assert reply["status"] == "created" and reply["evidence_created"] is True
    assert reply["prediction_status"] == "created" and reply["node_type"] == PREDICTIVE
    after = counts(env.home)
    assert after[PREDICTIVE] == 1 and after["prediction"] == 1 and after["evidence"] == evidence_before + 1
    ids = {"observation": reply[ID_KEY], "evidence": reply["evidence_id"], "prediction": reply["prediction_id"]}
    for role, node_id in ids.items():
        stored = json.loads(query(env.home, "SELECT embedding FROM nodes WHERE id = ?", (node_id,))[0][0])
        assert stored == blocks[role]["vector"], role
    assert len({json.dumps(b["vector"]) for b in blocks.values()}) == 3
    [row] = ledger_rows(env.home, OBS)
    assert row["verdict"] == "durable"
    assert reply["confidence"] == env.core._compute_confidence(
        env.core._get_db(), PREDICTIVE, quote_type="attributed_analysis", is_predictive=True, source_class="external")
    [obs_row] = [r for r in rows_of(env.home, PREDICTIVE)]
    assert obs_row[0] == ids["observation"] and obs_row[6] == reply["confidence"]
    assert metadata_of(env.home, ids["observation"]) == json.dumps({"source_class": "external", "quote_verified": False})


@requires_linux_owner
def test_the_reply_is_closed_and_every_nested_path_is_declared(armed):
    """GREEN BECAUSE every key of the answer is one the op declares (the stored form is built from the same
    declaration). Wrong build: an undeclared sub-key stored as it is."""
    env, _, _ = armed
    tw = tool_writes()
    declared = set(tw.REPLY_FIELDS[OBS])
    p = predictive(evidence_type="web_page", original_url="https://example.com/orig")
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-closed", blocks=blocks_for(env, p)))

    def paths(value, prefix=""):
        if isinstance(value, dict):
            for key, inner in value.items():
                yield from paths(inner, f"{prefix}{key}.")
        elif isinstance(value, list):
            for inner in value:
                yield from paths(inner, prefix)
        else:
            yield prefix[:-1]

    assert set(paths(reply)) <= declared, set(paths(reply)) - declared


def test_an_undeclared_sub_key_is_an_error_not_a_pass_through(env):
    """GREEN BECAUSE `minimal_form` raises for a sub-key of a nested block that no declaration names, at each of
    the nested places. Wrong build: a dict stored whole (the hole in the generic form)."""
    tw = tool_writes()
    good = {"status": "created", ID_KEY: "ob_00001", "evidence_id": "ev_00001", "evidence_created": False,
            "node_type": FACTUAL, "confidence": 0.7, "evidence_source_type": None}
    assert tw.minimal_form(OBS, good)["status"] == "created"
    failure = {"status": "failed", "detail": "x", "revive_attempted_at": None, "revive_result": "cooldown",
               "next_revive_not_before": None, "message": "m"}
    for key, value in (("observation_embedding_failure", failure), ("evidence_type_conflict", {
            "existing": "web_page", "attempted": "pdf"}), ("similar_existing_incomplete", {"ran": "none", "reason": "deadline"}),
                       ("person_mentions", [{"person_id": "pn_00001", "person_name": "x", "message": "m"}])):
        ok = tw.minimal_form(OBS, {**good, key: value})
        assert key in ok
        bad = {**value, "SENTINEL": 1} if isinstance(value, dict) else [{**value[0], "SENTINEL": 1}]
        with pytest.raises(ValueError) as caught:
            tw.minimal_form(OBS, {**good, key: bad})
        assert "SENTINEL" not in str(caught.value)
    with pytest.raises(ValueError):
        tw.minimal_form(OBS, {**good, "SENTINEL": 1})


@requires_linux_owner
def test_the_op_reaches_no_cache_write_and_is_no_post_commit_tool(armed, monkeypatch):
    """GREEN BECAUSE a good call reaches neither cache write nor the enactment reset, so the op has no post-commit
    part and is not in the registry of those. Wrong build: a rebuild reached from the body."""
    env, _, _ = armed
    reached = []
    for name in ("_write_json_cache_atomic", "_reset_principle_enactments"):
        real = getattr(env.core, name)
        monkeypatch.setattr(env.core, name, lambda *a, _real=real, _name=name, **k: reached.append(_name) or _real(*a, **k))
    p = predictive()
    with env.owner() as o:
        assert reply_of(send(env, o, p, "cell-nocache", blocks=blocks_for(env, p)))["status"] == "created"
    assert reached == [] and OBS not in tool_writes().POST_COMMIT_TOOLS


# --- the wire ---------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("name,change", [
    ("embedding_in_place_of_blocks", lambda p, b: {"payload_json": json.dumps(p), "request_id": "r",
                                                     "embedding": {"skipped": True}}),
    ("both_carriers", lambda p, b: {"payload_json": json.dumps(p), "request_id": "r", "blocks": b,
                                    "embedding": {"skipped": True}}),
    ("neither_carrier", lambda p, b: {"payload_json": json.dumps(p), "request_id": "r"}),
    ("another_key", lambda p, b: {"payload_json": json.dumps(p), "request_id": "r", "blocks": b, "x": 1}),
    ("payload_not_a_string", lambda p, b: {"payload_json": p, "request_id": "r", "blocks": b}),
    ("blocks_a_list", lambda p, b: {"payload_json": json.dumps(p), "request_id": "r", "blocks": [b]}),
    ("blocks_null", lambda p, b: {"payload_json": json.dumps(p), "request_id": "r", "blocks": None}),
    ("request_id_empty", lambda p, b: {"payload_json": json.dumps(p), "request_id": "", "blocks": b}),
])
def test_the_wire_is_exactly_payload_request_id_and_blocks(armed, name, change):
    """GREEN BECAUSE the op has its OWN exact-set check: `embedding` is refused here, `blocks` is the one carrier,
    never both and never neither. Nothing written. Wrong build: the shared three-key check widened to let
    `embedding` through."""
    env, before, seq = armed
    from _s41_harness import wire
    p = payload()
    with env.owner() as o:
        answer = wire(o, OBS, change(p, blocks_for(env, p)), "r")
    assert answer["status"] == "rejected" and answer["reason"] in ("invalid_params", "invalid_blocks"), answer
    assert PLANT not in json.dumps(answer)
    nothing_written(env, before, seq)


@requires_linux_owner
def test_blocks_are_refused_by_name_for_every_other_tool(armed):
    """GREEN BECAUSE a create that takes `embedding` and is sent `blocks` is refused with the word `blocks` in the
    text. Wrong build: the generic text that names neither."""
    env, before, seq = armed
    from _s41_harness import wire
    with env.owner() as o:
        for tool in sorted(env.lg.CREATE_WRITE_OPS - env.lg.BLOCKS_WRITE_OPS - env.lg.FACT_WRITE_OPS):
            answer = wire(o, tool, {"payload_json": "{}", "request_id": "r", "blocks": {}}, "r")
            assert answer["status"] == "rejected" and answer["reason"] == "invalid_params", (tool, answer)
            assert "blocks" in answer["detail"], (tool, answer)
    assert store_rows(env.home) == before and sequences(env.home) == seq


@requires_linux_owner
def test_a_request_over_the_limit_is_refused_before_any_write(armed):
    """GREEN BECAUSE the limit counts the WHOLE request (text and blocks together): a request whose text alone fits
    is over the cap with its three vectors, and is refused as `request_too_large` with nothing written. Wrong build:
    only the text counted (the request reaches the owner, which drops it without an answer)."""
    env, before, seq = armed
    import engramd_client as ec
    p = predictive(quoted_text="q" * 10)
    blocks = blocks_for(env, p)

    def size(pl, bl):
        return len((json.dumps({"contract_version": ec.CONTRACT_VERSION, "method": OBS, "request_id": "r", "params": {
            "payload_json": json.dumps(pl), "request_id": "r", "blocks": bl}}) + "\n").encode())

    room = ec.MAX_REQUEST_BYTES - size(p, None) - 4096  # the text alone fits with 4 KiB to spare
    p = predictive(quoted_text="q" * room)
    assert size(p, None) < ec.MAX_REQUEST_BYTES < size(p, blocks)
    with env.owner() as o:
        answer = ec.write(OBS, params(p, blocks, "r"), request_id="r", socket_path=o.socket_path)
    assert isinstance(answer, ec.Rejected) and answer.reason == "request_too_large", answer
    nothing_written(env, before, seq)


def test_the_request_with_three_vectors_and_a_long_quote_fits(env, monkeypatch):
    """GREEN BECAUSE a call with three vectors and a quote of 800 KiB is still under the cap (the measured size is
    printed for the handoff). Wrong build: vectors that the cap counts twice."""
    import engramd_client as ec
    env.arm()
    env.embedder(monkeypatch)
    p = predictive(quoted_text="q" * (800 * 1024))
    blocks = blocks_for(env, p)
    size = len(json.dumps({"contract_version": ec.CONTRACT_VERSION, "method": OBS, "request_id": "r", "params": {
        "payload_json": json.dumps(p), "request_id": "r", "blocks": blocks}}).encode())
    print("request bytes with three vectors and an 800 KiB quote:", size)
    assert size < ec.MAX_REQUEST_BYTES


# --- the fields -------------------------------------------------------------------------------------------------

BAD_FIELDS = [
    ("missing_claim", lambda p: p.pop("claim")),
    ("missing_many", lambda p: [p.pop(k) for k in ("claim", "quoted_text")]),
    ("unknown_field", lambda p: p.update({f"{PLANT}-unknown": 1})),
    ("confidence_sent", lambda p: p.update(confidence=0.99)),
    ("quote_verified_sent", lambda p: p.update(quote_verified=True)),
    ("evidence_metadata_sent", lambda p: p.update(evidence_metadata=f"{PLANT}-text")),
    ("evidence_new_sent", lambda p: p.update(evidence_new=True)),
    ("claim_number", lambda p: p.update(claim=5)),
    ("claim_empty", lambda p: p.update(claim="")),
    ("claim_nul", lambda p: p.update(claim="a\x00b")),
    ("summary_nul", lambda p: p.update(recall_summary="a\x00b")),
    ("quote_type_open", lambda p: p.update(quote_type="made_up")),
    ("source_class_open", lambda p: p.update(source_class="made_up")),
    ("node_type_open", lambda p: p.update(node_type="observation_made_up")),
    ("form_open", lambda p: p.update(evidence_form="both")),
    ("evidence_type_open", lambda p: p.update(evidence_type="made_up")),
    ("needs_tightening_text", lambda p: p.update(needs_tightening="false")),
    ("keywords_text", lambda p: p.update(recall_keywords="a,b")),
    ("fs_class_open", lambda p: p.update(fs_class="made_up")),
    ("lifetime_open", lambda p: p.update(lifetime="FOREVER")),
    ("outcome_open", lambda p: p.update(similar_outcome={"ran": "all", "reason": None})),
    ("outcome_reason_for_a_full_run", lambda p: p.update(similar_outcome={"ran": "full", "reason": "deadline"})),
    ("outcome_extra_key", lambda p: p.update(similar_outcome={"ran": "full", "reason": None, "x": 1})),
    ("factual_with_an_event", lambda p: p.update(predicted_event=EVENT)),
    ("lineage_open", lambda p: p.update(standpoint_lineage="NoColon")),
    ("architecture_open", lambda p: p.update(standpoint_architecture="made_up")),
    ("new_url_without_title", lambda p: p.update(evidence_title="")),
    ("url_form_with_an_id", lambda p: p.update(evidence_id="ev_00001")),
    ("url_empty", lambda p: p.update(evidence_url="")),
    ("url_blank", lambda p: p.update(evidence_url="   ")),
    ("url_invented_scheme", lambda p: p.update(evidence_url="conversation://x")),
    ("url_no_scheme", lambda p: p.update(evidence_url="example.com/page")),
    ("url_no_host", lambda p: p.update(evidence_url="https:///page")),
    ("url_host_without_a_dot", lambda p: p.update(evidence_url="https://conversation/x")),
    ("url_localhost", lambda p: p.update(evidence_url="http://localhost:5002/t/1")),
    ("url_that_cannot_be_parsed", lambda p: p.update(evidence_url="https://[bad/x")),
    ("url_file_not_absolute", lambda p: p.update(evidence_url="file://notes.txt")),
    ("summary_there_but_said_missing", lambda p: p.update(recall_summary="a summary", summary_missing=True)),
    ("summary_missing_but_said_there", lambda p: p.update(summary_missing=False)),
    ("summary_long_but_said_short", lambda p: p.update(
        recall_summary="s" * 200, summary_missing=False, needs_tightening=False)),
    ("summary_short_but_said_long", lambda p: p.update(
        recall_summary="s" * 100, summary_missing=False, needs_tightening=True)),
    ("summary_blank", lambda p: p.update(recall_summary="   ")),
    ("summary_not_stripped", lambda p: p.update(recall_summary=" a summary ", summary_missing=False)),
    ("keywords_blank", lambda p: p.update(recall_keywords=["a", " "])),
    ("keywords_not_trimmed", lambda p: p.update(recall_keywords=["a "])),
    ("keywords_double", lambda p: p.update(recall_keywords=["a", "a"])),
    ("keywords_seven", lambda p: p.update(recall_keywords=list("abcdefg"))),
    ("hash_for_a_web_url", lambda p: p.update(content_hash="a" * 64)),
    ("sha_for_a_web_url", lambda p: p.update(git_sha="a" * 40)),
    ("short_quote_of_a_web_url", lambda p: p.update(quoted_text="too short")),
    ("sha_surrogate", lambda p: p.update(git_sha="a\ud800b", evidence_url="file:///tmp/obs-cell.txt")),
    ("outcome_free_text", lambda p: p.update(similar_outcome={"ran": "none", "reason": f"{PLANT}-free text"})),
    *[(f"surrogate_{f}", lambda p, f=f: p.update({f: "a text that is long enough \ud800"})) for f in (
        "claim", "quoted_text", "interpretation", "evidence_title", "evidence_domain", "evidence_source_date",
        "standpoint_collection_id", "standpoint_override_tag")],
    ("surrogate_timeframe", lambda p: p.update(node_type=PREDICTIVE, predicted_event=EVENT,
                                               resolution_timeframe="soon \ud800")),
    ("surrogate_keyword", lambda p: p.update(recall_keywords=["good", "a \ud800"])),
    ("surrogate_id", lambda p: p.update(evidence_form="id", evidence_id="ev_\ud800", evidence_title="",
                                        evidence_domain="")),
    ("surrogate_url", lambda p: p.update(evidence_url="https://example.com/\ud800")),
    ("surrogate_author", lambda p: p.update(standpoint_author_id="orcid:\ud800")),
    ("surrogate_summary", lambda p: p.update(recall_summary="a \ud800", summary_missing=False)),
    ("surrogate_event", lambda p: p.update(node_type=PREDICTIVE, predicted_event="an event \ud800")),
]


@requires_linux_owner
@pytest.mark.parametrize("name,change", BAD_FIELDS, ids=[n for n, _ in BAD_FIELDS])
def test_a_field_set_that_is_not_the_closed_one_is_refused_by_name_and_shows_no_value(armed, name, change):
    """GREEN BECAUSE the op checks the closed set and each value's type and list before its first statement, and the
    refusal is the fixed word `invalid_field` with no value and no key typed by the caller. Wrong build: the check
    left to the body (a refusal that echoes the planted value, or a write that gets through)."""
    env, before, seq = armed
    p = payload(claim=f"{PLANT}-claim")
    change(p)
    with env.owner() as o:
        answer = send(env, o, p, "cell-fields", blocks=blocks_for(env, payload()))
    assert answer["status"] == "rejected" and answer["reason"] == "invalid_field", answer
    assert PLANT not in json.dumps(answer) and "SENTINEL" not in json.dumps(answer)
    nothing_written(env, before, seq)


@requires_linux_owner
@pytest.mark.parametrize("field,value,good", [
    ("content_hash", "", True), ("content_hash", "a" * 64, True), ("content_hash", "a" * 63, False),
    ("content_hash", "z" * 64, False), ("content_hash", "a" * 65, False),
    ("git_sha", "", True), ("git_sha", "a" * 40, True), ("git_sha", "abc", True), ("git_sha", "main", True),
    ("git_sha", "a" * 256, True), ("git_sha", "a" * 257, False), ("git_sha", "a b", False),
    ("git_sha", "a\x00b", False), ("git_sha", "a\nb", False), ("git_sha", "a\x7fb", False),
])
def test_the_hash_and_the_sha_are_checked_for_shape_at_the_owner(armed, field, value, good):
    """GREEN BECAUSE the content hash is empty or 64 hex and the git sha is bounded text with no NUL, space or control
    character (a short sha or a name is good). Wrong build: the sha required to be 40 hex."""
    env, before, seq = armed
    p = payload(**{field: value}, evidence_url="file:///tmp/obs-cell.txt")
    with env.owner() as o:
        answer = send(env, o, p, "cell-shape")
    if good:
        assert reply_of(answer)["status"] == "created"
        stored = json.loads(metadata_of(env.home, reply_of(answer)[ID_KEY]))
        assert stored.get(field, "") == value
    else:
        assert answer["status"] == "rejected" and answer["reason"] == "invalid_field", answer
        nothing_written(env, before, seq)


@requires_linux_owner
@pytest.mark.parametrize("change,reason", [
    ({"evidence_title": "x"}, "invalid_field"), ({"evidence_domain": "x"}, "invalid_field"),
    ({"evidence_source_date": "2026-01-01"}, "invalid_field"), ({"evidence_id": ""}, "invalid_field"),
    ({"evidence_id": "e" * 257}, "invalid_field"), ({"evidence_id": "e" * 256}, "changed_concurrently")],
    ids=["title", "domain", "source_date", "no_id", "id_257", "id_256"])
def test_the_id_form_takes_no_field_of_a_new_row_and_a_bounded_id(armed, change, reason):
    """GREEN BECAUSE a call that cites a row by id says nothing about that row, and its id has a bound: the last case
    is inside it, so it gets as far as the look-up. Wrong build: the fields dropped in silence, the id unbounded."""
    env, before, seq = armed
    p = {**by_id(env), **change}
    with env.owner() as o:
        answer = send(env, o, p, "cell-id-form", blocks=blocks_for(env, payload(), ("observation",)))
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    nothing_written(env, before, seq)


@requires_linux_owner
def test_a_blank_title_makes_no_evidence_row(armed):
    """GREEN BECAUSE a title of spaces is no title. Wrong build: only the empty text refused."""
    env, before, seq = armed
    p = payload(evidence_title=" \t ")
    with env.owner() as o:
        answer = send(env, o, p, "cell-blank-title")
    assert answer["status"] == "rejected" and answer["reason"] == "invalid_field", answer
    assert "evidence_title" in json.dumps(answer)
    nothing_written(env, before, seq)


@requires_linux_owner
def test_the_confidence_follows_the_source_class(armed):
    """GREEN BECAUSE the owner works the confidence out from the quote type AND the source class, as the direct path
    does. Wrong build: the class left out, so the agent's own earlier words count as an outside source."""
    env, _, _ = armed
    seen = {}
    with env.owner() as o:
        for source_class in ("external", "introspective", "user_stated"):
            p = payload(source_class=source_class, quote_type="hard_data", claim=f"{PLANT}-{source_class}")
            reply = reply_of(send(env, o, p, f"cell-class-{source_class}"))
            [(stored,)] = query(env.home, "SELECT confidence FROM nodes WHERE id = ?", (reply[ID_KEY],))
            assert stored == reply["confidence"]
            seen[source_class] = stored
    assert seen["introspective"] == pytest.approx(seen["external"] * 0.95, abs=0.001)  # stored rounded
    assert seen["user_stated"] == pytest.approx(0.85) and seen["external"] == pytest.approx(0.95)


@requires_linux_owner
@pytest.mark.parametrize("url,verified", [("file:///tmp/obs-cell.txt", True), (URL_NEW, False),
                                          ("https://example.com/?u=file://x", False)], ids=["file", "web", "file_inside"])
def test_quote_verified_is_true_only_for_a_file(armed, url, verified):
    """GREEN BECAUSE only a file source had its quote checked. Wrong build: every quote stored as verified."""
    env, _, _ = armed
    with env.owner() as o:
        reply = reply_of(send(env, o, payload(evidence_url=url), "cell-verified"))
    assert json.loads(metadata_of(env.home, reply[ID_KEY]))["quote_verified"] is verified


@requires_linux_owner
@pytest.mark.parametrize("ran", ["keywords", "semantic", "none"])
def test_every_search_that_did_not_run_in_full_is_told(armed, ran):
    """GREEN BECAUSE the reply repeats the outcome for all three partial kinds. Wrong build: told only for `none`."""
    env, _, _ = armed
    outcome = {"ran": ran, "reason": sorted(env.core.SIMILAR_NOT_RUN_REASONS)[0]}
    with env.owner() as o:
        reply = reply_of(send(env, o, payload(similar_outcome=outcome), "cell-search"))
    assert reply["similar_existing_incomplete"] == outcome


# --- blocks by role ---------------------------------------------------------------------------------------------


@requires_linux_owner
def test_the_role_cases(armed):
    """GREEN BECAUSE each role case gets its own answer: all three used; observation only for a found url; a null
    role is no block; an unknown role is refused by name without its name; a block for a role that turns out
    unused is dropped and never embedded. Wrong build: an unused block embedded or stored."""
    env, before, seq = armed
    p = predictive()
    full = blocks_for(env, p)
    with env.owner() as o:
        unknown = send(env, o, p, "cell-r-unknown", blocks={**full, f"{PLANT}-role": full["observation"]})
        assert unknown["status"] == "rejected" and unknown["reason"] == "unknown_role", unknown
        assert PLANT not in json.dumps(unknown)
        null_role = send(env, o, p, "cell-r-null", blocks={**full, "prediction": None})
        assert null_role["status"] == "rejected" and null_role["reason"] == "no_block_for_role", null_role
        only_obs = send(env, o, p, "cell-r-only", blocks={"observation": full["observation"]})
        assert only_obs["status"] == "rejected" and only_obs["reason"] == "no_block_for_role", only_obs
    nothing_written(env, before, seq)
    found = payload(evidence_url=URL_FOUND, evidence_title="")
    with env.owner() as o:
        reply = reply_of(send(env, o, found, "cell-r-unused", blocks={**blocks_for(env, found), "evidence": failing()}))
    assert reply["evidence_created"] is False and "evidence_embedding_failure" not in reply, reply


@requires_linux_owner
@pytest.mark.parametrize("name,block", [
    ("free_text_result", {"failure": {**failing()["failure"], "revive_result": f"{PLANT}-free text"}}),
    ("time_that_is_none", {"failure": {**failing()["failure"], "revive_attempted_at": f"{PLANT}-no time"}}),
    ("skipped_not_true", {"skipped": 1}), ("two_kinds", {**failing(), "skipped": True}), ("empty", {})],
    ids=lambda v: v if isinstance(v, str) else "")
@pytest.mark.parametrize("role", ["observation", "evidence"])
def test_a_block_of_the_wrong_shape_is_refused_for_each_role(armed, name, block, role):
    """GREEN BECAUSE every role's block goes through the owner's closed shape check before anything is stored: the
    ledger holds no free text. Wrong build: only the core's looser check."""
    env, before, seq = armed
    p = payload()
    with env.owner() as o:
        answer = send(env, o, p, "cell-shape-block", blocks={**blocks_for(env, p), role: block})
    assert answer["status"] == "rejected" and answer["reason"] == "invalid_blocks", answer
    assert PLANT not in json.dumps(answer)
    nothing_written(env, before, seq)


@requires_linux_owner
def test_a_prediction_block_for_a_call_with_no_event_is_refused_by_name(armed):
    """GREEN BECAUSE a prediction block without a predictive event is a wire the server must not send: refused by
    name, nothing written, not dropped. Wrong build: the block dropped in silence."""
    env, before, seq = armed
    factual = payload()
    pred_no_event = payload(node_type=PREDICTIVE)
    for p in (factual, pred_no_event):
        with env.owner() as o:
            blocks = {**blocks_for(env, p), "prediction": blocks_for(env, predictive())["prediction"]}
            answer = send(env, o, p, f"cell-nopred-{p['node_type']}", blocks=blocks)
        assert answer["status"] == "rejected" and answer["reason"] == "unexpected_prediction_block", answer
    nothing_written(env, before, seq)
    with env.owner() as o:  # a predictive call with no event makes an observation and no prediction
        reply = reply_of(send(env, o, pred_no_event, "cell-noevent-ok"))
    assert reply["node_type"] == PREDICTIVE and "prediction_id" not in reply and counts(env.home)["prediction"] == 0


@requires_linux_owner
@pytest.mark.parametrize("what,reason", [("another_row", "recipe_changed"), ("another_model", "epoch_changed")])
def test_a_vector_of_another_row_or_another_model_is_refused_by_name(armed, what, reason):
    """GREEN BECAUSE the used role's block is checked against the row text the write makes and the current epoch.
    Wrong build: a stamp that takes the vector without looking."""
    env, before, seq = armed
    p = predictive()
    blocks = blocks_for(env, p)
    if what == "another_row":
        blocks["prediction"] = {**blocks["prediction"], "text_sha256": blocks["observation"]["text_sha256"]}
    else:
        blocks["evidence"] = {**blocks["evidence"], "epoch": {**blocks["evidence"]["epoch"], "model": "other-model"}}
    with env.owner() as o:
        answer = send(env, o, p, "cell-vec", blocks=blocks)
    assert answer["status"] == "rejected" and answer["reason"] == reason, answer
    nothing_written(env, before, seq)


@requires_linux_owner
def test_each_vector_outcome_is_stored_and_told_for_its_own_role(armed, monkeypatch):
    """GREEN BECAUSE a `failure` block is stored as a failed vector and told under the key of ITS role, a `skipped`
    block as no vector and no word, and a good one as a vector. Wrong build: one outcome told for all roles."""
    env, _, _ = armed
    p = predictive()
    blocks = blocks_for(env, p)
    with env.owner() as o:
        both = reply_of(send(env, o, p, "cell-out-1", blocks={**blocks, "evidence": failing(), "prediction": {
            "skipped": True}}))
    assert both["evidence_embedding_failure"]["status"] == "failed" and "observation_embedding_failure" not in both
    assert "prediction_embedding_failure" not in both
    assert query(env.home, "SELECT embedding FROM nodes WHERE id = ?", (both["prediction_id"],))[0][0] is None
    assert query(env.home, "SELECT embedding FROM nodes WHERE id = ?", (both[ID_KEY],))[0][0] is not None
    p2 = predictive(claim=f"{PLANT}-second claim", predicted_event=f"{PLANT}-another event",
                    evidence_url="https://example.com/obs-cell-second")
    with env.owner() as o:
        obs_down = reply_of(send(env, o, p2, "cell-out-2", blocks={**blocks_for(env, p2), "observation": failing(
            detail=f"{PLANT}-down")}))
    assert obs_down["observation_embedding_failure"]["status"] == "failed"
    assert "evidence_embedding_failure" not in obs_down


@requires_linux_owner
def test_a_reused_row_is_never_told_a_failure_that_is_not_its_own(armed):
    """GREEN BECAUSE a failure block for the evidence row of a found url, and one for a prediction that already
    exists, are dropped: no failure is told for a row this call did not make. Wrong builds: the evidence failure told
    for a reused row; the prediction failure told for a reused prediction."""
    env, _, _ = armed
    first = predictive(evidence_url=URL_FOUND, evidence_title="")
    with env.owner() as o:
        reply_of(send(env, o, first, "cell-reuse-1"))
        again = predictive(evidence_url=URL_FOUND, evidence_title="", claim=f"{PLANT}-another claim")
        blocks = {**blocks_for(env, again), "evidence": failing(), "prediction": failing()}
        reply = reply_of(send(env, o, again, "cell-reuse-2", blocks=blocks))
    assert reply["prediction_status"] == "linked_to_existing" and reply["evidence_created"] is False
    assert "evidence_embedding_failure" not in reply and "prediction_embedding_failure" not in reply, reply
    assert counts(env.home)["prediction"] == 1


# --- evidence ---------------------------------------------------------------------------------------------------


@requires_linux_owner
def test_a_found_url_is_reused_and_an_id_is_cited(armed):
    """GREEN BECAUSE the evidence row is looked up again under the lock: a found url is reused (no new evidence row,
    its id answered), and an id whose row is there with the url the server checked is cited. Wrong build: the id
    taken from the wire for a url form."""
    env, _, _ = armed
    before = count(env.home, "evidence")
    found_id = evidence_id_of(env, URL_FOUND)
    with env.owner() as o:
        found = reply_of(send(env, o, payload(evidence_url=URL_FOUND, evidence_title=""), "cell-ev-url"))
        cited = reply_of(send(env, o, by_id(env, claim=f"{PLANT}-by id"), "cell-ev-id"))
    assert found["evidence_id"] == found_id == cited["evidence_id"] and not found["evidence_created"]
    assert count(env.home, "evidence") == before
    cites = query(env.home, "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'cites'", (cited[ID_KEY],))
    assert cites == [(found_id,)]


@requires_linux_owner
def test_two_rows_with_one_url_cite_the_newest_by_the_fixed_order(armed):
    """GREEN BECAUSE the look-up under the lock orders by `created_at DESC, rowid DESC`, so two rows of one url give
    the later one every time. Wrong build: a second look-up without the order (it takes the first row)."""
    env, _, _ = armed
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        conn.execute("INSERT INTO nodes (id, type, created_at, source_url, source_title, source_type) VALUES "
                     "('ev_09998', 'evidence', '2020-01-01T00:00:00+00:00', ?, 'older', 'web_page'), "
                     "('ev_09999', 'evidence', '2030-01-01T00:00:00+00:00', ?, 'newer', 'web_page')",
                     (URL_NEW, URL_NEW))
        conn.commit()
    finally:
        conn.close()
    with env.owner() as o:
        reply = reply_of(send(env, o, payload(), "cell-two-rows", blocks={"observation": blocks_for(env, payload())[
            "observation"]}))
    assert reply["evidence_id"] == "ev_09999" and reply["evidence_created"] is False


@requires_linux_owner
def test_another_writer_adds_the_evidence_row_before_the_op(armed):
    """GREEN BECAUSE the id answered is the one that was WRITTEN under the lock, not the one planned: the call was
    sent as a new url, another writer's row is there, the observation cites that row, and no second row is made.
    Wrong build: the evidence id taken from the plan (the read)."""
    env, _, _ = armed
    other = "ev_07777"
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        conn.execute("INSERT INTO nodes (id, type, created_at, source_url, source_title, source_type) VALUES "
                     "(?, 'evidence', '2029-01-01T00:00:00+00:00', ?, 'theirs', 'web_page')", (other, URL_NEW))
        conn.commit()
    finally:
        conn.close()
    p = payload()
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-race", blocks=blocks_for(env, p)))
    assert reply["evidence_id"] == other and reply["evidence_created"] is False
    assert [r[0] for r in query(env.home, "SELECT id FROM nodes WHERE type='evidence' AND source_url = ?", (URL_NEW,))] \
        == [other]
    assert "evidence_embedding_failure" not in reply
    assert query(env.home, "SELECT target_id FROM edges WHERE source_id = ? AND relation = 'cites'",
                 (reply[ID_KEY],)) == [(other,)]


@requires_linux_owner
@pytest.mark.parametrize("how", ["another_url", "gone"])
def test_by_id_with_another_url_or_gone_is_changed_concurrently(armed, how):
    """GREEN BECAUSE an evidence id is compared with the url the server checked the quote against: a row that now
    has another url, or no row, is refused with its own word `changed_concurrently`, nothing written. Wrong build:
    the id used without the comparison."""
    env, before, seq = armed
    p = by_id(env)
    if how == "another_url":
        execute(env.home, "UPDATE nodes SET source_url = ? WHERE id = ?", (f"https://example.com/{PLANT}", p["evidence_id"]))
    else:
        p["evidence_id"] = "ev_08888"
    before = store_rows(env.home)
    with env.owner() as o:
        answer = send(env, o, p, "cell-cc")
    assert answer["status"] == "rejected" and answer["reason"] == "changed_concurrently", answer
    assert PLANT not in json.dumps(answer)
    nothing_written(env, before, seq)


@requires_linux_owner
def test_a_url_found_by_the_read_and_gone_at_the_op_needs_its_block(armed):
    """GREEN BECAUSE the evidence block must be there when the row turns out to be new under the lock: refused by
    name `no_block_for_role`, nothing written. Wrong build: the plan trusted (no look-up), or a stamp that falls
    through to the embedder."""
    env, before, seq = armed
    p = payload(evidence_url="https://example.com/gone-since-the-read")
    only = {"observation": blocks_for(env, p)["observation"]}
    with env.owner() as o:
        answer = send(env, o, p, "cell-gone", blocks=only)
        untitled = send(env, o, {**p, "evidence_title": ""}, "cell-gone-untitled", blocks=only)
    assert answer["status"] == "rejected" and answer["reason"] == "no_block_for_role", answer
    assert untitled["status"] == "rejected" and untitled["reason"] == "invalid_field", untitled
    for refused in (answer, untitled):  # the store moved on: another build of either process would not help
        assert "repeat the call" in refused["remedy"] and "same build" not in refused["remedy"], refused
    nothing_written(env, before, seq)


@requires_linux_owner
def test_a_stamp_without_a_block_never_reaches_the_embedder(armed, monkeypatch):
    """GREEN BECAUSE a new prediction whose block is missing is refused at its stamp with the set lent, and the
    embedder is never called: the evidence row is a found url, so the op's own look-ahead does not catch it and only
    the stamp can. Wrong build: a stamp with no block that falls through to the embedder."""
    env, before, seq = armed
    fake = env.embedder(monkeypatch)
    p = predictive(evidence_url=URL_FOUND, evidence_title="")
    blocks = blocks_for(env, p)
    calls = len(fake.embeds)
    with env.owner() as o:
        answer = send(env, o, p, "cell-no-embed", blocks={"observation": blocks["observation"]})
    assert answer["status"] == "rejected" and answer["reason"] == "no_block_for_role", answer
    assert len(fake.embeds) == calls
    nothing_written(env, before, seq)


# --- evidence metadata ------------------------------------------------------------------------------------------


@requires_linux_owner
def test_metadata_changed_between_the_read_and_the_op_succeeds_with_both_changes(armed):
    """GREEN BECAUSE the owner reads the row's metadata under the lock and works from that, so a change another
    writer made since the server's read is kept and the call's own is added. Wrong build: the metadata the read saw
    carried to the op (a refusal, as the direct path gives)."""
    env, _, _ = armed
    found_id = evidence_id_of(env, URL_FOUND)
    set_metadata(env.home, found_id, json.dumps({"added_since_the_read": 1}))
    p = payload(evidence_url=URL_FOUND, evidence_title="", evidence_type="web_page", original_url="https://example.com/o")
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-meta"))
    assert reply["status"] == "created"
    assert json.loads(metadata_of(env.home, found_id)) == {
        "added_since_the_read": 1, "evidence_type": "web_page", "original_url": "https://example.com/o"}


@requires_linux_owner
def test_metadata_of_a_row_cited_by_id_is_kept_too(armed):
    """GREEN BECAUSE the id form reads the row's metadata under the lock as the url form does. Wrong build: read as
    empty there, so the call is refused as changed, or the row's own keys are lost."""
    env, _, _ = armed
    found_id = evidence_id_of(env, URL_FOUND)
    set_metadata(env.home, found_id, json.dumps({"kept": 1}))
    with env.owner() as o:
        reply = reply_of(send(env, o, by_id(env, evidence_type="web_page"), "cell-meta-id"))
    assert reply["status"] == "created"
    assert json.loads(metadata_of(env.home, found_id)) == {"kept": 1, "evidence_type": "web_page"}


@requires_linux_owner
@pytest.mark.parametrize("stored,expect_kind", [
    (None, None), ("{}", None), ('{"k": 1}', None), ("[1, 2]", "of type list"), ("null", "of type null"),
    ("5", "of type int"), ('"text"', "of type str")])
def test_every_stored_metadata_form_is_merged_or_replaced_with_its_kind(armed, stored, expect_kind):
    """GREEN BECAUSE a metadata value that is no object is replaced and its kind is answered (a closed word), and an
    object or an empty value is merged. Wrong build: a list treated as an object."""
    env, _, _ = armed
    found_id = evidence_id_of(env, URL_FOUND)
    set_metadata(env.home, found_id, stored)
    p = payload(evidence_url=URL_FOUND, evidence_title="", evidence_type="web_page")
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-meta-forms"))
    assert reply.get("metadata_replaced") == expect_kind
    assert json.loads(metadata_of(env.home, found_id))["evidence_type"] == "web_page"


@requires_linux_owner
def test_a_conflict_is_answered_with_what_the_row_holds_and_never_stored(armed):
    """GREEN BECAUSE a value already on the row that differs from the call's is answered as a conflict (the row's
    value is READ BACK, the call's is its own), the row keeps its value, and the ledger row holds neither value.
    Wrong build: the existing value stored in the form."""
    env, _, _ = armed
    found_id = evidence_id_of(env, URL_FOUND)
    set_metadata(env.home, found_id, json.dumps({"evidence_type": "pdf", "original_url": f"https://example.com/{PLANT}"}))
    p = payload(evidence_url=URL_FOUND, evidence_title="", evidence_type="web_page", original_url="https://example.com/n")
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-conflict"))
    assert reply["evidence_type_conflict"] == {"existing": "pdf", "attempted": "web_page"}
    assert reply["original_url_conflict"] == {"existing": f"https://example.com/{PLANT}",
                                              "attempted": "https://example.com/n"}
    assert json.loads(metadata_of(env.home, found_id))["evidence_type"] == "pdf"
    [row] = ledger_rows(env.home, OBS)
    assert PLANT not in json.dumps(row, default=str)
    set_metadata(env.home, found_id, json.dumps({"evidence_type": f"{PLANT}-outside-the-list"}))
    p2 = payload(evidence_url=URL_FOUND, evidence_title="", evidence_type="web_page", claim=f"{PLANT}-other")
    with env.owner() as o:
        again = reply_of(send(env, o, p2, "cell-conflict-2"))
    assert again["evidence_type_conflict"]["existing"] == f"{PLANT}-outside-the-list"
    assert PLANT not in json.dumps(ledger_rows(env.home, OBS)[1], default=str)


@requires_linux_owner
@pytest.mark.parametrize("held", [["pdf"], {"pdf": 1}, 5, True, ""], ids=repr)
def test_a_damaged_value_on_the_evidence_row_is_a_conflict_and_never_stops_the_write(armed, held):
    """GREEN BECAUSE a value of the row that is no text is answered as what the row holds, as on the direct path.
    Wrong build: a bare `value in words`, which raises TypeError on a list or an object, so no observation could
    cite that row with an `evidence_type` any more."""
    env, _, _ = armed
    found_id = evidence_id_of(env, URL_FOUND)
    set_metadata(env.home, found_id, json.dumps({"evidence_type": held, "original_url": held}))
    p = payload(evidence_url=URL_FOUND, evidence_title="", evidence_type="web_page", original_url="https://example.com/n")
    with env.owner() as o:
        first = send(env, o, p, "cell-conflict-damaged")
        assert reply_of(send(env, o, p, "cell-conflict-damaged")) == reply_of(first)
    reply = reply_of(first)
    assert reply["evidence_type_conflict"] == {"existing": held, "attempted": "web_page"}
    assert reply["original_url_conflict"] == {"existing": held, "attempted": "https://example.com/n"}


# --- the author -------------------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("how,good", [("none", True), ("current", True), ("retired", False), ("outside", False),
                                      ("namespaced", True), ("gate_off_outside", True), ("gate_off_retired", True),
                                      ("unknown_pn", False)])
def test_the_author_is_checked_again_under_the_lock(armed, how, good):
    """GREEN BECAUSE a person-node author is looked up again at the op (a person retired since the server's read
    is refused `author_not_current`), an author outside the form is refused `author_outside_form`, and with the gate
    off neither check runs. Wrong build: the author checked in the read only."""
    env, before, seq = armed
    person = env.ids["person"]
    author = {"none": "", "current": person, "retired": person, "outside": "Some Name", "namespaced": "orcid:0000",
              "gate_off_outside": "Some Name", "gate_off_retired": person, "unknown_pn": "pn_09999"}[how]
    if how in ("retired", "gate_off_retired"):
        execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (person,))
    if how.startswith("gate_off"):
        set_config(env.home, standpoint={"author_id_hard_gate": False})
    before = store_rows(env.home)
    with env.owner() as o:
        answer = send(env, o, payload(standpoint_author_id=author), "cell-author")
    if good:
        assert reply_of(answer)["status"] == "created"
        stored = rows_of(env.home, FACTUAL)[-1][7]
        assert (stored or "") == author
    else:
        reason = {"retired": "author_not_current", "unknown_pn": "author_not_current",
                  "outside": "author_outside_form"}[how]
        assert answer["status"] == "rejected" and answer["reason"] == reason, answer
        words = {"author_not_current": "name a current person node", "author_outside_form": "a stable id"}[reason]
        assert words in answer["remedy"] and "same build" not in answer["remedy"], answer
        assert "Some Name" not in json.dumps(answer)
        nothing_written(env, before, seq)


# --- the prediction ---------------------------------------------------------------------------------------------


@requires_linux_owner
def test_the_prediction_cases(armed):
    """GREEN BECAUSE the prediction is decided under the lock: new when no CURRENT prediction has the event, linked
    when one has (its block dropped, never embedded), new again when the existing one is not current. Wrong build:
    a prediction found without the current filter."""
    env, _, _ = armed
    p = predictive()
    with env.owner() as o:
        first = reply_of(send(env, o, p, "cell-p1"))
        assert first["prediction_status"] == "created"
        p2 = predictive(claim=f"{PLANT}-second", evidence_url="https://example.com/obs-cell-p2")
        second = reply_of(send(env, o, p2, "cell-p2"))
        assert second["prediction_status"] == "linked_to_existing" and second["prediction_id"] == first["prediction_id"]
        execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (first["prediction_id"],))
        p3 = predictive(claim=f"{PLANT}-third", evidence_url="https://example.com/obs-cell-p3")
        third = reply_of(send(env, o, p3, "cell-p3"))
    assert third["prediction_status"] == "created" and third["prediction_id"] != first["prediction_id"]
    assert counts(env.home)["prediction"] == 2


@requires_linux_owner
def test_a_prediction_added_since_the_read_is_linked_and_its_block_never_embedded(armed, monkeypatch):
    """GREEN BECAUSE the call was sent as a NEW prediction (the read saw none); another writer's row is there at the
    op, so the call links to it and the prediction block is dropped: no second prediction, no failure told even for a
    failing block. Wrong build: the prediction made from the plan."""
    env, _, _ = armed
    p = predictive()
    blocks = {**blocks_for(env, p)}
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        conn.execute("INSERT INTO nodes (id, type, predicted_event, status, created_at, is_current) VALUES "
                     "('pr_09999', 'prediction', ?, 'open', '2026-01-01T00:00:00+00:00', 1)", (EVENT,))
        conn.commit()
    finally:
        conn.close()
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-pred-race", blocks={**blocks, "prediction": failing()}))
    assert reply["prediction_id"] == "pr_09999" and reply["prediction_status"] == "linked_to_existing"
    assert "prediction_embedding_failure" not in reply and counts(env.home)["prediction"] == 1


# --- the turn and the config ------------------------------------------------------------------------------------


@requires_linux_owner
def test_the_turn_is_read_again_for_each_write(armed):
    """GREEN BECAUSE the owner reads config.json for each write: the second row carries the turn the file holds
    then. Wrong build: the turn read once when the owner started."""
    env, _, _ = armed
    set_config(env.home, memory={"current_turn": 500})
    with env.owner() as o:
        first = reply_of(send(env, o, payload(), "cell-turn-1"))
        set_config(env.home, memory={"current_turn": 777})
        second = reply_of(send(env, o, payload(claim=f"{PLANT}-two", evidence_url="https://example.com/obs-t2"),
                               "cell-turn-2"))
    assert set(edit_turns(env.home, first[ID_KEY])) == {500} and set(edit_turns(env.home, second[ID_KEY])) == {777}


@requires_linux_owner
@pytest.mark.parametrize("damage", ["{not json", "[1, 2]"])
def test_an_unreadable_config_refuses_and_leaves_no_row_and_no_used_id(armed, damage):
    """GREEN BECAUSE the config is read first, and a file that cannot be read refuses the call by name
    `config_unreadable`; nothing is written and no id is used. Wrong build: the failure left to the stamp, after
    the first statements."""
    env, before, seq = armed
    p = payload()
    blocks = blocks_for(env, p)  # the server's own side, before the file is damaged
    (env.home / "config.json").write_text(damage, encoding="utf-8")
    before = store_rows(env.home)
    with env.owner() as o:
        answer = send(env, o, p, "cell-config", blocks=blocks)
    assert answer["status"] == "rejected" and answer["reason"] == "config_unreadable", answer
    assert "repair config.json" in answer["remedy"] and "same build" not in answer["remedy"], answer
    nothing_written(env, before, seq)


def test_only_a_refusal_of_the_form_sends_the_reader_to_the_builds():
    """GREEN BECAUSE "the same build" is said where the two processes disagree about the form of the call, and
    nowhere else. Wrong build: one remedy for every refusal of the op."""
    import engram_observation as obs
    every = obs.OBSERVATION_REFUSALS | {"invalid_blocks"}  # the op raises this one too; the word is the owner's
    said = {reason for reason in every if "same build" in obs._op_refusal(reason, "x").remedy}
    assert said == {"invalid_field", "unexpected_prediction_block", "invalid_blocks"}


# --- lost answers and the digest --------------------------------------------------------------------------------


@requires_linux_owner
def test_a_lost_answer_sent_again_gives_the_same_ids_and_writes_nothing_more(armed):
    """GREEN BECAUSE the same request id finds its ledger row: the same answer, one observation, one evidence row,
    one prediction, no second write. Wrong build: a second write for a repeated id."""
    env, _, _ = armed
    p = predictive()
    with env.owner() as o:
        first = send(env, o, p, "cell-lost")
        after_first = counts(env.home), store_rows(env.home)
        again = send(env, o, p, "cell-lost")
    assert again["status"] == "ok" and again["result"]["duplicate"] is True
    assert reply_of(again) == reply_of(first)
    assert (counts(env.home), store_rows(env.home)) == after_first
    assert len(ledger_rows(env.home, OBS)) == 1


@requires_linux_owner
def test_a_lost_answer_after_the_owner_restarted_gives_the_same_answer(armed):
    """GREEN BECAUSE the answer comes from the ledger row of the store, not from the process. Wrong build: the
    replay kept in the owner's memory."""
    env, _, _ = armed
    p = predictive()
    with env.owner() as o:
        first = reply_of(send(env, o, p, "cell-restart"))
    with env.owner() as o:
        again = send(env, o, p, "cell-restart")
    assert again["result"]["duplicate"] is True and reply_of(again) == first
    assert counts(env.home)["prediction"] == 1


@requires_linux_owner
def test_only_the_number_arrays_are_outside_the_digest(armed):
    """GREEN BECAUSE a replay with other number arrays (the same text, the same epoch) is the same request, and any
    other value of a block is another request: the role set, the kind, the text hash, the epoch, a failure's
    values. Wrong builds: the digest over the arrays; the digest without the epoch."""
    env, _, _ = armed
    p = predictive()
    blocks = blocks_for(env, p)
    with env.owner() as o:
        first = reply_of(send(env, o, p, "cell-digest", blocks=blocks))
        other_numbers = {r: {**b, "vector": fake_vector(f"{r}-another")} for r, b in blocks.items()}
        assert reply_of(send(env, o, p, "cell-digest", blocks=other_numbers)) == first
        variants = {
            "role_dropped": {k: v for k, v in blocks.items() if k != "evidence"},
            "role_null": {**blocks, "evidence": None},
            "kind_skipped": {**blocks, "evidence": {"skipped": True}},
            "kind_failure": {**blocks, "evidence": failing()},
            "text_hash": {**blocks, "evidence": {**blocks["evidence"], "text_sha256": "0" * 64}},
            "epoch": {**blocks, "evidence": {**blocks["evidence"],
                                              "epoch": {**blocks["evidence"]["epoch"], "model": "other-model"}}},
        }
        for name, other in variants.items():
            answer = send(env, o, p, "cell-digest", blocks=other)
            assert answer["status"] == "rejected" and answer["reason"] == "request_id_reused", (name, answer)
        failed_once = send(env, o, p, "cell-digest-f", blocks={**blocks, "evidence": failing("a")})
        assert failed_once["status"] == "ok"
        again = send(env, o, p, "cell-digest-f", blocks={**blocks, "evidence": failing("b")})
        assert again["status"] == "rejected" and again["reason"] == "request_id_reused", again
        same = send(env, o, payload(claim=f"{PLANT}-changed"), "cell-digest")
        assert same["status"] == "rejected" and same["reason"] == "request_id_reused", same
    assert counts(env.home)["prediction"] == 1


BAD_FORMS = [
    ("status_unknown", lambda f: f.update(status="SENTINEL")),
    ("id_number", lambda f: f.update(observation_id=5)),
    ("id_lost", lambda f: f.pop("observation_id")),
    ("evidence_id_lost", lambda f: f.pop("evidence_id")),
    ("confidence_text", lambda f: f.update(confidence="SENTINEL")),
    ("type_open", lambda f: f.update(node_type="SENTINEL")),
    ("created_text", lambda f: f.update(evidence_created="SENTINEL")),
    ("prediction_without_status", lambda f: f.pop("prediction_status")),
    ("prediction_status_open", lambda f: f.update(prediction_status="SENTINEL")),
    ("undeclared_key", lambda f: f.update(a_key_no_reply_has="SENTINEL")),
    ("metadata_kind_open", lambda f: f.update(metadata_replaced="SENTINEL")),
    ("metadata_kind_list", lambda f: f.update(metadata_replaced=["SENTINEL"])),
    ("source_type_object", lambda f: f.update(evidence_source_type={"SENTINEL": 1})),
    ("type_list", lambda f: f.update(node_type=["SENTINEL"])),
    ("conflict_list", lambda f: f.update(evidence_type_conflict={"existing": ["SENTINEL"], "attempted": None})),
    ("failure_revive_list", lambda f: f["evidence_embedding_failure"].update(revive_result=["SENTINEL"])),
    ("failure_undeclared_sub_key", lambda f: f["evidence_embedding_failure"].update(SENTINEL="SENTINEL")),
    ("failure_status", lambda f: f["evidence_embedding_failure"].update(status="embedded")),
    ("failure_revive", lambda f: f["evidence_embedding_failure"].update(revive_result="SENTINEL")),
    ("failure_for_a_row_not_made", lambda f: f.update(evidence_created=False)),
    ("incomplete_open", lambda f: f.update(similar_existing_incomplete={"ran": "SENTINEL", "reason": None})),
    ("mention_key", lambda f: f.update(person_mentions=[{"person_id": "pn_00001", "SENTINEL": 1}])),
]


def _rewrite_form(env, change) -> None:
    [row] = ledger_rows(env.home, OBS)
    [column] = [c for c, v in row.items() if isinstance(v, str) and '"form"' in v]
    stored = json.loads(row[column])
    change(stored["result"]["form"])
    execute(env.home, f"UPDATE owner_write_ledger SET {column} = ? WHERE method = ?",
            (json.dumps(stored, separators=(",", ":")), OBS))


@requires_linux_owner
@pytest.mark.parametrize("name,change", BAD_FORMS, ids=[n for n, _ in BAD_FORMS])
def test_a_replay_of_a_damaged_row_is_refused_in_words(armed, name, change):
    """GREEN BECAUSE the stored form is checked closed on the way back: any value or key outside the declared ones
    refuses the replay as `committed_reply_unbuildable`, with no stored value in the text. Wrong build: the stored
    values given to the agent as they are."""
    env, _, _ = armed
    p = predictive()
    blocks = {**blocks_for(env, p), "evidence": failing()}
    with env.owner() as o:
        assert reply_of(send(env, o, p, "cell-damaged", blocks=blocks))["status"] == "created"
        _rewrite_form(env, change)
        after = store_rows(env.home)
        replay = send(env, o, p, "cell-damaged", blocks=blocks)
    assert replay["status"] == "rejected" and replay["reason"] == "committed_reply_unbuildable", replay
    assert "SENTINEL" not in json.dumps(replay) and store_rows(env.home) == after


@requires_linux_owner
def test_control_a_replay_of_the_row_rewritten_unchanged_gives_the_first_answer(armed):
    """CONTROL for the cell above: the same rewrite with no change is still an ordinary replay."""
    env, _, _ = armed
    p = predictive()
    blocks = {**blocks_for(env, p), "evidence": failing()}
    with env.owner() as o:
        fresh = send(env, o, p, "cell-damaged", blocks=blocks)
        _rewrite_form(env, lambda form: None)
        replay = send(env, o, p, "cell-damaged", blocks=blocks)
    assert replay["status"] == "ok" and replay["result"]["reply"] == fresh["result"]["reply"], replay


@requires_linux_owner
def test_person_mentions_are_worked_out_again_from_the_claim_on_a_replay(armed):
    """GREEN BECAUSE the mentions are read from the claim over the CURRENT people by a plain read: the ledger row
    holds the person's id only, a rename gives a new name in the replay, and the replay writes nothing. Wrong build:
    the first answer's names kept."""
    env, _, _ = armed
    conn = sqlite3.connect(str(env.home / "knowledge.db"))
    try:
        name = conn.execute("SELECT json_extract(metadata, '$.name') FROM nodes WHERE id = ?",
                            (env.ids["person"],)).fetchone()[0]
    finally:
        conn.close()
    p = payload(claim=f"{name} and Zed Renamed said something to the cell")
    with env.owner() as o:
        first = reply_of(send(env, o, p, "cell-mention"))
        assert [m["person_id"] for m in first["person_mentions"]] == [env.ids["person"]]
        assert first["person_mentions"][0]["person_name"] == name
        [row] = ledger_rows(env.home, OBS)
        assert name not in json.dumps(row, default=str)
        execute(env.home, "UPDATE nodes SET metadata = json_set(metadata, '$.name', ?) WHERE id = ?",
                ("Zed Renamed", env.ids["person"]))
        after = store_rows(env.home)
        again = reply_of(send(env, o, p, "cell-mention"))
    assert again["person_mentions"][0]["person_id"] == env.ids["person"]
    assert [m["person_name"] for m in again["person_mentions"]] == ["Zed Renamed"]
    assert store_rows(env.home) == after


@requires_linux_owner
def test_a_person_row_that_is_not_current_is_no_mention(armed):
    """GREEN BECAUSE only current people are named. Wrong build: a superseded row suggested for an edge."""
    env, _, _ = armed
    set_metadata(env.home, env.ids["person"], json.dumps({"name": "Quill"}))
    with env.owner() as o:
        first = reply_of(send(env, o, payload(claim="Quill spoke first"), "cell-person-now"))
        assert [m["person_name"] for m in first["person_mentions"]] == ["Quill"]
        execute(env.home, "UPDATE nodes SET is_current = 0 WHERE id = ?", (env.ids["person"],))
        later = reply_of(send(env, o, payload(claim="Quill spoke later"), "cell-person-old"))
    assert "person_mentions" not in later


@requires_linux_owner
@pytest.mark.parametrize("damaged", [{"name": 5}, {"name": ["x"]}, {"name": "Quill", "aliases": [5, None, "Zedalias"]}],
                         ids=["name_number", "name_list", "alias_number"])
def test_a_damaged_person_row_never_stops_a_write_nor_hides_another_person(armed, damaged):
    """GREEN BECAUSE the people are a hint: a name or an alias that is no text is passed over. Wrong build: the scan
    raises before the commit, so one damaged person row refuses EVERY observation of the seat."""
    env, _, _ = armed
    set_metadata(env.home, env.ids["person"], json.dumps(damaged))
    execute(env.home, "INSERT INTO nodes (id, type, claim, created_at, metadata, is_current) "
                      "VALUES ('pn_90001', 'person', 'Marlow', '2026-01-01T00:00:00+00:00', ?, 1)",
            (json.dumps({"name": "Marlow"}),))
    with env.owner() as o:
        reply = reply_of(send(env, o, payload(claim="Marlow and Zedalias spoke of 5 things"), "cell-person-damaged"))
    named = [m["person_name"] for m in reply["person_mentions"]]
    assert named == (["Quill", "Marlow"] if "aliases" in damaged else ["Marlow"])


@requires_linux_owner
def test_a_python_that_cannot_guard_the_index_tables_names_the_setting_of_this_tool(armed, monkeypatch):
    """GREEN BECAUSE the remedy names `observation_single_via_owner`. Wrong build: `creates_via_owner`, which turns
    other tools off and leaves this one as it was."""
    env, before, seq = armed
    with env.owner() as o:
        monkeypatch.setattr(sys.modules[type(o).__module__], "_set_shadow_table_guard", lambda *a, **k: None)
        answer = send(env, o, payload(), "cell-no-guard")
    assert answer["status"] == "rejected" and answer["reason"] == "create_guard_unavailable", answer
    assert "engramd.observation_single_via_owner off" in answer["remedy"], answer
    nothing_written(env, before, seq)


# --- a fault at each statement ----------------------------------------------------------------------------------


#: a fault here may be absorbed: it costs a vector or its flag, never part of the write.
ABSORBED_STEPS = ("SET embedding", "vec_nodes", "embedding_restore_state", "recall_summary_vector_refresh")


@requires_linux_owner
def test_a_fault_at_each_statement_leaves_no_partial_write(env, monkeypatch):
    """GREEN BECAUSE the whole call is one transaction: for every statement n of it, a failure either leaves the
    store, the id counters and the ledger as they were (and the answer is not `ok`), or is a vector step that is
    absorbed (the rows are all there, one ledger row, the vector told as failed). The next request runs. Wrong
    build: the evidence row or the id counter committed on its own."""
    for n in range(1, 400):
        env.arm()
        env.embedder(monkeypatch)
        before, seq = store_rows(env.home), sequences(env.home)
        p = predictive()
        blocks = blocks_for(env, p)
        with env.owner() as o:
            proxy = with_fault(o, at=n)
            try:
                answer = send(env, o, p, f"cell-fault-{n}", blocks=blocks)
            finally:
                o._owner_conn = proxy._real
            if proxy.fired is None:
                assert answer["status"] == "ok" and n > 10, (n, answer)
                return
            if answer["status"] != "ok":
                assert store_rows(env.home) == before and sequences(env.home) == seq, (n, proxy.fired)
                assert ledger_rows(env.home, OBS) == [] and integrity_ok(env.home), (n, proxy.fired)
                nxt = reply_of(send(env, o, p, f"cell-fault-next-{n}", blocks=blocks))
                assert nxt["status"] == "created", (n, proxy.fired)
                continue
            assert any(step in proxy.fired for step in ABSORBED_STEPS), (n, proxy.fired, answer)
            reply = reply_of(answer)
            assert counts(env.home)["prediction"] == 1 and len(ledger_rows(env.home, OBS)) == 1, (n, proxy.fired)
            assert {reply[ID_KEY], reply["evidence_id"], reply["prediction_id"]} <= {
                r[0] for r in query(env.home, "SELECT id FROM nodes")}, (n, proxy.fired)
    raise AssertionError("the fault loop never ran out of statements")


@requires_linux_owner
def test_a_failed_commit_leaves_the_store_as_it_was(armed):
    """GREEN BECAUSE a COMMIT that fails leaves nothing: no row, no id used, no ledger row."""
    env, before, seq = armed
    p = predictive()
    blocks = blocks_for(env, p)
    with env.owner() as o:
        proxy = with_fault(o, fail_commit=True)
        try:
            answer = send(env, o, p, "cell-commit", blocks=blocks)
        finally:
            o._owner_conn = proxy._real
    assert answer["status"] != "ok" and proxy.fired == "COMMIT", (answer, proxy.fired)
    nothing_written(env, before, seq)


# --- the stored text and the log --------------------------------------------------------------------------------

MARK = "ZQXMARK"


def _all_marked(env) -> dict:
    """The payload with one marker in EACH text field, and the blocks with one in each block field."""
    return payload(
        claim=f"{MARK}claim", quoted_text=f"{MARK}quote", interpretation=f"{MARK}interp", evidence_title=f"{MARK}title",
        evidence_url=f"file:///tmp/{MARK}url", original_url=f"https://example.com/{MARK}orig",
        evidence_type="web_page", standpoint_author_id=f"orcid:{MARK}author", standpoint_collection_id=f"{MARK}coll",
        standpoint_override_tag=f"{MARK}tag", recall_summary=f"{MARK}summary", recall_keywords=[f"{MARK}kw"],
        evidence_domain=f"{MARK}.example.com", node_type=PREDICTIVE, predicted_event=f"{MARK}event",
        resolution_timeframe=f"{MARK}when", git_sha=f"{MARK}sha")


def _leaks(env, caplog, capsys, allowed_edit_history=("prediction_decomposed",)) -> list:
    """Where the marker is: any ledger column, any log line or captured stderr, and edit_history rows other than the
    ones the direct path writes it in."""
    found = []
    for row in ledger_rows(env.home, OBS):
        found += [("ledger", k) for k, v in row.items() if MARK in json.dumps(v, default=str)]
    found += [("log", r.getMessage()[:40]) for r in caplog.records if MARK in r.getMessage() or MARK in str(r.args)]
    err = capsys.readouterr()
    found += [("stderr", "x") for s in (err.out, err.err) if MARK in s]
    for action, details in query(env.home, "SELECT action, details FROM edit_history"):
        if MARK in (details or "") and action not in allowed_edit_history:
            found.append(("edit_history", action))
    return found


@requires_linux_owner
def test_a_planted_word_in_every_field_is_in_no_ledger_row_log_line_or_history_row(armed, caplog, capsys):
    """GREEN BECAUSE nothing of the call's text reaches the ledger, a log line or edit_history beyond the direct
    path's one row for a prediction (its event). After a success, a refusal, a replay and a lost answer."""
    env, _, _ = armed
    caplog.set_level(logging.DEBUG)
    p = _all_marked(env)
    blocks = blocks_for(env, p)
    blocks["evidence"] = failing(f"{MARK}detail")
    refused = {**blocks, "prediction": {**blocks["prediction"], "text_sha256": f"{MARK}"}}
    with env.owner() as o:
        send(env, o, p, "cell-mark", blocks=blocks)  # a success
        send(env, o, p, "cell-mark", blocks=blocks)  # a replay, as a lost answer sent again
        send(env, o, {**p, "claim": f"{MARK}other"}, "cell-mark-2", blocks=refused)  # a refusal
        send(env, o, {**p, f"{MARK}extra": 1}, "cell-mark-3", blocks=blocks)  # a refusal by name
        send(env, o, p, "cell-mark-4", blocks={**blocks, f"{MARK}role": blocks["observation"]})  # unknown role
    assert _leaks(env, caplog, capsys) == []
    # the direct path's own row for the event is the one place the event is in edit_history
    assert any(MARK in d for _a, d in query(env.home, "SELECT action, details FROM edit_history"))


@requires_linux_owner
def test_control_the_scan_goes_red_for_a_planted_leak(armed, caplog, capsys, monkeypatch):
    """CONTROL: the same scan over a build that stores the claim in the ledger finds it. Without this the cell above
    could be green because the scan sees nothing."""
    env, _, _ = armed
    caplog.set_level(logging.DEBUG)
    real = env.lg.MINIMAL_FORMS[OBS]

    def leaky(response):
        form = real(response)
        form["result"]["form"]["observation_id"] = f"{MARK}"
        return form

    monkeypatch.setitem(env.lg.MINIMAL_FORMS, OBS, leaky)
    with env.owner() as o:
        send(env, o, _all_marked(env), "cell-leak")
    assert _leaks(env, caplog, capsys), "the scan did not see a planted leak"


# --- the allowlist, measured ------------------------------------------------------------------------------------

#: What the call writes, by statement shape. MEASURED over the states below (see `test_the_statements_are_measured`);
#: written here by hand after the measurement.
OP_WRITES = (
    {("insert", t, None) for t in ("nodes", "edges", "edit_history", "sequences", "embedding_restore_state")}
    | {("update", "sequences", "last_num")}
    | {("update", "nodes", c) for c in ("importance_base", "importance_score", "recall_turn", "embedding", "metadata")}
    | {("update", "embedding_restore_state", c) for c in ("not_fully_restored", "null_count", "cause", "updated_at")})
VERBS = {sqlite3.SQLITE_INSERT: "insert", sqlite3.SQLITE_DELETE: "delete", sqlite3.SQLITE_UPDATE: "update"}


def _indexed(table):
    return table.startswith(("vec_", "nodes_fts", "sqlite_"))


@requires_linux_owner
def test_the_statements_are_measured_over_every_state(armed, monkeypatch):
    """GREEN BECAUSE the authorizer, recording through the owner, sees exactly the hand list over: a new url, a
    found url, by id, a predictive call with a new and an existing prediction, each vector outcome. A
    call across a vec0 chunk border is not among them. Printed for the handoff."""
    env, _, _ = armed
    seen: dict = {}
    real = env.eo._tool_write_allows

    def recording(tool):
        inner = real(tool)

        def allows(action, arg1, arg2, db, trigger):
            if trigger is None and action in VERBS and not _indexed(arg1):
                seen.setdefault((VERBS[action], arg1, arg2 if action == sqlite3.SQLITE_UPDATE else None), set()).add(
                    state[0])
            return inner(action, arg1, arg2, db, trigger)

        return allows

    state = ["?"]
    monkeypatch.setattr(env.eo, "_tool_write_allows", recording)
    cases = [("new_url", payload(), None), ("found_url", payload(evidence_url=URL_FOUND, evidence_title="",
                                                                   claim=f"{PLANT}-f", evidence_type="web_page"), None),
             ("by_id", by_id(env, claim=f"{PLANT}-i"), None),
             ("predictive_new", predictive(claim=f"{PLANT}-pn", evidence_url="https://example.com/m1"), None),
             ("predictive_existing", predictive(claim=f"{PLANT}-pe", evidence_url="https://example.com/m2"), None),
             ("obs_failure", payload(claim=f"{PLANT}-of", evidence_url="https://example.com/m3"), "observation"),
             ("evidence_failure", payload(claim=f"{PLANT}-ef", evidence_url="https://example.com/m4"), "evidence"),
             ("skipped", payload(claim=f"{PLANT}-sk", evidence_url="https://example.com/m5"), "skip")]
    with env.owner() as o:
        for name, p, break_role in cases:
            state[0] = name
            blocks = blocks_for(env, p)
            if break_role == "skip":
                blocks = {r: {"skipped": True} for r in blocks}
            elif break_role:
                blocks[break_role] = failing()
            assert reply_of(send(env, o, p, f"cell-m-{name}", blocks=blocks))["status"] == "created", name
    print("MEASURED statements per state:")
    for shape in sorted(seen, key=repr):
        print("  ", shape, sorted(seen[shape]))
    assert set(seen) <= set(OP_WRITES) | {("insert", "owner_write_ledger", None)} | {
        ("update", "owner_write_ledger", c) for c in ("reply", "verdict")}, set(seen) - set(OP_WRITES)
    assert OP_WRITES - {("update", "embedding_restore_state", c) for c in (
        "not_fully_restored", "null_count", "cause", "updated_at")} - {("insert", "embedding_restore_state", None)} \
        <= set(seen)


def test_the_op_is_admitted_to_write_only_what_it_writes(env):
    """GREEN BECAUSE the owner's authorizer for the op is asked about every insert, delete and column update of the
    schema and admits exactly the hand list (a metadata update is new; no utility update and no reward
    savepoint). Wrong build: the list widened, or the reward admitted."""
    allows = env.eo._tool_write_allows(OBS)
    env.arm()
    conn = env.core._get_db()
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        columns = {t: [r[1] for r in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))]
                   for t in tables if not _indexed(t)}
    finally:
        conn.close()
    admitted = set()
    for table, cols in columns.items():
        for code in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE):
            if allows(code, table, None, "main", None):
                admitted.add((VERBS[code], table, None))
        admitted |= {("update", table, c) for c in cols if allows(sqlite3.SQLITE_UPDATE, table, c, "main", None)}
    assert admitted == OP_WRITES, (sorted(admitted - OP_WRITES, key=repr), sorted(OP_WRITES - admitted, key=repr))
    assert not allows(sqlite3.SQLITE_SAVEPOINT, "BEGIN", env.eo.USE_REWARD_SAVEPOINT, None, None)


# --- the lost-row answer -----------------------------------------------------------------------------------------


@requires_linux_owner
@pytest.mark.parametrize("lost", ["observation", "evidence", "prediction"])
def test_each_new_row_lost_alone_makes_the_verdict_not_durable(armed, monkeypatch, lost):
    """GREEN BECAUSE the read-back follows ALL the new ids: after the commit one row is removed through another
    connection, and the verdict is not `durable` whichever of the three it was, with the other two present. Wrong
    build: only the observation followed."""
    env, _, _ = armed
    tw = tool_writes()
    real = tw.create_snapshot
    p = predictive()
    with env.owner() as o:
        calls = []

        def hook(conn, ids, new_ids):
            calls.append(1)
            if len(calls) == 2:
                [target] = [i for i in new_ids if i.startswith({"observation": "ob_", "evidence": "ev_",
                                                                  "prediction": "pr_"}[lost])]
                execute(env.home, "DELETE FROM nodes WHERE id = ?", (target,))
            return real(conn, ids, new_ids)

        monkeypatch.setattr(tw, "create_snapshot", hook)
        answer = send(env, o, p, f"cell-lost-{lost}")
    assert answer["status"] == "ok" and answer["result"]["verdict"] != "durable", answer


def test_the_lost_row_sentence_names_every_id_this_call_made_and_not_the_reused_ones(env):
    """GREEN BECAUSE the answer for a not-durable call lists each id THIS call made with its role, says that at
    least one part could not be confirmed, that the others may be in the store and it is not known which, and says
    to inspect each id and not to repeat the call. Reused ids are not in it. Wrong build: the one-row sentence."""
    tw = tool_writes()
    reply = {"status": "created", ID_KEY: "ob_00100", "evidence_id": "ev_00100", "evidence_created": True,
             "prediction_id": "pr_00100", "prediction_status": "created", "node_type": PREDICTIVE}
    out = tw.failure_reply(OBS, {"claim": "c"}, reply, "failed_not_durable")
    text = json.dumps(out)
    for role, node_id in (("observation", "ob_00100"), ("evidence", "ev_00100"), ("prediction", "pr_00100")):
        assert node_id in text and role in text
    for sentence in ("at least one", "could not be confirmed", "may be in the store", "not known which",
                     "inspect each", "do not repeat"):
        assert sentence in out["error"].lower().replace("do not", "do not"), (sentence, out["error"])
    reused = {**reply, "evidence_created": False, "prediction_status": "linked_to_existing"}
    out2 = json.dumps(tw.failure_reply(OBS, {"claim": "c"}, reused, "durability_indeterminate"))
    assert "ob_00100" in out2 and "ev_00100" not in out2 and "pr_00100" not in out2
    assert "the row is missing" not in out["error"]


def test_new_node_fields_names_the_observation_text(env):
    """GREEN BECAUSE the helper the server uses to make a vector's text gives the observation's fields, and None for a
    call the body will refuse. Wrong build: the tool left out (a `None` for every call)."""
    tw = tool_writes()
    fields = tw.new_node_fields(OBS, {"claim": "a claim", "recall_summary": "s", "recall_keywords": ["k"],
                                      "is_predictive": True})
    assert fields["node_type"] == PREDICTIVE and fields["claim"] == "a claim"
    assert tw.new_node_fields(OBS, {"claim": ""}) is None and tw.new_node_fields(OBS, {"is_predictive": "x"}) is None


# --- the values a caller could get wrong (the peer read of PR 5606) ----------------------------------------------


@requires_linux_owner
def test_a_url_that_makes_no_new_row_can_still_be_found(armed):
    """GREEN BECAUSE the url's form is judged for a NEW row only, as on the direct path: a row that is there is cited
    whatever its url. Wrong build: the check moved to every call, which cuts an old row off."""
    env, _, _ = armed
    ev = evidence_id_of(env, URL_FOUND)
    con = sqlite3.connect(env.home / "knowledge.db")
    con.execute("UPDATE nodes SET source_url = 'conversation://old' WHERE id = ?", (ev,))
    con.commit()
    con.close()
    with env.owner() as o:
        reply = reply_of(send(env, o, payload(evidence_url="conversation://old"), "cell-old-url"))
    assert reply["evidence_id"] == ev and reply["evidence_created"] is False


@requires_linux_owner
@pytest.mark.parametrize("stored", [None, ""], ids=["null", "empty"])
def test_a_row_without_a_url_is_cited_by_its_id(armed, stored):
    """GREEN BECAUSE the direct path takes such a row, and the comparison under the lock reads NULL as empty. Wrong
    build: an empty url refused for the id form too, with a remedy about the builds that never helps."""
    env, _, _ = armed
    ev = evidence_id_of(env, URL_FOUND)
    con = sqlite3.connect(env.home / "knowledge.db")
    con.execute("UPDATE nodes SET source_url = ? WHERE id = ?", (stored, ev))
    con.commit()
    con.close()
    p = {**payload(evidence_title="", evidence_domain=""), "evidence_form": "id", "evidence_id": ev, "evidence_url": ""}
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-no-url"))
    assert reply["evidence_id"] == ev
    assert json.loads(metadata_of(env.home, reply[ID_KEY]))["quote_verified"] is False


@requires_linux_owner
@pytest.mark.parametrize("url", ["", "   "], ids=["empty", "blank"])
def test_a_url_that_says_nothing_never_finds_a_row_without_one(armed, url):
    """GREEN BECAUSE the url form needs a url before the look-up, as on the direct path. Wrong build: the check left to
    the one for a new row, which never runs here: the call is written on a row it did not name."""
    env, _, _ = armed
    con = sqlite3.connect(env.home / "knowledge.db")
    con.execute("UPDATE nodes SET source_url = ? WHERE id = ?", (url, evidence_id_of(env, URL_FOUND)))
    con.commit()
    con.close()
    before, seq = store_rows(env.home), sequences(env.home)
    with env.owner() as o:
        answer = send(env, o, payload(evidence_url=url), "cell-says-nothing")
    assert answer.get("reason") == "invalid_field", answer
    nothing_written(env, before, seq)


@requires_linux_owner
def test_a_url_of_a_bad_form_is_told_with_both_of_its_causes(armed):
    """GREEN BECAUSE the server judges the form only when it finds no row, so this is an old row that is gone, or
    another build. Wrong build: the remedy of one of the two, which cannot help in the other case."""
    env, _, _ = armed
    with env.owner() as o:
        text = json.dumps(send(env, o, payload(evidence_url="conversation://x"), "cell-bad-form"))
    assert all(part in text for part in ("no evidence row", "with a resolvable url", "same build")), text


@requires_linux_owner
@pytest.mark.parametrize("node_type", [FACTUAL, PREDICTIVE])
def test_a_timeframe_that_is_not_stored_is_not_judged(armed, node_type):
    """GREEN BECAUSE the timeframe is written with a prediction only, and the direct path takes the call. Wrong build:
    the surrogate check run on it for every call."""
    env, _, _ = armed
    with env.owner() as o:
        reply = reply_of(send(env, o, payload(node_type=node_type, resolution_timeframe="soon \ud800"), "cell-frame"))
    assert reply["status"] == "created" and "prediction_id" not in reply


@pytest.mark.parametrize("summary", ["", "   ", "a summary", "  padded  ", "s" * 140, "s" * 141, "s" * 279])
@pytest.mark.parametrize("keywords", [None, [], [" a ", "a", "", "b"], list("abcdefgh")],
                         ids=["none", "empty", "untidy", "eight"])
def test_what_the_server_prepares_is_what_the_op_takes(env, summary, keywords):
    """GREEN BECAUSE the op refuses only what `_observation_prepare` never makes: its own output passes. Wrong build:
    a check of the op stricter than the server's own (a refusal of a good call)."""
    import engram_observation as eo

    made = eo._observation_prepare(
        quoted_text="a quote of some length", interpretation="i", claim="c", quote_type="editorial", url=URL_FOUND,
        title="t", domain="", source_date="", evidence_id="", is_predictive=False, predicted_event="",
        resolution_timeframe="", source_class=None, content_hash="", git_sha="", standpoint_author_id="",
        standpoint_collection_id="", standpoint_override_tag="", standpoint_lineage="", standpoint_architecture="",
        fs_class=None, lifetime=None, source_repo="", repo_path="", session_id="", recall_summary=summary,
        recall_keywords=keywords, evidence_type="", original_url="")
    assert isinstance(made, dict), made
    sent = {f: made["fields"][f] for f in eo.OBSERVATION_OP_FIELDS if f in made["fields"]}
    sent.update(evidence_form="url", evidence_id="", evidence_title="t", similar_outcome=made["similar_outcome"])
    assert eo._op_payload(json.dumps(sent)) == sent


@requires_linux_owner
def test_a_payload_nested_too_deep_is_refused_in_words(armed):
    """GREEN BECAUSE the parser's depth error is one more payload that is no object. Wrong build: only ValueError."""
    env, before, seq = armed
    with env.owner() as o:
        answer = send(env, o, payload(), "cell-deep", payload_json="[" * 200000 + "]" * 200000)
    assert answer.get("reason") == "invalid_field", answer
    nothing_written(env, before, seq)


@requires_linux_owner
@pytest.mark.parametrize("turn", [True, "5", None], ids=["true", "text", "null"])
def test_a_turn_that_is_no_number_refuses(armed, turn):
    """GREEN BECAUSE the type is checked, not only that the file can be read. Wrong build: `true` stored as turn 1."""
    env, before, seq = armed
    set_config(env.home, memory={"current_turn": turn})
    with env.owner() as o:
        answer = send(env, o, payload(), "cell-turn-type")
    assert answer.get("reason") == "config_unreadable", answer
    nothing_written(env, before, seq)


@requires_linux_owner
def test_each_failure_tells_the_reason_of_its_own_role(armed):
    """GREEN BECAUSE each role's failure block is built from that role's outcome. Wrong build: one outcome told three
    times."""
    env, _, _ = armed
    p = predictive()
    with env.owner() as o:
        reply = reply_of(send(env, o, p, "cell-own-reason", blocks={
            role: failing(f"down-{role}") for role in blocks_for(env, p)}))
    for role in ("observation", "evidence", "prediction"):
        assert f"down-{role}" in reply[f"{role}_embedding_failure"]["detail"], (role, reply)


@requires_linux_owner
def test_a_role_sent_as_null_is_another_request_than_a_role_not_sent(armed):
    """GREEN BECAUSE the digest covers which roles were sent. Wrong build: null dropped before the digest."""
    env, _, _ = armed
    p = payload()
    blocks = blocks_for(env, p)
    with env.owner() as o:
        reply_of(send(env, o, p, "cell-null-role", blocks={**blocks, "prediction": None}))
        answer = send(env, o, p, "cell-null-role", blocks=blocks)
    assert answer.get("reason") == "request_id_reused", answer
