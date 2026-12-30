"""
One piece of background work on the whole screen: a subagent's conversation, drawn with the blocks of the main one, or
what a command prints.

``fullscreen.Screen.view`` puts it where the main conversation stands. It is read again for every frame, from the messages
the subagent works with, so it grows while one looks at it, and it is complete when the work has ended.
"""
from __future__ import annotations

import re
import time
from typing import Any, NamedTuple

from axon.context.messages import STEER_PREFIX, is_summary, split_notices, text_of
from axon.ui import theme as T
from axon.ui import tool_cards
from axon.ui.theme import glyph, sanitize, strip_ansi
from axon.untrusted import unwrap

PROMPT_ROWS = 10             # of a longer message until it is opened
PREVIEW_ROWS = 4             # a long thought or command output shows this many rows until it is opened
PREVIEW_MIN = 8              # shorter ones are simply shown
KEEP_LINES = 20_000          # newest lines of a command's output that one can scroll through
_LIMIT = re.compile(r"\n\n\(You have at most \d+ steps \(model calls\) for this message\.\)\Z")
_CUT = re.compile(r"\n\n\((?:Your previous reply was cut off here|Your unfinished reply was discarded)[^)]*\)\Z")


class Row(NamedTuple):
    text: str
    tag: int | None      # uid of the block it belongs to
    line: Any            # what it was made from; all rows of an opened block share it, and the view holds on to it


def more_row(like: str, n: int) -> str:
    lead = re.match(r"[ │|▎▏]*", strip_ansi(like)).group(0) or "  "  # type: ignore[union-attr]
    return (f"{T.SUBTLE}{lead}{T.RST}{T.MUTED}{glyph('ellipsis')} +{n} row{'s' if n != 1 else ''} "
            f"{glyph('dot')} click to open{T.RST}")


def folded(e: Any, texts: list[str], flipped: bool) -> list[str] | None:
    """The rows of a thought or of a command's output as they are shown; None: all of them. *flipped*: a click opened (a
    long one) or closed (a short one) it."""
    keep = getattr(e, "keep", 0)
    if sum(1 for t in texts if strip_ansi(t).strip(" │|")) < PREVIEW_MIN and not keep:     # short: shown in full, a click folds it
        if not flipped:
            return None
        if e.kind == "thinking":
            return [f"{tool_cards.thinking_label(e.duration)}  {T.DIM}{T.ITALIC}{' '.join(strip_ansi(e.body).split())}{T.RST}"]
        return texts[:1] + [more_row(texts[0], len(texts) - 1)] if len(texts) > 1 else None
    if flipped or len(texts) <= keep:
        return None
    keep = keep or PREVIEW_ROWS
    return texts[:keep] + [more_row(texts[keep - 1], len(texts) - keep)]


def _printed(line: str) -> str:
    """A line as a terminal leaves it: what a progress bar wrote before was drawn over."""
    return sanitize(strip_ansi(line.rstrip("\r").rpartition("\r")[2]))


class TaskView:
    """The rows of one task. ``rows`` may be called for every frame."""

    def __init__(self, agent: Any, ident: str, layout: Any) -> None:
        self.agent, self.ident, self.layout = agent, ident, layout
        self.grown = 0                                   # goes up when something new has come
        self._entries: list[Any] = []
        self._made_from: Any = None
        self._drawn: dict[tuple[Any, ...], list[str]] = {}
        self._last: list[Row] = []
        self._at, self._lines, self._rest, self._dropped = 0, [], "", 0      # a command's output as read so far
        self._slots: list[Any] = []                      # one lasting object for each line of it, for the scroll position

    def entries(self) -> dict[int, Any]:
        return {e.uid: e for e in self._entries}

    def rows(self, width: int, toggled: set[int]) -> list[Row]:
        from axon.ui.agent_panel import task_rows
        task = next((t for t in task_rows(self.agent) if t.id == self.ident), None)
        if task is None:                                 # cleared from the list: the prompt goes back to main
            return self._last
        try:
            self._last = self._conversation(task, width, toggled) if getattr(task, "kind", "agent") == "agent" else self._output(task, width)
        except (RuntimeError, IndexError):               # its thread changed the lists while they were read: the next frame has it
            pass
        return self._last

    # ── a subagent ─────────────────────────────────────────────────────────
    def _conversation(self, task: Any, width: int, toggled: set[int]) -> list[Row]:
        now, live = time.time(), task.status in ("running", "queued", "pending")
        messages = list(getattr(getattr(task.live_agent, "conversation", None) or task.conversation, "messages", None) or ())
        made_from = (len(messages), id(messages[-1]) if messages else 0, task.status, len(task.received))
        if made_from != self._made_from:
            self._made_from = made_from
            self._entries = self._keep(self._read(task, messages))
        self._mark_running(task, messages, live)
        out: list[Row] = []
        level = getattr(getattr(self.agent, "renderer", None), "trace_level", "normal")
        above = 0                                        # rows of the block right above
        for e in [*self._entries, *self._under_way(task, messages, live)]:
            if e.kind == "thinking" and level == "compact":
                continue
            rows = self._block(e, width, now, e.uid in toggled, level != "compact")
            if out and not (e.kind == "tool" and len(rows) == 1 == above):     # calls of one row stand together
                out.append(Row("", None, e))
            above = len(rows) if e.kind == "tool" else 0
            out += [Row(r, e.uid, e) for r in rows]
        end = self._end(task, now, live)
        if end:
            out += [Row("", None, self), Row(f"  {end}", None, self)]
        self.grown = len(messages) + len(task.timeline)
        return out

    def _read(self, task: Any, messages: list[dict[str, Any]]) -> list[Any]:
        """The conversation as blocks. What others sent while the subagent worked travels inside a tool result or a note:
        here it is a message of its own."""
        from axon.ui.render import TranscriptEntry
        from axon.ui.transcript_view import entries_from_messages
        waiting = list(task.received)

        def handed_over(text: str) -> tuple[str, list[dict[str, Any]]]:
            """A tool result without the messages that came with it, and those messages."""
            from axon.agent.state import AGENT_NOTE, LEAD_NOTE
            said = []
            for who, words in list(waiting):
                note = next((n for n in (f"{STEER_PREFIX} {words}", f"{LEAD_NOTE} {words}", f"{AGENT_NOTE}\n\n{words}") if n in text), "")
                if note:
                    text = text.replace(note, "", 1)
                    waiting.remove((who, words))
                    said.append({"role": "user", "content": words, "who": who})
            return (text.rstrip() if said else text), said

        clean: list[dict[str, Any]] = [{"role": "user", "content": task.prompt, "who": "you"}]
        first = True                                     # the next message is the task itself
        for m in messages:
            if not isinstance(m, dict):
                continue
            role, content = m.get("role"), m.get("content")
            if is_summary(m):
                clean.append({"role": "user", "content": text_of(content), "who": "summary"})
                continue
            if role == "tool":
                text, said = handed_over(text_of(content))
                clean += [{**m, "content": text}, *said]
                continue
            if role != "user":
                clean.append(m)
                continue
            results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] if isinstance(content, list) else []
            for b in results:
                text, said = handed_over(text_of(b.get("content")))
                clean += [{"role": "user", "content": [{**b, "content": text}]}, *said]
            text = text_of([b for b in content if b not in results] if results else content).strip()
            if text:
                clean += self._messages(task, text, waiting, first)
                first = False
        out = entries_from_messages(clean, registry=self.layout.registry)
        spoken = [m for m in clean if "who" in m]
        for e in out:
            if e.kind == "turn" and e.body:
                at = next((i for i, m in enumerate(spoken) if str(m["content"]).strip() == e.body.strip()), 0)
                who = spoken.pop(at)["who"] if spoken else "you"
                e.kind, e.title = ("output", "summary") if who == "summary" else ("prompt", who)
        if not messages and task.result_text and task.status == "completed":        # only its report was kept
            out.append(TranscriptEntry("text", 1, body=sanitize(strip_ansi(task.result_text))))
        return [e for e in out if e.kind != "turn"]

    @staticmethod
    def _messages(task: Any, text: str, waiting: list[tuple[str, str]], first: bool) -> list[dict[str, Any]]:
        """A user message of the subagent's conversation, which Axon composed, as what each sender wrote."""
        from axon.agent.state import AGENT_NOTE, LEAD_NOTE
        from axon.ui.history_view import _internal
        heard, text = split_notices(text)
        out = [{"role": "user", "content": line, "who": "axon"} for line in heard]
        text = _CUT.sub("", _LIMIT.sub("", text)).strip()
        if not text or first and task.prompt.strip() and task.prompt.strip() in text and not _internal(text):
            return out                                   # the task itself, with what Axon says about the report: it stands at the top
        parts = re.split(rf"^({re.escape(STEER_PREFIX)}|{re.escape(LEAD_NOTE)}) ", text, flags=re.M)
        for note, words in zip(parts[1::2], parts[2::2]):
            who = "you" if note == STEER_PREFIX else "main"
            out.append({"role": "user", "content": words.strip(), "who": who})
        rest = parts[0].strip()
        if rest.startswith(AGENT_NOTE):
            words = rest[len(AGENT_NOTE):].strip()
            who = next((w for w, said in waiting if said.strip() == words), "a subagent")
            out.append({"role": "user", "content": words, "who": who})
        elif rest and not _internal(rest):
            out.append({"role": "user", "content": rest, "who": "you"})
        for m in out:
            known = next(((w, s) for w, s in waiting if s.strip() == m["content"]), None)
            if known is not None:
                waiting.remove(known)
        return out

    def _keep(self, new: list[Any]) -> list[Any]:
        """*new* with the blocks that were there before: a block one has opened, or scrolled to, stays the same one."""
        def key(e: Any) -> tuple[str, str]:
            return (e.kind, e.id) if e.kind == "tool" and e.id else (e.kind, e.body)
        before: dict[tuple[str, str], list[Any]] = {}
        for e in self._entries:
            before.setdefault(key(e), []).append(e)
        out = []
        for e in new:
            known = before.get(key(e))
            if known:
                old = known.pop(0)
                old.body, old.status, old.summary, old.why = e.body, e.status, e.summary, e.why
                e = old
            out.append(e)
        return out

    def _mark_running(self, task: Any, messages: list[dict[str, Any]], live: bool) -> None:
        """How far each call is: the results of one step join the conversation together, when the last of its calls has ended."""
        asked = bool(messages) and messages[-1].get("role") == "assistant"
        for e in self._entries:
            if e.kind != "tool":
                continue
            began, e.duration = task.calls.get(e.id, (0.0, None))
            if e.summary not in ("(no result)", tool_cards.STOPPED):
                continue
            if e.id in task.fresh:
                text, is_error = task.fresh[e.id]
                e.body, e.status = sanitize(strip_ansi(unwrap(text))), "error" if is_error else "ok"
            elif live and asked:
                e.status, e.started_at = "running", began
            else:
                e.status, e.summary = "error", tool_cards.STOPPED

    def _under_way(self, task: Any, messages: list[dict[str, Any]], live: bool) -> list[Any]:
        """What the model writes just now, and the messages that wait for its next step."""
        from axon.ui.render import TranscriptEntry
        out = []
        now = task.timeline[-1] if task.timeline else {}
        if live and now.get("kind") in ("text", "thinking") and not (messages and messages[-1].get("role") == "assistant"):
            out.append(TranscriptEntry(now["kind"], 0, body=sanitize(strip_ansi(str(now["text"]))), uid=-1))
        queue = getattr(getattr(task.live_agent, "message_queue", None), "items", None) or ()
        waiting = [(it.text, it.origin, it.sender) for it in list(queue)] + list(task.inbox)
        out += [TranscriptEntry("prompt", 0, title="you" if origin == "user" else sender or "main", body=str(text), status="waiting", uid=-2 - i)
                for i, (text, origin, sender) in enumerate(waiting) if origin != "system"]
        return out

    def _block(self, e: Any, width: int, now: float, flipped: bool, preview: bool) -> list[str]:
        if e.kind == "tool":
            return self.layout.call_rows(e, width, now, flipped, preview=preview)
        if e.uid < 0:                                    # it changes with every frame
            return self._draw(e, width, flipped)
        key = (e.uid, width, flipped, len(e.body), e.status, T.RST)
        known = self._drawn.get(key)
        if known is None:
            if len(self._drawn) > 5000:
                self._drawn.clear()
            known = self._drawn[key] = self._draw(e, width, flipped)
        return known

    @staticmethod
    def _draw(e: Any, width: int, flipped: bool) -> list[str]:
        if e.kind == "text":
            return tool_cards.answer_rows(e.body, width)
        if e.kind == "thinking":
            rows = tool_cards.thinking_rows(e.body, width)
            return folded(e, rows, flipped) or rows
        if e.kind == "output":                           # the summary that took the place of earlier steps
            e.keep = 1
            rows = [f"{T.MUTED}{glyph('star')} Earlier steps were summarized to save room{T.RST}"]
            rows += [f"  {T.MUTED}{r}{T.RST}" for r in tool_cards._wrap_plain(e.body, max(20, width - 2), 10_000)]
            return folded(e, rows, flipped) or rows
        if e.title == "axon":
            return tool_cards.notice_rows(e.body, width)
        from axon.ui.input import format_user_prompt_banner
        label = "" if e.title == "you" else e.title
        rows = format_user_prompt_banner(e.body, subagent_label=label, max_w=width).splitlines()
        e.keep = PROMPT_ROWS if len(rows) > PROMPT_ROWS + 2 else 0
        if e.keep and not flipped:
            rows = format_user_prompt_banner(e.body, subagent_label=label, max_w=width, max_rows=e.keep).splitlines()
        return rows + ([f"    {T.MUTED}waits for its next step{T.RST}"] if e.status == "waiting" else [])

    @staticmethod
    def _end(task: Any, now: float, live: bool) -> str:
        """The last row: what it is at, or how it ended."""
        if task.status in ("queued", "pending"):
            return f"{T.MUTED}waits for a free slot{T.RST}"
        if live:
            kind = task.timeline[-1]["kind"] if task.timeline else ""
            if kind == "tool":                           # the running call says so itself
                return ""
            frames = glyph("spinner")
            said = {"text": "writing", "thinking": "thinking"}.get(kind) or ("waiting for the model" if task.timeline else "starting")
            return f"{T.ACCENT}{frames[int(now * 10) % len(frames)] if frames else '*'}{T.RST} {T.MUTED}{said}{T.RST}"
        took = tool_cards._elapsed(task.elapsed_s)
        if task.status == "completed":
            return f"{T.SUCCESS}{glyph('ok')} Done{T.RST} {T.MUTED}in {took}{T.RST}"
        if task.status == "exhausted":
            return f"{T.WARNING}{glyph('warn')} Stopped at its step limit{T.RST} {T.MUTED}after {took}{T.RST}"
        if task.status == "cancelled":
            return f"{T.MUTED}{glyph('fail')} Stopped after {took}{T.RST}"
        why = " ".join(sanitize(strip_ansi(str(task.error_msg or "failed"))).split())
        return f"{T.ERROR}{glyph('fail')} {why}{T.RST}"

    # ── a command and the rest ─────────────────────────────────────────────
    def _output(self, task: Any, width: int) -> list[Row]:
        shell = getattr(task, "shell", None)
        if shell is not None:
            head = [f"  {T.MUTED}$ {T.RST}{T.TEXT}{line}{T.RST}" if i == 0 else f"    {T.TEXT}{line}{T.RST}"
                    for i, line in enumerate(sanitize(str(shell.command)).splitlines())]
            self._read_shell(shell)
            lines, first = [*self._lines, *([_printed(self._rest)] if self._rest else [])], self._dropped
        else:
            head = [f"  {T.TEXT}{line}{T.RST}" for line in sanitize(str(task.prompt or task.title)).splitlines()]
            lines, first = task.transcript(), 0
        out = [Row(r, None, self) for line in head for r in T.wrap_ansi(line, max(10, width - 2))]
        if first:
            log = getattr(shell, "log_path", None)
            where = f": all of it is in {tool_cards.tidy_paths(str(log))}" if log and shell.logged else ""
            out += [Row("", None, self), Row(f"  {T.MUTED}{first:,} earlier lines are not shown{where}{T.RST}", None, self)]
        out.append(Row("", None, self))
        while len(self._slots) < first + len(lines):
            self._slots.append(object())
        for i, line in enumerate(lines, first):
            out += [Row(f"  {r}", None, self._slots[i]) for r in T.hard_wrap_ansi(line.expandtabs(4), max(10, width - 2)) or [""]]
        if not lines:
            out.append(Row(f"  {T.MUTED}{'nothing printed yet' if task.status == 'running' else 'it printed nothing'}{T.RST}", None, self))
        if task.status != "running":
            took = tool_cards._elapsed(task.elapsed_s)
            text, color = {"completed": (f"{glyph('ok')} Done in {took}", T.SUCCESS), "cancelled": (f"{glyph('fail')} Stopped after {took}", T.MUTED)}.get(
                task.status, (f"{glyph('fail')} {task.error_msg or 'failed'} after {took}", T.ERROR))
            out += [Row("", None, self), Row(f"  {color}{text}{T.RST}", None, self)]
        self.grown = first + len(lines)
        return out

    def _read_shell(self, shell: Any) -> None:
        """Take what the command printed since the last frame."""
        stream = shell.stream
        with stream.lock:
            start = max(self._at, stream.base)
            new, self._at = stream.buf[start - stream.base:], stream.base + len(stream.buf)
        if not new:
            return
        *whole, self._rest = (self._rest + new).replace("\r\n", "\n").split("\n")
        self._lines += [_printed(line) for line in whole]
        extra = len(self._lines) - KEEP_LINES
        if extra > 0:
            del self._lines[:extra]
            self._dropped += extra


__all__ = ["PREVIEW_MIN", "PREVIEW_ROWS", "Row", "TaskView", "folded", "more_row"]
