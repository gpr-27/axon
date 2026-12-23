"""The web app wakes an idle lead when a subagent reports, shows who wrote it, and loses no message around the turn's end."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from axon.agent.state import AGENT_NOTE
from axon.agent.subagent import delegate
from axon.features.dash_runtime import Runtime
from axon.providers.base import AssistantTurn, ToolUseBlock, Usage
from fakes import FakeProvider, scripted
from test_core_helpers import make_agent


class Crew(FakeProvider):
    """The lead starts *starts* agents with its first call and says what it read; an agent reports once its gate opens."""

    def __init__(self, starts: int) -> None:
        super().__init__([])
        self.starts, self.gate, self.lead_saw = starts, threading.Event(), []
        self._mine = threading.local()

    def stream(self, **kw: Any) -> Any:
        said = json.dumps(kw["messages"], ensure_ascii=False)
        if "AGENT-JOB" in json.dumps(kw["messages"][:1]):
            assert self.gate.wait(20)
            turn = scripted("REPORT-BODY")[0]
        else:
            self.lead_saw.append(said)
            turn = scripted("READ-IT" if "REPORT-BODY" in said else "IDLE")[0]
            if len(self.lead_saw) == 1 and self.starts:
                turn = AssistantTurn(blocks=[ToolUseBlock(id=f"t{i}", name="Task", input={
                    "description": f"job {i}", "prompt": "AGENT-JOB look", "subagent_type": "general-purpose"})
                    for i in range(self.starts)], stop_reason="tool_use", usage=Usage(input=10, output=5))
        sub = FakeProvider([turn])
        yield from sub.stream(**kw)
        self._mine.last = sub.finalize()

    def finalize(self) -> Any:
        return self._mine.last


@pytest.fixture()
def web(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    made: list[Runtime] = []

    def make(crew: Crew) -> Runtime:
        def own(*_a: Any) -> Crew:                  # like a real provider: one instance per subagent, no shared lock
            twin = Crew(0)
            twin.gate = crew.gate
            return twin
        monkeypatch.setattr("axon.agent.subagent._make_provider", own)
        rt = Runtime("k", make_agent(crew, workspace), workspace)
        rt.attach()
        made.append(rt)
        return rt

    yield make
    for rt in made:
        rt.close()


def _until(check: Any, timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def _events(rt: Runtime, kind: str) -> list[dict[str, Any]]:
    return [e for _seq, e in rt.hub.read(0, 0.01)[0] if e.get("type") == kind]


def test_reports_wake_the_idle_lead_once_and_are_shown_as_the_subagents(web) -> None:
    crew = Crew(2)
    rt = web(crew)
    rt.send("start two")
    _until(lambda: _events(rt, "turn_end") and not rt.busy)          # both run in the background: the lead is free
    asked = len(crew.lead_saw)
    crew.gate.set()
    _until(lambda: len(_events(rt, "turn_end")) == 2 and not rt.busy)
    assert len(crew.lead_saw) == asked + 1, "two reports, one turn"
    assert crew.lead_saw[-1].count("REPORT-BODY") == 2 and AGENT_NOTE in crew.lead_saw[-1]
    assert [e["text"] for e in _events(rt, "user")] == ["start two"]                # no made-up user message
    assert any("sub-1" in e["message"] and "sub-2" in e["message"] for e in _events(rt, "note"))
    assert rt.agent._user_request == "start two"


def test_a_message_sent_while_the_turn_ends_is_never_lost(web) -> None:
    crew = Crew(0)
    rt = web(crew)
    for i in range(25):
        rt.send(f"msg-{i}.")
        time.sleep(0.002 * (i % 7))
    _until(lambda: not rt.busy and not len(rt.agent.message_queue))
    assert all(f"msg-{i}." in crew.lead_saw[-1] for i in range(25))


def test_a_finished_turn_leaves_the_agent_free(web) -> None:
    """The turn's thread used to live a moment longer than the turn: a queued message that started then was refused and lost."""
    rt = web(Crew(0))
    for i in range(60):
        rt.agent.run_turn_threaded(f"turn {i}")
        assert not rt.agent.busy


def test_a_refused_turn_is_sent_again(web) -> None:
    from axon.agent.loop import TurnBusyError
    crew = Crew(0)
    rt = web(crew)
    run, tries = rt.agent.run_turn_threaded, []

    def refuse_once(text: str, **kw: Any) -> Any:
        tries.append(text)
        if len(tries) == 1:
            raise TurnBusyError("a turn is already running")
        return run(text, **kw)

    rt.agent.run_turn_threaded = refuse_once
    rt.send("keep me")
    _until(lambda: not rt.busy)
    assert tries == ["keep me", "keep me"] and "keep me" in crew.lead_saw[-1] and not _events(rt, "error")


def test_the_page_answers_approvals_of_a_turn_a_subagent_started_and_detach_lets_go(web) -> None:
    crew = Crew(1)
    rt = web(crew)
    seen: list[bool] = []
    run = rt.agent.run_turn

    def turn(text: str) -> Any:
        seen.append(rt.agent.on_approval == rt.approver)
        return run(text)

    rt.agent.run_turn = turn
    rt.send("start one")
    _until(lambda: _events(rt, "turn_end") and not rt.busy)
    crew.gate.set()
    _until(lambda: len(_events(rt, "turn_end")) == 2 and not rt.busy)
    assert seen == [True, True] and "REPORT-BODY" in crew.lead_saw[-1]
    rt.detach()
    assert rt.agent.on_agent_message is None and rt.agent.person_present is False


def test_an_agent_nobody_watches_still_waits_for_the_report(workspace: Path) -> None:
    crew = Crew(0)
    crew.gate.set()
    assert "REPORT-BODY" in delegate("AGENT-JOB", make_agent(crew, workspace), subagent_type="general-purpose", description="d")
