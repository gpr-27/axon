"""One model call: streaming, retries, the per-provider lock and the call record. Part of ``Agent`` (agent/loop.py)."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
import weakref
from typing import Any, Iterator
from axon import interruptible
from axon.errors import ProviderError
from axon.agent.state import StopSafeLock, record_usage
from axon.agent.trace import (
    ContextEditEvent,
    cost_breakdown,
    LLMCallEnd,
    LLMRequestInfo,
    RetryEvent,
)
from axon.providers.base import (
    BAD_CALL,
    AssistantTurn,
    StreamEvent,
    TextBlock,
    TextDelta,
    ThinkingDelta,
    ToolBatchStart,
    ToolUseComplete,
    ToolUseStart,
    Usage,
)
from axon.agent import follow_up
from axon.agent.turn_common import INTERRUPTED_NOTE, _as_float


RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529})
_RETRYABLE_NAMES = ("timeout", "connect", "ratelimit", "overloaded", "internalserver", "remoteprotocol", "readerror")


class _SteerAbort(BaseException):
    """Raised inside a model call that a typed message cuts short (before it started any tool call)."""
_PROVIDER_LOCKS: dict[int, StopSafeLock] = {}
_PROVIDER_LOCKS_GUARD = threading.Lock()


def _provider_lock(provider: Any) -> StopSafeLock:
    """Providers keep per-call state between stream() and finalize(); calls on one
    shared provider instance (e.g. parallel subagents) must not interleave."""
    with _PROVIDER_LOCKS_GUARD:
        lock = _PROVIDER_LOCKS.get(id(provider))
        if lock is None:
            lock = StopSafeLock()
            _PROVIDER_LOCKS[id(provider)] = lock
            _forget_lock_when_collected(provider)
        return lock


def _forget_lock_when_collected(provider: Any) -> None:
    """Drop the provider's lock once the provider is garbage collected, so the table does not grow."""
    try:
        weakref.finalize(provider, _PROVIDER_LOCKS.pop, id(provider), None)
    except TypeError:  # not weak-referenceable: keep the lock
        pass


def _is_transport_failure(exc: BaseException) -> bool:
    """A dropped / reset / broken / timed-out connection, however the provider wrapped it."""
    from axon.providers.transport import _is_connection_error
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if _is_connection_error(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return isinstance(exc, ProviderError) and str(exc).lstrip().lower().startswith(("network error", "cannot connect", "request timed out", "timed out"))


def _is_retryable(exc: BaseException) -> bool:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in RETRYABLE_STATUS
    name = type(exc).__name__.lower()
    cause = type(exc.__cause__).__name__.lower() if exc.__cause__ else ""
    return any(k in name or k in cause for k in _RETRYABLE_NAMES)


class ModelCalls:
    def _record_call(self, turn: AssistantTurn | None, outcome: str, err: BaseException | None, iteration: int,
                     fingerprint: dict[str, Any] | None, context_tokens: int) -> tuple[float, str]:
        """Ledger, usage log, LLMCallEnd and cache status for one finished model call. Returns (cost, model)."""
        cost = 0.0
        call_model = (getattr(turn, "model", None) if turn is not None else None) or self.settings.model
        cut = Usage()
        if turn is not None:
            cost = _as_float(record_usage(self.ledger, call_model, turn.usage, source="main" if not self.is_subagent else self.agent_name))
        elif outcome == "error":
            cut = getattr(self, "_cut_usage", None) or Usage()
            self._cut_usage = Usage()
            if cut.input or cut.output or cut.cache_read or cut.cache_write:
                cost = _as_float(record_usage(self.ledger, call_model, cut, source="main" if not self.is_subagent else self.agent_name))
            else:
                cut = Usage()
        self._last_cut_usage = cut
        t0, t1 = self._last_call_window
        cache_status = None
        if turn is not None and fingerprint is not None:
            cache_status = self._cache_status(fingerprint, turn.usage, iteration, context_tokens,
                                              getattr(turn, "diagnostics", None))
        self._annotate_manifest(cost, cache_status, call_model, turn)
        if turn is not None:
            self._log_usage(call_model, turn.usage, cost, self.agent_name if self.is_subagent else "main", t1 - t0)
        elif cut != Usage():
            self._log_usage(call_model, cut, cost, self.agent_name if self.is_subagent else "main", t1 - t0)
        self._emit(LLMCallEnd(
            iteration=iteration,
            model=call_model,
            usage=turn.usage if turn is not None else cut,
            cost=cost,
            duration_s=max(0.0, t1 - t0),
            stop_reason=turn.stop_reason if turn is not None else "error",
            started_at=t0,
            ended_at=t1,
            tool_use_count=len(turn.tool_uses) if turn is not None else 0,
            text_chars=len(turn.text) if turn is not None else 0,
            outcome=outcome,
            error=str(err) if err else "",
            cost_breakdown=cost_breakdown(call_model, turn.usage if turn is not None else cut) if (turn is not None or cut != Usage()) else {},
            cache_miss_cause=cache_status.cause if cache_status is not None else "",
            cache_miss_detail=self._cache_detail(call_model, turn, cache_status),
            context_used=context_tokens,
            context_window=self.context.context_window(self.settings.model),
        ))
        try:   # the session record keeps the context size too, so a restored turn shows the same gauge
            if isinstance(self._call_meta, dict):
                self._call_meta["context_used"] = int(context_tokens or 0)
                self._call_meta["context_window"] = int(self.context.context_window(self.settings.model) or 0)
        except Exception:
            pass
        if cache_status is not None:
            self._emit(cache_status)
        if not self.is_subagent:
            self._budget_notices()
        return cost, call_model

    def _request_info(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]], iteration: int) -> LLMRequestInfo:
        sys_text = "".join(str(b.get("text", "")) for b in system_blocks)
        markers = sum(1 for b in system_blocks if isinstance(b, dict) and "cache_control" in b)
        markers += sum(1 for t in tool_schemas if isinstance(t, dict) and "cache_control" in t)
        for m in self.conversation.messages[-6:]:
            c = m.get("content")
            if isinstance(c, list):
                markers += sum(1 for b in c if isinstance(b, dict) and "cache_control" in b)
        return LLMRequestInfo(
            iteration=iteration,
            model=self.settings.model,
            max_tokens=self._max_output_tokens(),
            effort=str(self.settings.effort),
            thinking=bool(self.settings.thinking),
            message_count=len(self.conversation.messages),
            system_tokens=int(len(sys_text) / 3.7),
            tool_schema_tokens=int(len(json.dumps(tool_schemas, default=str, separators=(",", ":"))) / 4.0),
            conversation_tokens=self.conversation.token_estimate(),
            tool_count=len(tool_schemas),
            cache_markers=markers,
            provider=str(getattr(self.provider, "name", "")),
            prompt_tools=self._prompt_tools_active(),
        )

    def _prompt_tools_active(self) -> bool:
        """True when the endpoint has no native tool calling and the tools are described in the prompt."""
        check = getattr(self.provider, "_prompt_tools_mode", None)
        try:
            return bool(check()) if callable(check) else False
        except Exception:
            return False

    def _call_model(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]], iteration: int = 0) -> tuple[AssistantTurn | None, str, BaseException | None]:
        """Stream one model call. Returns (turn, outcome, error) with outcome ok|cut|steered|interrupted|error.

        A failure before anything streamed was retried by the provider. A connection lost half-way is asked again here:
        the same request while no text was shown, else ("cut") the turn goes on from the text that arrived."""
        try:
            self._emit(self._request_info(system_blocks, tool_schemas, iteration))
        except Exception:
            pass
        started = time.time()
        try:    # the Messages API task budget (the provider adds it only where the model and endpoint take it)
            self.provider.task_budget_tokens = getattr(self.settings, "task_budget_tokens", None)
        except Exception:
            pass
        steer_on = self.steer_interrupts_on() and not getattr(self, "_no_steer_interrupt", False)
        self._steer_abort = False
        self._call_after_steer, self._after_steer = self._after_steer, False
        self._call_gen += 1
        gen = self._call_gen
        self._call_started = time.monotonic()
        self._stream_events = 0
        self._phase = "streaming"
        watch = self._start_steer_watch(gen) if steer_on else None
        try:
            return self._call_model_inner(system_blocks, tool_schemas, iteration, started, steer_on, gen)
        finally:
            if self._phase == "streaming":
                self._phase = "tools"
            if watch is not None:
                watch[0].set()
                with self._steer_lock():     # a cancel already under way finishes; none can start after this call
                    pass
                watch[1].join(1.0)

    def _refresh_provider_clients(self) -> None:
        for provider in (self.provider, getattr(self, "_side_provider", None)):
            refresh = getattr(provider, "refresh_client", None)
            if callable(refresh):
                try:
                    refresh()
                except Exception:
                    pass

    def _steer_lock(self) -> threading.Lock:
        lock = self.__dict__.get("_steer_cancel_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_steer_cancel_lock", threading.Lock())
        return lock

    def _start_steer_watch(self, gen: int) -> tuple[threading.Event, threading.Thread]:
        """While a call streams, watch for a typed message: a stream blocked on a silent server never yields an
        event to notice it on, so the watcher aborts that read from outside (the provider's own cancel).

        Single-shot and bound to its own call (*gen*): it never cancels a later call's connection, never fires
        in the first moments of a request, and at most once per STEER_MIN_GAP_S."""
        stop = threading.Event()
        ident = threading.get_ident()
        lock = self._steer_lock()

        def run() -> None:
            while not stop.wait(0.05):
                with lock:
                    if stop.is_set() or not self._steer_ready(gen):
                        continue
                    self._steer_abort = True
                    self._last_steer_abort = time.monotonic()
                    self._cancel_provider_stream(ident)
                return
        thread = threading.Thread(target=run, name="axon-steer-watch", daemon=True)
        thread.start()
        return stop, thread

    def _call_model_inner(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]], iteration: int,
                          started: float, steer_on: bool, gen: int | None = None) -> tuple[AssistantTurn | None, str, BaseException | None]:
        attempt = 0
        empty = 0
        spent = Usage()         # by empty and lost replies asked again: they were billed too
        nudge = ""              # said to the model in the next request only, never saved
        healed = False
        gen = self._call_gen if gen is None else gen
        while True:
            partial_text: list[str] = []
            open_calls: list[str] = []
            emitted = streamed = False
            lock = _provider_lock(self.provider)
            try:
                with lock:
                    from axon.providers import toolflow
                    toolflow.set_hints(serial_tools=int(getattr(self.settings, "parallel_tools", 1) or 0) <= 1,
                                       **self._tool_search_hints())
                    from axon.agent import context_edit as _ctx_edit, speed as _speed
                    _ctx_edit.arm(self)       # server-side clearing of old tool results, where the provider and model allow it
                    from axon.agent import client_budget as _cb, client_context as _cc
                    _sent_messages, _client_edit = _cc.view(self, system_blocks, tool_schemas)   # old results stubbed in the request copy only
                    if _client_edit is not None:
                        self._emit(_client_edit)  # one line: 'cleared 12 old tool results · saved ~38k tokens'
                    if nudge:
                        _sent_messages = [*_sent_messages, {"role": "user", "content": nudge}]
                    stream: Iterator[StreamEvent] = self.provider.stream(
                        model=self.settings.model,
                        system=_cb.with_note(self, system_blocks),     # client-side task budget note (no-op with a native one)
                        messages=_sent_messages,
                        tools=tool_schemas,
                        max_tokens=self._max_output_tokens(),
                        effort=_speed.prepare(self, iteration),   # fast-mode flag, auto per-message effort (agent/speed.py)
                        thinking=self.settings.thinking,
                    )
                    think_started: float | None = None
                    for event in stream:
                        if isinstance(event, (TextDelta, ToolUseStart)):
                            emitted = True
                        if isinstance(event, (TextDelta, ToolUseStart, ThinkingDelta)):
                            streamed = True
                        if isinstance(event, ToolUseStart):
                            open_calls.append(event.id)
                        if isinstance(event, (ToolUseStart, ToolBatchStart)):
                            self._phase = "tool_call"       # past this point a typed message waits for the tool boundary
                        if isinstance(event, TextDelta):
                            partial_text.append(event.text)
                        # Thinking blocks are timed the way the live view times them: from the first thinking
                        # chunk to the first text or tool call (or the end of the stream).
                        if isinstance(event, ThinkingDelta):
                            if think_started is None:
                                think_started = time.time()
                        elif think_started is not None and isinstance(event, (TextDelta, ToolBatchStart)):
                            self._think_blocks.append(round(max(0.1, time.time() - think_started), 3))
                            think_started = None
                        self._emit(event)
                        self._stream_events += 1
                        if steer_on and self._steer_ready(gen):
                            self._last_steer_abort = time.monotonic()
                            close = getattr(stream, "close", None)
                            if callable(close):
                                try:
                                    close()
                                except Exception:
                                    pass
                            raise _SteerAbort()
                    if think_started is not None:
                        self._think_blocks.append(round(max(0.1, time.time() - think_started), 3))
                    turn = self.provider.finalize()
                    from axon.agent.exact_count import note_call as _note_call
                    _note_call(self, turn, system_blocks, tool_schemas)   # calibrate the estimate against the reported prompt size
                    _edit_event = _ctx_edit.collect(self)
                    if _edit_event is not None:
                        self._emit(_edit_event)   # one line: 'cleared 12 old tool results · saved ~38k tokens'
                # Some models (Gemini Flash Lite after a tool result) now and then answer with nothing at all: ask again.
                silent = not turn.tool_uses and not turn.text.strip()
                unread = (turn.stop_details or {}).get("reason") == BAD_CALL
                if empty < 2 and turn.stop_reason == "end_turn" and silent:
                    empty += 1
                    spent += turn.usage
                    nudge = follow_up.CALL_AGAIN if unread else follow_up.SAY_SOMETHING if empty == 2 else ""
                    self._note_retry(empty, 2, 0.0, "the model's tool call could not be read" if unread else "the model sent an empty reply",
                                     iteration)
                    continue
                if spent != Usage():
                    turn = replace(turn, usage=spent + turn.usage)
                self._last_call_window = (started, time.time())
                self._reply_silent = silent
                return self._normalize_turn(turn, self._silence(iteration, turn)) if silent else turn, "ok", None
            except (_SteerAbort, KeyboardInterrupt) as stop:
                if isinstance(stop, _SteerAbort) or (self._steer_abort and self._phase == "streaming" and self._steer_pending()):
                    self._last_call_window = (started, time.time())
                    text = "".join(partial_text).rstrip()
                    self._after_steer = True
                    steer_usage = Usage()
                    try:    # the cut call was still processed (and billed) up to here: keep what the provider reported
                        with lock:
                            steer_usage = getattr(self.provider.finalize(), "usage", None) or Usage()
                    except BaseException:
                        pass
                    return AssistantTurn(blocks=[TextBlock(text=text)] if text else [], stop_reason="end_turn",
                                         usage=steer_usage), "steered", None
                text = ""
                usage = Usage()
                try:
                    with lock:
                        t = self.provider.finalize()
                    text = t.text or ""
                    usage = t.usage
                except BaseException:
                    pass
                text = (text or "".join(partial_text)).rstrip()
                full = f"{text}\n\n{INTERRUPTED_NOTE}" if text else INTERRUPTED_NOTE
                self._last_call_window = (started, time.time())
                # Never replay partial tool calls: their arguments are incomplete and unpaired.
                return AssistantTurn(blocks=[TextBlock(text=full)], stop_reason="end_turn", usage=usage), "interrupted", None
            except Exception as e:
                if not emitted and not healed and self._call_after_steer and _is_transport_failure(e):
                    # The call right after a steer interrupt hit a transport error: heal quietly. Evict the whole
                    # connection pool, retry this step at once, and stop interrupting for the rest of the session
                    # (messages are then read at the next step). The user's message is already in the history.
                    healed = True
                    self._steer_paused = True
                    self._refresh_provider_clients()
                    self.journal("steer", {"action": "healed", "error": f"{type(e).__name__}: {e}"[:500], "iteration": iteration})
                    self._emit(ContextEditEvent(cleared_tool_uses=0, cleared_input_tokens=0, message="steering: interrupts paused for this session "
                                     "after a connection error; messages will be read at the next step"))
                    continue
                if streamed and self.max_retries and self._stream_cuts < follow_up.MAX_STREAM_CUTS and (_is_transport_failure(e) or _is_retryable(e)):
                    self._stream_cuts += 1
                    try:       # what was generated until then is billed as well
                        with lock:
                            spent += self.provider.finalize().usage or Usage()
                    except Exception:
                        pass
                    for call_id in open_calls:                    # begun, never run
                        self._emit(ToolUseComplete(id=call_id))
                    text = "".join(partial_text)
                    if text.strip():
                        self._note_retry(self._stream_cuts, follow_up.MAX_STREAM_CUTS, 0.0,
                                         "the answer was cut off half-way; it goes on from there", iteration, e)
                        self._last_call_window = (started, time.time())
                        return AssistantTurn(blocks=[TextBlock(text=text)], stop_reason="end_turn", usage=spent), "cut", None
                    delay = 0.0 if self._stream_cuts == 1 else self.retry_backoff_s * 2 ** (self._stream_cuts - 2)
                    self._note_retry(self._stream_cuts, follow_up.MAX_STREAM_CUTS, delay, "the answer was cut off half-way; asking again",
                                     iteration, e)
                    try:
                        interruptible.sleep(delay)
                    except KeyboardInterrupt:
                        self._last_call_window = (started, time.time())
                        return AssistantTurn(blocks=[TextBlock(text=INTERRUPTED_NOTE)], usage=spent), "interrupted", None
                    continue
                if not emitted and attempt < self.max_retries and self._should_retry(e):
                    attempt += 1
                    delay = self.retry_backoff_s * (2 ** (attempt - 1))
                    self._note_retry(attempt, self.max_retries, delay, f"{type(e).__name__}: {e}", iteration)
                    try:
                        interruptible.sleep(delay)
                    except KeyboardInterrupt:
                        return AssistantTurn(blocks=[TextBlock(text=INTERRUPTED_NOTE)]), "interrupted", None
                    continue
                self._last_call_window = (started, time.time())
                self._cut_usage = Usage()
                try:       # a stream cut part-way was still processed (and billed) by the provider: keep what it reported
                    with lock:
                        self._cut_usage = self.provider.finalize().usage
                except BaseException:
                    pass
                self._cut_usage = spent + (self._cut_usage or Usage())
                return None, "error", e

    def _note_retry(self, attempt: int, most: int, delay: float, why: str, iteration: int, exc: BaseException | None = None) -> None:
        self._emit(RetryEvent(attempt=attempt, max_attempts=most, delay_s=delay, error=why, iteration=iteration))
        self.journal("retry", {"attempt": attempt, "max_attempts": most, "delay_s": delay, "iteration": iteration,
                               "error": (f"{why} ({type(exc).__name__}: {exc})" if exc else why)[:1000]})

    def _should_retry(self, exc: BaseException) -> bool:
        """Retry only when the provider did not already retry internally (Axon's own providers do)."""
        if getattr(exc, "retryable", None) is False:
            return False
        if type(self.provider).__module__.startswith("axon.providers"):
            return False
        return _is_retryable(exc)

    def _silence(self, iteration: int, turn: AssistantTurn) -> str:
        """What stands in for the words of a model that wrote none. It says only what is known: how the last step went."""
        if turn.stop_reason == "refusal":
            return "The provider's safety filter stopped this answer. Say it differently, or choose another model with /model."
        if turn.stop_reason == "max_tokens":
            return ("The model used its whole output limit for thinking and wrote no answer. Lower the thinking with /effort, "
                    "or choose another model with /model.")
        if iteration < 2 or not self._last_batch:
            return "The model gave no answer. Ask again, or choose another model with /model."
        call, result = self._last_batch[-1]
        if result.is_error:
            return "The last step failed and the model wrote no answer. Ask again."
        words = call.input if isinstance(call.input, dict) else {}
        if call.name == "BrowserClick" and words.get("text"):
            return f"Clicked “{words['text']}”."
        if call.name == "BrowserNavigate" and words.get("url"):
            return f"Opened {words['url']}."
        return "The last step ran without an error, but the model wrote no answer. Ask again if you expected one."

    @staticmethod
    def _normalize_turn(turn: AssistantTurn, words: str) -> AssistantTurn:
        """Give a reply without words (which providers reject on replay) the *words*; its thinking stays in front of them."""
        thinking = [b for b in turn.blocks if not isinstance(b, TextBlock)]
        native = turn.native if thinking else None
        if isinstance(native, dict):
            native = {**native, "content": words}
        elif isinstance(native, list):
            native = [b for b in native if not (isinstance(b, dict) and b.get("type") == "text")] + [{"type": "text", "text": words}]
        return replace(turn, blocks=[*thinking, TextBlock(text=words)], native=native)
