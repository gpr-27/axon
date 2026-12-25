"""
OpenAI-compatible provider (OpenAI, Azure OpenAI, Gemini, OpenRouter, xAI, Groq, Mistral, DeepSeek,
Together, Fireworks, Cerebras, Ollama, LM Studio, AgentRouter) over raw httpx streaming.

Speaks both Chat Completions (`/chat/completions`) and the Responses API (`/responses`, used for
gpt-6 class models or when `settings.wire_api == "responses"`).
"""
from __future__ import annotations

import json
import re
import threading
import uuid
from typing import Any, Iterator

try:
    import httpx
except ImportError:  # pragma: no cover - anthropic>=1 ships httpx2
    import httpx2 as httpx  # type: ignore[no-redef]

from axon.errors import ProviderError
from axon.providers.base import (
    BAD_CALL,
    plain_tool_name,
    StreamCanceller,
    refresh_http_pool,
    retry_event,
    AssistantTurn,
    Block,
    StopReason,
    StreamEvent,
    StreamState,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolArgsDelta,
    ToolResultBlock,
    ToolUseBlock,
    ToolUseComplete,
    ToolUseStart,
    TurnComplete,
    Usage,
    parse_tool_arguments,
)
from axon.providers.transport import (
    note_rate_limits,
    host_of,
    azure_chat_url,
    backoff_delay,
    chat_completions_url,
    classify_error,
    connection_error,
    default_headers,
    extract_error_detail,
    is_agentrouter,
    is_azure,
    is_official_openai,
    is_retryable_exception,
    max_retries_for,
    openai_reasoning_effort,
    parse_retry_after,
    request_timeout_for,
    responses_url,
    retry_budget,
    should_retry_status,
)
from axon.providers import net, prompt_tools
from axon.providers import toolflow as _toolflow
from axon.providers import transport as _transport

# Message fields that strict OpenAI-compatible servers reject (Groq, Mistral, OpenAI, ...).
_NON_STANDARD_MESSAGE_KEYS = ("reasoning_content", "reasoning", "reasoning_details")

# Thinking-mode APIs that require `reasoning_content` on every assistant message carrying tool_calls
# (DeepSeek: "The `reasoning_content` in the thinking mode must be passed back to the API"). The model
# sometimes emits a tool call with no reasoning at all; an empty string counts as missing, so such
# turns are replayed with this placeholder instead.
REASONING_PLACEHOLDER = "(no reasoning)"
_PASSBACK_MODEL_PREFIXES = ("deepseek-v4", "deepseek-v3.2", "deepseek-reasoner")


def needs_reasoning_passback(model: str, messages: list[dict[str, Any]]) -> bool:
    """True when tool-call turns must carry reasoning_content: a known thinking-mode model family, or a
    conversation that already round-trips reasoning_content (the endpoint returned it, we send it back)."""
    if _bare(model).startswith(_PASSBACK_MODEL_PREFIXES):
        return True
    return any(isinstance(m, dict) and m.get("role") == "assistant" and m.get("reasoning_content") for m in messages)


def _with_reasoning(m: dict[str, Any]) -> dict[str, Any]:
    """*m* with a non-empty reasoning_content when it is an assistant tool_calls message (copy if changed)."""
    if m.get("role") != "assistant" or not m.get("tool_calls"):
        return m
    rc = m.get("reasoning_content")
    if isinstance(rc, str) and rc.strip():
        return m
    return {**m, "reasoning_content": REASONING_PLACEHOLDER}


def _copy_content(c: Any) -> Any:
    return [dict(b) if isinstance(b, dict) else b for b in c] if isinstance(c, list) else c


def _strip_cache_control(content: Any) -> Any:
    if isinstance(content, list):
        return [{k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b for b in content]
    return content


_BAD_NAME_CHARS = re.compile(r"[^a-zA-Z0-9_-]")


def _valid_call(tc: Any) -> Any:
    """A tool call as every server takes it back: a plain name, and arguments that are a JSON object. A call that was
    broken when a model wrote it would otherwise be refused with each later request."""
    fn = tc.get("function") if isinstance(tc, dict) else None
    if not isinstance(fn, dict):
        return tc
    name, args = str(fn.get("name") or ""), fn.get("arguments")
    good_name = _BAD_NAME_CHARS.sub("_", name)[:64] or "unknown_tool"
    good_args = args if _is_json_object(args) else json.dumps(parse_tool_arguments(args)[0], ensure_ascii=False)
    if good_name == name and good_args is args:
        return tc
    return {**tc, "function": {**fn, "name": good_name, "arguments": good_args}}


def _is_json_object(text: Any) -> bool:
    try:
        return isinstance(text, str) and isinstance(json.loads(text), dict)
    except ValueError:
        return False


def sanitize_openai_messages(messages: list[dict[str, Any]], *, strict: bool = False,
                             reasoning_passback: bool = False, tool_images: bool = False) -> list[dict[str, Any]]:
    """
    Normalize a mixed Anthropic/OpenAI conversation into valid OpenAI chat messages:
    1. Unpack accidental nested message dicts; content is never None.
    2. Assistant block lists -> text + tool_calls (thinking blocks dropped).
    3. User tool_result blocks -> role="tool" messages; image blocks -> image_url parts.
    4. Every assistant tool_calls message is followed by one tool message per id (synthesized if missing).
    5. Orphaned tool messages and empty assistant turns are dropped; consecutive user turns are merged.
    6. strict=True strips non-standard fields (reasoning_content, cache_control) for picky servers.
    8. A tool result's ``images`` (file references) become a user message with image_url parts right
       after its tool messages when tool_images=True (Chat Completions tool messages are text only);
       otherwise they are dropped and the tool's text stands alone. The key never reaches the wire.
    7. reasoning_passback=True (ignored when strict) gives every assistant tool_calls message a
       non-empty reasoning_content, as thinking-mode APIs (DeepSeek) reject the request otherwise.
    Input messages are never mutated.
    """
    if not messages:
        return []

    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        m = dict(msg)
        m.pop("axon_skills", None)          # Axon's own note on a /skill message
        if isinstance(m.get("content"), dict) and "role" in m["content"]:
            m = dict(m["content"])
        elif isinstance(m.get("content"), dict):
            m["content"] = json.dumps(m["content"])
        if m.get("content") is None:
            m["content"] = ""
        m["content"] = _copy_content(m["content"])
        role = m.get("role")

        if role == "assistant" and isinstance(m.get("content"), list):
            t_calls: list[dict[str, Any]] = list(m.get("tool_calls") or [])
            t_texts: list[str] = []
            for b in m["content"]:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    inp = b.get("input", {})
                    t_calls.append({
                        "id": b.get("id", ""),
                        "type": "function",
                        "function": {"name": b.get("name", ""), "arguments": inp if isinstance(inp, str) else json.dumps(inp)},
                    })
                elif b.get("type") == "text":
                    t_texts.append(b.get("text", ""))
            m["content"] = "\n".join(t for t in t_texts if t)
            if t_calls:
                m["tool_calls"] = t_calls

        if role == "user" and isinstance(m.get("content"), list):
            has_tool_res = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
            if has_tool_res:
                user_texts: list[str] = []
                for b in m["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        raw_c = b.get("content", "")
                        if isinstance(raw_c, list):
                            parts = [x.get("text", "") for x in raw_c if isinstance(x, dict) and x.get("type") == "text"]
                            c_str = "\n".join(parts) if parts else json.dumps(raw_c)
                        else:
                            c_str = raw_c if isinstance(raw_c, str) else json.dumps(raw_c)
                        if b.get("is_error") and not c_str.startswith("Error"):
                            c_str = f"Error: {c_str}"
                        tool_msg: dict[str, Any] = {"role": "tool", "tool_call_id": b.get("tool_use_id", ""), "content": c_str}
                        if b.get("images"):
                            tool_msg["images"] = b["images"]
                        cleaned.append(tool_msg)
                    elif isinstance(b, dict) and b.get("type") == "text":
                        user_texts.append(b.get("text", ""))
                if user_texts:
                    cleaned.append({"role": "user", "content": "\n".join(user_texts)})
                continue
            converted: list[dict[str, Any]] = []
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "image":
                    src = b.get("source", {}) or {}
                    if src.get("type") == "url" and src.get("url"):
                        url = src["url"]
                    else:
                        url = f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}"
                    converted.append({"type": "image_url", "image_url": {"url": url}})
                elif isinstance(b, dict):
                    converted.append(dict(b))
            m["content"] = converted

        if role == "assistant" and m.get("tool_calls"):
            m["tool_calls"] = [_valid_call(tc) for tc in m["tool_calls"]]
        if strict:
            for k in _NON_STANDARD_MESSAGE_KEYS:
                m.pop(k, None)
            m["content"] = _strip_cache_control(m.get("content"))
        elif reasoning_passback:
            m = _with_reasoning(m)
        cleaned.append(m)

    sanitized: list[dict[str, Any]] = []
    i = 0
    while i < len(cleaned):
        m = cleaned[i]
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            expected_ids = [tc["id"] for tc in m["tool_calls"] if isinstance(tc, dict) and tc.get("id")]
            sanitized.append(m)
            i += 1
            found_ids: set[str] = set()
            picture_refs: list[Any] = []
            while i < len(cleaned) and cleaned[i].get("role") == "tool":
                tm = cleaned[i]
                tid = tm.get("tool_call_id")
                if tid in expected_ids and tid not in found_ids:
                    if "images" in tm:
                        tm = dict(tm)
                        picture_refs.extend(tm.pop("images") or [])
                    sanitized.append(tm)
                    found_ids.add(tid)
                i += 1
            for tid in expected_ids:
                if tid not in found_ids:
                    sanitized.append({"role": "tool", "tool_call_id": tid, "content": "[Tool execution completed or interrupted]"})
            if tool_images and picture_refs:
                from axon.providers.base import load_image_refs
                parts: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": f"data:{mt};base64,{b64}"}}
                                               for mt, b64 in load_image_refs(picture_refs) if mt.startswith("image/")]   # a PDF read earlier on Claude stays as its text note
                if parts:
                    sanitized.append({"role": "user", "content": [{"type": "text", "text": "Image(s) returned by the tool call(s) above:"}, *parts]})
        elif role == "tool":
            i += 1  # orphaned tool message
        elif role == "assistant" and not m.get("content") and not m.get("tool_calls"):
            i += 1  # empty assistant turn -> upstream invalid_request_error
        elif role == "user" and sanitized and sanitized[-1].get("role") == "user":
            prev = sanitized[-1]
            prev_c, curr_c = prev.get("content", ""), m.get("content", "")
            if isinstance(prev_c, str) and isinstance(curr_c, str):
                prev["content"] = f"{prev_c}\n\n{curr_c}".strip()
            else:
                as_list = lambda c: c if isinstance(c, list) else ([{"type": "text", "text": c}] if c else [])  # noqa: E731
                prev["content"] = list(as_list(prev_c)) + list(as_list(curr_c))
            i += 1
        else:
            sanitized.append(m)
            i += 1
    return sanitized


def pass_thought_signatures(messages: list[dict[str, Any]], *, gemini: bool, signed: bool) -> list[dict[str, Any]]:
    """Gemini rejects a tool call sent back without the thought signature it came with (HTTP 400). Calls it did not
    make itself (another model, an older session) get Google's documented placeholder on the first call of the message.
    Other servers never see the field: strict ones refuse unknown keys."""
    out: list[dict[str, Any]] = []
    for m in messages:
        calls = m.get("tool_calls") if m.get("role") == "assistant" else None
        if calls:
            if not gemini:
                calls = [{k: v for k, v in c.items() if k != "extra_content"} for c in calls]
            elif signed and not (calls[0].get("extra_content") or {}).get("google", {}).get("thought_signature"):
                calls = [{**calls[0], "extra_content": {"google": {"thought_signature": "skip_thought_signature_validator"}}}, *calls[1:]]
            m = {**m, "tool_calls": calls}
        out.append(m)
    return out


def normalize_tools_for_chat(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Accept OpenAI function tools or Anthropic {name, input_schema} tools; return OpenAI format."""
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = dict(t["function"])
        elif "name" in t:
            fn = {"name": t["name"], "description": t.get("description", ""), "parameters": t.get("input_schema") or t.get("parameters") or {}}
        else:
            continue
        params = dict(fn.get("parameters") or {})
        params.setdefault("type", "object")
        if params.get("properties") is None:
            params["properties"] = {}
        fn["parameters"] = params
        out.append({"type": "function", "function": fn})
    return out


def chat_tools_to_responses(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in normalize_tools_for_chat(tools):
        fn = t["function"]
        out.append({"type": "function", "name": fn.get("name", ""), "description": fn.get("description", ""), "parameters": fn.get("parameters", {})})
    return out


def chat_messages_to_responses_input(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Convert sanitized chat messages into (instructions, Responses API input items)."""
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content", "")
        if role in ("system", "developer"):
            instructions.append(content if isinstance(content, str) else " ".join(b.get("text", "") for b in content if isinstance(b, dict)))
        elif role == "user":
            if isinstance(content, str):
                items.append({"role": "user", "content": content})
            else:
                parts: list[dict[str, Any]] = []
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text":
                        parts.append({"type": "input_text", "text": b.get("text", "")})
                    elif b.get("type") == "image_url":
                        iu = b.get("image_url")
                        parts.append({"type": "input_image", "image_url": iu.get("url", "") if isinstance(iu, dict) else str(iu)})
                items.append({"role": "user", "content": parts})
        elif role == "assistant":
            text = content if isinstance(content, str) else ""
            if text:
                items.append({"role": "assistant", "content": text})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                items.append({"type": "function_call", "call_id": tc.get("id", ""), "name": fn.get("name", ""), "arguments": fn.get("arguments", "") or "{}"})
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": m.get("tool_call_id", ""), "output": content if isinstance(content, str) else json.dumps(content)})
    return "\n\n".join(i for i in instructions if i), items


_REASONING_PREFIXES = ("o1", "o3", "o4", "gpt-5", "gpt-6", "gemini-2.5", "gemini-3", "grok-3-mini", "gpt-oss", "openai/gpt-oss")


def _bare(model: str) -> str:
    return model.lower().rsplit("/", 1)[-1]


def is_reasoning_model(model: str) -> bool:
    m = _bare(model)
    return m.startswith(_REASONING_PREFIXES) or "astra" in m


def _lines(resp: Any) -> Iterator[Any]:
    """The lines of a streamed body, split at line feeds only. httpx also splits at U+2028, U+0085 and other characters
    a model may write inside a JSON string, which tore such an event apart and lost its text."""
    if not isinstance(resp, httpx.Response):
        yield from resp.iter_lines()
        return
    rest = b""
    chunks = resp.iter_bytes()
    for chunk in chunks:
        *lines, rest = (rest + chunk).split(b"\n")
        for line in lines:
            line = line.rstrip(b"\r")
            if line == b"data: [DONE]":
                net.finish(resp, chunks)
            yield line
    if rest:
        yield rest


class _ToolAcc:
    __slots__ = ("id", "item_id", "name", "arguments", "started", "extra")

    def __init__(self, id: str = "", name: str = "", item_id: str = "") -> None:
        self.id = id
        self.item_id = item_id
        self.name = name
        self.arguments = ""
        self.started = False
        self.extra: dict[str, Any] | None = None     # the call's ``extra_content``: Gemini's thought signature


class _Outcome:
    """Result of one HTTP attempt (kept outside `with` so mocked context managers can't swallow it)."""
    __slots__ = ("status", "text", "headers", "events_yielded", "stream_error", "transport_exc", "complete")

    def __init__(self) -> None:
        self.status: int | None = None
        self.text = ""
        self.headers: Any = None
        self.events_yielded = False
        self.stream_error: Any = None
        self.transport_exc: BaseException | None = None
        self.complete = False   # the stream reached its own end ([DONE], a finish_reason or a completed response)


CHARS_PER_TOKEN = 3.7


def _usage_is_empty(usage: Usage) -> bool:
    return not (usage.input or usage.output or usage.cache_read or usage.cache_write)


def _estimate_usage(sent_messages: list[dict[str, Any]], turn: AssistantTurn) -> Usage:
    """Token counts for gateways that stream no usage: about one token per 3.7 characters.

    Only used when the endpoint reported nothing, so real numbers always win."""
    sent_text = json.dumps(sent_messages, ensure_ascii=False, default=str)
    received_text = turn.text + turn.thinking
    if turn.tool_uses:
        received_text += json.dumps([tu.input for tu in turn.tool_uses], default=str)
    if not received_text.strip():
        return turn.usage
    return Usage(
        input=max(1, int(len(sent_text) / CHARS_PER_TOKEN)),
        output=max(1, int(len(received_text) / CHARS_PER_TOKEN)),
    )


class OpenAICompatProvider:
    name: str = "openai_compat"

    def __init__(self, settings: Any, *, model_prefix: str = "", preset: Any = None, http_client: Any = None,
                 aliases: dict[str, str] | None = None) -> None:
        self.settings = settings
        self._model_prefix = model_prefix or ""
        self._aliases = dict(aliases or {})
        if preset is None:
            try:
                from axon.providers.catalog import find_preset_by_url
                preset = find_preset_by_url(settings.base_url)
            except Exception:
                preset = None
        self._preset = preset
        self._client = http_client
        base = str(settings.base_url)
        self._azure = is_azure(base) or getattr(preset, "id", None) == "azure"
        self._url = chat_completions_url(base)
        self._responses_url = responses_url(base)
        self._local = threading.local()
        # Request features this endpoint rejected (per model), learned so we stop re-sending them.
        self._rejected_features: dict[str, set[str]] = {}
        self._rejected_lock = threading.Lock()
        self._canceller = StreamCanceller()

    def cancel(self, thread_ident: int | None = None) -> bool:
        """Abort the in-flight stream (of *thread_ident*, default all) from another thread."""
        return self._canceller.cancel(thread_ident)

    def refresh_client(self) -> None:
        """Evict every pooled HTTP connection (of the client all providers share: only the ones nobody uses now)."""
        if self._client is not None:
            refresh_http_pool(self._client)
        else:
            net.drop_idle(net.shared_client(httpx, str(self.settings.base_url)))

    # ── helpers ──────────────────────────────────────────────────────────
    @property
    def _last_turn(self) -> AssistantTurn | None:  # backwards-compatible accessor
        st = getattr(self._local, "state", None)
        return st.turn if st else None

    def _wire_model(self, model: str) -> str:
        """Model id as sent on the wire: alias resolved, "[1m]" suffix and route prefix stripped."""
        m = self._aliases.get(model, model)
        if m.lower().endswith("[1m]"):
            m = m[:-4]
        if self._model_prefix and m.startswith(self._model_prefix):
            m = m[len(self._model_prefix):]
        return m

    def endpoint_label(self) -> str:
        """Human label for messages: preset name, else the endpoint host ("api.example.com")."""
        name = getattr(self._preset, "name", None)
        if name:
            return str(name)
        try:
            from urllib.parse import urlparse
            host = urlparse(str(self.settings.base_url)).netloc
        except Exception:
            host = ""
        return host or self.name

    def _api_key(self) -> str:
        key = getattr(self.settings, "api_key", None)
        val = key.get_secret_value() if hasattr(key, "get_secret_value") else str(key or "")
        return "" if (val or "").strip().lower() in ("", "local", "none", "null") else val.strip()

    def _headers(self) -> dict[str, str]:
        headers = default_headers(str(self.settings.base_url))
        key = self._api_key()
        style = getattr(self._preset, "auth_style", "bearer") if self._preset else "bearer"
        if self._azure:
            style = "api-key"
        if key:
            if style == "api-key":
                headers["api-key"] = key
            else:
                headers["authorization"] = f"Bearer {key}"
        if self._preset is not None and self._preset.id == "openrouter":
            headers.setdefault("http-referer", "https://github.com/axon-terminal")
            headers.setdefault("x-title", "Axon")
        from axon.features.otel import propagation_headers   # {} unless telemetry.propagate is on and this is the user's own endpoint
        headers.update(propagation_headers(self.settings))
        return headers

    def _prompt_tools_mode(self) -> bool:
        """True for an endpoint that drops the ``tools`` field: tools are described in the prompt instead."""
        return not bool(getattr(self._preset, "native_tools", True))

    def _strict(self) -> bool:
        return bool(getattr(self._preset, "strict_messages", False)) or self._azure

    def _rejected(self, model: str) -> set[str]:
        with self._rejected_lock:
            return set(self._rejected_features.get(model, set()))

    def _learn(self, model: str, feature: str) -> None:
        with self._rejected_lock:
            self._rejected_features.setdefault(model, set()).add(feature)

    def _uses_max_completion_tokens(self) -> bool:
        return self._azure or is_official_openai(self.settings.base_url)

    def _chat_url_for(self, wire_model: str) -> str:
        if self._azure:
            import os
            ver = getattr(self.settings, "azure_api_version", None) or os.environ.get("AZURE_OPENAI_API_VERSION") or getattr(self._preset, "api_version", None)
            deployment = os.environ.get("AZURE_OPENAI_DEPLOYMENT") or wire_model
            return azure_chat_url(str(self.settings.base_url), deployment, ver)
        return self._url

    def _open(self, url: str, body: dict[str, Any]) -> Any:
        timeout = request_timeout_for(self.settings)
        t = (min(10.0, timeout), timeout, timeout, timeout)    # connect, read, write, pool: any httpx takes a tuple
        client = self._client if self._client is not None else net.shared_client(httpx, url)
        return client.stream("POST", url, headers=self._headers(), json=body, timeout=t)

    # ── request bodies ───────────────────────────────────────────────────
    def _clamp_tokens(self, model: str, max_tokens: int) -> int:
        try:
            from axon.providers.registry import known_max_output
            cap = known_max_output(model)
        except Exception:
            cap = None
        return max(1, min(int(max_tokens), cap)) if cap else max(1, int(max_tokens))

    def _chat_body(self, model: str, wire_model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], max_tokens: int, effort: str | None) -> dict[str, Any]:
        rejected = self._rejected(model)
        gemini = "gemini" in wire_model.lower() or host_of(self._chat_url_for(wire_model)).endswith("googleapis.com")
        body: dict[str, Any] = {"model": wire_model, "messages": pass_thought_signatures(messages, gemini=gemini, signed=not re.search(r"gemini-[12]\b", wire_model.lower())), "stream": True}
        if "stream_options" not in rejected and getattr(self._preset, "id", None) != "mistral":
            body["stream_options"] = {"include_usage": True}
        limit = self._clamp_tokens(model, max_tokens)
        use_mct = (self._uses_max_completion_tokens() or "use_max_completion_tokens" in rejected) and "use_max_tokens" not in rejected
        body["max_completion_tokens" if use_mct else "max_tokens"] = limit
        if tools:
            body["tools"] = normalize_tools_for_chat(tools)
            _toolflow.apply_openai(body, rejected, str(self.settings.base_url or ""))   # parallel_tool_calls: false when asked
        reasoning = openai_reasoning_effort(effort)
        if reasoning and is_reasoning_model(model) and "reasoning" not in rejected:
            bare = _bare(model)
            ar_restricted = is_agentrouter(self.settings.base_url) and bare.startswith(("gpt-5", "gpt-6")) or "gpt-6" in bare or "astra" in bare
            if not (tools and ar_restricted):
                if bare.startswith("grok-3-mini") and reasoning == "medium":
                    reasoning = "low"
                body["reasoning_effort"] = reasoning
        return body

    def _responses_body(self, wire_model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]], max_tokens: int, effort: str | None, model: str) -> dict[str, Any]:
        instructions, items = chat_messages_to_responses_input(messages)
        body: dict[str, Any] = {
            "model": wire_model,
            "input": items,
            "stream": True,
            "store": False,
            "max_output_tokens": self._clamp_tokens(model, max_tokens),
        }
        if instructions:
            body["instructions"] = instructions
        reasoning = openai_reasoning_effort(effort)
        if reasoning and "reasoning" not in self._rejected(model):
            body["reasoning"] = {"effort": reasoning}
        if tools:
            body["tools"] = chat_tools_to_responses(tools)
        return body

    def _wants_responses(self, model: str) -> bool:
        if self._azure:
            return False
        wire = getattr(self.settings, "wire_api", None) or getattr(self.settings, "api_format", None)
        if wire == "responses":
            return True
        if wire == "chat":
            return False
        if "use_chat" in self._rejected(model):
            return False
        return "gpt-6" in _bare(model)

    # ── streaming ────────────────────────────────────────────────────────
    def stream(
        self,
        *,
        model: str,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        effort: str | None = None,
        thinking: bool = True,
    ) -> Iterator[StreamEvent]:
        state = StreamState()
        self._local.state = state
        self._canceller.begin()
        wire_model = self._wire_model(model)
        model = wire_model  # capability checks use the concrete id

        system_text = "\n\n".join(b.get("text", "") for b in system if isinstance(b, dict) and b.get("text"))
        raw_messages: list[dict[str, Any]] = []
        if system_text:
            raw_messages.append({"role": "system", "content": system_text})
        raw_messages.extend(messages)
        strict = self._strict()
        passback = not strict and ("reasoning_passback" in self._rejected(model) or needs_reasoning_passback(model, messages))
        chat_messages = sanitize_openai_messages(raw_messages, strict=strict, reasoning_passback=passback,
                                                 tool_images=self.supports("tool_images") and not self._prompt_tools_mode())

        prompt_mode = self._prompt_tools_mode() and bool(tools)
        if prompt_mode:
            chat_messages = prompt_tools.messages_for_wire(chat_messages, normalize_tools_for_chat(tools))
            tools = []  # nothing is sent in the `tools` field

        try:     # Ollama cuts a prompt longer than its context window without telling anyone: say so
            from axon.providers import ollama_ctx
            est = int((len(json.dumps(chat_messages, default=str)) + len(json.dumps(tools, default=str))) / 3.6)
            self._local.est_tokens = est
            ollama_ctx.check_once(str(self.settings.base_url), wire_model, est)
        except Exception:
            self._local.est_tokens = None

        use_responses = self._wants_responses(model) and not prompt_mode
        tried: set[str] = set()
        images_stripped = False

        try:
            while True:
                if use_responses:
                    url = self._responses_url
                    body = self._responses_body(wire_model, chat_messages, tools, max_tokens, effort, model)
                else:
                    url = self._chat_url_for(wire_model)
                    body = self._chat_body(model, wire_model, chat_messages, tools, max_tokens, effort)
                for feature in tried:
                    if feature == "no_reasoning":
                        body.pop("reasoning", None)
                        body.pop("reasoning_effort", None)
                    elif feature == "no_stream_options":
                        body.pop("stream_options", None)
                    elif feature == "no_parallel_flag":
                        body.pop("parallel_tool_calls", None)

                acc: dict[int, _ToolAcc] = {}
                shown = prompt_tools.Shown()
                stop: list[StopReason] = ["end_turn"]
                outcome = _Outcome()
                events = self._attempt_with_retries(url, body, outcome, state, acc, stop, thinking, responses=use_responses)
                for event in events:
                    if prompt_mode and isinstance(event, TextDelta):
                        event = TextDelta(text=shown.feed(event.text))     # raw <tool_call> tags must never show
                        if not event.text:
                            continue
                    yield event

                if outcome.status is not None and 200 <= outcome.status < 300 and outcome.stream_error is None and outcome.transport_exc is None:
                    break
                if outcome.events_yielded or outcome.stream_error is not None:
                    detail = outcome.stream_error if outcome.stream_error is not None else outcome.transport_exc
                    if isinstance(detail, BaseException):
                        raise connection_error(detail, str(self.settings.base_url))
                    raise classify_error(status=_status_of_stream_error(detail), body=detail, base_url=str(self.settings.base_url), model=model, url=url)
                if outcome.transport_exc is not None:
                    raise outcome.transport_exc

                err = (outcome.text or "").lower()
                status = outcome.status or 0
                reasoning_sent = "reasoning" in body or "reasoning_effort" in body
                # Recovery ladder: each adjustment is tried once, then remembered for this host/model.
                if not passback and not strict and "reasoning_content" in err and ("passed back" in err or "missing" in err):
                    passback = True  # thinking-mode API wants reasoning_content on tool-call turns
                    self._learn(model, "reasoning_passback")
                    chat_messages = [_with_reasoning(m) for m in chat_messages]
                    continue
                if reasoning_sent and "no_reasoning" not in tried and (
                    "reasoning_effort" in err or "reasoning" in err and "not supported" in err
                    or "does not support thinking" in err or "does not support reasoning" in err
                    or ("thinking" in err and status == 400)
                ):
                    if (not use_responses and "reasoning_effort" in err and "tool" in err and self._responses_url != url
                            and not self._azure and "use_chat" not in tried):
                        use_responses = True
                        continue
                    tried.add("no_reasoning")
                    self._learn(model, "reasoning")
                    continue
                if status == 404 and use_responses and "use_chat" not in tried:
                    tried.add("use_chat")
                    self._learn(model, "use_chat")
                    use_responses = False
                    continue
                if not use_responses and "stream_options" in body and ("stream_options" in err or "extra_forbidden" in err or "extra inputs" in err) and "no_stream_options" not in tried:
                    tried.add("no_stream_options")
                    self._learn(model, "stream_options")
                    continue
                if not use_responses and "max_tokens" in body and "max_completion_tokens" in err and "mct" not in tried:
                    tried.add("mct")
                    self._learn(model, "use_max_completion_tokens")
                    continue
                if not use_responses and "max_completion_tokens" in body and "max_completion_tokens" in err and "unsupported" in err and "mt" not in tried:
                    tried.add("mt")
                    self._learn(model, "use_max_tokens")
                    continue
                if "parallel_tool_calls" in body and "no_parallel_flag" not in tried and _toolflow.rejected_openai(status, err):
                    tried.add("no_parallel_flag")      # this host does not know the field: strip it and retry once
                    self._learn(model, "parallel_tool_calls")
                    continue
                if "cache_control" in err and "no_cache_control" not in tried:
                    tried.add("no_cache_control")
                    chat_messages = [{**m, "content": _strip_cache_control(m.get("content"))} for m in chat_messages]
                    continue
                if not images_stripped and ("does not support image" in err or "invalid_image" in err or "image input" in err and "not" in err):
                    images_stripped = True
                    chat_messages = _strip_images(chat_messages)
                    continue
                raise classify_error(status=outcome.status, body=outcome.text, headers=outcome.headers, base_url=str(self.settings.base_url), model=model, url=url)

            if prompt_mode:
                turn = self._assemble_prompt_tools(state, stop[0])
                yield from self._prompt_tool_events(turn, shown.text)
            else:
                turn = self._assemble(state, acc, stop[0])
            if _usage_is_empty(turn.usage):
                turn.usage = _estimate_usage(chat_messages, turn)
            for tu in turn.tool_uses:
                yield ToolUseComplete(id=tu.id)
            _kept_ids = {tu.id for tu in turn.tool_uses}
            for _a in acc.values():        # a call cut off mid-arguments is dropped (never run): close its live row too
                if _a.started and _a.id and _a.id not in _kept_ids:
                    yield ToolUseComplete(id=_a.id)
            turn.model = wire_model
            state.turn = turn
            yield TurnComplete(stop_reason=turn.stop_reason, usage=turn.usage)
        except ProviderError:
            raise
        except Exception as e:
            if is_retryable_exception(e):
                raise connection_error(e, str(self.settings.base_url)) from e
            raise classify_error(status=getattr(e, "status_code", None), base_url=str(self.settings.base_url), model=model, url=self._url, exc=e) from e

    def _attempt_with_retries(self, url: str, body: dict[str, Any], outcome: _Outcome, state: StreamState,
                              acc: dict[int, _ToolAcc], stop: list[StopReason], thinking: bool, *, responses: bool) -> Iterator[StreamEvent]:
        retries = max_retries_for(self.settings)
        base_url = str(self.settings.base_url)
        attempt = -1
        self._local.used_ids = {str(tc.get("id")) for m in body.get("messages") or [] for tc in m.get("tool_calls") or []}
        while attempt < retries:
            attempt += 1
            outcome.status = None
            outcome.transport_exc = None
            outcome.complete = False   # an end marker seen by a failed attempt says nothing about this one
            delay: float | None = None
            reason = ""
            try:
                self._canceller.check()
                with self._canceller.open_stream(lambda: self._open(url, body)) as resp:
                    status = int(getattr(resp, "status_code", 0) or 0)
                    outcome.status = status
                    outcome.headers = getattr(resp, "headers", None)
                    note_rate_limits(outcome.headers, self.name)
                    if 200 <= status < 300:
                        parser = self._parse_responses if responses else self._parse_chat
                        for ev in parser(resp, state, acc, stop, thinking, outcome):
                            outcome.events_yielded = True
                            yield ev
                        if outcome.stream_error is None and not outcome.complete:
                            # The connection ended without the model's own end marker: a cut stream, not an answer.
                            if not outcome.events_yielded:
                                _reset_stream(state, acc, stop)
                            extra = ""
                            try:
                                from axon.providers import ollama_ctx
                                extra = ollama_ctx.hint(base_url, str(body.get("model") or ""), getattr(self._local, "est_tokens", None))
                            except Exception:
                                extra = ""
                            raise httpx.RemoteProtocolError("the stream ended before the model finished its reply" + extra)
                        if outcome.stream_error is not None and not outcome.events_yielded:
                            # An error sent in place of the first chunk (OpenRouter / gateways answer 200, then
                            # `{"error": {"code": 502}}`): nothing was shown yet, so it is retried like a 5xx.
                            err_status = _status_of_stream_error(outcome.stream_error)
                            budget = retry_budget(retries, err_status, outcome.stream_error, base_url)
                            if err_status is not None and attempt < budget and should_retry_status(
                                    err_status, outcome.stream_error, attempt, base_url) and _transport.worth_waiting(
                                    err_status, None, outcome.stream_error):
                                retries = budget
                                detail = extract_error_detail(outcome.stream_error)
                                delay = backoff_delay(min(attempt, 4), parse_retry_after(None, outcome.stream_error))
                                outcome.stream_error = None
                                _reset_stream(state, acc, stop)
                                reason = f"HTTP {err_status} from {self.endpoint_label()}" + (f": {detail[:160]}" if detail else "")
                    else:
                        try:
                            resp.read()
                        except Exception:
                            pass
                        txt = getattr(resp, "text", "")
                        outcome.text = txt if isinstance(txt, str) else str(txt)
                        budget = retry_budget(retries, status, outcome.text, base_url)
                        if (attempt < budget and should_retry_status(status, outcome.text, attempt, base_url)
                                and _transport.worth_waiting(status, outcome.headers, outcome.text)):
                            retries = budget
                            delay = backoff_delay(min(attempt, 4), parse_retry_after(outcome.headers, outcome.text))
                            detail = extract_error_detail(outcome.text)
                            reason = f"HTTP {status} from {self.endpoint_label()}" + (f": {detail[:160]}" if detail else "")
            except Exception as e:
                self._canceller.check()  # an aborted read surfaces as a transport error: report Esc/Ctrl+C
                retries, wait = _transport.retry_after_failure(e, attempt, retries)
                if outcome.events_yielded or not is_retryable_exception(e) or attempt >= retries:
                    outcome.transport_exc = e
                    return
                _reset_stream(state, acc, stop)   # unshown leftovers of the cut attempt (hidden thinking, a tool call with no arguments yet)
                delay = wait
                reason = _transport.failure_reason(e, base_url)
                self.refresh_client()   # a transport error: never retry on the (possibly dead) pooled connection
            self._canceller.check()
            if delay is None:
                return
            yield retry_event(attempt + 1, retries, delay, reason)
            _transport._sleep(delay)

    # ── SSE parsing ──────────────────────────────────────────────────────
    @staticmethod
    def _sse(resp: Any) -> Iterator[tuple[str, Any]]:
        event = ""
        seen_data = False
        stray: list[str] = []   # a gateway that ignores stream=true answers with one plain JSON body
        for line in _lines(resp):
            if isinstance(line, bytes):
                line = line.decode("utf-8", "replace")
            if not line:
                event = ""
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event = line[6:].strip()
                continue
            if not line.startswith("data:"):
                if not seen_data and len(stray) < 20000:
                    stray.append(line)
                continue
            seen_data = True
            raw = line[5:].strip()
            if raw == "[DONE]":
                yield "__done__", {}
                return
            try:
                chunk = json.loads(raw)
            except ValueError:
                continue
            yield event, chunk
        if not seen_data and stray:
            try:
                whole = json.loads("\n".join(stray))
            except ValueError:
                return
            if isinstance(whole, dict):
                yield "", whole
                yield "__done__", {}

    @staticmethod
    def _usage_from(u: dict[str, Any]) -> Usage:
        prompt_t = u.get("prompt_tokens") or u.get("input_tokens") or 0
        details_in = u.get("prompt_tokens_details") or u.get("input_tokens_details") or u.get("input_token_details") or {}
        cache_hit = u.get("prompt_cache_hit_tokens") or (details_in.get("cached_tokens") if isinstance(details_in, dict) else 0) or u.get("cache_read_tokens") or 0
        details_out = u.get("completion_tokens_details") or u.get("output_tokens_details") or u.get("output_token_details") or {}
        reasoning = details_out.get("reasoning_tokens", 0) if isinstance(details_out, dict) else 0
        out_t = u.get("completion_tokens") or u.get("output_tokens") or 0
        total_in = prompt_t if prompt_t >= cache_hit else prompt_t + cache_hit
        return Usage(input=int(total_in or 0), output=int(out_t or 0), cache_read=int(cache_hit or 0), reasoning=int(reasoning or 0))

    def _start_tool(self, tc: _ToolAcc) -> Iterator[StreamEvent]:
        if not tc.started and tc.name:
            tc.name = plain_tool_name(tc.name)
            if not tc.id or tc.id in getattr(self._local, "used_ids", ()):       # some servers number each answer's calls from 0 again
                tc.item_id, tc.id = tc.id or tc.item_id, f"call_{uuid.uuid4().hex[:24]}"
            tc.started = True
            yield ToolUseStart(id=tc.id, name=tc.name)

    @staticmethod
    def _content_events(pieces: Iterator[tuple[str, str]], state: StreamState, thinking: bool) -> Iterator[StreamEvent]:
        for kind, words in pieces:
            if kind == "text":
                state.text_parts.append(words)
                yield TextDelta(text=words)
                continue
            state.thinking_parts.append(words)
            if thinking:
                yield ThinkingDelta(text=words)

    def _parse_chat(self, resp: Any, state: StreamState, acc: dict[int, _ToolAcc], stop: list[StopReason], thinking: bool, outcome: _Outcome) -> Iterator[StreamEvent]:
        refused = False   # the model's own refusal text (message.refusal) counts as a refusal like finish_reason content_filter
        content = _Content()
        moved: dict[int, int] = {}   # wire index -> our slot, for servers that number every parallel call 0 (Gemini)
        for _event, chunk in self._sse(resp):
            if not isinstance(chunk, dict):
                continue
            if _event == "__done__":
                outcome.complete = True
                continue
            if chunk.get("error"):
                outcome.stream_error = chunk
                return
            u = chunk.get("usage")
            if isinstance(u, dict) and u:
                state.usage = self._usage_from(u)
            choices = chunk.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                continue
            choice = choices[0]
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            if not delta and isinstance(choice.get("message"), dict):
                delta = choice["message"]  # some servers send a final non-delta message

            reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if isinstance(reasoning, str) and reasoning:
                state.thinking_parts.append(reasoning)
                if thinking:
                    yield ThinkingDelta(text=reasoning)
            yield from self._content_events(content.feed(delta.get("content")), state, thinking)
            said_no = delta.get("refusal")
            if isinstance(said_no, str) and said_no:
                refused = True
                state.text_parts.append(said_no)
                yield TextDelta(text=said_no)

            raw_calls = delta.get("tool_calls")
            if isinstance(raw_calls, list):
                for tc in raw_calls:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index")
                    tc_id = tc.get("id") or ""
                    if not isinstance(idx, int):
                        match = next((i for i, a in acc.items() if tc_id and tc_id in (a.id, a.item_id)), None)
                        idx = match if match is not None else (len(acc) if tc_id or not acc else max(acc))
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    wire_idx = idx
                    if not tc_id:
                        idx = moved.get(idx, idx)
                    entry = acc.get(idx)
                    if (entry is not None and not tc_id and fn.get("name") and fn.get("arguments")
                            and _is_json_object(entry.arguments) and json.loads(entry.arguments)):
                        # No id at all: a name and arguments after complete arguments are the next call.
                        if fn["arguments"] in (entry.arguments, json.loads(entry.arguments)):
                            continue                          # or the same one, sent whole once more
                        idx = moved[wire_idx] = max(acc) + 1
                        entry = None
                    elif entry is not None and tc_id and entry.id and tc_id not in (entry.id, entry.item_id):
                        # A new id with a name at an index already in use is another call, not more of the first one
                        # (Gemini's OpenAI endpoint sends every parallel call with index 0).
                        known = next((i for i, a in acc.items() if tc_id in (a.id, a.item_id)), None)
                        if known is not None:
                            idx = known
                        elif isinstance(fn.get("name"), str) and fn.get("name"):
                            idx = moved[wire_idx] = max(acc) + 1
                        entry = acc.get(idx)
                    if entry is None:
                        entry = acc[idx] = _ToolAcc(id=tc_id)
                    elif tc_id and not entry.id:
                        entry.id = tc_id
                    if isinstance(tc.get("extra_content"), dict):
                        entry.extra = tc["extra_content"]
                    name = fn.get("name")
                    if isinstance(name, str) and name and not entry.started:
                        # Fragments concatenate ("Wri" + "te"); servers that resend the full name each delta
                        # repeat or extend what we already have.
                        if not entry.name or name.startswith(entry.name):
                            entry.name = name
                        elif not entry.name.endswith(name):
                            entry.name += name
                    frag = fn.get("arguments")
                    if isinstance(frag, dict):
                        frag = json.dumps(frag)
                    if frag:
                        yield from self._start_tool(entry)  # the name is complete once arguments flow
                        entry.arguments += frag
                        if entry.started:
                            yield ToolArgsDelta(id=entry.id, fragment=frag)

            fr = choice.get("finish_reason")
            if fr:
                why = str(fr).lower()
                if why == "error":           # the gateway's model failed half-way (OpenRouter): what came is not an answer
                    outcome.stream_error = {"error": {"code": 502, "message": "the model stopped with an error"}}
                    return
                outcome.complete = True
                state.bad_call = "malformed" in why or "unexpected_tool_call" in why      # Gemini could not read its own tool call
                if why in ("tool_calls", "function_call", "tool_use"):
                    stop[0] = "tool_use"
                elif why in ("length", "max_tokens"):
                    stop[0] = "max_tokens"
                elif refused or why in _FILTER_REASONS:
                    stop[0] = "refusal"
                else:
                    stop[0] = "end_turn"
        yield from self._content_events(content.rest(), state, thinking)
        for entry in list(acc.values()):  # calls whose arguments never arrived (e.g. "{}" omitted)
            yield from self._start_tool(entry)

    def _parse_responses(self, resp: Any, state: StreamState, acc: dict[int, _ToolAcc], stop: list[StopReason], thinking: bool, outcome: _Outcome) -> Iterator[StreamEvent]:
        def find(chunk: dict[str, Any]) -> _ToolAcc | None:
            item_id = chunk.get("item_id") or ""
            call_id = chunk.get("call_id") or ""
            for a in acc.values():
                if (item_id and a.item_id == item_id) or (call_id and a.id == call_id) or (item_id and a.id == item_id):
                    return a
            oi = chunk.get("output_index")
            if isinstance(oi, int) and oi in acc:
                return acc[oi]
            return None

        refused = False
        for event, chunk in self._sse(resp):
            if not isinstance(chunk, dict):
                continue
            et = chunk.get("type") or event
            if et == "__done__":
                outcome.complete = True
                continue
            if et == "error" or (et == "" and chunk.get("error")):
                outcome.stream_error = chunk
                return
            resp_obj = chunk.get("response") if isinstance(chunk.get("response"), dict) else None
            u = chunk.get("usage") if isinstance(chunk.get("usage"), dict) else (resp_obj.get("usage") if resp_obj and isinstance(resp_obj.get("usage"), dict) else None)
            if u:
                state.usage = self._usage_from(u)

            if et in ("response.output_text.delta", "response.text.delta"):
                d = chunk.get("delta") or chunk.get("text") or ""
                if isinstance(d, str) and d:
                    state.text_parts.append(d)
                    yield TextDelta(text=d)
            elif et == "response.refusal.delta":
                d = chunk.get("delta") or ""
                if isinstance(d, str) and d:
                    refused = True
                    state.text_parts.append(d)
                    yield TextDelta(text=d)
            elif et in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta", "response.reasoning.delta", "response.thought.delta"):
                d = chunk.get("delta") or chunk.get("text") or ""
                if isinstance(d, str) and d:
                    state.thinking_parts.append(d)
                    if thinking:
                        yield ThinkingDelta(text=d)
            elif et in ("response.output_item.added", "response.output_item.done"):
                item = chunk.get("item") if isinstance(chunk.get("item"), dict) else {}
                if item.get("type") != "function_call":
                    continue
                call_id = item.get("call_id") or item.get("id") or ""
                entry = None
                for a in acc.values():
                    if (call_id and a.id == call_id) or (item.get("id") and a.item_id == item.get("id")):
                        entry = a
                        break
                if entry is None:
                    oi = chunk.get("output_index")
                    idx = oi if isinstance(oi, int) and oi not in acc else (max(acc) + 1 if acc else 0)
                    entry = acc[idx] = _ToolAcc(id=call_id, name=item.get("name", ""), item_id=item.get("id", ""))
                if item.get("name"):
                    entry.name = item["name"]
                yield from self._start_tool(entry)
                args = item.get("arguments")
                if et == "response.output_item.done" and isinstance(args, str) and args:
                    entry.arguments = args
            elif et == "response.function_call_arguments.delta":
                entry = find(chunk)
                if entry is None:
                    entry = acc[max(acc) + 1 if acc else 0] = _ToolAcc(id=chunk.get("call_id") or "", item_id=chunk.get("item_id") or "")
                frag = chunk.get("delta") or ""
                if isinstance(frag, str) and frag:
                    entry.arguments += frag
                    if entry.started:
                        yield ToolArgsDelta(id=entry.id, fragment=frag)
            elif et == "response.function_call_arguments.done":
                entry = find(chunk)
                if entry is not None and isinstance(chunk.get("arguments"), str):
                    entry.arguments = chunk["arguments"]
            elif et in ("response.completed", "response.done", "response.incomplete"):
                outcome.complete = True
                st = resp_obj.get("status", "") if resp_obj else ""
                why = str(((resp_obj or {}).get("incomplete_details") or {}).get("reason") or "")
                if refused or why == "content_filter":
                    stop[0] = "refusal"
                elif et == "response.incomplete" or st == "incomplete":
                    stop[0] = "max_tokens"
                else:
                    stop[0] = "tool_use" if acc else "end_turn"
            elif et == "response.failed":
                outcome.stream_error = (resp_obj or {}).get("error") or chunk
                return

    # ── turn assembly ────────────────────────────────────────────────────
    def _assemble(self, state: StreamState, acc: dict[int, _ToolAcc], stop_reason: StopReason) -> AssistantTurn:
        blocks: list[Block] = []
        if state.thinking:
            blocks.append(ThinkingBlock(text=state.thinking))
        if state.text:
            blocks.append(TextBlock(text=state.text))

        kept: list[tuple[_ToolAcc, ToolUseBlock]] = []
        for idx in sorted(acc):
            tc = acc[idx]
            if not tc.name:
                continue  # unnamed call can't be executed or replayed
            if not tc.id:
                tc.id = f"call_{uuid.uuid4().hex[:24]}"
            tc.name = plain_tool_name(tc.name)
            parsed, perr = parse_tool_arguments(tc.arguments)
            if perr and stop_reason == "max_tokens":
                continue  # truncated mid-arguments: drop rather than leave a dangling call
            kept.append((tc, ToolUseBlock(id=tc.id, name=tc.name, input=parsed, parse_error=perr)))

        if kept and stop_reason in ("end_turn", "max_tokens", "stop_sequence"):
            stop_reason = "tool_use"  # e.g. finish_reason "stop" with tool calls (Gemini, Ollama)
        if not kept and stop_reason == "tool_use":
            stop_reason = "end_turn"
        blocks.extend(b for _, b in kept)

        native: dict[str, Any] = {"role": "assistant", "content": state.text or ""}
        if state.thinking:
            native["reasoning_content"] = state.thinking
        if kept:
            native["tool_calls"] = [
                {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments if _is_json_object(tc.arguments) else json.dumps(blk.input)},
                 **({"extra_content": tc.extra} if tc.extra else {})}
                for tc, blk in kept
            ]
        return AssistantTurn(blocks=blocks, stop_reason=stop_reason, usage=state.usage, native=native,
                             stop_details={"reason": BAD_CALL} if state.bad_call and not kept else None)

    def _assemble_prompt_tools(self, state: StreamState, stop_reason: StopReason) -> AssistantTurn:
        """Turn for a prompt-tools reply: ``<tool_call>`` blocks leave the text and become tool calls."""
        # a call the reply was cut off in comes back with a parse_error: the loop answers it and never runs it
        cut_off = {"max_tokens": "max_tokens", "refusal": "content_filter"}.get(stop_reason, "")
        text, calls = prompt_tools.parse_reply(state.text, cut_off)
        state.text_parts[:] = [text] if text else []
        turn = self._assemble(state, {}, stop_reason)
        if not calls:
            return turn
        turn.blocks.extend(calls)
        turn.stop_reason = "tool_use"
        turn.native["tool_calls"] = prompt_tools.native_tool_calls(calls)
        return turn

    @staticmethod
    def _prompt_tool_events(turn: AssistantTurn, shown: str) -> Iterator[StreamEvent]:
        """The rest of the reply: the text not *shown* while it came in, then the start of each call."""
        rest = turn.text[len(shown):] if turn.text.startswith(shown) else ""
        if rest:
            yield TextDelta(text=rest)
        for call in turn.tool_uses:
            yield ToolUseStart(id=call.id, name=call.name)

    def finalize(self) -> AssistantTurn:
        state: StreamState | None = getattr(self._local, "state", None)
        self._local.state = None
        if state is None:
            return AssistantTurn(blocks=[], stop_reason="end_turn", usage=Usage())
        if state.turn is not None:
            return state.turn
        if self._prompt_tools_mode():         # stopped half-way: a half-written <tool_call> is not part of the answer
            text, _calls = prompt_tools.parse_reply(state.text, "stopped")
            state.text_parts[:] = [text] if text else []
        return state.partial_turn("openai")

    def encode_tool_results(self, results: list[ToolResultBlock]) -> list[dict[str, Any]]:
        # OpenAI requires one role="tool" message per result.
        out = []
        for r in results:
            content = r.content
            if r.is_error and not content.startswith("Error"):
                content = f"Error: {content}"
            msg: dict[str, Any] = {"role": "tool", "tool_call_id": r.tool_use_id, "content": content}
            if r.images:
                msg["images"] = [i.to_dict() for i in r.images]   # by reference; see sanitize_openai_messages
            out.append(msg)
        return out

    def supports(self, feature: str) -> bool:
        if feature in ("tools", "streaming"):
            return True
        if feature in ("reasoning", "thinking"):
            return True
        if feature == "responses_api":
            return not self._azure
        if feature == "tool_images":
            # Only endpoints known to take image_url parts; everything else keeps the text-only result.
            if getattr(self._preset, "id", "") in ("openai", "gemini"):
                return True
            try:    # any other endpoint whose model list says the model takes pictures (image_url parts)
                from axon.providers import model_caps
                model = str(getattr(self.settings, "model", ""))
                known = model_caps.allows(model, "image_input")
                if known is not None:
                    return known
                from axon.tools.pdf_render import name_looks_visual
                return name_looks_visual(model)
            except Exception:
                return False
        return False


_FILTER_REASONS = frozenset({"content_filter", "safety", "recitation", "blocklist", "prohibited_content", "spii", "refusal"})


class _Content:
    """The ``content`` of a stream as ("text" | "thinking", words). Local servers and gateways often leave the thinking of a
    reasoning model in the answer, as <think>...</think> at its start; Mistral sends a list of typed parts."""
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.mode = "start"              # start -> thinking -> gap (blank lines after it) -> text
        self.held = ""

    def feed(self, content: Any) -> Iterator[tuple[str, str]]:
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                inner = part.get("thinking")
                if isinstance(inner, list):
                    inner = "".join(str(p.get("text") or "") for p in inner if isinstance(p, dict))
                if isinstance(inner, str) and inner:
                    yield "thinking", inner
                elif isinstance(part.get("text"), str) and part["text"]:
                    yield "text", part["text"]
            return
        if not isinstance(content, str) or not content:
            return
        self.held += content
        if self.mode == "start":
            head = self.held.lstrip()
            if head.startswith(self.OPEN):
                self.mode, self.held = "thinking", head[len(self.OPEN):]
            elif self.OPEN.startswith(head):
                return                   # may still become the tag
            else:
                self.mode = "text"
        if self.mode == "thinking":
            words, tag, after = self.held.partition(self.CLOSE)
            if tag:
                self.mode, self.held = "gap", after
            else:                        # keep back what may be the start of the closing tag
                keep = next((n for n in range(len(self.CLOSE) - 1, 0, -1) if words.endswith(self.CLOSE[:n])), 0)
                words, self.held = words[:len(words) - keep], words[len(words) - keep:]
            if words:
                yield "thinking", words
        if self.mode == "gap":
            self.held = self.held.lstrip()
            self.mode = "text" if self.held else "gap"
        if self.mode == "text":
            words, self.held = self.held, ""
            yield "text", words

    def rest(self) -> Iterator[tuple[str, str]]:
        """What was kept back when the stream ended."""
        if self.held:
            yield ("thinking" if self.mode == "thinking" else "text"), self.held
        self.held = ""


def _status_of_stream_error(err: Any) -> int | None:
    if isinstance(err, dict):
        e = err.get("error", err)
        if isinstance(e, dict):
            for k in ("status", "code", "status_code"):
                v = e.get(k)
                if isinstance(v, int):
                    return v
                if isinstance(v, str) and v.isdigit():
                    return int(v)
            t = str(e.get("type") or e.get("code") or "")
            if "rate_limit" in t:
                return 429
            if "overloaded" in t or "server_error" in t:
                return 503
    return None


def _reset_stream(state: StreamState, acc: dict[int, _ToolAcc], stop: list[StopReason]) -> None:
    """Forget what a failed attempt accumulated without showing it, before the request is sent again."""
    state.text_parts.clear()
    state.thinking_parts.clear()
    state.usage = Usage()
    state.bad_call = False
    acc.clear()
    stop[0] = "end_turn"


def _strip_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in messages:
        m = dict(m)
        if isinstance(m.get("content"), list):
            parts = []
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "text":
                    parts.append(b.get("text", ""))
                elif isinstance(b, dict) and b.get("type") == "image_url":
                    parts.append("[Attached image omitted: this model does not accept images]")
            m["content"] = "\n".join(parts)
        out.append(m)
    return out


__all__ = [
    "OpenAICompatProvider",
    "sanitize_openai_messages",
    "normalize_tools_for_chat",
    "chat_messages_to_responses_input",
    "chat_tools_to_responses",
    "is_reasoning_model",
]
