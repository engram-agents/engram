"""The reasoning_type lists a caller reads equal the server's allowed set (engram issue 5381).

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

engram_add_lesson has the same "One of:" sentence in its reasoning_type entry;
the server refuses any value outside REASONING_TYPES there too.

engram_client.TOOL_SCHEMAS holds hand-written schemas for non-MCP callers.
Their lists are read from the schema object: derive's "Types:" sentence and
"(one of a/b/...)" list, its "each of type a/b/..." premise list, and
add_lesson's "(one of a/b/...)" list.

Each derivation_mode text must say its values are not reasoning_type values.
"""

import asyncio
import os
import re
import sys
import types

import pytest


@pytest.fixture
def received(tmp_path, monkeypatch):
    """The served descriptions: derive's whole text and per-field entry readers."""
    monkeypatch.setenv("ENGRAM_HOME", str(tmp_path))
    monkeypatch.setenv("ENGRAM_NO_DB_GUARDS", os.environ.get("ENGRAM_NO_DB_GUARDS", "1"))
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import engram_confidence
    import engram_core
    import server

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}

    def reader(tool_name):
        tool = tools[tool_name]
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

        return whole, entry

    whole, entry = reader("engram_derive")

    return types.SimpleNamespace(
        whole=whole,
        entry=entry,
        lesson_entry=reader("engram_add_lesson")[1],
        reasoning_types=set(engram_confidence.REASONING_TYPES),
        claim_bearing_types=set(engram_core.CLAIM_BEARING_TYPES),
    )


def assert_names(items, allowed):
    named = {item.strip() for item in items}
    assert named == allowed, (
        f"missing={sorted(allowed - named)}, not allowed={sorted(named - allowed)}"
    )


def one_of_sentence(entry):
    sentence = re.search(r"One of:(.*?)\.(?:\s|$)", entry)
    assert sentence, f"no 'One of:' list sentence in: {entry}"
    return re.split(r"[,;]", re.sub(r"\([^()]*\)", "", sentence.group(1)))


def client_texts(tool_name):
    import engram_client

    schema = engram_client.TOOL_SCHEMAS[tool_name]
    return schema["description"], schema["parameters"]["payload_json"]["description"]


def slash_list(pattern, text):
    found = re.search(pattern, text)
    assert found, f"no list matching {pattern!r} in: {text}"
    return found.group(1).split("/")


CLIENT_REASONING_LIST = r"\breasoning_type \(one of ([^;)\u2014]*)"


def test_reasoning_type_list_equals_the_allowed_set(received):
    entry = received.entry("reasoning_type", "derivation_mode")
    assert_names(one_of_sentence(entry), received.reasoning_types)


def test_lesson_reasoning_type_list_equals_the_allowed_set(received):
    entry = received.lesson_entry("reasoning_type", "context_ids")
    assert_names(one_of_sentence(entry), received.reasoning_types)


def test_client_derive_description_types_equal_the_allowed_set(received):
    description, _ = client_texts("engram_derive")
    plain = re.sub(r"\([^()]*\)", "", description)
    sentence = re.search(r"Types:(.*?)\.(?:\s|$)", plain)
    assert sentence, f"no 'Types:' list sentence in: {description}"
    assert_names(sentence.group(1).split(","), received.reasoning_types)


def test_client_derive_field_reasoning_types_equal_the_allowed_set(received):
    _, fields = client_texts("engram_derive")
    assert_names(slash_list(CLIENT_REASONING_LIST, fields), received.reasoning_types)


def test_client_derive_premise_types_equal_the_claim_bearing_set(received):
    _, fields = client_texts("engram_derive")
    named = slash_list(r"\bsupporting_ids \([^()]*\beach of type ([^;)]*)", fields)
    assert_names(named, received.claim_bearing_types)


def test_client_lesson_reasoning_type_list_equals_the_allowed_set(received):
    _, fields = client_texts("engram_add_lesson")
    assert_names(slash_list(CLIENT_REASONING_LIST, fields), received.reasoning_types)


def test_derivation_mode_texts_say_they_are_not_reasoning_type(received):
    server_entry = received.entry("derivation_mode", "context_ids")
    assert "not of reasoning_type" in server_entry, server_entry
    _, fields = client_texts("engram_derive")
    client_entry = re.search(r"\bderivation_mode \((.*?)\), context_ids\b", fields)
    assert client_entry, f"derivation_mode entry not found in: {fields}"
    assert "not of reasoning_type" in client_entry.group(1), client_entry.group(1)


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
