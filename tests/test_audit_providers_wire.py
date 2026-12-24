"""
Regressions from the provider wire audit (OpenAI-compatible streaming, the stream canceller, Anthropic usage):

* a transport error that cuts a stream before anything was shown is retried from a clean slate: a tool call whose
  name had arrived (no arguments yet) is not run after the retry, and hidden reasoning is not kept twice,
* parallel tool calls that all carry ``index: 0`` but different ids (Gemini's OpenAI endpoint) stay separate calls,
* an Esc that lands just as the response opens still closes that response,
* the tokens of a server-side compaction call keep their cache split on the final usage.
"""
from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from axon.config import Settings
from axon.providers import transport
from axon.providers.base import StreamCanceller, ThinkingBlock, ToolUseStart
from axon.providers.openai_compat import OpenAICompatProvider

SSE = {"content-type": "text/event-stream"}
BASH = [{"name": "Bash", "description": "run", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
READ = [{"name": "Read", "description": "read", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}}}]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "_sleep", lambda s: None)


def _sse(*chunks: dict, done: bool = True) -> bytes:
    out = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
    return out + (b"data: [DONE]\n\n" if done else b"")


class _CutStream(httpx.SyncByteStream):
    """Sends *data*, then the connection dies."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data
        raise httpx.ReadError("connection reset by peer")


def _provider(*responses: httpx.Response, base_url: str = "https://api.deepseek.com") -> tuple[OpenAICompatProvider, list]:
    queue = list(responses)
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return queue.pop(0)

    settings = Settings(base_url=base_url, api_key=SecretStr("sk-test-key"))
    return OpenAICompatProvider(settings, http_client=httpx.Client(transport=httpx.MockTransport(handler))), calls


def _run(prov: OpenAICompatProvider, **kw):
    params = dict(model="deepseek-chat", system=[], messages=[{"role": "user", "content": "hi"}], tools=[],
                  max_tokens=100, effort=None, thinking=False)
    params.update(kw)
    events = list(prov.stream(**params))
    return events, prov.finalize()


def _delta(**delta) -> dict:
    return {"choices": [{"index": 0, "delta": delta}]}


def _finish(reason: str, **delta) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}


def _call(index: int, call_id: str | None, name: str | None, arguments: str) -> dict:
    fn: dict = {"arguments": arguments}
    if name:
        fn["name"] = name
    tc: dict = {"index": index, "type": "function", "function": fn}
    if call_id:
        tc["id"] = call_id
    return tc


# ─── a cut stream is retried from a clean slate ─────────────────────────────

def test_transport_error_retry_forgets_a_tool_call_that_was_never_shown() -> None:
    cut = httpx.Response(200, headers=SSE, stream=_CutStream(_sse(_delta(tool_calls=[_call(0, "call_A", "Bash", "")]), done=False)))
    answer = httpx.Response(200, headers=SSE, content=_sse(_finish("stop", content="No tool needed.")))
    prov, calls = _provider(cut, answer)
    events, turn = _run(prov, tools=BASH)
    assert len(calls) == 2                                  # the cut attempt was retried
    assert not [e for e in events if isinstance(e, ToolUseStart)]
    assert turn.tool_uses == []                             # the retried answer holds no tool call
    assert turn.stop_reason == "end_turn"
    assert turn.text == "No tool needed."


def test_transport_error_retry_does_not_keep_hidden_reasoning_twice() -> None:
    cut = httpx.Response(200, headers=SSE, stream=_CutStream(_sse(_delta(reasoning_content="let me think. "), done=False)))
    answer = httpx.Response(200, headers=SSE, content=_sse(_delta(reasoning_content="let me think. "), _finish("stop", content="done")))
    prov, calls = _provider(cut, answer)
    _events, turn = _run(prov, thinking=False)
    assert len(calls) == 2
    assert [b.text for b in turn.blocks if isinstance(b, ThinkingBlock)] == ["let me think. "]


# ─── parallel calls that share index 0 ──────────────────────────────────────

def test_parallel_tool_calls_with_the_same_index_and_different_ids_stay_separate() -> None:
    body = _sse(_delta(role="assistant", tool_calls=[_call(0, "call_1", "Read", '{"path":"a.py"}')]),
                _delta(role="assistant", tool_calls=[_call(0, "call_2", "Read", '{"path":"b.py"}')]),
                _finish("tool_calls"))
    prov, _calls = _provider(httpx.Response(200, headers=SSE, content=body),
                             base_url="https://generativelanguage.googleapis.com/v1beta/openai")
    _events, turn = _run(prov, model="gemini-2.5-flash", tools=READ)
    assert [(t.id, t.name, t.input, t.parse_error) for t in turn.tool_uses] == [
        ("call_1", "Read", {"path": "a.py"}, None), ("call_2", "Read", {"path": "b.py"}, None)]


def test_same_index_calls_keep_their_later_argument_fragments_apart() -> None:
    # The second call reuses index 0; its id-less continuation belongs to it, and a fragment that names the
    # first call's id goes back to the first call.
    body = _sse(_delta(tool_calls=[_call(0, "call_1", "Read", '{"path":')]),
                _delta(tool_calls=[_call(0, "call_2", "Read", '{"path":')]),
                _delta(tool_calls=[_call(0, None, None, '"b.py"}')]),
                _delta(tool_calls=[_call(0, "call_1", None, '"a.py"}')]),
                _finish("tool_calls"))
    prov, _calls = _provider(httpx.Response(200, headers=SSE, content=body))
    _events, turn = _run(prov, tools=READ)
    assert [(t.id, t.input, t.parse_error) for t in turn.tool_uses] == [
        ("call_1", {"path": "a.py"}, None), ("call_2", {"path": "b.py"}, None)]


def test_standard_indexed_tool_call_deltas_still_assemble() -> None:
    # Guard for the usual wire shape: one index per call, the id (and name) resent on every fragment by some servers.
    body = _sse(_delta(tool_calls=[_call(0, "call_1", "Read", '{"pa')]),
                _delta(tool_calls=[_call(0, "call_1", "Read", 'th":"a.py"}')]),
                _delta(tool_calls=[_call(1, "call_2", "Read", "")]),
                _delta(tool_calls=[_call(1, None, None, '{"path":"b.py"}')]),
                _finish("tool_calls"))
    prov, _calls = _provider(httpx.Response(200, headers=SSE, content=body))
    _events, turn = _run(prov, tools=READ)
    assert [(t.id, t.name, t.input, t.parse_error) for t in turn.tool_uses] == [
        ("call_1", "Read", {"path": "a.py"}, None), ("call_2", "Read", {"path": "b.py"}, None)]


# ─── cancel landing as the response opens ───────────────────────────────────

def test_cancel_as_the_response_opens_still_closes_it() -> None:
    class Ctx:
        entered = exited = 0

        def __enter__(self):
            Ctx.entered += 1
            return object()

        def __exit__(self, *exc):
            Ctx.exited += 1

    canceller = StreamCanceller()
    canceller.begin()
    canceller.mark_waiting()
    canceller.cancel()               # Esc pressed while the request is on its way; the response then opens at once
    with pytest.raises(KeyboardInterrupt):
        with canceller.open_stream(Ctx):
            pytest.fail("the body must not run after a cancel")
    assert (Ctx.entered, Ctx.exited) == (1, 1)      # the opened response was closed, not left in the pool
    assert canceller._active == {}                  # and it is no longer registered as this thread's stream
    assert canceller.is_cancelled() is False        # the cancel was consumed by the KeyboardInterrupt


# ─── Anthropic: server-side compaction tokens keep their cache split ────────

def test_compaction_call_tokens_keep_their_cache_split_on_the_final_usage() -> None:
    import anthropic._base_client as bc
    from anthropic import DefaultHttpxClient

    from axon.providers.anthropic import AnthropicProvider

    hx = getattr(bc, "httpx2", None) or bc.httpx
    events = [
        {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                              "content": [], "stop_reason": None, "stop_sequence": None,
                                              "usage": {"input_tokens": 100, "output_tokens": 1, "cache_read_input_tokens": 0,
                                                        "cache_creation_input_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
        {"type": "content_block_stop", "index": 0},
        # usage.iterations arrives on message_delta only; the SDK's final message does not carry it.
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 3, "iterations": [
             {"type": "compaction", "input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 50},
             {"type": "message", "input_tokens": 100, "output_tokens": 3}]}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()

    def handler(request):
        return hx.Response(200, headers=SSE, content=body)

    prov = AnthropicProvider(Settings(base_url="https://api.anthropic.com", api_key=SecretStr("sk-ant-test")),
                             http_client=DefaultHttpxClient(transport=hx.MockTransport(handler)))
    list(prov.stream(model="claude-opus-5-5", system=[], messages=[{"role": "user", "content": "hi"}], tools=[],
                     max_tokens=1000, effort=None, thinking=False))
    usage = prov.finalize().usage
    assert (usage.input, usage.output) == (100 + 10 + 1000 + 50, 3 + 20)     # the summarizing call is billed too
    assert (usage.cache_read, usage.cache_write) == (1000, 50)               # ...at its cache rates, not as fresh input


# ─── Gemini thought signatures ──────────────────────────────────────────────

@pytest.mark.parametrize("sent,expected", [("sig-1", "sig-1"), (None, "skip_thought_signature_validator")])
def test_a_tool_call_goes_back_to_gemini_with_its_thought_signature(sent: str | None, expected: str) -> None:
    call = _call(0, "call_A", "Read", '{"path": "a"}')
    if sent:
        call["extra_content"] = {"google": {"thought_signature": sent}}
    first = httpx.Response(200, headers=SSE, content=_sse(_finish("tool_calls", tool_calls=[call])))
    second = httpx.Response(200, headers=SSE, content=_sse(_finish("stop", content="done")))
    prov, calls = _provider(first, second, base_url="https://generativelanguage.googleapis.com/v1beta/openai/")
    _, turn = _run(prov, model="gemini-3.8-flash", tools=READ)
    history = [{"role": "user", "content": "hi"}, turn.native, {"role": "tool", "tool_call_id": "call_A", "content": "x"}]
    _run(prov, model="gemini-3.8-flash", tools=READ, messages=history)
    sent_back = json.loads(calls[1].content)["messages"][-2]["tool_calls"][0]
    assert sent_back["extra_content"] == {"google": {"thought_signature": expected}}


def test_other_servers_never_get_the_signature_field() -> None:
    old = {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "Read", "arguments": "{}"},
                                                               "extra_content": {"google": {"thought_signature": "s"}}}]}
    prov, calls = _provider(httpx.Response(200, headers=SSE, content=_sse(_finish("stop", content="ok"))))
    _run(prov, messages=[{"role": "user", "content": "hi"}, old, {"role": "tool", "tool_call_id": "c", "content": "x"}])
    assert "extra_content" not in json.loads(calls[0].content)["messages"][-2]["tool_calls"][0]
