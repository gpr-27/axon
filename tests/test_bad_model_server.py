"""The whole agent against a model server that misbehaves the way real ones do (tests/bad_model_server.py)."""
from __future__ import annotations

import email.utils
import json
import select
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from axon.agent.follow_up import announces_a_step
from axon.providers import net, transport
from axon.providers.anthropic import AnthropicProvider
from axon.providers.base import TextDelta, parse_tool_arguments
from axon.providers.openai_compat import OpenAICompatProvider, sanitize_openai_messages
from bad_model_server import DONE, BadModel, call, claude, data, delta, drop, status, stream, text, tool
from test_core_helpers import make_agent, make_settings

READ = {"path": "a.txt"}
LOST = "cut off by a connection problem"


@pytest.fixture
def play(workspace: Path, monkeypatch: Any) -> Any:
    """play(plans...) -> (result, server, retries, slept): one turn against a server that answers with the plans."""
    slept: list[float] = []
    servers: list[BadModel] = []
    monkeypatch.setattr(transport, "_sleep", slept.append)
    (workspace / "a.txt").write_text("hello file\n")

    def run(*plans: Any, claude_api: bool = False, prompt: str = "hi", **kw: Any) -> Any:
        slept.clear()
        server = BadModel(*plans)
        servers.append(server)
        kw = {"base_url": server.url, "model": "some-model", **kw}
        settings = make_settings(workspace, api_key="k", **kw)
        provider = (AnthropicProvider if claude_api else OpenAICompatProvider)(settings)
        events: list[Any] = []
        agent = make_agent(provider, workspace, events=events, **kw)
        result = agent.run_turn(prompt)
        run.agent, run.events = agent, events         # type: ignore[attr-defined]
        return result, server, [e.error for e in events if type(e).__name__ == "RetryEvent"], slept
    yield run
    for server in servers:
        server.close()


# ── the connection drops ──────────────────────────────────────────────────────

def test_an_answer_cut_half_way_goes_on_from_there(play: Any) -> None:
    result, server, retries, _ = play(stream(delta(content="The answer is "), cut=True), text("42."))
    assert (result.final_text, result.stop_reason) == ("The answer is 42.", "end_turn") and len(retries) == 1
    sent = server.bodies[1]["messages"]
    assert "The answer is" in str(sent[-2]) and LOST in str(sent[-1])


@pytest.mark.parametrize("claude_api", [False, True])
def test_a_reply_cut_before_any_text_is_asked_again_as_it_was(play: Any, claude_api: bool) -> None:
    cut = (claude({"type": "thinking", "thinking": "hm"}, cut_after=3) if claude_api
           else stream(delta(reasoning_content="hm"), delta(tool_calls=[call('{"path": "a.')]), cut=True))
    result, server, _, _ = play(cut, claude_api=claude_api)
    assert result.final_text == "All done." and result.tool_calls_count == 0
    assert server.bodies[0]["messages"] == server.bodies[1]["messages"]


def test_a_connection_that_always_drops_ends_with_the_text_kept(play: Any) -> None:
    result, server, _, _ = play(*[stream(delta(content=f"part{i} "), cut=True) for i in range(9)])
    assert result.stop_reason == "error" and len(server.bodies) == 4
    assert "part2" in str(play.agent.conversation.messages) and play.agent.last_failed_turn["resume"] is True


def test_no_network_is_waited_out_for_half_a_minute(play: Any, monkeypatch: Any) -> None:
    real, fails = socket.getaddrinfo, [6]

    def offline(*a: Any, **k: Any) -> Any:
        if fails[0]:
            fails[0] -= 1
            raise socket.gaierror(8, "nodename nor servname provided, or not known")
        return real(*a, **k)
    net.drop_idle(net.shared_client(httpx, "http://127.0.0.1"))
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    result, server, retries, _ = play()
    assert result.final_text == "All done." and len(server.bodies) == 1 and len(retries) == 6
    assert "is this computer online?" in retries[0]


# ── replies without words ─────────────────────────────────────────────────────

NOTHING = stream(delta(reasoning_content="hm"), delta("stop"), DONE)


def test_silence_is_asked_again_then_named_on_the_screen(play: Any) -> None:
    result, server, retries, _ = play(NOTHING, NOTHING, NOTHING)
    assert result.final_text.startswith("The model gave no answer") and len(retries) == 2
    assert "Your last reply was empty" in str(server.bodies[2]["messages"][-1]) and "was empty" not in str(play.agent.conversation.messages)
    assert result.final_text in [e.text for e in play.events if isinstance(e, TextDelta)]


@pytest.mark.parametrize("finish,words", [("length", "output limit"), ("content_filter", "safety filter"), ("SAFETY", "safety filter")])
def test_a_reply_without_words_says_why(play: Any, finish: str, words: str) -> None:
    result, *_ = play(*[stream(delta(finish), DONE)] * 4)
    assert result.final_text.count(words) == 1 and result.stop_reason in ("max_tokens", "refusal")


def test_a_tool_call_the_server_could_not_read_is_asked_for_again(play: Any) -> None:
    result, server, _, _ = play(stream(delta("function_call_filter: MALFORMED_FUNCTION_CALL"), DONE), tool(READ))
    assert result.tool_calls_count == 1 and "could not be read" in str(server.bodies[1]["messages"][-1])


def test_a_step_that_was_only_announced_is_asked_for_once(play: Any) -> None:
    result, server, _, _ = play(text("I'll read the file now."), tool(READ), text("It says hello."))
    assert (result.final_text, result.tool_calls_count) == ("It says hello.", 1)
    result, server, _, _ = play(text("Let me check the file:"), text("Let me check the file:"))
    assert len(server.bodies) == 2


@pytest.mark.parametrize("words,yes", [
    ("Sure! Let me look at the config file first:", True), ("Now I\u2019ll run the tests.", True), ("I'm going to update `a.py`.", True),
    ("Done. Let me know if you need more.", False), ("I'll add the tests if you like.", False), ("Shall I run it?", False),
    ("I'll read the file once you confirm.", False), ("I read the file. It says hello.", False), ("I will remember that.", False),
])
def test_what_counts_as_an_announced_step(words: str, yes: bool) -> None:
    assert announces_a_step(words) is yes


# ── tool calls ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    (json.dumps(json.dumps(READ)), READ), ("null", {}), ('{}{"path": "a.txt"}', READ), ('{"path": "a.txt"}' * 2, READ),
    ('```json\n{"path": "a.txt"}\n```', READ), ("{'path': 'a.txt', }", READ), ('{"t": "one\ntwo"}', {"t": "one\ntwo"}), ('[{"path": "a.txt"}]', READ),
])
def test_complete_arguments_in_odd_wrapping_are_read(raw: str, want: Any) -> None:
    assert parse_tool_arguments(raw) == (want, None)


@pytest.mark.parametrize("raw", ['{"path": "a.t', '{"command": "rm -rf build', '{"a": 1}{"a": 2}', "[1, 2]", '{"a": 1}{"b'])
def test_incomplete_or_unclear_arguments_stay_an_error(raw: str) -> None:
    assert parse_tool_arguments(raw)[1]


def test_calls_without_ids_and_with_repeated_ids_stay_apart(play: Any) -> None:
    two = stream(delta(tool_calls=[call('{"path": "a.txt"}', id=None)]), delta(tool_calls=[call('{"path": "b.txt"}', id=None)]), delta("tool_calls"), DONE)
    result, *_ = play(two, tool(READ, name="default_api.Read", id="call_0"), tool({"path": "."}, name="Ls", id="call_0"))
    ids = [c["id"] for m in play.agent.conversation.messages for c in m.get("tool_calls") or []]
    assert result.tool_calls_count == 4 and len(set(ids)) == 4
    assert [e.name for e in play.events if type(e).__name__ == "ToolExecutionResult"] == ["Read", "Read", "Read", "Ls"]


def test_a_broken_call_in_the_history_is_sent_in_a_form_every_server_takes() -> None:
    broken = {"id": "c1", "type": "function", "function": {"name": "functions.Read x", "arguments": '{"path": "a.'}}
    out = sanitize_openai_messages([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "", "tool_calls": [broken]},
                                    {"role": "tool", "tool_call_id": "c1", "content": "bad"}])
    fn = out[1]["tool_calls"][0]["function"]
    assert fn["name"] == "functions_Read_x" and isinstance(json.loads(fn["arguments"]), dict)


# ── what the text is wrapped in ───────────────────────────────────────────────

@pytest.mark.parametrize("parts,answer,thinking", [
    (["<thi", "nk>secret", " plan</th", "ink>\n\n", "The answer."], "The answer.", "secret plan"),
    (["<th", "ree"], "<three", ""), (["a <think> tag"], "a <think> tag", ""),
    ([[{"type": "thinking", "thinking": [{"type": "text", "text": "hm"}]}], [{"type": "text", "text": "Hi"}]], "Hi", "hm"),
    (["one\u2028two\u0085three"], "one\u2028two\u0085three", ""),
])
def test_text_and_thinking_are_told_apart(play: Any, parts: list[Any], answer: str, thinking: str) -> None:
    result, *_ = play(stream(*[delta(content=p) for p in parts], delta("stop"), DONE))
    assert result.final_text == answer
    assert (play.agent.conversation.messages[-1].get("reasoning_content") or "") == thinking


def test_a_gateway_without_native_tools_streams_its_text_and_hides_the_tags(play: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(OpenAICompatProvider, "_prompt_tools_mode", lambda self: True)
    result, *_ = play(stream(delta(content="Reading "), delta(content="it. <tool"), delta(content='_call>{"name": "Read", "arguments": {"path": "a.txt"}}'),
                             delta(content="</tool_call>"), delta("stop"), DONE))
    shown = [e.text for e in play.events if isinstance(e, TextDelta)]
    assert result.tool_calls_count == 1 and shown[0] == "Reading" and "".join(shown).startswith("Reading it.") and "<tool" not in "".join(shown)


# ── errors ────────────────────────────────────────────────────────────────────

def test_a_limit_is_waited_for_only_when_waiting_helps(play: Any) -> None:
    def refused(message: str, **more: Any) -> Any:
        return status(429, {"error": {"code": 429, "message": message, **more}})
    minute = refused("quota", details=[{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "21s"}])
    result, _, _, slept = play(minute)
    assert result.final_text == "All done." and slept == [21.0]
    day = refused("quota", details=[{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}])
    for plan, words in ((day, "daily quota"), (refused("no", code="insufficient_quota"), "daily quota"), (status(429, Retry_After="3600"), "60 minutes")):
        result, server, _, slept = play(plan)
        assert result.stop_reason == "error" and words in result.final_text and len(server.bodies) == 1 and not slept


@pytest.mark.parametrize("code,message,yes", [
    (400, "The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).", True),
    (400, "the request exceeds the available context size, try increasing it", True), (429, "Too many tokens per minute", False), (413, "", True),
    (400, "tools: too many functions", False),
])
def test_which_errors_mean_the_context_is_full(code: int, message: str, yes: bool) -> None:
    assert transport.is_context_overflow(code, message) is yes


def test_a_web_page_as_an_error_shows_its_title_only(play: Any) -> None:
    page = "<html><head><title>502 Bad Gateway</title></head><body><center>nginx</center></body></html>"
    result, *_ = play(*[status(502, page)] * 9)
    assert "502 Bad Gateway" in result.final_text and "<" not in result.final_text


# ── connections ───────────────────────────────────────────────────────────────

def test_an_address_that_never_answers_does_not_hold_up_the_next_one(monkeypatch: Any) -> None:
    server = BadModel()
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(0)
    fillers = []
    try:
        for _ in range(300):                    # until the backlog is full: further connections are not answered
            fillers.append(s := socket.socket())
            s.setblocking(False)
            s.connect_ex(silent.getsockname())
            if not select.select([], [s], [], 0.1)[1]:
                break
        else:
            pytest.skip("this system answers every connection")
        both = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", silent.getsockname()), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", server.port))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: both)
        t0 = time.monotonic()
        sock = net.dial("model.test", 1, 10)
        assert sock.getpeername()[1] == server.port and time.monotonic() - t0 < 3
        sock.close()
    finally:
        for s in (*fillers, silent):
            s.close()
        server.close()


def test_calls_share_a_connection_until_it_was_idle_for_long(play: Any, monkeypatch: Any) -> None:
    result, server, *_ = play(tool(READ), tool({"path": "."}, name="Ls"))
    assert len(server.bodies) == 3 and server.connections == 1
    monkeypatch.setattr(net, "_last_use", net._last_use - 3600)          # the Mac slept
    play.agent.run_turn("again")
    assert server.connections == 2


def test_a_model_on_this_computer_is_not_asked_through_a_proxy(play: Any, monkeypatch: Any) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setattr(net, "_shared", {})
    assert play()[0].final_text == "All done." and play(claude_api=True)[0].final_text == "All done."


def test_a_dropped_request_is_sent_again_at_once(play: Any) -> None:
    result, server, retries, slept = play(drop, stream(data({"error": {"code": 502, "message": "upstream"}})))
    assert result.final_text == "All done." and slept[0] == 0.0 and len(retries) == 2


@pytest.mark.parametrize("person,answer,asked,requests", [(True, "Wait", 1, 2), (True, "Stop here", 1, 1), (True, None, 1, 1), (False, "Wait", 0, 1)])
def test_a_long_limit_is_waited_for_only_when_the_person_says_so(play: Any, monkeypatch: Any, person: bool, answer: str | None,
                                                                asked: int, requests: int) -> None:
    from axon.agent import limit_wait
    from axon.agent.loop import Agent
    now, seen = [time.time()], []
    monkeypatch.setattr(limit_wait, "time", SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0], strftime=time.strftime, localtime=time.localtime))
    monkeypatch.setattr(limit_wait.interruptible, "sleep", lambda s: now.__setitem__(0, now[0] + 1800))        # the Mac slept through it
    monkeypatch.setattr(Agent, "person_present", person, raising=False)

    def ask(q: Any, i: int, n: int) -> Any:
        seen.append(q["question"])
        return [answer] if answer else None
    real = Agent.__init__

    def start(self: Any, *a: Any, **k: Any) -> None:
        real(self, *a, **k)
        tool = self.registry.get("AskUserQuestion")
        tool._ask, tool._interactive = ask, lambda: True
    monkeypatch.setattr(Agent, "__init__", start)
    result, server, _, _ = play(status(429, Retry_After="3600"))
    assert (len(seen), len(server.bodies)) == (asked, requests)
    assert (result.final_text == "All done.") is (requests == 2)
    assert not seen or "ends in 60 minutes" in seen[0]


def test_an_overloaded_server_a_date_to_wait_for_and_an_answer_without_done(play: Any) -> None:
    soon = email.utils.formatdate(time.time() + 8, usegmt=True)
    result, server, retries, slept = play(status(529), status(503, Retry_After=soon), stream(delta(content="Fine."), delta("stop")))
    assert result.final_text == "Fine." and len(server.bodies) == 3 and len(retries) == 2
    assert 5 <= slept[-1] <= 8.5


def test_the_thought_signature_of_a_call_goes_back_with_it(play: Any) -> None:
    signed = {"google": {"thought_signature": "sig-1"}}
    _, server, _, _ = play(tool(READ, extra_content=signed), model="gemini-3-pro")
    sent = next(m for m in server.bodies[1]["messages"] if m.get("tool_calls"))
    assert sent["tool_calls"][0]["extra_content"] == signed
