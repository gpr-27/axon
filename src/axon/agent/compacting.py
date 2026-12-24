"""When and how the conversation is compacted. Part of ``Agent`` (agent/loop.py)."""
from __future__ import annotations

from typing import Any
from axon.agent.state import record_usage
from axon.agent import large_input
from axon.agent.trace import (
    CompactionEvent,
)
from axon.agent.model_call import _provider_lock
from axon.agent.turn_common import FILE_PATH_KEYS, POST_COMPACT_FILES, POST_COMPACT_FILE_CHARS, WRITE_TOOLS, _as_float


class Compacting:
    # ── compaction ──────────────────────────────────────────────────
    def _compaction_provider(self) -> tuple[Any, str]:
        """The summariser runs on settings.small_model when set (fresh provider), else the main model."""
        from axon.agent import loop as _loop      # looked up there, so a patch of the loop module still applies
        model = self.settings.small_model or self.settings.model
        provider = self.provider
        if model != self.settings.model and type(provider).__module__.startswith("axon.providers"):
            try:
                provider = _loop.make_provider(model, self.settings, role="compact")
            except Exception:
                provider, model = self.provider, self.settings.model
        return provider, model

    def _compact_instructions(self, instructions: str) -> str:
        if instructions:
            return instructions
        try:
            from axon.agent.memory import compact_instructions
            return compact_instructions(self.memory_text())
        except Exception:
            return ""

    def _manual_keep(self, trigger: str) -> int | None:
        """Turns kept word for word by a /compact you typed: just the latest one, as /compact always did, unless
        you set ``compact_keep_turns`` yourself. Automatic compaction uses the setting (default 2)."""
        if trigger == "manual" and "compact_keep_turns" not in getattr(self.settings, "model_fields_set", set()):
            return 1
        return None

    def _generate_summary(self, instructions: str, keep: int | None = None, cut: int | None = None) -> tuple[str | None, Any, str]:
        """(summary, usage, model). When the small model fails (e.g. it belongs to the provider the session
        just switched away from), the main model writes the summary instead of a lossy heuristic one."""
        provider, model = self._compaction_provider()
        text = self._compact_instructions(instructions)
        self._side_provider = provider      # so Esc aborts this stream too (it may not be self.provider)
        try:
            with _provider_lock(provider):
                summary, usage = self.context.generate_summary(self.conversation, provider, model, instructions=text,
                                                               keep_turns=keep, cut=cut)
        finally:
            self._side_provider = None
        if summary is None and provider is not self.provider:
            provider, model = self.provider, self.settings.model
            with _provider_lock(provider):
                summary, usage = self.context.generate_summary(self.conversation, provider, model, instructions=text,
                                                               keep_turns=keep, cut=cut)
        return summary, usage, model

    def compact_preview(self, instructions: str = "") -> str | None:
        """Generate the summary that compaction would use, without changing the conversation."""
        summary, usage, model = self._generate_summary(instructions, self._manual_keep("manual"))
        cost = _as_float(record_usage(self.ledger, model, usage, source="compact")) if usage is not None else 0.0
        if usage is not None:
            self._log_usage(model, usage, cost, "compact")
        n = len(self.conversation.messages)
        t = self.conversation.token_estimate()
        self._emit(CompactionEvent(trigger="preview", messages_before=n, messages_after=n, tokens_before=t, tokens_after=t,
                                   usage=usage, cost=cost, model=model, summary=(summary or "")[:4000], preview=True))
        self._pending_summary = summary
        return summary

    def compact(self, trigger: str = "manual", instructions: str = "", summary: str | None = None,
                usage_in: Any = None, model_in: str = "", cut: int | None = None) -> bool:
        """Summarize older turns (PreCompact hook first) on the cheap model. Pass ``summary`` (e.g. from
        :meth:`compact_preview`) to apply an already generated summary; *usage_in* / *model_in* are what writing it
        cost and *cut* the number of messages it covers (a background summary). Returns True if the conversation really
        became smaller. Nothing is asked for or changed when no cut frees enough; when the summary call fails, the
        checkpoint Axon builds itself is used alone and the event says ``fallback``."""
        if trigger != "background":
            try:
                from axon.agent.compaction import cancel_background
                cancel_background(self)      # its cut no longer matches once this compaction rewrites the history
            except Exception:
                pass
        keep = self._manual_keep(trigger)
        if cut is None and summary is None:
            plan = self.context.plan(self.conversation, trigger, keep)
            cut = plan.cut if plan is not None else 0
        elif cut is None:
            cut = self.context.split_point(self.conversation, keep)     # where compact_preview cut for this summary
        if cut <= 0:
            return False    # no cut frees enough: a paid summary call would change nothing worth it
        res = self._hook("PreCompact", {"trigger": trigger, "custom_instructions": instructions or None})
        if res is not None and getattr(res, "blocked", False):
            n = len(self.conversation.messages)
            t = self.conversation.token_estimate()
            self._emit(CompactionEvent(trigger=trigger, messages_before=n, messages_after=n, tokens_before=t, tokens_after=t, blocked_by_hook=True))
            return False
        before = len(self.conversation.messages)
        tokens_before = self.conversation.token_estimate()
        need = self.context.min_gain(self.conversation, trigger)
        usage, cost, model = None, 0.0, ""
        if summary is not None and usage_in is not None:
            usage, model = usage_in, model_in or self.settings.model
            cost = _as_float(record_usage(self.ledger, model, usage, source="compact"))
            self._log_usage(model, usage, cost, "compact")
        if summary is None:
            summary, usage, model = self._generate_summary(instructions, keep, cut)
            if usage is not None:
                cost = _as_float(record_usage(self.ledger, model, usage, source="compact"))
                self._log_usage(model, usage, cost, "compact")
        original = (self.conversation.messages, getattr(self.conversation, "checkpoint", None), getattr(self.context, "last_receipt", None))
        self.context._summarize_older_turns(self.conversation, summary_text=summary, cut=cut)
        tokens_after = self.conversation.token_estimate()
        changed = self.conversation.messages is not original[0] and tokens_after < tokens_before
        if not changed:         # the summary is no smaller than what it would replace: keep the conversation
            self.conversation.messages, self.conversation.checkpoint, self.context.last_receipt = original  # type: ignore[attr-defined]
            tokens_after = tokens_before
        if trigger != "manual":
            self._consecutive_compactions = 0 if tokens_before - tokens_after >= need else self._consecutive_compactions + 1
        fallback = changed and summary is None
        if fallback:
            summary = str(self.conversation.messages[0].get("content"))
            model = model if usage is not None else ""      # no model wrote this
        if changed and isinstance(getattr(self.context, "last_receipt", None), dict):
            self.context.last_receipt["trigger"] = trigger
        self._emit(CompactionEvent(
            trigger=trigger,
            messages_before=before,
            messages_after=len(self.conversation.messages),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            usage=usage,
            cost=cost,
            model=model,
            summary=(summary or "")[:4000],
            fallback=fallback,
        ))
        self.journal("compact", {"trigger": trigger, "messages_before": before, "messages_after": len(self.conversation.messages),
                                 "tokens_before": tokens_before, "tokens_after": tokens_after, "changed": changed, "fallback": fallback,
                                 "cost_usd": round(float(cost or 0), 6)})
        if changed:
            self.last_compaction = trigger
            # A typed record, so a resumed session replays the compacted history (not everything before it)
            # and its ledger still counts the summary call.
            record: dict[str, Any] = {"messages": self.conversation.messages, "trigger": trigger,
                                      "checkpoint": getattr(self.conversation, "checkpoint", None)}
            if usage is not None and hasattr(usage, "input"):
                record["model"] = model
                record["usage"] = {k: int(getattr(usage, k, 0) or 0) for k in ("input", "output", "cache_read", "cache_write", "reasoning")}
            try:
                self.session.append("compaction", record)
            except Exception:
                pass
            # Re-read instructions and git state from disk, and let SessionStart hooks re-inject context.
            self._git_snapshot = None
            self._repo_map = None
            self.reload_memory()
            self._post_compact_context = self._reread_recent_files()
            if self._session_started and not self.is_subagent:
                self.start_session("compact")
        self._hook("PostCompact", {"trigger": trigger, "compacted": changed,
                                   "compact_summary": (summary or "")[:20_000], "summary": (summary or "")[:4000]})
        return changed

    def _server_compaction_covers(self, system_blocks: list[dict[str, Any]], tool_schemas: list[dict[str, Any]]) -> bool:
        """True while the API compacts by itself (so the client waits), unless the prompt is well past the point
        (the safety net: a tenth of the window over it)."""
        try:
            from axon.agent.compaction import server_active
            if not server_active(self):
                return False
            window = self.context.context_window(self.settings.model)
            return self.context.projected_tokens(self.conversation, system_blocks, tool_schemas) < \
                self.context.threshold(self.settings.model) + window // 10
        except Exception:
            return False

    def _recent_edited_files(self, limit: int = POST_COMPACT_FILES) -> list[str]:
        """Most recently written/edited file paths, newest first, from the turn traces."""
        seen: list[str] = []
        for tr in reversed(self.traces):
            for st in reversed(list(tr.steps)):
                if st.kind != "tool" or st.data.get("name") not in WRITE_TOOLS or st.data.get("is_error"):
                    continue
                inp = st.data.get("input") or {}
                path = next((str(inp.get(k)) for k in FILE_PATH_KEYS if isinstance(inp, dict) and inp.get(k)), "")
                if path and path not in seen:
                    seen.append(path)
                if len(seen) >= limit:
                    return seen
        return seen

    def _reread_recent_files(self) -> str:
        """After compaction the summary loses exact file contents: re-read the files edited most
        recently (capped) so the model keeps working on their current state."""
        total = self.context.reread_chars(self.conversation, POST_COMPACT_FILES * POST_COMPACT_FILE_CHARS)
        files = self._recent_files.load(self._recent_edited_files(), self.settings.workspace, max_chars=POST_COMPACT_FILE_CHARS,
                                        total_chars=total, on_read=self.file_state.record_read)
        from axon.agent import shell_notices
        from axon.agent.subagent import running_note
        # Subagents and background commands as they were at the compaction.
        self._running_subagents = "\n\n".join(t for t in (running_note(self), shell_notices.running_note(self)) if t)
        return "\n\n".join(t for t in (files, self._running_subagents) if t)

    def _refresh_recent_files(self) -> bool:
        """Drop re-read copies whose file changed since. True when the block changed."""
        if not self._recent_files.refresh():
            return False
        self._post_compact_context = "\n\n".join(t for t in (self._recent_files.text(), self._running_subagents) if t)
        return True

    def _recover_from_overflow(self, attempt: int) -> bool:
        """The provider refused the request as too large, or the context filled mid-reply. Shrink oversized
        messages and tool results, and summarize older turns, each attempt harder. True if anything shrank."""
        before = self.conversation.token_estimate()
        # Summarize first: afterwards the old results are placeholders, and an error in them could not reach the summary.
        try:
            self.compact(trigger="overflow")
        except Exception as e:
            self.journal("error", {"error": f"compaction after overflow failed: {type(e).__name__}: {e}"[:2000]})
        # Sized from the request that failed, not the window on record: a provider's real limit can be lower.
        limit = max(large_input.MIN_RECOVERY_LIMIT, before // (4 if attempt == 1 else 16))
        large_input.shrink_messages(self.conversation.messages, limit)
        self.context._trim_large_results(self.conversation)
        if attempt > 1 or self.conversation.token_estimate() > before // 2:
            self.context._evict_stale_results(self.conversation)
        after = self.conversation.token_estimate()
        self.journal("context_overflow", {"attempt": attempt, "tokens_before": before, "tokens_after": after})
        return after < before

    def _drop_from(self, message: dict[str, Any]) -> None:
        """Remove *message* and everything after it. Found by identity: compaction or the history window
        may have shortened the list since the message was added."""
        messages = self.conversation.messages
        index = next((i for i, m in enumerate(messages) if m is message), None)
        if index is not None:
            del messages[index:]
