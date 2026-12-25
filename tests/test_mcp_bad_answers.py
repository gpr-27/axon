"""An MCP server that answers badly fails the call at once instead of holding it until its time limit."""
import sys
import time

import httpx
import pytest

from axon.mcp.bridge import _redact, tool_problem
from axon.mcp.client import MCPClient, MCPError
from axon.mcp.config import ServerSpec
from axon.mcp.transports import StdioTransport, StreamableHTTPTransport

SERVER = """
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        r = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {}}
    else:
        r = {"content": [{"type": "text", "text": "x" * 3_000_000}]}
    if "id" in m:
        print(json.dumps({"jsonrpc": "2.0", "id": str(m["id"]), "result": r}), flush=True)
"""


def test_a_large_answer_with_a_text_id_arrives_quickly(tmp_path):
    client = MCPClient("big", StdioTransport("big", sys.executable, ["-c", SERVER]), timeout=20)
    try:
        client.connect()
        start = time.monotonic()
        assert len(client.call_tool("t")["content"][0]["text"]) == 3_000_000
        assert time.monotonic() - start < 5
    finally:
        client.close()


@pytest.mark.parametrize("answer", [{"content": b": hi\n\n", "headers": {"content-type": "text/event-stream"}}, {"content": b""}])
def test_a_connection_that_ends_without_an_answer(answer):
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, **answer)))
    client = MCPClient("h", StreamableHTTPTransport("http://h/mcp", client=http, name="h"), timeout=20)
    client.transport.start(client._on_message, client._on_transport_closed)
    start = time.monotonic()
    with pytest.raises(MCPError, match="h (closed|sent an empty)"):
        client.call_tool("t")
    assert time.monotonic() - start < 5
    client.close()


def test_a_nameless_tool_is_left_out_and_the_env_hint_stays_readable():
    assert tool_problem({"name": ""}) and not tool_problem({"name": "a"})
    spec = ServerSpec(name="s", command="x")
    assert "${API_KEY}" in _redact('add "env": {"API_KEY": "${API_KEY}"}', spec)
    assert "hunter2" not in _redact("API_KEY=hunter2", spec)
