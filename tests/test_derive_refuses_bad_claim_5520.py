"""engram_derive refuses a bad `claim` or `logical_chain` before it writes (#5520).

Unchecked, both reach the store: the node is written and the call then fails
(the reply slices `logical_chain`, and the read-back calls an empty claim not
durable).

Each refusal cell asserts the named sentence, an unchanged store (every row of
every table: nodes, edges, the id sequences, premise utility), no
`engram.tool.engram_call` event, and that the store was never opened.
"""

import json
import os
import sys

import pytest

CLAIM_REFUSAL = "claim is required and cannot be empty."

_OMIT = object()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    monkeypatch.setenv("ENGRAM_NO_EMBEDDINGS", "1")
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(str(tmp_path))
    server._ensure_data_dir()

    premises = []
    for name in ("A", "B"):
        r = json.loads(server.engram_add_axiom(payload_json=json.dumps({
            "claim": f"Premise {name} holds in the test scenario.",
            "basis": f"test fixture premise {name}.",
        })))
        premises.append(r["axiom_id"])

    derive = sys.modules["engram_derive"]
    events = []
    monkeypatch.setattr(derive, "emit_if_initialized", lambda **kw: events.append(kw))
    return server, sys.modules["engram_core"], ",".join(premises), events


def _dump(core):
    conn = core._get_db()
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def _payload(premises, claim, chain):
    payload = {"supporting_ids": premises, "reasoning_type": "deductive_modus_ponens"}
    if claim is not _OMIT:
        payload["claim"] = claim
    if chain is not _OMIT:
        payload["logical_chain"] = chain
    return json.dumps(payload)


def _assert_refused(env, monkeypatch, claim, chain, sentence):
    server, core, premises, events = env
    before = _dump(core)
    real_get_db = core._get_db
    opened = []

    def spy():
        opened.append(1)
        return real_get_db()

    monkeypatch.setattr(core, "_get_db", spy)
    try:
        reply = json.loads(server.engram_derive(payload_json=_payload(premises, claim, chain)))
    finally:
        monkeypatch.setattr(core, "_get_db", real_get_db)
    assert reply == {"error": sentence}
    assert _dump(core) == before
    assert events == []
    assert opened == [], "refused only after the store was opened"


@pytest.mark.parametrize(
    "claim",
    [_OMIT, "", "   ", "\n\t ", None, 5, 0, False, ["a claim"], [], {"text": "a claim"}],
    ids=["missing", "empty", "spaces", "whitespace", "null", "int", "zero",
         "false", "list", "empty-list", "object"],
)
def test_bad_claim_is_refused_and_writes_nothing(env, monkeypatch, claim):
    _assert_refused(env, monkeypatch, claim, "A and B give C.", CLAIM_REFUSAL)


@pytest.mark.parametrize(
    "chain,type_name",
    [(None, "NoneType"), (5, "int"), (0, "int"), (False, "bool"),
     (["a step"], "list"), ([], "list"), ({"step": 1}, "dict")],
    ids=["null", "int", "zero", "false", "list", "empty-list", "object"],
)
def test_non_string_logical_chain_is_refused_and_writes_nothing(env, monkeypatch, chain, type_name):
    _assert_refused(env, monkeypatch, "A and B give C.", chain,
                    f"logical_chain must be a string, got {type_name}")


@pytest.mark.parametrize("chain", ["", _OMIT], ids=["empty", "missing"])
def test_empty_or_missing_logical_chain_still_creates(env, chain):
    server, core, premises, events = env
    reply = json.loads(server.engram_derive(
        payload_json=_payload(premises, "A and B give C.", chain)))
    assert reply.get("status") == "created", reply
    assert reply["logical_chain_preview"] == ""
    assert len(events) == 1
    conn = core._get_db()
    try:
        row = conn.execute(
            "SELECT claim, logical_chain FROM nodes WHERE id = ?", (reply["derivation_id"],)
        ).fetchone()
    finally:
        conn.close()
    assert (row["claim"], row["logical_chain"]) == ("A and B give C.", "")
