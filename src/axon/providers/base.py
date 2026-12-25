"""
Internal normalized data model and Provider Protocol.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Literal, Protocol

# ─── Normalized Block Types ────────────────────────────────────────────────
@dataclass(frozen=True)
class TextBlock:
    text: str

@dataclass(frozen=True)
class ThinkingBlock:
    text: str
    signature: str | None = None

@dataclass(frozen=True)
class ToolUseBlock:
    id: str
    name: str
    input: dict[str, Any]  # ALWAYS a parsed dict
    # Set when the model emitted arguments that are not a JSON object; `input` then holds {"raw": ...}.
    # The agent loop should answer such a call with an error tool_result instead of running it.
    parse_error: str | None = field(default=None, compare=False)

@dataclass(frozen=True)
class ImageRef:
    """A picture a tool result carries, by reference: the file stays on disk and is only read (and
    base64-encoded) when a request is built, so neither the history nor session.jsonl holds image bytes."""
    path: str
    media_type: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "media_type": self.media_type}


@dataclass(frozen=True)
class ToolResultBlock:
    tool_use_id: str
    content: str
    is_error: bool = False
    images: tuple[ImageRef, ...] = ()


MAX_TOOL_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TOOL_PDF_BYTES = 24 * 1024 * 1024


def load_image_refs(refs: Any) -> list[tuple[str, str]]:
    """[(media_type, base64)] for the readable referenced files; missing or oversized ones are skipped."""
    import base64
    out: list[tuple[str, str]] = []
    for ref in refs or []:
        if not isinstance(ref, dict) or not ref.get("path"):
            continue
        try:
            p = Path(str(ref["path"]))
            mt = str(ref.get("media_type") or "image/png")
            if p.stat().st_size > (MAX_TOOL_PDF_BYTES if mt == "application/pdf" else MAX_TOOL_IMAGE_BYTES):
                continue
            out.append((mt, base64.b64encode(p.read_bytes()).decode("ascii")))
        except OSError:
            continue
    return out

Block = TextBlock | ThinkingBlock | ToolUseBlock | ToolResultBlock

StopReason = Literal["end_turn", "max_tokens", "stop_sequence", "tool_use", "pause_turn", "refusal", "model_context_window_exceeded"]

BAD_CALL = "malformed_tool_call"      # AssistantTurn.stop_details["reason"]: the reply ended in a tool call nobody could read


def _sum_speed(a: Any, b: Any) -> str:
    """Speed of a summed usage: that of the non-empty side, "" (standard) when fast and standard calls mix."""
    sa, sb = getattr(a, "speed", ""), getattr(b, "speed", "")
    if not (a.input or a.output):
        return sb
    if not (b.input or b.output):
        return sa
    return sa if sa == sb else ""


@dataclass(frozen=True)
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning: int = 0
    # Portion of cache_write written with the 1-hour TTL (billed higher than 5-minute writes).
    cache_write_1h: int = 0
    # "fast" when the call ran at Anthropic fast-mode speed (billed at a premium); "" for standard speed.
    speed: str = ""
    # Where inference ran, as reported by the API (usage.inference_geo); "" when not reported.
    inference_geo: str = ""

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input=self.input + other.input,
            output=self.output + other.output,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            reasoning=self.reasoning + other.reasoning,
            cache_write_1h=self.cache_write_1h + getattr(other, "cache_write_1h", 0),
            speed=_sum_speed(self, other),
            inference_geo=self.inference_geo if self.inference_geo == getattr(other, "inference_geo", "") else (self.inference_geo or getattr(other, "inference_geo", "")),
        )

@dataclass
class AssistantTurn:
    blocks: list[Block] = field(default_factory=list)
    stop_reason: StopReason = "end_turn"
    usage: Usage = field(default_factory=Usage)
    native: Any = None  # Provider-native payload replayed verbatim (ADR-003)
    model: str | None = None  # model that actually produced the turn (differs from settings.model after failover)
    diagnostics: dict[str, Any] | None = None  # Claude API cache diagnostics, when the API returned them
    stop_details: dict[str, Any] | None = None  # why the model stopped (refusal category / explanation), when given

    @property
    def tool_uses(self) -> list[ToolUseBlock]:
        return [b for b in self.blocks if isinstance(b, ToolUseBlock)]

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.blocks if isinstance(b, TextBlock))

    @property
    def thinking(self) -> str:
        return "".join(b.text for b in self.blocks if isinstance(b, ThinkingBlock))

# ─── Stream Events for Renderer ───────────────────────────────────────────
@dataclass(frozen=True)
class TextDelta:
    text: str

@dataclass(frozen=True)
class ThinkingDelta:
    text: str

@dataclass(frozen=True)
class ToolUseStart:
    id: str
    name: str

@dataclass(frozen=True)
class ToolArgsDelta:
    id: str
    fragment: str

@dataclass(frozen=True)
class ToolUseComplete:
    id: str

@dataclass(frozen=True)
class ToolBatchStart:
    total_count: int
    tools: list[ToolUseBlock]
    user_prompt: str = ""
    mode: str = ""
    parallel: bool | None = None   # how the loop runs the batch (None: not said, the reader infers it)

@dataclass(frozen=True)
class ToolExecutionStart:
    id: str
    name: str
    input: dict[str, Any]
    mode: str = ""
    user_prompt: str = ""
    rationale: str = ""          # the model's own words just before this call (never invented)
    rationale_source: str = ""   # where the rationale came from: "text" | "thinking" | ""
    parse_error: str = ""        # set when the arguments were not valid JSON (input is then {"raw": text})
    server: str = ""             # the MCP server this call goes to ("" for a built-in tool)

@dataclass(frozen=True)
class ToolExecutionResult:
    id: str
    name: str
    input: dict[str, Any]
    content: str
    is_error: bool = False
    changes: tuple[Any, ...] = ()   # axon.agent.filechanges.FileChange: files a shell command changed
    server: str = ""                # the MCP server that answered ("" for a built-in tool)
    duration_ms: int = 0            # time inside the tool itself (for MCP: the server's answer), without approval waits

@dataclass(frozen=True)
class TurnComplete:
    stop_reason: StopReason
    usage: Usage
    stop_details: dict[str, Any] | None = None   # refusal category / explanation / recommended_model, when the API gave them

@dataclass(frozen=True)
class LLMCallStart:
    iteration: int
    max_iterations: int
    model: str
    message_count: int
    tokens_in: int = 0
    tools_ingested: list[dict[str, Any]] = field(default_factory=list)
    user_prompt: str = ""
    mode: str = ""

StreamEvent = (
    TextDelta
    | ThinkingDelta
    | LLMCallStart
    | ToolUseStart
    | ToolArgsDelta
    | ToolUseComplete
    | ToolBatchStart
    | ToolExecutionStart
    | ToolExecutionResult
    | TurnComplete
)

@dataclass(frozen=True)
class ProviderRetry:
    """Fallback retry/failover notice, used when axon.agent.trace.RetryEvent is unavailable.
    Same fields as RetryEvent so trace consumers can treat both alike."""
    attempt: int
    max_attempts: int
    delay_s: float
    error: str
    iteration: int = 0


def retry_event(attempt: int, max_attempts: int, delay_s: float, error: str) -> Any:
    """Build the trace's RetryEvent (preferred) or the local ProviderRetry equivalent."""
    try:
        from axon.agent.trace import RetryEvent  # CORE-owned event class
        return RetryEvent(attempt=attempt, max_attempts=max_attempts, delay_s=delay_s, error=error)
    except Exception:
        return ProviderRetry(attempt=attempt, max_attempts=max_attempts, delay_s=delay_s, error=error)


# ─── Shared helpers ───────────────────────────────────────────────────────
_ARGS_FENCE = re.compile(r"^```\w*\s*\n?(.*?)\n?```$", re.DOTALL)


# Some models put the name of the tool list in front of the tool: "default_api.Read" (Gemini), "functions.Read" (gpt-oss, Kimi).
_NAME_PREFIX = re.compile(r"^(?:default_api|functions|tools?)[.:/](?=\w)")


def plain_tool_name(name: str) -> str:
    return _NAME_PREFIX.sub("", name)


def _read_arguments(text: str) -> Any:
    import ast
    import json
    import warnings
    fence = _ARGS_FENCE.match(text)
    text = fence.group(1) if fence else text
    try:
        val = json.loads(text, strict=False)              # raw line breaks inside a string
    except ValueError:
        docs = _json_documents(text)
        if docs is not None:                              # "{}{...}", or the whole arguments sent twice
            return docs
        try:                                              # a Python literal: single quotes, None, a trailing comma
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                val = json.loads(json.dumps(ast.literal_eval(text)))
        except Exception:
            val = None
        if not isinstance(val, dict):
            raise
        return val
    if isinstance(val, str) and val.lstrip().startswith("{"):
        val = json.loads(val, strict=False)               # encoded twice
    if isinstance(val, list) and len(val) == 1 and isinstance(val[0], dict):
        val = val[0]
    return {} if val is None else val


def _json_documents(text: str) -> dict[str, Any] | None:
    """The one object that several JSON objects written after each other stand for, or None."""
    import json
    decoder, at, found = json.JSONDecoder(strict=False), 0, []
    while at < len(text):
        try:
            val, at = decoder.raw_decode(text, at)
        except ValueError:
            return None
        if not isinstance(val, dict):
            return None
        if val and val not in found:
            found.append(val)
        while at < len(text) and text[at].isspace():
            at += 1
    return found[0] if len(found) == 1 else None


def parse_tool_arguments(raw: str | dict[str, Any] | None) -> tuple[dict[str, Any], str | None]:
    """Parse streamed tool-call arguments. Returns (input_dict, parse_error).

    Small models and some servers wrap complete arguments in a way that is not strict JSON; those are read as what they
    are. Incomplete arguments are never completed: they stay an error."""
    if isinstance(raw, dict):
        return raw, None
    text = (raw or "").strip()
    if not text:
        return {}, None
    try:
        val = _read_arguments(text)
    except (ValueError, TypeError) as e:
        return {"raw": text}, f"Tool arguments are not valid JSON ({e})"
    if not isinstance(val, dict):
        return {"raw": text}, f"Tool arguments must be a JSON object, got {type(val).__name__}"
    return val, None


class StreamState:
    """Per-stream accumulator. finalize() uses it to return a consistent turn even when the stream
    was interrupted (KeyboardInterrupt / GeneratorExit / error) before completing."""

    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.thinking_parts: list[str] = []
        self.usage: Usage = Usage()
        self.bad_call = False                  # the model tried to call a tool and its server could not read the call
        self.turn: AssistantTurn | None = None

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    @property
    def thinking(self) -> str:
        return "".join(self.thinking_parts)

    def partial_turn(self, native_style: str) -> AssistantTurn:
        """Turn built from what streamed so far. Never contains tool_use blocks (they would dangle)."""
        text = self.text
        blocks: list[Block] = []
        if self.thinking:
            blocks.append(ThinkingBlock(text=self.thinking))
        if text:
            blocks.append(TextBlock(text=text))
        native: Any
        if native_style == "anthropic":
            native = [{"type": "text", "text": text}] if text else [{"type": "text", "text": "[interrupted]"}]
        else:
            native = {"role": "assistant", "content": text or "[interrupted]"}
        return AssistantTurn(blocks=blocks, stop_reason="end_turn", usage=self.usage, native=native)


# ─── Provider Protocol ────────────────────────────────────────────────────
class Provider(Protocol):
    name: str

    def stream(
        self,
        *,
        model: str,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        effort: str | None,
        thinking: bool,
    ) -> Iterator[StreamEvent]:
        """Stream provider responses and yield normalized stream events."""
        ...

    def finalize(self) -> AssistantTurn:
        """Produce the finalized AssistantTurn containing normalized blocks and native payload."""
        ...

    def encode_tool_results(self, results: list[ToolResultBlock]) -> list[dict[str, Any]]:
        """Encode normalized tool results into provider-specific message list."""
        ...

    def supports(self, feature: str) -> bool:
        """Check whether provider/model supports a given feature."""
        ...


# ─── Cancellation of an in-flight HTTP stream ──────────────────────────────

def abort_http_response(resp: Any) -> None:
    """Abort a streaming HTTP response from *another* thread, waking a blocked socket read.

    Closing an httpx response alone does not reliably interrupt a ``recv()`` blocked in a different
    thread, so the underlying socket is shut down (the read then returns immediately).
    Accepts an ``httpx.Response`` or an object exposing one as ``.response`` (SDK stream wrappers).

    When the shutdown succeeds the response is NOT closed here: closing it from this thread sets
    the socket's fd to -1 while the streaming thread may be about to ``poll()`` it again, and a poll
    on fd -1 sleeps for the whole read timeout (seen as Esc leaving the turn hung on "responding").
    The streaming thread closes the response itself when the aborted read unwinds its ``with``.
    """
    import socket as _socket
    import sys as _sys

    target = getattr(resp, "response", None) if not hasattr(resp, "extensions") else resp
    for obj in (target, resp):
        try:
            ns = (getattr(obj, "extensions", None) or {}).get("network_stream")
            sock = ns.get_extra_info("socket") if ns is not None else None
            if sock is not None:
                # Shut down only the READ side, at the plain socket level. A full SHUT_RDWR on a TLS socket (what
                # this did before) poisoned the next request of the process: right after a steer interrupt the
                # following model call died with ``ReadError [Errno 32] Broken pipe`` (reproduced against a local
                # TLS server: 10 of 12 interrupted turns failed with SHUT_RDWR, none with SHUT_RD). SHUT_RD still
                # wakes the blocked read at once; and ssl.SSLSocket.shutdown() is bypassed because it drops the
                # socket's TLS object while the streaming thread is still using it.
                if isinstance(sock, _socket.socket):
                    _socket.socket.shutdown(sock, _socket.SHUT_RD)
                else:
                    sock.shutdown(_socket.SHUT_RD)
                if _sys.platform == "win32":
                    # Winsock's shutdown() does not wake a blocked (or later) recv(); closing does, and
                    # a read on a closed Windows socket fails at once instead of polling fd -1.
                    sock.close()
                return
        except Exception:
            continue
    for obj in (resp, target):
        close = getattr(obj, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def refresh_http_pool(client: Any) -> None:
    """Drop every pooled connection of an SDK / httpx client (the next request opens a fresh one).

    Used before a retry after a transport error (ReadError, Broken pipe, connection reset, ...) so a retry can
    never reuse a dead keep-alive connection. Safe on any object: unknown shapes are ignored."""
    http = getattr(client, "_client", client)
    transports = [getattr(http, "_transport", None), *list((getattr(http, "_mounts", None) or {}).values())]
    for transport in transports:
        close = getattr(transport, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


class StreamCanceller:
    """Per-thread registry of active streaming responses so ``cancel()`` can abort them.

    Providers call :meth:`begin` when a stream starts, wrap each HTTP response in :meth:`track`
    and call :meth:`check` after transport errors; :meth:`cancel` (from any thread) aborts the
    blocked read and makes the streaming thread raise ``KeyboardInterrupt``.
    """

    def __init__(self) -> None:
        import threading as _threading
        self._lock = _threading.Lock()
        self._active: dict[int, Any] = {}
        self._cancelled: set[int] = set()

    @staticmethod
    def _me() -> int:
        import threading as _threading
        return _threading.get_ident()

    def begin(self) -> None:
        with self._lock:
            self._cancelled.discard(self._me())

    def check(self) -> None:
        """Raise KeyboardInterrupt in the streaming thread when its stream was cancelled."""
        me = self._me()
        with self._lock:
            hit = me in self._cancelled
            self._cancelled.discard(me)
        if hit:
            raise KeyboardInterrupt

    def track(self, resp: Any) -> "_Tracked":
        return _Tracked(self, resp)

    def is_cancelled(self) -> bool:
        """True when this thread's stream was cancelled (does not consume the cancel)."""
        with self._lock:
            return self._me() in self._cancelled

    def mark_waiting(self) -> None:
        """Register this thread before the response exists, so an Esc pressed now is not lost."""
        with self._lock:
            self._active.setdefault(self._me(), None)

    def forget_waiting(self) -> None:
        with self._lock:
            if self._active.get(self._me(), 0) is None:
                self._active.pop(self._me(), None)

    def open_stream(self, factory: Any) -> "_CancellableStream":
        """Open an HTTP stream so that cancel() also works while waiting for the first response bytes."""
        return _CancellableStream(self, factory)

    def cancel(self, thread_ident: int | None = None) -> bool:
        """Abort the stream of *thread_ident* (default: every active stream). True if one was hit."""
        with self._lock:
            idents = [thread_ident] if thread_ident is not None else list(self._active)
            hits = [(i, self._active.get(i)) for i in idents]
            for i in idents:
                if i is not None:
                    self._cancelled.add(i)
        aborted = False
        for _, resp in hits:
            if resp is not None:
                abort_http_response(resp)
                aborted = True
        return aborted


class _CancellableStream:
    """Context manager for ``httpx.stream(...)`` that stays cancellable while the server is silent.

    Some gateways send nothing until the whole answer is ready. The request is opened in a helper
    thread and this thread polls for a cancel every 0.1 s instead of blocking in the read."""

    POLL_SECONDS = 0.1

    def __init__(self, owner: StreamCanceller, factory: Any) -> None:
        self.owner = owner
        self.factory = factory
        self._context: Any = None
        self._tracked: _Tracked | None = None

    def __enter__(self) -> Any:
        import threading as _threading
        self.owner.mark_waiting()
        self._context = self.factory()
        result: dict[str, Any] = {}
        opened = _threading.Event()

        def open_in_background() -> None:
            try:
                result["response"] = self._context.__enter__()
            except BaseException as error:
                result["error"] = error
            finally:
                opened.set()

        _threading.Thread(target=open_in_background, daemon=True).start()
        while not opened.wait(self.POLL_SECONDS):
            if self.owner.is_cancelled():
                self._close_later(opened, result)
                self.owner.forget_waiting()
                self.owner.check()
        if "error" in result:
            self.owner.forget_waiting()
            self.owner.check()
            raise result["error"]
        self._tracked = self.owner.track(result["response"])
        try:
            self._tracked.__enter__()
        except BaseException:
            # Cancelled just as the response opened: `with` never calls __exit__ after a failed __enter__,
            # so the response is closed (and forgotten) here instead of staying open in the pool.
            try:
                self.__exit__(None, None, None)
            except Exception:
                pass
            raise
        return result["response"]

    def _close_later(self, opened: Any, result: dict[str, Any]) -> None:
        import threading as _threading

        def close_when_open() -> None:
            opened.wait()
            if "response" in result:
                try:
                    self._context.__exit__(None, None, None)
                except Exception:
                    pass

        _threading.Thread(target=close_when_open, daemon=True).start()

    def __exit__(self, exc_type: Any, *exc: Any) -> None:
        try:
            if self._tracked is not None:
                self._tracked.__exit__(exc_type, *exc)
        finally:
            if self._context is not None:
                self._context.__exit__(exc_type, *exc)


class _Tracked:
    def __init__(self, owner: StreamCanceller, resp: Any) -> None:
        self.owner, self.resp = owner, resp

    def __enter__(self) -> Any:
        me = self.owner._me()
        with self.owner._lock:
            self.owner._active[me] = self.resp
            cancelled = me in self.owner._cancelled
        if cancelled:  # cancelled while connecting
            abort_http_response(self.resp)
            self.owner.check()
        return self.resp

    def __exit__(self, exc_type: Any, *exc: Any) -> None:
        with self.owner._lock:
            self.owner._active.pop(self.owner._me(), None)
        if exc_type is not None and issubclass(exc_type, Exception):
            self.owner.check()  # the aborted read failed (Windows): report it as the cancel it was
