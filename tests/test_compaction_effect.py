"""CTX-01, 03, 04, 05, 06, 07, 09: a compaction must free room, keep the request, and never lose facts silently.

Fakes only: the provider below answers summary requests itself and plays scripted turns for the rest."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from axon.agent.trace import CompactionEvent
from axon.providers.base import AssistantTurn, TextBlock, ToolUseBlock, Usage
from tests.fakes import FakeProvider
from tests.test_core_helpers import make_agent

WINDOW = 60_000
SUMMARY = "## Decisions\n- Files are written one at a time.\n\n## Narrative\nThe files are being written in order."


def _tokens(obj: Any) -> int:
    return int(len(json.dumps(obj, default=str)) / 3.7)


class SummarisingProvider(FakeProvider):
    """Plays *turns*; a request without tools that asks for a summary is answered with *summary* and counted.
    Usage is the size of the request, so the context meter behaves as it does with a real provider."""

    def __init__(self, turns: list[AssistantTurn], summary: str | None = SUMMARY, summary_stop: str = "end_turn") -> None:
        super().__init__(turns)
        self.summary, self.summary_stop = summary, summary_stop
        self.summaries: list[str] = []
        self.sent: list[int] = []

    def stream(self, *, model: str, system: Any, messages: Any, tools: Any, **kw: Any):  # type: ignore[override]
        size = _tokens(messages) + int(sum(len(str(b.get("text", ""))) for b in system) / 3.7) + int(len(json.dumps(tools, default=str)) / 4)
        if not tools and "Summarize this conversation" in str(messages[-1].get("content"))[:200]:
            self.summaries.append(messages[-1]["content"])
            if self.summary is None:
                raise RuntimeError("the summary model is unavailable")
            self._last = AssistantTurn(blocks=[TextBlock(text=self.summary)], stop_reason=self.summary_stop,  # type: ignore[arg-type]
                                       usage=Usage(input=size, output=60))
            return iter(())
        self.sent.append(size)
        if self._turns:
            self._turns[0].usage = Usage(input=size, output=50)
        return super().stream(model=model, system=system, messages=messages, tools=tools, max_tokens=kw.get("max_tokens", 0))


def _write(i: int, chars: int = 24_000) -> AssistantTurn:
    body = (f"value_{i} = " + "x" * 60 + "\n") * (chars // 72)
    return AssistantTurn(blocks=[ToolUseBlock(id=f"w{i}", name="Write", input={"path": f"mod_{i}.py", "content": body})], stop_reason="tool_use")


def _say(text: str) -> AssistantTurn:
    return AssistantTurn(blocks=[TextBlock(text=text)], stop_reason="end_turn")


def _agent(provider: Any, workspace: Path, events: list | None = None, window: int = WINDOW, **kw: Any) -> Any:
    kw.setdefault("compact_background", False)
    return make_agent(provider, workspace, events=events, context_limit=window, repo_map=False, **kw)


def _compactions(events: list[Any]) -> list[CompactionEvent]:
    return [e for e in events if isinstance(e, CompactionEvent) and not e.phase and not e.preview]


def _pairs_intact(msgs: list[dict]) -> bool:
    waiting: set[str] = set()
    for m in msgs:
        c = m.get("content")
        for b in c if isinstance(c, list) else []:
            if b.get("type") == "tool_use":
                waiting.add(b["id"])
            elif b.get("type") == "tool_result":
                if b["tool_use_id"] not in waiting:
                    return False
                waiting.discard(b["tool_use_id"])
    return not waiting


THIRD = "Write the fourteen modules. Do NOT change the DB schema, and keep every value name exactly as given."


@pytest.mark.parametrize("background,most", [(False, 2), (True, 3)])      # in the background it starts earlier, at 80%
def test_long_third_turn_needs_few_summaries_and_stays_inside_the_window(workspace: Path, background: bool, most: int) -> None:
    events: list[Any] = []
    prov = SummarisingProvider([_say("ok one"), _say("ok two"), *[_write(i) for i in range(14)], _say("all done")])
    agent = _agent(prov, workspace, events, compact_background=background)
    if background:
        from axon.agent.compaction import BackgroundCompaction
        bg = agent._bg_compact = BackgroundCompaction(agent)
        # the default writer builds a real provider: use this one, on the same worker thread
        bg.summarize = lambda snap, ins: (*agent.context.generate_summary(snap, prov, "m", instructions=ins, quiet=True, cut=snap.cut), "m")
    agent.run_turn("first question")
    agent.run_turn("second question")
    result = agent.run_turn(THIRD)
    assert result.final_text == "all done", result
    assert 1 <= len(prov.summaries) <= most, len(prov.summaries)
    assert max(prov.sent) < WINDOW, prov.sent
    done = _compactions(events)
    assert len(done) >= len(prov.summaries) - 1            # a background one may still be running when the turn ends
    assert all(e.tokens_before - e.tokens_after >= agent.context.threshold() * 0.1 for e in done)
    assert THIRD in [m["content"] for m in agent.conversation.messages if isinstance(m["content"], str)]   # word for word
    assert _pairs_intact(agent.conversation.messages)
    records = [json.loads(ln) for ln in agent.session.active_file.read_text(encoding="utf-8").splitlines()]
    assert sum(r["type"] == "compaction" for r in records) == len(done)
