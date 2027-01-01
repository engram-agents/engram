"""engram_derive's registered tool description names both abductive types (#5309 step 1).

Before this, the only abductive type an agent saw before deriving was
abductive_best_explanation; abductive_elimination was never shown. The
text is what an MCP client receives from list_tools(). FastMCP splits the
docstring: the summary becomes tool.description and the Args block becomes the
payload_json parameter's description in the input schema, so the reasoning_type
text (an Args entry) is read from there, not from tool.description.
"""

import asyncio
import os
import sys


def _fresh_server_module():
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    os.environ.setdefault("ENGRAM_NO_DB_GUARDS", "1")
    import server

    return server


def test_engram_derive_registered_description_names_both_abductive_types():
    srv = _fresh_server_module()
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    tool = tools["engram_derive"]
    description = (tool.description or "") + "\n" + tool.parameters["properties"]["payload_json"]["description"]
    assert "abductive_best_explanation" in description
    assert "abductive_elimination" in description
