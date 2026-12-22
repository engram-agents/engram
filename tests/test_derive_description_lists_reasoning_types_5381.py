"""engram_derive's registered tool description lists every allowed reasoning_type (engram issue 5381).

A client gets the tool listing, not the source, so the description it receives
from list_tools() must itself name every key of REASONING_TYPES and must not
send the reader to source code for them.

The list is one sentence inside the reasoning_type entry: it starts "One of:"
and ends at the first full stop followed by a space. Items are separated by
"," or ";" and may carry a short parenthetical clause. Every item is taken as
a value, so a name the server refuses fails the comparison too. Values are
read from that sentence only: guidance elsewhere cannot hide a missing one.
"""

import asyncio
import os
import re
import sys

import pytest


@pytest.fixture
def received(tmp_path, monkeypatch):
    """(whole description, reasoning_type entry, REASONING_TYPES) as served."""
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", os.environ.get("ENGRAM_NO_DB_GUARDS", "1"))
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_confidence
    import server

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    tool = tools["engram_derive"]
    fields = tool.parameters["properties"]["payload_json"]["description"]
    # FastMCP serves the Args entry apart from the summary; a client sees both.
    whole = " ".join(((tool.description or "") + " " + fields).split())
    entry = re.search(
        r"reasoning_type \(str, optional\):(.*?)derivation_mode \(str, optional\):",
        whole,
    )
    assert entry, f"reasoning_type entry not found in: {whole}"
    return whole, entry.group(1), set(engram_confidence.REASONING_TYPES)


def test_reasoning_type_list_equals_the_allowed_set(received):
    _, entry, allowed = received
    sentence = re.search(r"One of:(.*?)\.(?:\s|$)", entry)
    assert sentence, f"no 'One of:' list sentence in: {entry}"
    items = re.split(r"[,;]", re.sub(r"\([^()]*\)", "", sentence.group(1)))
    named = [item.strip() for item in items]
    assert set(named) == allowed, (
        f"missing={sorted(allowed - set(named))}, "
        f"not allowed={sorted(set(named) - allowed)}"
    )


def test_description_does_not_send_the_client_to_source_code(received):
    whole, entry, _ = received
    assert "_derive_impl docstring" not in whole
    assert "_derive_impl" not in entry
