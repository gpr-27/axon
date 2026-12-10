"""
Context management: token projection, prompt-cache breakpoints and the compaction ladder.

Rungs (cheapest first):
  1. trim oversized tool outputs
  2. clear stale tool outputs (older than the last few messages)
  3. summarize older turns (via the provider when available, heuristic fallback)

All cuts happen at genuine user-turn boundaries so a tool_result is never orphaned
from its tool_use.
"""
from __future__ import annotations
import json
import re
from contextlib import nullcontext
from typing import Any
from axon.agent.state import Conversation, estimate_content_tokens, is_tool_result_message, is_turn_start
from axon.config import Settings
from axon.waitmarks import waiting

DEFAULT_CONTEXT_WINDOW = 128_000
TRIM_THRESHOLD_CHARS = 8_000
STALE_PLACEHOLDER = "[Result cleared to reclaim context. Re-run the tool if needed.]"

# ── side-panel pruning ────────────────────────────────────────────────
# A browser chat re-sends every earlier page read, observation and screenshot on every model call, though a page
# read goes stale the moment the page changes. This keeps the newest observations whole and reduces the rest to a
# one-line stub (the tool_use / tool_result pairing is untouched, so no provider sees a broken history).
OBSERVATION_STUB = "[Earlier {tool} result cleared: the page may have changed. Run {tool} again if you need it.]"
KEEP_RECENT_READS = 2                 # newest page reads kept whole inside the current turn
STUB_ABOVE_CHARS = 600                # shorter results are kept: they are the cheap "clicked X" lines
_READS = {"BrowserRead", "BrowserExtract", "BrowserDebug"}      # screenshots: tiny text, their picture has its own rule
OBSERVED_MARK = "[Axon in Chrome observed"


def _tool_names(conv: Conversation) -> dict[str, str]:
    """tool_use id -> tool name, from either message format."""
    names: dict[str, str] = {}
    for m in conv.messages:
        if m.get("role") != "assistant":
            continue
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            names[str(call.get("id") or "")] = str(fn.get("name") or call.get("name") or "")
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    names[str(b.get("id") or "")] = str(b.get("name") or "")
    return names


def _results(conv: Conversation) -> list[tuple[int, dict[str, Any], str]]:
    """Every tool result as (message index, the dict holding ``content``/``images``, tool_use id), oldest first."""
    out: list[tuple[int, dict[str, Any], str]] = []
    for i, m in enumerate(conv.messages):
        if m.get("role") == "tool":
            out.append((i, m, result_id(m)))
        elif isinstance(m.get("content"), list):
            out.extend((i, b, result_id(m, b)) for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result")
    return out


def _is_browser(name: str) -> bool:
    return name.startswith("Browser") or name == "WebFetch"


def prune_observations(conv: Conversation, pins: Any = ()) -> int:
    """Shrink stale browser observations in place; returns how many things were cut. Safe to call every model call:
    a stub is never rewritten, so the history prefix stays byte-identical afterwards (prompt caches keep working)."""
    msgs = conv.messages
    starts = [i for i, m in enumerate(msgs) if is_turn_start(m)]
    current = starts[-1] if starts else 0
    names = _tool_names(conv)
    cut = 0
    reads_seen = 0
    newest_image_seen = False
    for idx, holder, tid in reversed(_results(conv)):            # newest first
        if tid in pins:
            continue
        name = names.get(tid, "")
        old_turn = idx < current
        text = holder.get("content")
        is_read = name in _READS
        stub_it = False
        if _is_browser(name) and isinstance(text, str) and text != OBSERVATION_STUB.format(tool=name):
            if old_turn:
                stub_it = len(text) > STUB_ABOVE_CHARS or is_read
            elif is_read:
                reads_seen += 1
                stub_it = reads_seen > KEEP_RECENT_READS
        if stub_it:
            holder["content"] = OBSERVATION_STUB.format(tool=name)
            holder.pop("images", None)
            cut += 1
        elif holder.get("images"):
            if old_turn or newest_image_seen:                       # only the single newest screenshot stays
                holder.pop("images", None)
                cut += 1
            else:
                newest_image_seen = True
    for i, m in enumerate(msgs[:current]):                          # earlier user turns: the auto-observation block + pictures
        if m.get("role") != "user" or is_tool_result_message(m):
            continue
        c = m.get("content")
        if isinstance(c, str) and OBSERVED_MARK in c:
            m["content"] = c[:c.index(OBSERVED_MARK)].rstrip() + "\n[earlier page observation removed]"
            cut += 1
        elif isinstance(c, list):
            kept = [b for b in c if not (isinstance(b, dict) and b.get("type") in ("image", "image_url"))]
            for b in kept:
                if isinstance(b, dict) and b.get("type") == "text" and OBSERVED_MARK in str(b.get("text")):
                    t = str(b["text"])
                    b["text"] = t[:t.index(OBSERVED_MARK)].rstrip() + "\n[earlier page observation removed]"
                    cut += 1
            if len(kept) != len(c):
                cut += len(c) - len(kept)
                m["content"] = kept or "[earlier picture removed]"
    return cut


SUMMARY_SYSTEM = (
    "You are compacting a coding-assistant conversation so work can continue in a fresh context. "
    "Write a dense, factual summary. Preserve: the user's goals and explicit instructions; key decisions; "
    "files read or modified (exact paths) and what changed; commands run and their outcomes; errors and how "
    "they were resolved; open questions; and the precise next steps. Do not invent details. Use markdown headings."
)


def _strip_cache_control(obj: Any) -> None:
    if isinstance(obj, dict):
        obj.pop("cache_control", None)
        for v in obj.values():
            if isinstance(v, (list, dict)):
                _strip_cache_control(v)
    elif isinstance(obj, list):
        for v in obj:
            _strip_cache_control(v)


def _render_for_summary(messages: list[dict[str, Any]], limit_chars: int = 400_000) -> str:
    lines: list[str] = []
    for m in messages:
        role = str(m.get("role", "?"))
        content = m.get("content")
        if isinstance(content, str):
            lines.append(f"[{role}] {content}")
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                t = b.get("type")
                if t == "text":
                    lines.append(f"[{role}] {b.get('text', '')}")
                elif t == "tool_use":
                    lines.append(f"[{role} tool_use {b.get('name')}] {json.dumps(b.get('input', {}), default=str)[:2000]}")
                elif t == "tool_result":
                    lines.append(f"[tool_result] {str(b.get('content', ''))[:3000]}")
                elif t == "image":
                    lines.append(f"[{role}] (image)")
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict):
                fn = tc.get("function", {}) or {}
                lines.append(f"[{role} tool_call {fn.get('name')}] {str(fn.get('arguments', ''))[:2000]}")
    text = "\n".join(lines)
    if len(text) > limit_chars:
        half = limit_chars // 2
        text = text[:half] + "\n[... middle of transcript omitted ...]\n" + text[-half:]
    return text


PIN_MARK = "\n\n[Pinned results kept verbatim]\n"
_PINNED_BLOCK = re.compile(r'<pinned id="([^"]*)" label="[^"]*">\n(.*?)\n</pinned>', re.S)


def result_id(message: dict[str, Any], block: dict[str, Any] | None = None) -> str:
    """tool_use id a tool result answers (a tool_result block, or an OpenAI-style ``tool`` message)."""
    if block is not None:
        return str(block.get("tool_use_id") or "")
    return str(message.get("tool_call_id") or "")


def result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


class ContextManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # tool_use id -> {"label", "tokens"}: results the user pinned (/pin). Never trimmed, evicted or summarised away.
        self.pins: dict[str, dict[str, Any]] = {}
        self.last_receipt: dict[str, Any] | None = None   # the last summary split: sizes, summary, replaced messages (/compact --last)
        from axon.agent.exact_count import ExactCounter
        self.exact = ExactCounter()                       # exact prompt size from the count-tokens endpoint (when it was asked)

    # ── budgeting ───────────────────────────────────────────────────
    def context_window(self, model: str | None = None) -> int:
        """The model's window, capped by the context_limit setting (default: auto, the model's full window)."""
        from axon.providers.registry import effective_context_window
        return effective_context_window(model or self.settings.model, self.settings, default=DEFAULT_CONTEXT_WINDOW)

    def get_effective_budget(self, model: str | None = None) -> int:
        """Usable prompt capacity: the model's context window (less room for the reply)."""
        window = self.context_window(model)
        reserve = min(int(self.settings.max_tokens), window // 4)
        return max(window - reserve, window // 2)

    @staticmethod
    def overhead_tokens(system: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        sys_text = "".join(str(b.get("text", "")) for b in system)
        return max(0, int(len(sys_text) / 3.7)) + max(0, int(len(json.dumps(tools, separators=(",", ":"), default=str)) / 4.0))

    def estimated_tokens(self, conv: Conversation, system: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        return conv.token_estimate() + self.overhead_tokens(system, tools)

    def projected_tokens(self, conv: Conversation, system: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        """The prompt size: the endpoint's exact count when it measured this conversation, else the local estimate."""
        exact = self.exact.value_for(conv, self.settings.model)
        return exact if exact is not None else self.estimated_tokens(conv, system, tools)

    def projected_reading(self, conv: Conversation, system: list[dict[str, Any]], tools: list[dict[str, Any]]) -> tuple[int, bool]:
        exact = self.exact.value_for(conv, self.settings.model)
        return (exact, True) if exact is not None else (self.estimated_tokens(conv, system, tools), False)

    def threshold(self, model: str | None = None) -> int:
        """Auto-compact point: ``compact_at`` (default 75%) of the context window in use, but never past
        the usable part (the reply needs its reserve)."""
        return min(int(self.context_window(model) * float(self.settings.compact_at)), self.get_effective_budget(model))

    def needs_compaction(self, conv: Conversation, system: list[dict[str, Any]], tools: list[dict[str, Any]], model: str | None = None) -> bool:
        return self.projected_tokens(conv, system, tools) > self.threshold(model)

    # ── main entry ──────────────────────────────────────────────────
    def prepare(self, conv: Conversation, system: list[dict[str, Any]], tools: list[dict[str, Any]], model: str | None = None) -> None:
        """Apply sliding window, cheap compaction rungs and prompt-cache breakpoints."""
        if getattr(self.settings, "prune_observations", False):
            prune_observations(conv, self.pins)
        before = len(conv.messages)
        self._apply_sliding_window(conv)
        rewritten = len(conv.messages) != before

        if self.needs_compaction(conv, system, tools, model):
            self._trim_large_results(conv)
        if self.needs_compaction(conv, system, tools, model):
            self._evict_stale_results(conv)
        if self.needs_compaction(conv, system, tools, model) and len(conv.messages) >= 12:
            rewritten = self._summarize_older_turns(conv) or rewritten

        if rewritten:
            self._drop_thinking_blocks(conv)

        self._apply_cache_control(conv, system, tools, model=model)

    def _apply_sliding_window(self, conv: Conversation) -> None:
        if self.settings.max_history_turns <= 0:
            return
        max_msgs = self.settings.max_history_turns * 2
        if len(conv.messages) <= max_msgs:
            return
        start_idx = len(conv.messages) - max_msgs
        while start_idx < len(conv.messages) and not is_turn_start(conv.messages[start_idx]):
            start_idx += 1
        if start_idx >= len(conv.messages):
            # No clean boundary inside the window: fall back to the latest genuine user turn.
            starts = [i for i, m in enumerate(conv.messages) if is_turn_start(m)]
            if not starts:
                return
            start_idx = starts[-1]
        conv.messages = conv.messages[start_idx:]

    @staticmethod
    def _drop_thinking_blocks(conv: Conversation) -> None:
        """Remove thinking blocks from history once its prefix changed (window trim, summary).

        Anthropic signs each thinking block against the conversation before it, so after older
        messages are cut the replayed signatures are rejected with HTTP 400 ("Invalid `signature`
        in `thinking` block"). Thinking is optional context, so dropping it is safe."""
        for m in conv.messages:
            content = m.get("content")
            if m.get("role") != "assistant" or not isinstance(content, list):
                continue
            kept = [b for b in content if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))]
            if kept and len(kept) != len(content):
                m["content"] = kept

    # ── rung 0: cache breakpoints ───────────────────────────────────
    def _apply_cache_control(
        self,
        conv: Conversation,
        system: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str | None = None,
    ) -> None:
        """Place at most 3 Anthropic cache breakpoints (tools, system, conversation prefix).

        Old markers on messages are always removed first so they never accumulate past
        the API limit of 4 breakpoints."""
        for m in conv.messages:
            _strip_cache_control(m.get("content"))
        active_model = model or self.settings.model
        try:
            from axon.providers.registry import ANTHROPIC_MODELS
        except ImportError:
            ANTHROPIC_MODELS = set()  # type: ignore[assignment]
        if not (active_model in ANTHROPIC_MODELS or "claude" in str(active_model).lower()):
            return
        if tools and isinstance(tools[-1], dict):
            tools[-1]["cache_control"] = {"type": "ephemeral"}
        if system and isinstance(system[-1], dict):
            for b in system[:-1]:
                if isinstance(b, dict):
                    b.pop("cache_control", None)
            system[-1]["cache_control"] = {"type": "ephemeral"}
        # Breakpoint on the newest structured message so the prefix is cached for the next call.
        for m in reversed(conv.messages[-4:]):
            content = m.get("content")
            if isinstance(content, list) and content and isinstance(content[-1], dict):
                content[-1]["cache_control"] = {"type": "ephemeral"}
                break

    # ── rung 1 / 2 ──────────────────────────────────────────────────
    def _trim_large_results(self, conv: Conversation) -> None:
        def trim(txt: str) -> str:
            half = 3000
            return txt[:half] + "\n\n[... truncated by Axon context compaction ...]\n\n" + txt[-half:]

        for m in conv.messages:
            content = m.get("content")
            if m.get("role") == "tool" and isinstance(content, str) and len(content) > TRIM_THRESHOLD_CHARS:
                if result_id(m) not in self.pins:
                    m["content"] = trim(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result" and result_id(m, block) not in self.pins:
                        inner = block.get("content", "")
                        if isinstance(inner, str) and len(inner) > TRIM_THRESHOLD_CHARS:
                            block["content"] = trim(inner)

    def _evict_stale_results(self, conv: Conversation) -> None:
        """Clear tool outputs older than the last 4 messages (pairing is preserved)."""
        cutoff = max(0, len(conv.messages) - 4)
        for idx in range(cutoff):
            m = conv.messages[idx]
            content = m.get("content")
            if m.get("role") == "tool":
                if result_id(m) not in self.pins:
                    m["content"] = STALE_PLACEHOLDER
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result" and result_id(m, block) not in self.pins:
                        block["content"] = STALE_PLACEHOLDER

    # ── rung 3 ──────────────────────────────────────────────────────
    def keep_turns(self, override: int | None = None) -> int:
        """Newest user turns kept word for word after the summary: *override*, else ``compact_keep_turns`` (at least 1)."""
        n = override if override is not None else getattr(self.settings, "compact_keep_turns", 2)
        try:
            return max(1, int(n))
        except (TypeError, ValueError):
            return 2

    @staticmethod
    def safe_cut(messages: list[dict[str, Any]], cut: int) -> int:
        """Move *cut* back until the first kept message is not a tool result, so a tool_use and its
        tool_result are never split between the summarized part and the kept tail. 0: nothing can be cut."""
        cut = min(max(0, int(cut)), len(messages))
        while 0 < cut < len(messages) and is_tool_result_message(messages[cut]):
            cut -= 1
        return cut

    def split_point(self, conv: Conversation, keep_turns: int | None = None) -> int:
        """Index of the first message to keep: the start of the ``keep_turns``-th last user turn."""
        keep = self.keep_turns(keep_turns)
        starts = [i for i, m in enumerate(conv.messages) if is_turn_start(m)]
        if len(starts) <= keep:
            # Few (long agentic) turns: cut before an assistant message, keeping the last 4 messages.
            n = len(conv.messages)
            for i in range(n - 4, 1, -1):
                if conv.messages[i].get("role") == "assistant":
                    return self.safe_cut(conv.messages, i)
            return 0
        return self.safe_cut(conv.messages, starts[-keep])

    def _summarize_older_turns(self, conv: Conversation, summary_text: str | None = None, keep_turns: int | None = None,
                               cut: int | None = None) -> bool:
        """Replace older turns with a summary message, cutting at a clean boundary. *cut* (a background summary
        that covers exactly ``messages[:cut]``) overrides the boundary; the messages after it stay untouched."""
        cut = self.split_point(conv, keep_turns) if cut is None else self.safe_cut(conv.messages, cut)
        if cut <= 0:
            return False
        old_msgs = conv.messages[:cut]
        recent = conv.messages[cut:]
        if summary_text is None:
            points: list[str] = []
            for m in old_msgs:
                role = str(m.get("role", "unknown"))
                content = m.get("content", "")
                if isinstance(content, str) and content.strip():
                    points.append(f"- {role.title()}: {content.strip().splitlines()[0][:160]}")
                elif isinstance(content, list):
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                            points.append(f"- {role.title()}: {str(b['text']).strip()[:160]}")
                        elif isinstance(b, dict) and b.get("type") == "tool_use":
                            points.append(f"- Tool: {b.get('name')}")
            summary_text = "\n".join(points[-40:]) or "(no textual content)"
        summary_msg = {
            "role": "user",
            "content": (
                f"[Summary of the earlier conversation ({len(old_msgs)} messages compacted)]\n\n{summary_text.strip()}"
                f"{self._carried_pins(old_msgs)}"
            ),
        }
        if recent and recent[0].get("role") == "user":
            # Keep strict user/assistant alternation: an assistant ack between two user messages.
            conv.messages = [summary_msg, {"role": "assistant", "content": [{"type": "text", "text": "Understood. Continuing from the summary."}]}] + recent
        else:
            conv.messages = [summary_msg] + recent
        try:
            from axon.features.insights import build_receipt
            self.last_receipt = build_receipt(old_msgs, recent, conv.messages, summary_text)
        except Exception:
            pass
        return True

    def _carried_pins(self, old_msgs: list[dict[str, Any]]) -> str:
        """Pinned results from the messages about to be summarised, verbatim, so the summary never loses them."""
        if not self.pins:
            return ""
        found: dict[str, str] = {}
        for m in old_msgs:
            content = m.get("content")
            if isinstance(content, str) and PIN_MARK in content:      # carried by an earlier summary
                for pid, body in _PINNED_BLOCK.findall(content.split(PIN_MARK, 1)[1]):
                    found.setdefault(pid, body)
            elif m.get("role") == "tool" and result_id(m) in self.pins:
                found[result_id(m)] = result_text(content)
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and result_id(m, b) in self.pins:
                        found[result_id(m, b)] = result_text(b.get("content"))
        blocks = [f'<pinned id="{pid}" label="{str(self.pins[pid].get("label", "")).replace(chr(34), chr(39))}">\n{body}\n</pinned>'
                  for pid, body in found.items() if pid in self.pins]
        return PIN_MARK + "\n".join(blocks) if blocks else ""

    def generate_summary(
        self,
        conv: Conversation,
        provider: Any,
        model: str,
        instructions: str = "",
        keep_turns: int | None = None,
        thinking: bool = False,
        quiet: bool = False,
    ) -> tuple[str | None, Any]:
        """Ask the provider for a summary of the turns before the split point.
        Returns (summary or None, usage or None). Does not modify the conversation."""
        cut = self.split_point(conv, keep_turns)
        if cut <= 0:
            return None, None
        transcript = _render_for_summary(conv.messages[:cut])
        ask = "Summarize this conversation transcript for continuation."
        if instructions:
            ask += f"\nAdditional focus: {instructions}"
        try:
            with (nullcontext() if quiet else waiting("compact", model=model)):       # the status line under the spinner says what is happening (not for a background summary)
                stream = provider.stream(
                    model=model,
                    system=[{"type": "text", "text": SUMMARY_SYSTEM}],
                    messages=[{"role": "user", "content": f"{ask}\n\n<transcript>\n{transcript}\n</transcript>"}],
                    tools=[],
                    max_tokens=4096,
                    effort="low",
                    thinking=thinking,
                )
                for _ in stream:
                    pass
                turn = provider.finalize()
        except Exception:
            return None, None
        return ((turn.text or "").strip() or None), getattr(turn, "usage", None)

    def summarize_with_provider(
        self,
        conv: Conversation,
        provider: Any,
        model: str,
        instructions: str = "",
        keep_turns: int | None = None,
    ) -> Any:
        """Summarize older turns with an LLM call and apply it. Returns the call's Usage (or None).
        Falls back to the heuristic summary when the provider fails."""
        if self.split_point(conv, keep_turns) <= 0:
            return None
        summary, usage = self.generate_summary(conv, provider, model, instructions, keep_turns)
        self._summarize_older_turns(conv, summary_text=summary, keep_turns=keep_turns)
        return usage


__all__ = ["ContextManager", "estimate_content_tokens", "DEFAULT_CONTEXT_WINDOW"]
