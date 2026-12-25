"""
Anthropic provider: native Messages API through the official SDK (streaming, prompt caching,
adaptive / budgeted extended thinking, effort, tool_use with input_json_delta, cache usage).
"""
from __future__ import annotations

import json
import re
import threading
from typing import Any, Iterator

import inspect as _inspect


from axon.errors import ProviderError
from axon.providers.base import (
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
from axon.providers import net
from axon.providers import transport as _transport
from axon.providers.base import StreamCanceller, refresh_http_pool, retry_event
from axon.providers.transport import (
    note_rate_limits,
    backoff_delay,
    parse_retry_after,
    retry_budget,
    should_retry_status,
    canonical_effort,
    classify_error,
    connection_error,
    default_headers,
    is_agentrouter,
    is_official_anthropic,
    is_retryable_exception,
    max_retries_for,
    request_timeout_for,
)

def _load_sdk() -> tuple[Any, Any, bool]:
    """The Anthropic SDK is the heaviest import in the app (about 0.6s), so it loads when a client is built,
    not when Axon starts: `axon --version`, other providers and the menus never pay for it."""
    from anthropic import Anthropic
    try:
        from anthropic import Omit
    except ImportError:  # pragma: no cover - very old SDKs
        from anthropic._types import Omit
    # SDK 2.x added credentials=/config=/profile= and rejects api_key= together with auth_token=.
    return Anthropic, Omit, "credentials" in _inspect.signature(Anthropic.__init__).parameters


MAX_CACHE_BREAKPOINTS = 4

# ─── Model capability families ─────────────────────────────────────────────
# Thinking is always on (explicit disable / budget_tokens are 400s): omit `thinking` to disable.
_ALWAYS_ON = ("claude-fable-", "claude-mythos-", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5")
# Adaptive thinking ({type: adaptive}); budget_tokens removed or deprecated.
_ADAPTIVE = ("claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6", "claude-sonnet-5")
# Legacy extended thinking ({type: enabled, budget_tokens}).
_BUDGET = ("claude-opus-4-5", "claude-opus-4-1", "claude-opus-4-0", "claude-opus-4-2025", "claude-sonnet-4-5",
           "claude-sonnet-4-0", "claude-sonnet-4-2025", "claude-haiku-4-5", "claude-3-7-sonnet")
# Effort support: xhigh available from Opus 4.7 / 5.x on; Opus 4.6 / Sonnet 4.6 up to high/max; Opus 4.5 low..high.
_EFFORT_XHIGH = _ALWAYS_ON + ("claude-opus-4-8", "claude-opus-4-7", "claude-sonnet-5")
_EFFORT_BASIC = ("claude-opus-4-6", "claude-sonnet-4-6", "claude-opus-4-5")
# Families whose effort scale tops out at "max" (no xhigh): Axon's top tier (xhigh) maps there.
_EFFORT_MAX = ("claude-opus-4-6", "claude-sonnet-4-6")

_THINKING_BUDGET = {"low": 2_048, "medium": 6_000, "high": 16_000, "xhigh": 32_000}


def _geo_reported(raw: Any) -> str:
    from axon.providers.geo_wire import reported
    return reported(raw)


def _bare(model: str) -> str:
    m = (model or "").lower().rsplit("/", 1)[-1]
    return re.sub(r"(?<=\d)\.(?=\d)", "-", m)


def _matches(model: str, prefixes: tuple[str, ...]) -> bool:
    m = _bare(model)
    for p in prefixes:
        if m == p or (m.startswith(p) and (p.endswith("-") or m[len(p)] in "-@:")):
            return True
    return False


def thinking_mode(model: str) -> str:
    """'always_on' | 'adaptive' | 'budget' | 'none' for a Claude model id."""
    if _matches(model, _ALWAYS_ON):
        return "always_on"
    if _matches(model, _ADAPTIVE):
        return "adaptive"
    if _matches(model, _BUDGET):
        return "budget"
    m = _bare(model)
    found = re.match(r"claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)", m)
    if found and int(found.group(1)) >= 5:
        return "always_on"  # future 5.x+ ids follow the current API surface
    return "none"


def build_thinking_params(model: str, *, thinking: bool, effort: str | None, max_tokens: int) -> dict[str, Any]:
    """Request fields (thinking / output_config) appropriate for this model."""
    out: dict[str, Any] = {}
    mode = thinking_mode(model)
    level = canonical_effort(effort)
    from axon.providers import model_caps
    live_caps = model_caps.live(model)
    if live_caps is not None and live_caps.source == "live" and live_caps.thinking_types:
        # The Models API said which thinking types and effort levels this model takes: send nothing else.
        return model_caps.build_thinking_params(live_caps, model=model, thinking=thinking, level=level,
                                                max_tokens=max_tokens, budgets=_THINKING_BUDGET)
    if thinking:
        if mode in ("always_on", "adaptive"):
            out["thinking"] = {"type": "adaptive", "display": "summarized"}
        elif mode == "budget" and max_tokens > 2_048:
            budget = min(_THINKING_BUDGET.get(level or "high", 16_000), max_tokens - 1_024)
            if budget >= 1_024:
                out["thinking"] = {"type": "enabled", "budget_tokens": budget}
    if level:
        if _matches(model, _EFFORT_XHIGH) or (mode == "always_on"):
            out["output_config"] = {"effort": level}
        elif _matches(model, _EFFORT_BASIC):
            top = "max" if _matches(model, _EFFORT_MAX) else "high"
            out["output_config"] = {"effort": top if level == "xhigh" else level}
    return out


# ─── Message conversion (OpenAI-shaped history -> Anthropic) ───────────────
def _image_block(url: str) -> dict[str, Any] | None:
    m = re.match(r"data:([^;]+);base64,(.*)", url or "", re.DOTALL)
    if m:
        return {"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}}
    if url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def _compaction_as_text(block: dict[str, Any]) -> dict[str, Any] | None:
    """A server compaction block sent where the beta is not armed (a resumed session, the setting turned off): its summary as text."""
    text = str(block.get("content") or "").strip()
    return {"type": "text", "text": f"[Summary of the earlier conversation]\n\n{text}"} if text else None


def to_anthropic_messages(messages: list[dict[str, Any]], keep_compaction: bool = False) -> list[dict[str, Any]]:
    """Normalize history for the Messages API: convert OpenAI tool_calls / role=tool, drop empty
    turns and non-standard fields, and make every tool_use answered by a tool_result."""
    out: list[dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "tool":
            block = {"type": "tool_result", "tool_use_id": msg.get("tool_call_id", ""),
                     "content": content if isinstance(content, str) else json.dumps(content)}
            if msg.get("images"):
                block["images"] = msg["images"]
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in out[-1]["content"]
            ):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue
        if role in ("system", "developer"):
            text = content if isinstance(content, str) else " ".join(b.get("text", "") for b in content or [] if isinstance(b, dict))
            if text:
                out.append({"role": "user", "content": [{"type": "text", "text": f"[System note] {text}"}]})
            continue
        if role not in ("user", "assistant"):
            continue
        if isinstance(content, str):
            blocks: list[dict[str, Any]] = [{"type": "text", "text": content}] if content else []
        elif isinstance(content, list):
            blocks = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "image_url":
                    iu = b.get("image_url")
                    img = _image_block(iu.get("url", "") if isinstance(iu, dict) else str(iu))
                    if img:
                        blocks.append(img)
                elif b.get("type") == "text" and not b.get("text"):
                    continue
                elif b.get("type") == "compaction" and not keep_compaction:
                    as_text = _compaction_as_text(b)
                    if as_text:
                        blocks.append(as_text)
                else:
                    blocks.append(dict(b))
        else:
            blocks = []
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                parsed, _err = parse_tool_arguments(fn.get("arguments"))
                blocks.append({"type": "tool_use", "id": tc.get("id", ""), "name": fn.get("name", ""), "input": parsed})
        if not blocks:
            continue
        out.append({"role": role, "content": blocks})

    # Pair tool_use with tool_result: every tool_use is answered in the next user message, and a
    # tool_result whose call is not in the turn just before it (history trimmed, a dropped empty
    # assistant turn, a duplicate) is kept as plain text: the API rejects it as a tool_result.
    fixed: list[dict[str, Any]] = []
    i = 0
    while i < len(out):
        m = out[i]
        i += 1
        if m["role"] == "user":
            prev = fixed[-1] if fixed and fixed[-1]["role"] == "assistant" else None
            cleaned = _answer_tool_uses(m, _tool_use_ids(prev) if prev is not None else [])
            if cleaned is not None:
                fixed.append(cleaned)
            continue
        fixed.append(m)
        ids = _tool_use_ids(m)
        if ids and (i >= len(out) or out[i]["role"] != "user"):
            fixed.append({"role": "user", "content": _interrupted_stubs(ids)})
    _clean_tool_ids(fixed)
    _attach_tool_images(fixed)
    return fixed


def _attach_tool_images(messages: list[dict[str, Any]]) -> None:
    """Turn a tool_result's ``images`` (file references) into image blocks inside its content; the key
    never reaches the wire. A file that is gone or too large is dropped and the text stands alone."""
    from axon.providers.base import load_image_refs
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for i, block in enumerate(content):
            if not (isinstance(block, dict) and block.get("type") == "tool_result" and "images" in block):
                continue
            block = content[i] = dict(block)
            pics = load_image_refs(block.pop("images"))
            if pics and isinstance(block.get("content"), str):
                block["content"] = [{"type": "text", "text": block["content"] or "(image)"},
                                    *({"type": "document" if mt == "application/pdf" else "image",     # tool_result content may hold document blocks
                                   "source": {"type": "base64", "media_type": mt, "data": b64}} for mt, b64 in pics)]


_VALID_TOOL_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _valid_tool_id(tool_id: str, taken: set[str]) -> str:
    """*tool_id* made acceptable to the Messages API (letters, digits, '_' and '-'), unique among *taken*."""
    if _VALID_TOOL_ID.match(tool_id):
        return tool_id
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", tool_id)[:60] or "tool"
    candidate = cleaned
    counter = 1
    while candidate in taken:
        counter += 1
        candidate = f"{cleaned}_{counter}"
    return candidate


def _clean_tool_ids(messages: list[dict[str, Any]]) -> None:
    """Rewrite tool ids from other providers (dots, colons, empty) the same way in tool_use and tool_result."""
    renamed: dict[str, str] = {}
    taken: set[str] = set()
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            field = "id" if block.get("type") == "tool_use" else "tool_use_id" if block.get("type") == "tool_result" else ""
            if not field:
                continue
            original = str(block.get(field) or "")
            if original not in renamed:
                renamed[original] = _valid_tool_id(original, taken)
                taken.add(renamed[original])
            block[field] = renamed[original]


THINKING_TYPES = ("thinking", "redacted_thinking")


def _is_tool_result_message(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return (
        message.get("role") == "user"
        and isinstance(content, list)
        and len(content) > 0
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def _current_turn_start(messages: list[dict[str, Any]]) -> int:
    """Index of the last message the user actually typed (not a tool result)."""
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user" and not _is_tool_result_message(messages[i]):
            return i
    return 0


def strip_thinking(messages: list[dict[str, Any]], *, keep_current_turn: bool) -> list[dict[str, Any]]:
    """Return a copy of the messages without thinking blocks.

    Anthropic signs every thinking block against the system prompt, the model and the messages
    before it. If any of those changed (provider switch, compaction, new system prompt), sending
    the old block back is a 400. The only blocks the API requires are the ones in the tool loop
    that is still open, so with keep_current_turn=True those are left alone.
    """
    keep_from = _current_turn_start(messages) if keep_current_turn else len(messages)
    result = []
    for index, message in enumerate(messages):
        content = message.get("content")
        is_old_assistant_message = (
            index < keep_from and message.get("role") == "assistant" and isinstance(content, list)
        )
        if not is_old_assistant_message:
            result.append(message)
            continue
        kept = [b for b in content if not (isinstance(b, dict) and b.get("type") in THINKING_TYPES)]
        if not kept and content:
            kept = [{"type": "text", "text": "[thinking omitted]"}]
        result.append({**message, "content": kept})
    return result


def _tool_use_ids(msg: dict[str, Any]) -> list[str]:
    return [b["id"] for b in msg.get("content") or [] if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")]


def _interrupted_stubs(ids: list[str]) -> list[dict[str, Any]]:
    return [{"type": "tool_result", "tool_use_id": t, "content": "[Tool execution was interrupted]", "is_error": True} for t in ids]


def _result_text(block: dict[str, Any]) -> str:
    c = block.get("content", "")
    if isinstance(c, list):
        return "\n".join(str(x.get("text", "")) for x in c if isinstance(x, dict) and x.get("type") == "text")
    return c if isinstance(c, str) else json.dumps(c)


def _answer_tool_uses(msg: dict[str, Any], ids: list[str]) -> dict[str, Any] | None:
    """*msg* (a user message) with exactly one tool_result per id in *ids*, first; None when left empty."""
    results: dict[str, dict[str, Any]] = {}
    others: list[dict[str, Any]] = []
    for b in msg["content"]:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            tid = b.get("tool_use_id")
            if tid in ids:
                results.setdefault(tid, b)
                continue
            text = _result_text(b)
            if text:
                others.append({"type": "text", "text": f"[Result of an earlier tool call]\n{text}"})
        else:
            others.append(b)
    answered = [results[t] if t in results else _interrupted_stubs([t])[0] for t in ids]
    content = answered + others
    return {**msg, "content": content} if content else None


def limit_cache_breakpoints(system: list[dict[str, Any]], tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[list, list, list]:
    """Copy request parts keeping at most 4 cache_control markers (oldest message markers dropped);
    adds a system breakpoint when none exists."""
    system = [dict(b) for b in system or [] if isinstance(b, dict)]
    tools = [dict(t) for t in tools or [] if isinstance(t, dict)]
    msgs = [dict(m) for m in messages]
    for m in msgs:
        if isinstance(m.get("content"), list):
            m["content"] = [dict(b) if isinstance(b, dict) else b for b in m["content"]]

    def count() -> int:
        n = sum(1 for b in system if "cache_control" in b) + sum(1 for t in tools if "cache_control" in t)
        for m in msgs:
            if isinstance(m.get("content"), list):
                n += sum(1 for b in m["content"] if isinstance(b, dict) and "cache_control" in b)
        return n

    if system and count() == 0:
        system[-1]["cache_control"] = {"type": "ephemeral"}
    excess = count() - MAX_CACHE_BREAKPOINTS
    for m in msgs:
        if excess <= 0:
            break
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                if excess > 0 and isinstance(b, dict) and "cache_control" in b:
                    del b["cache_control"]
                    excess -= 1
    for t in tools:
        if excess > 0 and "cache_control" in t:
            del t["cache_control"]
            excess -= 1
    return system, tools, msgs


def cache_on_last_message_only(system: list[dict[str, Any]], tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> tuple[list, list, list]:
    """Strip every cache_control marker and put one on the last block of the last message."""
    def strip(blocks: list[Any]) -> list[Any]:
        return [{k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b for b in blocks]

    msgs = []
    for m in messages:
        m = dict(m)
        if isinstance(m.get("content"), list):
            m["content"] = strip(m["content"])
        msgs.append(m)
    if msgs:
        last = msgs[-1]
        content = last.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}] if content else []
        if content and isinstance(content[-1], dict):
            content = list(content)
            content[-1] = {**content[-1], "cache_control": {"type": "ephemeral"}}
            last["content"] = content
    return strip(system or []), strip(tools or []), msgs


def normalize_tools_for_anthropic(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            out.append({"name": fn.get("name", ""), "description": fn.get("description", ""),
                        "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}})
        else:
            out.append(t)
    return out


# Anthropic error types (https://docs.anthropic.com/en/api/errors) -> the HTTP status they stand for.
_ERROR_TYPE_STATUS = {
    "invalid_request_error": 400, "authentication_error": 401, "billing_error": 402, "permission_error": 403,
    "not_found_error": 404, "request_too_large": 413, "rate_limit_error": 429, "api_error": 500,
    "timeout_error": 504, "overloaded_error": 529,
}


def stream_error_status(body: Any) -> int | None:
    """HTTP status for an error event sent inside a 200 stream (None when the type is unknown)."""
    err = body.get("error", body) if isinstance(body, dict) else None
    etype = err.get("type") if isinstance(err, dict) else None
    if isinstance(etype, str) and etype in _ERROR_TYPE_STATUS:
        return _ERROR_TYPE_STATUS[etype]
    text = str(body or "").lower()
    for etype, code in _ERROR_TYPE_STATUS.items():
        if etype in text:
            return code
    return None


def _object_field(obj: Any, name: str) -> dict[str, Any] | None:
    """A dict-valued field the SDK may not model yet (``diagnostics``, ``stop_details``), from an event, message or dict."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        value = obj.get(name)
    else:
        value = getattr(obj, name, None)
        if value is None:
            extra = getattr(obj, "model_extra", None)
            value = extra.get(name) if isinstance(extra, dict) else None
    if hasattr(value, "model_dump"):
        value = value.model_dump(exclude_none=True)
    return dict(value) if isinstance(value, dict) and value else None


class AnthropicProvider:
    name: str = "anthropic"

    def __init__(self, settings: Any, *, model_prefix: str = "", http_client: Any = None,
                 aliases: dict[str, str] | None = None) -> None:
        self.settings = settings
        self._model_prefix = model_prefix or ""
        self._aliases = dict(aliases or {})
        self._max_retries = max_retries_for(settings)
        self._cache_last_only = False  # set when a gateway rejects cache_control placement
        self._official = False
        self._diagnostics_on = True    # cleared for the session when the API rejects the diagnostics field
        self.context_edit: dict[str, Any] | None = None       # context_management for the next call (set by the agent loop)
        self.last_context_edit: dict[str, Any] | None = None  # what the API reported clearing on the last call
        self._context_edit_off = False  # the endpoint rejected the field: stop sending it this session
        self._prev_message_ids: dict[tuple[int, bool], str] = {}
        self._canceller = StreamCanceller()
        key_obj = getattr(settings, "api_key", None)
        key = key_obj.get_secret_value() if hasattr(key_obj, "get_secret_value") else str(key_obj or "")
        key = "" if key.strip().lower() in ("local", "none", "null") else key.strip()
        base = str(settings.base_url)
        for tail in ("/v1/messages", "/v1"):  # the SDK adds /v1/messages itself (the key check accepts both spellings)
            if base.rstrip("/").endswith(tail):
                base = base.rstrip("/")[: -len(tail)]
                break
        Anthropic, Omit, _SDK_HAS_CREDENTIALS = _load_sdk()
        kwargs: dict[str, Any] = {
            "base_url": base,
            "max_retries": 0,  # retries are done here so each one is visible in the trace
            "timeout": request_timeout_for(settings),
        }
        if is_official_anthropic(base):
            self._official = True
            kwargs["api_key"] = key or None
            if key and _SDK_HAS_CREDENTIALS:
                # SDK 2.x sends api_key= as "Authorization: Bearer"; api.anthropic.com expects x-api-key.
                kwargs["default_headers"] = {"x-api-key": key, "Authorization": Omit()}
        else:
            # Anthropic-compatible gateways (AgentRouter & co.) authenticate with a Bearer token.
            # Never None here: the SDK would then read ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN from the
            # shell and send the user's official Anthropic credentials to this third-party host.
            kwargs["auth_token"] = key or "none"
            if not _SDK_HAS_CREDENTIALS:
                # SDK 1.x reads ANTHROPIC_API_KEY when api_key is None; SDK 2.x rejects api_key + auth_token together
                # and does not read the environment once any credential is passed.
                kwargs["api_key"] = key or "none"
        from axon.providers.anthropic_wire import api_version, LEGACY_API_VERSION
        wire_version = api_version(base)
        if wire_version != LEGACY_API_VERSION:   # the SDK pins its own (older) version header; the official host gets the current one
            kwargs["default_headers"] = {**kwargs.get("default_headers", {}), "anthropic-version": wire_version}
        if is_agentrouter(base):
            kwargs["default_headers"] = {**kwargs.get("default_headers", {}), **{k: v for k, v in default_headers(base).items() if k.startswith(("user-agent", "x-stainless"))}}
        if http_client is not None:
            kwargs["http_client"] = http_client
        self._client = Anthropic(**kwargs)
        if http_client is None:
            net.tune(self._client._client, local=net.is_loopback(base))
        self._local = threading.local()

    @property
    def _last_turn(self) -> AssistantTurn | None:  # backwards-compatible accessor
        st = getattr(self._local, "state", None)
        return st.turn if st else None

    def _wire_model(self, model: str) -> str:
        """Model id as sent: alias resolved, "[1m]" suffix and route prefix stripped."""
        m = self._aliases.get(model, model)
        if m.lower().endswith("[1m]"):
            m = m[:-4]
        if self._model_prefix and m.startswith(self._model_prefix):
            m = m[len(self._model_prefix):]
        return m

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
        wire_model = self._wire_model(model)
        try:
            from axon.providers.registry import known_max_output
            cap = known_max_output(wire_model)
        except Exception:
            cap = None
        limit = max(1, min(int(max_tokens), cap) if cap else int(max_tokens))

        from axon.providers.anthropic_wire import has_compaction
        compact_armed = bool(self._official and not getattr(self, "_compact_off", False) and has_compaction(self.context_edit))
        sys_blocks, tool_defs, msgs = limit_cache_breakpoints(
            system, normalize_tools_for_anthropic(tools),
            strip_thinking(to_anthropic_messages(messages, keep_compaction=compact_armed), keep_current_turn=True))
        if self._cache_last_only:
            sys_blocks, tool_defs, msgs = cache_on_last_message_only(sys_blocks, tool_defs, msgs)
        from axon.providers import files_api       # large attachments by file id (official host), indexed once elsewhere
        msgs_inline = msgs
        files_key = getattr(getattr(self.settings, "api_key", None), "get_secret_value", lambda: "")()
        msgs = files_api.use_file_ids(msgs, str(self.settings.base_url), files_key)
        files_retry = msgs is not msgs_inline      # file ids were substituted: one re-upload retry if one is gone (404)
        kwargs: dict[str, Any] = {"model": wire_model, "max_tokens": limit, "messages": msgs}
        if sys_blocks:
            kwargs["system"] = sys_blocks
        if tool_defs:
            kwargs["tools"] = tool_defs
            from axon.providers import toolflow
            toolflow.apply(kwargs, wire_model, official=self._official)   # eager input streaming, disable_parallel_tool_use
            from axon.providers import toolsearch
            toolsearch.apply(kwargs, wire_model, official=self._official, settings=self.settings)   # defer_loading + server tool search
        extra = build_thinking_params(wire_model, thinking=thinking, effort=effort, max_tokens=limit)
        if extra:
            kwargs["extra_body"] = extra
        from axon.providers import task_budget as _tb       # advisory task budget: supported models on the Claude API only
        _tb.apply(kwargs, wire_model, None if getattr(self, "_task_budget_off", False) else getattr(self, "task_budget_tokens", None),
                  official=self._official)
        # (the context-1m-2025-08-07 beta is gone: retired 2026-04-30 for Sonnet 4 / 4.5, and the header no longer has an effect.)
        from axon.providers import model_caps as _mc, speed_wire as _sw
        self.last_speed_note = ""
        if getattr(self, "fast_speed", False) and not getattr(self, "_fast_off", False) and _sw.supports_fast(wire_model, official=self._official):
            _sw.apply_fast(kwargs, wire_model)          # API fast mode: `speed: "fast"` (+ beta header where the model needs it)
        from axon.providers import geo_wire as _geo
        if not getattr(self, "_geo_off", False):
            _geo.apply(kwargs, wire_model, getattr(self.settings, "inference_geo", ""), official=self._official)   # data residency
        marks = []
        if getattr(self, "turn_effort", None) or getattr(self, "_effort_state", None):
            _out = (kwargs.get("extra_body") or {}).get("output_config") or {}
            marks = _sw.update_marks(self.__dict__.setdefault("_effort_state", {}), getattr(self, "turn_effort", None),
                                     kwargs["messages"], _out.get("effort"), wire_model)
        if (marks and not getattr(self, "_mid_effort_off", False) and _sw.supports_mid_effort(wire_model, official=self._official)
                and _mc.thinking_type_sent(kwargs.get("extra_body")) not in ("between_tools", "disabled")):
            from axon.providers.anthropic_wire import add_beta as _add_beta
            kwargs["messages"], applied = _sw.inject_effort_marks(kwargs["messages"], marks)   # per-message effort keeps the cache
            if applied:
                _add_beta(kwargs, _sw.BETA_MID_EFFORT)
        self.last_context_edit = None
        if self.context_edit and self._official and not self._context_edit_off and _mc.allows(wire_model, "context_management") is not False:
            from axon.providers.anthropic_wire import apply_context_management   # server-side clearing of old tool results (beta)
            apply_context_management(kwargs, self.context_edit)
            if not compact_armed:
                from axon.providers.anthropic_wire import strip_compaction_edit
                strip_compaction_edit(kwargs)       # compaction was turned off for this session (the endpoint refused it)

        from axon.agent import refusal as _refusal       # refusal_fallback_model: fallback-credit beta (token echoed on the retry)
        if not getattr(self, "_credit_off", False):
            _refusal.apply_credit(kwargs, self.settings, official=self._official, token=_refusal.take_credit())

        diag_key = (threading.get_ident(), bool(tool_defs))
        prev_id = self._prev_message_ids.get(diag_key)
        if self._official and self._diagnostics_on:
            # Claude API only: ask which part of the request broke the cache, relative to the previous call.
            # The first call sends null: that opts in (the API stores a fingerprint only for opted-in requests).
            kwargs["extra_body"] = {**kwargs.get("extra_body", {}), "diagnostics": {"previous_message_id": prev_id or None}}

        stripped_thinking = False
        toolflow_stripped = False
        toolsearch_stripped = False
        credit_stripped = False
        dropped_signatures = False
        retry_no = 0
        self._canceller.begin()
        while True:
            emitted = [False]
            try:
                self._canceller.check()
                yield from self._run(kwargs, state, emitted, thinking, wire_model)
                self._canceller.check()
                if self._official and getattr(state, "message_id", ""):
                    self._prev_message_ids[diag_key] = state.message_id
                return
            except ProviderError:
                self._canceller.check()
                raise
            except Exception as e:
                self._canceller.check()  # an aborted read surfaces as a transport error: report Esc/Ctrl+C
                status = getattr(e, "status_code", None)
                body = getattr(e, "body", None)
                in_stream = isinstance(status, int) and 200 <= status < 300
                if in_stream:
                    # An `event: error` inside the stream (overloaded_error, api_error, ...): the SDK raises it
                    # with the HTTP status of the stream itself (200). Use the status the error type stands for.
                    status = stream_error_status(body)
                text = f"{getattr(e, 'message', '')} {body or ''} {e}".lower()
                if not emitted[0] and _sw.is_fast_request(kwargs) and (status in (429, 529) or (status == 400 and "speed" in text)):
                    _sw.strip_fast(kwargs)       # fast capacity is separate: resend at standard speed (a prompt-cache miss)
                    self._fast_off = status == 400   # a 400 means the model/endpoint has no fast mode: stop asking this session
                    self.last_speed_note = f"fast mode {status}: resent at standard speed (prompt cache miss)"
                    yield retry_event(1, 1, 0.0, self.last_speed_note)
                    continue
                if not emitted[0] and _geo.is_set(kwargs) and _geo.rejected(status, text):
                    _geo.strip(kwargs)               # the endpoint or model takes no inference_geo: resend without it, once
                    self._geo_off = True
                    continue
                if not emitted[0] and kwargs.get("messages") and _sw.mark_rejected(status, text) and any(
                        m.get("role") == "system" for m in kwargs["messages"] if isinstance(m, dict)):
                    _sw.strip_effort_marks(kwargs)   # the model/endpoint takes no per-message effort: keep the top-level one
                    self._mid_effort_off = True
                    continue
                if not emitted[0] and _tb.rejected(status, text) and _tb.strip(kwargs):
                    self._task_budget_off = True   # the endpoint does not take a task budget: stop sending it this session
                    continue
                if not emitted[0] and status == 400 and "compact" in text and not getattr(self, "_compact_off", False):
                    from axon.providers.anthropic_wire import strip_compaction_edit
                    if strip_compaction_edit(kwargs):
                        self._compact_off = True       # the endpoint or model does not take server compaction: client-side only from now on
                        compact_armed = False
                        kwargs["messages"] = [
                            {**m, "content": [(_compaction_as_text(b) or {"type": "text", "text": ""}) if isinstance(b, dict) and b.get("type") == "compaction" else b
                                              for b in m["content"]]} if isinstance(m.get("content"), list) else m
                            for m in kwargs["messages"]]
                        continue
                if (not emitted[0] and status == 400 and "context_management" in kwargs.get("extra_body", {})
                        and any(k in text for k in ("context_management", "context-management", "context management", "clear_tool_uses", "anthropic-beta"))):
                    from axon.providers.anthropic_wire import strip_context_management
                    strip_context_management(kwargs)
                    self._context_edit_off = True  # the endpoint does not take context editing: stop sending it this session
                    continue
                if (not emitted[0] and status == 400 and "diagnostics" in kwargs.get("extra_body", {}) and "diagnostics" in text):
                    self._diagnostics_on = False   # the API does not take the field: stop sending it this session
                    rest = {k: v for k, v in kwargs["extra_body"].items() if k != "diagnostics"}
                    if rest:
                        kwargs["extra_body"] = rest
                    else:
                        kwargs.pop("extra_body", None)
                    continue
                if not emitted[0] and status == 400 and not credit_stripped and _refusal.strip_credit(kwargs, text):
                    credit_stripped = self._credit_off = True        # the endpoint does not know the fallback-credit beta: retry without it
                    continue
                if not emitted[0] and status == 400 and not toolsearch_stripped:
                    from axon.providers import toolsearch
                    if toolsearch.strip(kwargs, text):
                        toolsearch_stripped = True    # the endpoint does not know defer_loading / tool search: retry with every tool loaded
                        continue
                if not emitted[0] and files_retry and files_api.is_missing_file_error(status, text):
                    files_retry = False               # a cached file id expired or was deleted: forget it, upload again, retry once
                    files_api.session_for(str(self.settings.base_url), files_key).forget_ids(kwargs["messages"])
                    kwargs["messages"] = files_api.use_file_ids(msgs_inline, str(self.settings.base_url), files_key)
                    continue
                if not emitted[0] and status == 400 and not toolflow_stripped:
                    from axon.providers import toolflow
                    if toolflow.strip(kwargs, text):
                        toolflow_stripped = True      # the endpoint does not know a tool streaming/parallel field: retry plain
                        continue
                if (not emitted[0] and not stripped_thinking and status == 400 and set(kwargs.get("extra_body", {})) - {"diagnostics"}
                        and any(k in text for k in ("thinking", "effort", "output_config", "budget_tokens", "adaptive"))):
                    diag = kwargs.get("extra_body", {}).get("diagnostics")
                    kwargs.pop("extra_body", None)  # endpoint/model rejects thinking params: retry plain
                    if diag:
                        kwargs["extra_body"] = {"diagnostics": diag}
                    stripped_thinking = True
                    continue
                if (not emitted[0] and not dropped_signatures and status == 400
                        and ("signature" in text or "thinking" in text) and "messages" in text):
                    kwargs["messages"] = strip_thinking(kwargs["messages"], keep_current_turn=False)
                    dropped_signatures = True  # signed against a different system/model/endpoint: replay without
                    continue
                if not emitted[0] and status == 400 and "cache_control" in text and not self._cache_last_only:
                    # Gateway rejects our breakpoints: keep a single marker on the last message for this session.
                    self._cache_last_only = True
                    s_, t_, m_ = cache_on_last_message_only(kwargs.get("system", []), kwargs.get("tools", []), kwargs["messages"])
                    if s_:
                        kwargs["system"] = s_
                    if t_:
                        kwargs["tools"] = t_
                    kwargs["messages"] = m_
                    continue
                base_url = str(self.settings.base_url)
                retryable = should_retry_status(status, text, retry_no, base_url) if isinstance(status, int) else is_retryable_exception(e)
                budget = retry_budget(self._max_retries, status, text, base_url)
                headers = getattr(getattr(e, "response", None), "headers", None)
                cause = e.__cause__ if status is None and e.__cause__ is not None else e       # the SDK's own words are only "Connection error."
                if status is None:
                    budget, delay = _transport.retry_after_failure(cause, retry_no, budget)
                else:
                    delay = backoff_delay(min(retry_no, 4), parse_retry_after(headers, body))
                if not emitted[0] and retryable and retry_no < budget and _transport.worth_waiting(status, headers, body):
                    retry_no += 1
                    state.text_parts.clear()  # unshown leftovers of the failed attempt (thinking when hidden)
                    state.thinking_parts.clear()
                    if status is None:
                        self.refresh_client()   # a transport error: never retry on the (possibly dead) pooled connection
                    yield retry_event(retry_no, budget, delay,
                                      f"HTTP {status} from {_transport._provider_label(base_url)}" if status else _transport.failure_reason(cause, base_url))
                    _transport._sleep(delay)
                    continue
                if status is None and is_retryable_exception(e):
                    raise connection_error(cause, str(self.settings.base_url)) from e
                raise classify_error(status=status, body=body if body is not None else getattr(e, "message", None),
                                     base_url=str(self.settings.base_url), model=model, headers=headers,
                                     exc=e if status is None and not in_stream else None) from e

    def cancel(self, thread_ident: int | None = None) -> bool:
        """Abort the in-flight stream (of *thread_ident*, default all) from another thread."""
        return self._canceller.cancel(thread_ident)

    def refresh_client(self) -> None:
        """Evict every pooled HTTP connection: the next request opens a fresh one (after a transport error)."""
        refresh_http_pool(self._client)

    def _run(self, kwargs: dict[str, Any], state: StreamState, emitted: list[bool], thinking: bool, wire_model: str = "") -> Iterator[StreamEvent]:
        buffers: dict[int, dict[str, Any]] = {}
        blocks: list[Block] = []
        diagnostics: dict[str, Any] | None = None
        stop_details: dict[str, Any] | None = None
        compaction_blocks: list[dict[str, Any]] = []     # server-side compaction summaries, in stream order
        iter_rows: list[dict[str, int]] = []             # usage.iterations entries of type compaction
        from axon.features.otel import propagation_headers   # {} unless telemetry.propagate is on and this is the user's own endpoint
        _tp = propagation_headers(self.settings)
        if _tp:
            kwargs["extra_headers"] = {**(kwargs.get("extra_headers") or {}), **_tp}
        with self._canceller.open_stream(lambda: self._client.messages.stream(**kwargs)) as stream:
            note_rate_limits(getattr(getattr(stream, "response", None), "headers", None), self.name)
            saw_stop = False
            for event in stream:
                etype = getattr(event, "type", "")
                if etype == "message_stop":
                    saw_stop = True
                if etype == "message_start":
                    # The prompt is billed from here on: keep its tokens so a stream cut short (Esc, a dropped
                    # connection) still reports them; message_delta only arrives at the very end.
                    msg0 = getattr(event, "message", None)
                    state.message_id = str(getattr(msg0, "id", "") or "")
                    diagnostics = _object_field(msg0, "diagnostics") or diagnostics
                    stop_details = _object_field(msg0, "stop_details") or stop_details
                    started = getattr(msg0, "usage", None)
                    if started is not None:
                        state.usage = self._usage(started, state.usage)
                elif etype == "content_block_start":
                    cb = event.content_block
                    idx = event.index
                    ctype = getattr(cb, "type", "")
                    if ctype == "thinking":
                        buffers[idx] = {"type": "thinking", "text": getattr(cb, "thinking", "") or "", "signature": getattr(cb, "signature", None)}
                    elif ctype == "text":
                        buffers[idx] = {"type": "text", "text": getattr(cb, "text", "") or ""}
                    elif ctype == "compaction":      # server-side compaction: the whole summary arrives in one compaction_delta
                        buffers[idx] = {"type": "compaction", "content": getattr(cb, "content", None), "signature": getattr(cb, "signature", None)}
                    elif ctype == "tool_use":
                        buffers[idx] = {"type": "tool_use", "id": cb.id, "name": cb.name, "json": ""}
                        emitted[0] = True
                        yield ToolUseStart(id=cb.id, name=cb.name)
                elif etype == "content_block_delta":
                    d = event.delta
                    buf = buffers.get(event.index)
                    dtype = getattr(d, "type", "")
                    if dtype == "thinking_delta":
                        th = getattr(d, "thinking", "") or ""
                        if buf is not None:
                            buf["text"] += th
                        state.thinking_parts.append(th)
                        if th and thinking:
                            emitted[0] = True
                            yield ThinkingDelta(text=th)
                    elif dtype == "compaction_delta":
                        if buf is not None and buf.get("type") == "compaction":
                            buf["content"] = getattr(d, "content", None) or buf.get("content")
                            buf["signature"] = getattr(d, "signature", None) or buf.get("signature")
                    elif dtype == "signature_delta":
                        if buf is not None:
                            buf["signature"] = (buf.get("signature") or "") + (getattr(d, "signature", "") or "")
                    elif dtype == "text_delta":
                        txt = getattr(d, "text", "") or ""
                        if buf is not None:
                            buf["text"] += txt
                        state.text_parts.append(txt)
                        if txt:
                            emitted[0] = True
                            yield TextDelta(text=txt)
                    elif dtype == "input_json_delta":
                        frag = getattr(d, "partial_json", "") or ""
                        if buf is not None:
                            buf["json"] += frag
                            if frag:
                                emitted[0] = True
                                yield ToolArgsDelta(id=buf["id"], fragment=frag)
                elif etype == "content_block_stop":
                    buf = buffers.get(event.index)
                    if not buf:
                        continue
                    if buf["type"] == "compaction":
                        compaction_blocks.append({k: v for k, v in (("type", "compaction"), ("content", buf.get("content")),
                                                                    ("signature", buf.get("signature"))) if v is not None})
                        continue
                    if buf["type"] == "thinking":
                        blocks.append(ThinkingBlock(text=buf["text"], signature=buf.get("signature")))
                    elif buf["type"] == "text":
                        blocks.append(TextBlock(text=buf["text"]))
                    elif buf["type"] == "tool_use":
                        parsed, perr = parse_tool_arguments(buf["json"])
                        blocks.append(ToolUseBlock(id=buf["id"], name=buf["name"], input=parsed, parse_error=perr))
                elif etype == "message_delta":
                    for holder in (event, getattr(event, "delta", None)):
                        diagnostics = _object_field(holder, "diagnostics") or diagnostics
                        stop_details = _object_field(holder, "stop_details") or stop_details
                        self.last_context_edit = _object_field(holder, "context_management") or self.last_context_edit  # server-side clearing report
                    u = getattr(event, "usage", None)
                    if u is not None:
                        from axon.providers.anthropic_wire import compaction_iterations
                        iter_rows = compaction_iterations(u) or iter_rows      # (the SDK's final message drops usage.iterations)
                        state.usage = self._usage(u, state.usage)
            if not saw_stop:
                # The connection ended without message_stop: a cut stream, not a finished reply.
                raise ConnectionError("the stream ended before the model finished its reply")
            final_msg = stream.get_final_message()

        stop_reason: StopReason = getattr(final_msg, "stop_reason", None) or "end_turn"  # type: ignore[assignment]
        diagnostics = _object_field(final_msg, "diagnostics") or diagnostics
        stop_details = _object_field(final_msg, "stop_details") or stop_details
        self.last_context_edit = _object_field(final_msg, "context_management") or self.last_context_edit
        if not getattr(state, "message_id", ""):
            state.message_id = str(getattr(final_msg, "id", "") or "")
        raw_usage = getattr(final_msg, "usage", None)
        usage = self._usage(raw_usage, Usage()) if raw_usage is not None else state.usage
        if iter_rows and raw_usage is not None:
            from axon.providers.anthropic_wire import compaction_iterations
            if not compaction_iterations(raw_usage):       # the summarizing call is billed too: count it
                from dataclasses import replace as _replace
                usage = _replace(usage, input=usage.input + sum(r["input_tokens"] + r["cache_read_input_tokens"] + r["cache_creation_input_tokens"] for r in iter_rows),
                                 output=usage.output + sum(r["output_tokens"] for r in iter_rows),
                                 cache_read=usage.cache_read + sum(r["cache_read_input_tokens"] for r in iter_rows),
                                 cache_write=usage.cache_write + sum(r["cache_creation_input_tokens"] for r in iter_rows))
        state.usage = usage

        native: list[Any] = []
        for b in getattr(final_msg, "content", []) or []:
            native.append(b.model_dump(exclude_none=True) if hasattr(b, "model_dump") else b)
        if compaction_blocks:       # the SDK does not accumulate compaction_delta: put the streamed summary back
            queue = list(compaction_blocks)
            native = [queue.pop(0) if isinstance(n, dict) and n.get("type") == "compaction" and queue else n for n in native]
            if not any(isinstance(n, dict) and n.get("type") == "compaction" for n in native):
                native = [*compaction_blocks, *native]

        # A tool_use the turn can't complete (truncated JSON at max_tokens) is dropped from both the
        # normalized blocks and the replayed content so history never holds an unanswered tool_use.
        # Fine-grained tool streaming: the API does not validate the input, so a call can end invalid. The call is
        # kept (with an empty input in the replayed content) and the loop answers it with an INVALID_JSON error,
        # so the model sees what happened and retries; it is never executed.
        cut = {b.id for b in blocks if isinstance(b, ToolUseBlock) and b.parse_error and stop_reason == "max_tokens"}
        if cut:
            why_cut = "Tool call cut off by the output limit (max_tokens), so its input is incomplete"
            blocks = [ToolUseBlock(id=b.id, name=b.name, input=b.input, parse_error=why_cut)
                      if isinstance(b, ToolUseBlock) and b.id in cut else b for b in blocks]
            native = [{**n, "input": {}} if isinstance(n, dict) and n.get("type") == "tool_use" and n.get("id") in cut else n
                      for n in native]
        has_tools = any(isinstance(b, ToolUseBlock) for b in blocks)
        if has_tools and stop_reason in ("max_tokens", "end_turn", "stop_sequence"):
            stop_reason = "tool_use"
        if not native:
            native = [{"type": "text", "text": "".join(b.text for b in blocks if isinstance(b, TextBlock)) or "[empty response]"}]

        for b in blocks:
            if isinstance(b, ToolUseBlock):
                yield ToolUseComplete(id=b.id)
        state.turn = AssistantTurn(blocks=blocks, stop_reason=stop_reason, usage=usage, native=native, model=wire_model or None,
                                diagnostics=diagnostics, stop_details=stop_details)
        yield TurnComplete(stop_reason=stop_reason, usage=usage, stop_details=stop_details)

    @staticmethod
    def _usage(raw: Any, prev: Usage) -> Usage:
        def g(name: str, fallback: int) -> int:
            v = getattr(raw, name, None)
            return int(v) if isinstance(v, int) else fallback

        uncached = g("input_tokens", max(0, prev.input - prev.cache_read - prev.cache_write))
        cache_read = g("cache_read_input_tokens", prev.cache_read)
        cache_write = g("cache_creation_input_tokens", prev.cache_write)
        split = getattr(raw, "cache_creation", None)
        w1h = getattr(split, "ephemeral_1h_input_tokens", None) if split is not None else None
        if w1h is None and isinstance(split, dict):
            w1h = split.get("ephemeral_1h_input_tokens")
        write_1h = int(w1h) if isinstance(w1h, int) else prev.cache_write_1h
        total_in = uncached + cache_read + cache_write if uncached or cache_read or cache_write else prev.input
        out_t = g("output_tokens", prev.output)
        try:
            from axon.providers.anthropic_wire import compaction_iterations
            for it in compaction_iterations(raw):    # server-side compaction: its summarizing call is billed too (top-level excludes it)
                total_in += it["input_tokens"] + it["cache_read_input_tokens"] + it["cache_creation_input_tokens"]
                out_t += it["output_tokens"]
                cache_read += it["cache_read_input_tokens"]
                cache_write += it["cache_creation_input_tokens"]
        except Exception:
            pass
        return Usage(input=total_in, output=out_t, cache_read=cache_read, cache_write=cache_write,
                     reasoning=prev.reasoning, cache_write_1h=min(write_1h, cache_write),
                     speed="fast" if getattr(raw, "speed", None) == "fast" else "",
                     inference_geo=_geo_reported(raw) or prev.inference_geo)

    def finalize(self) -> AssistantTurn:
        state: StreamState | None = getattr(self._local, "state", None)
        self._local.state = None
        if state is None:
            return AssistantTurn(blocks=[], stop_reason="end_turn", usage=Usage())
        if state.turn is not None:
            return state.turn
        return state.partial_turn("anthropic")

    def encode_tool_results(self, results: list[ToolResultBlock]) -> list[dict[str, Any]]:
        # Anthropic requires ALL results in ONE user message.
        content = []
        for r in results:
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": r.tool_use_id, "content": r.content}
            if r.is_error:
                block["is_error"] = True
            if r.images:
                block["images"] = [i.to_dict() for i in r.images]   # by reference; read when the request is built
            content.append(block)
        return [{"role": "user", "content": content}]

    def count_tokens(self, *, model: str, system: list[dict[str, Any]], messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                     context_management: dict[str, Any] | None = None, timeout: float = 2.0) -> int:
        """Exact input tokens of the request :meth:`stream` would send (POST /v1/messages/count_tokens, free, rate limited).

        Official host only (gateways rarely implement it). One attempt with a hard timeout and no retries: the caller
        (agent.exact_count) decides what a failure means. Raises the SDK's error on a non-2xx answer."""
        if not self._official:
            raise RuntimeError("count_tokens is only available on the official Anthropic API")
        wire_model = self._wire_model(model)
        sys_blocks, tool_defs, msgs = limit_cache_breakpoints(
            system, normalize_tools_for_anthropic(tools), strip_thinking(to_anthropic_messages(messages), keep_current_turn=True))
        if self._cache_last_only:
            sys_blocks, tool_defs, msgs = cache_on_last_message_only(sys_blocks, tool_defs, msgs)
        kwargs: dict[str, Any] = {"model": wire_model, "messages": msgs}
        if sys_blocks:
            kwargs["system"] = sys_blocks
        if tool_defs:
            kwargs["tools"] = tool_defs
        if context_management and not self._context_edit_off:
            from axon.providers.anthropic_wire import apply_context_management, COMPACT_EDIT
            counted = {**context_management, "edits": [e for e in context_management.get("edits", []) if e.get("type") != COMPACT_EDIT]}
            if counted["edits"]:       # a summary is not simulated: the count is what the model sees after clearing
                apply_context_management(kwargs, counted)
        result = self._client.with_options(timeout=timeout, max_retries=0).messages.count_tokens(**kwargs)
        return int(getattr(result, "input_tokens", 0) or 0)

    def supports(self, feature: str) -> bool:
        return feature in ("tools", "thinking", "prompt_caching", "streaming", "tool_images", "tool_pdf") or (
            feature == "count_tokens" and self._official)

