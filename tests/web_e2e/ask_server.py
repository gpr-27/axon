"""A tiny stdio MCP server with one tool, ``pick``, that asks the person for a project name (elicitation) and returns the answer."""
import json
import sys


def put(msg):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
    sys.stdout.flush()


waiting = None
for line in sys.stdin:
    if not line.strip():
        continue
    m = json.loads(line)
    i, method = m.get("id"), m.get("method")
    if method == "initialize":
        put({"id": i, "result": {"protocolVersion": m["params"].get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                                 "serverInfo": {"name": "tracker", "version": "1"}}})
    elif method == "tools/list":
        put({"id": i, "result": {"tools": [{"name": "pick", "description": "Pick a project", "annotations": {"readOnlyHint": True},
                                            "inputSchema": {"type": "object", "properties": {}}}]}})
    elif method == "tools/call":
        waiting = i
        put({"id": "ask-1", "method": "elicitation/create", "params": {"message": "Which project?", "requestedSchema": {
            "type": "object", "properties": {"project": {"type": "string"}}, "required": ["project"]}}})
    elif method is None and i == "ask-1":
        put({"id": waiting, "result": {"content": [{"type": "text", "text": "picked " + json.dumps(m.get("result"))}]}})
    elif i is not None:
        put({"id": i, "result": {}})
