"""AG2: a prompt-tools call cut off by the output limit goes back to the model as an error and never runs."""
from __future__ import annotations

import http.server
import json
import threading
from pathlib import Path

import pytest
from pydantic import SecretStr

from axon.config import Settings
from axon.providers import prompt_tools
from axon.providers.catalog import ProviderPreset
from axon.providers.openai_compat import OpenAICompatProvider

BASH = {"name": "Bash", "description": "Run a command.",
        "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}
WHOLE = '<tool_call>{"name": "Read", "arguments": {"path": "/x"}}</tool_call>'
NS = "ant" + "ml:"          # the namespaced spelling of the same tags

CUT = {
    "tool_call json": '<tool_call>{"name": "Bash", "arguments": {"command": "rm -rf build/tmp',
    "tool_call that happens to parse": '<tool_call>{"name": "Bash", "arguments": {"command": "rm -rf build"}}',
    "tool_call fenced": '<tool_call>\n```json\n{"name": "Bash", "arguments": {"command": "rm -rf build"}}\n',
    "tool_call just opened": "<tool_call>",
    "parameter": '<function_calls><invoke name="Bash"><parameter name="command">rm -rf build/tmp',
    "parameter with a prefix": f'<{NS}function_calls><{NS}invoke name="Bash"><{NS}parameter name="command">rm -rf /',
    "between parameters": '<function_calls><invoke name="Bash"><parameter name="command">rm -rf build</parameter>',
    "closing tag inside the text": ('<function_calls><invoke name="Write"><parameter name="content">see </invoke> and'),
    "invoke tag": '<function_calls>\n<invoke name="Ba',
    "block just opened": "<function_calls>\n",
}


@pytest.mark.parametrize("cut", CUT.values(), ids=CUT.keys())
def test_a_cut_call_is_an_error_in_every_format(cut: str) -> None:
    text, calls = prompt_tools.parse_reply("On it. " + cut, cut_off="max_tokens")
    assert text == "On it."
    assert calls and all(c.parse_error and "max_tokens" in c.parse_error for c in calls)


def test_finished_calls_before_the_cut_one_are_kept() -> None:
    block = ('<function_calls><invoke name="Read"><parameter name="path">/a</parameter></invoke>'
             '<invoke name="Bash"><parameter name="command">rm -rf bu')
    _text, calls = prompt_tools.parse_reply(block, cut_off="max_tokens")
    assert [(c.name, bool(c.parse_error)) for c in calls] == [("Read", False), ("Bash", True)]
    _text, calls = prompt_tools.parse_reply(WHOLE + '<tool_call>{"name": "Bash", "argu', cut_off="max_tokens")
    assert [(c.name, bool(c.parse_error)) for c in calls] == [("Read", False), ("Bash", True)]


def test_complete_calls_are_not_touched_by_the_limit() -> None:
    block = '<function_calls><invoke name="Read"><parameter name="path">/a</parameter></invoke>'
    for reply in (WHOLE, block, block + "\n</function_calls>", block + "\n</function_ca"):
        _text, calls = prompt_tools.parse_reply(reply, cut_off="max_tokens")
        assert [(c.name, c.parse_error) for c in calls] == [("Read", None)], reply


def test_a_forgotten_closing_tag_still_works_when_nothing_was_cut() -> None:
    _text, calls = prompt_tools.parse_reply('<tool_call>{"name": "Read", "arguments": {"path": "/x"}}')
    assert calls[0].input == {"path": "/x"} and calls[0].parse_error is None


class _Gateway:
    """Streams scripted (text, finish_reason) replies and keeps the requests."""

    def __init__(self, replies: list[tuple[str, str]]) -> None:
        self.requests: list[dict] = []
        gateway = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                gateway.requests.append(json.loads(self.rfile.read(int(self.headers.get("content-length", 0)))))
                text, finish = replies.pop(0) if replies else ("done", "stop")
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for choice in ({"delta": {"content": text}}, {"delta": {}, "finish_reason": finish}):
                    self.wfile.write(f"data: {json.dumps({'choices': [{'index': 0, **choice}]})}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"


def provider_for(gateway: _Gateway) -> OpenAICompatProvider:
    preset = ProviderPreset(id="fakegw", name="Fake", description="", category="Custom", base_url=gateway.url,
                            default_model="m", requires_key=False, native_tools=False)
    return OpenAICompatProvider(Settings(base_url=gateway.url, api_key=SecretStr("local")), preset=preset)


@pytest.mark.parametrize("finish", ["length", "content_filter"])
@pytest.mark.parametrize("cut", [CUT["parameter"], CUT["tool_call json"], CUT["tool_call that happens to parse"]])
def test_the_provider_returns_the_cut_call_as_an_error(cut: str, finish: str) -> None:
    gateway = _Gateway([(cut, finish)])
    provider = provider_for(gateway)
    try:
        list(provider.stream(model="m", system=[], messages=[{"role": "user", "content": "go"}], tools=[BASH], max_tokens=50))
        turn = provider.finalize()
    finally:
        gateway.server.shutdown()
        gateway.server.server_close()
    assert [t.name for t in turn.tool_uses] == ["Bash"] and turn.tool_uses[0].parse_error
    assert turn.stop_reason == "tool_use"          # the loop answers it, so the model can try again


def test_the_agent_never_runs_it_and_tells_the_model(workspace: Path) -> None:
    from axon.agent.loop import Agent
    from axon.agent.context import ContextManager
    from axon.permissions.engine import PermissionEngine
    from axon.session.ledger import Ledger
    from axon.session.store import SessionStore
    from axon.tools import create_default_registry
    gateway = _Gateway([('<function_calls><invoke name="Bash"><parameter name="command">touch ran.txt && rm -rf bu', "length")])
    settings = Settings(base_url=gateway.url, api_key=SecretStr("local"), workspace=workspace, mode="bypass",
                        model="m")
    agent = Agent(provider=provider_for(gateway), tools=create_default_registry(), permissions=PermissionEngine(settings),
                  context=ContextManager(settings), session=SessionStore(workspace), ledger=Ledger(), settings=settings)
    try:
        agent.run_turn("go")
    finally:
        gateway.server.shutdown()
        gateway.server.server_close()
    assert not (workspace / "ran.txt").exists()
    sent = [json.dumps(request["messages"]) for request in gateway.requests]
    assert any("INVALID_JSON" in text and "max_tokens" in text and "smaller parts" in text for text in sent)
