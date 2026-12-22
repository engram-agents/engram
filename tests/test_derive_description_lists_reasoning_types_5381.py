"""engram_derive's registered tool description lists every allowed reasoning_type (engram issue 5381).

A client gets the tool listing, not the source, so the description it receives
from list_tools() must itself name every key of REASONING_TYPES and must not
send the reader to source code for them.

The list is one sentence inside the reasoning_type entry: it starts "One of:"
and ends at the first full stop followed by a space. Items are separated by
"," or ";" and may carry a short parenthetical clause. Every item is taken as
a value, so a name the server refuses fails the comparison too. Values are
read from that sentence only: guidance elsewhere cannot hide a missing one.

The supporting_ids entry likewise names the node types a premise may have, in
one sentence starting "The cited nodes must each be one of these types:". The
types are read from that entry only and must equal CLAIM_BEARING_TYPES.
"""

import asyncio
import os
import re
import sys
import types

import pytest


@pytest.fixture
def received(tmp_path, monkeypatch):
    """The served description: whole text and a per-field entry reader."""
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", os.environ.get("ENGRAM_NO_DB_GUARDS", "1"))
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_confidence
    import engram_core
    import server

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    tool = tools["engram_derive"]
    fields = tool.parameters["properties"]["payload_json"]["description"]
    # FastMCP serves the Args entry apart from the summary; a client sees both.
    whole = " ".join(((tool.description or "") + " " + fields).split())

    def entry(field, next_field):
        found = re.search(
            rf"\b{field} \(str, \w+\):(.*?)\b{next_field} \(str, \w+\):",
            whole,
        )
        assert found, f"{field} entry not found in: {whole}"
        return found.group(1)

    return types.SimpleNamespace(
        whole=whole,
        entry=entry,
        reasoning_types=set(engram_confidence.REASONING_TYPES),
        claim_bearing_types=set(engram_core.CLAIM_BEARING_TYPES),
    )


def test_reasoning_type_list_equals_the_allowed_set(received):
    entry = received.entry("reasoning_type", "derivation_mode")
    allowed = received.reasoning_types
    sentence = re.search(r"One of:(.*?)\.(?:\s|$)", entry)
    assert sentence, f"no 'One of:' list sentence in: {entry}"
    items = re.split(r"[,;]", re.sub(r"\([^()]*\)", "", sentence.group(1)))
    named = [item.strip() for item in items]
    assert set(named) == allowed, (
        f"missing={sorted(allowed - set(named))}, "
        f"not allowed={sorted(set(named) - allowed)}"
    )


def test_description_does_not_send_the_client_to_source_code(received):
    assert "_derive_impl docstring" not in received.whole
    assert "_derive_impl" not in received.entry("reasoning_type", "derivation_mode")


def test_supporting_ids_type_list_equals_the_claim_bearing_set(received):
    entry = received.entry("supporting_ids", "logical_chain")
    allowed = received.claim_bearing_types
    sentence = re.search(
        r"The cited nodes must each be one of these types:(.*?)\.(?:\s|$)", entry
    )
    assert sentence, f"no type list sentence in: {entry}"
    named = [item.strip() for item in sentence.group(1).split(",")]
    assert set(named) == allowed, (
        f"missing={sorted(allowed - set(named))}, "
        f"not allowed={sorted(set(named) - allowed)}"
    )
