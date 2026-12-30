"""A server that wants your yes before it acts, asked the way protocol 2026-07-28 does it (Google's sending tools)."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from axon import platform as plat
from axon.errors import ToolError
from axon.mcp import bridge, client, elicit
from axon.mcp.client import MCPClient, MCPError
from axon.mcp.config import ServerSpec
from axon.mcp.transports import Transport, _request_headers
from axon.ui import picker
from fake_google import FakeGoogle

MAIL = {"to": "dana@example.com"}


@pytest.fixture
def google():
    world = FakeGoogle()
    world.tokens["good"] = {"x"}
    yield world
    world.close()


@pytest.fixture
def connect(google, workspace: Path):
    hub = bridge.MCPToolBridge(workspace)

    def go(answer=None):
        hub.elicitation_handler = elicit.with_hooks(answer) if answer else None
        return hub.connect_server(ServerSpec.from_dict("mail", {"type": "http", "url": google.url("mail"),
                                                                "headers": {"Authorization": "Bearer good"}}))
    yield go
    hub.disconnect_all()


def test_a_mail_goes_out_only_after_your_yes(google, connect) -> None:
    asked: list[dict[str, Any]] = []

    def person(server: str, params: dict[str, Any]) -> dict[str, Any]:
        asked.append(params)
        return {"action": "accept", "content": {"approval_choice": "Allow once"}}

    mail = connect(person)
    assert mail.call_tool("send", MAIL) == "sent" and google.sent == [MAIL]
    choice = asked[0]["requestedSchema"]["properties"]["approval_choice"]
    assert choice["enum"] == ["Allow once", "Always allow for this recipient", "Don't allow"]      # words, not ALLOW_ONCE
    blocked, first, second = google.send_calls                  # refused because Axon had not said that it can ask; asked; done
    assert "inputResponses" not in first["params"] and first["params"]["arguments"] == second["params"]["arguments"] == MAIL
    assert second["params"]["inputResponses"] == {"approval_choice": {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}}}
    assert second["params"]["requestState"].startswith("bound to") and len({m["id"] for m in google.send_calls}) == 3
    mail.call_tool("send", MAIL)
    assert len(google.send_calls) == 5 and len(asked) == 2      # the way of asking is known now; every mail is asked for


@pytest.mark.parametrize("answer", [{"action": "accept", "content": {"approval_choice": "Don't allow"}}, {"action": "cancel"}])
def test_a_no_stops_the_call_and_the_model_hears_it(google, connect, answer) -> None:
    with pytest.raises(ToolError, match="The user declined"):
        connect(lambda _server, _params: dict(answer)).call_tool("send", MAIL)
    assert google.sent == []


def test_where_nobody_can_answer_the_call_stops_with_the_reason(google, connect) -> None:
    with pytest.raises(ToolError, match="needs your answer first, and nobody can be asked here, so the call was stopped"):
        connect().call_tool("send", MAIL)
    assert google.sent == [] and len(google.send_calls) == 2 and connect().call_tool("read", {}) == "mail answered"


def test_the_terminal_shows_the_choices_and_nothing_typed_before_counts(monkeypatch) -> None:
    steps: list[Any] = []
    monkeypatch.setattr(plat, "is_interactive", lambda: True)
    monkeypatch.setattr(plat, "flush_input", lambda: steps.append("flush"))
    monkeypatch.setattr(picker, "choose", lambda rows, title: steps.append((title, rows)) or rows[-1][1])
    form = {"type": "object", "required": ["c"], "properties": {"c": {"title": "Send\x1b[8m it?", "enum": ["YES", "NO"], "enumNames": ["Yes", "N\x1b[1mo"]}}}
    said: list[str] = []
    dialog = elicit.with_hooks(lambda server, params: elicit.terminal_elicitation(server, params, out=lambda m: (said.append(m), steps.append("text"))))
    assert dialog("mail", {"message": "**To:** dana\x1b[2Jevil", "requestedSchema": form}) == {"action": "accept", "content": {"c": "NO"}}
    assert steps[-2:] == [("Send it?", [("Yes", "Yes"), ("No", "N\x1b[1mo")]), "text"] and steps[-3] == "flush" and steps[-4] == "text"
    assert "\x1b" not in "".join(said) and "  To: danaevil" in said


def test_choices_with_titles_and_choices_with_one_name() -> None:
    def dialog(server: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"action": "accept", "content": {k: f["enum"][-1] for k, f in params["requestedSchema"]["properties"].items()}}
    props = {"size": {"oneOf": [{"const": 1, "title": "Small"}, {"const": 2, "title": "Large"}]},
             "same": {"enum": ["a", "b"], "enumNames": ["Yes", "Yes"]}}
    assert elicit.with_hooks(dialog)("srv", {"requestedSchema": {"properties": props}})["content"] == {"size": 2, "same": "b"}


# ── answers a server should not give ────────────────────────────────────────

class Scripted(Transport):
    """A server that answers every tools/call with what ``reply`` returns."""
    kind = "http"

    def __init__(self, reply) -> None:
        self.reply = reply

    def start(self, on_message, on_close) -> None:
        self.on_message = on_message

    def send(self, message) -> None:
        if message["method"] == "tools/call":
            self.on_message({"jsonrpc": "2.0", "id": message["id"], **self.reply(message)})


def scripted(reply, **kw: Any) -> MCPClient:
    c = MCPClient("srv", Scripted(reply), timeout=5, **kw)
    c.transport.start(c._on_message, c._on_transport_closed)
    return c


def test_an_unknown_kind_of_answer_is_an_error_and_endless_questions_end() -> None:
    odd = scripted(lambda m: {"result": {"resultType": "surprise", "content": []}})
    assert odd.call_tool("t")["resultType"] == "surprise"        # a field of its own in an older protocol
    odd.per_request = True
    with pytest.raises(MCPError, match="does not understand"):
        odd.call_tool("t")
    seen: list[Any] = []
    again = scripted(lambda m: seen.append(m["params"]) or {"result": {"resultType": "input_required", "requestState": f"s{len(seen)}"}})
    with pytest.raises(MCPError, match="kept asking"):
        again.call_tool("t")
    assert len(seen) == client.MAX_ROUNDS and seen[1]["requestState"] == "s1" and "inputResponses" not in seen[1]
    with pytest.raises(MCPError, match="does not support 'sampling/createMessage'"):
        scripted(lambda m: {"result": {"resultType": "input_required", "inputRequests": {"x": {"method": "sampling/createMessage"}}}}).call_tool("t")


def test_calls_side_by_side_all_learn_that_the_server_asks() -> None:
    together = threading.Barrier(2, timeout=5)

    def reply(message: dict[str, Any]) -> dict[str, Any]:
        if "io.modelcontextprotocol/clientCapabilities" not in message["params"]["_meta"]:
            together.wait()                                      # both are refused before either is sent again
            return {"error": {"code": client.MISSING_CAPABILITY, "message": "cannot ask"}}
        return {"result": {"content": []}}
    c, done = scripted(reply), []
    threads = [threading.Thread(target=lambda: done.append(c.call_tool("t"))) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert done == [{"content": []}] * 2


def test_the_headers_name_the_tool_safely() -> None:
    def headers(name: str) -> str:
        return _request_headers({"method": "tools/call", "params": {"name": name, "_meta": {client.PROTOCOL_KEY: "2026-07-28"}}})["Mcp-Name"]
    assert headers("send_message") == "send_message"
    assert headers("a\r\nX-Evil: 1") == "=?base64?YQ0KWC1FdmlsOiAx?=" and headers("é") == "=?base64?w6k=?="
    assert _request_headers({"method": "tools/call", "params": {"name": "send"}}) == {}
