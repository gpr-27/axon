"""A plan is approved by a person: yes leaves plan mode and the work starts, no keeps it, and nothing else can answer."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from axon.providers.base import AssistantTurn, ToolUseBlock, Usage
from axon.ui.approve import Answer
from fakes import FakeProvider, scripted
from test_core_helpers import make_agent

PLAN = "1. Write new.txt"


def _call(name: str, **args: Any) -> AssistantTurn:
    return AssistantTurn(blocks=[ToolUseBlock(id=f"c_{name}", name=name, input=args)], stop_reason="tool_use", usage=Usage(input=10, output=5))


def _agent(workspace: Path, before: str | None = None, answers: Any = "once", **kw: Any):
    prov = FakeProvider([_call("ExitPlanMode", plan=PLAN), _call("Write", path="new.txt", content="hi"), scripted("done")[0]])
    agent, asked = make_agent(prov, workspace, **kw), []
    if before is not None:
        agent.set_mode(before)
    agent.set_mode("plan")

    def approve(tool: str, args: dict[str, Any], decision: Any) -> Any:
        asked.append(tool)
        return answers if tool == "ExitPlanMode" else "once"

    agent.on_approval = approve
    return agent, prov, asked


def _said(prov: FakeProvider) -> str:
    return str(prov.requests[-1])


def test_yes_leaves_plan_mode_and_the_work_starts(workspace: Path) -> None:
    agent, prov, asked = _agent(workspace, before="acceptEdits")
    agent.run_turn("plan it")
    assert asked == ["ExitPlanMode"] and agent.settings.mode == "acceptEdits"          # the mode from before the plan
    assert (workspace / "new.txt").read_text() == "hi" and "approved the plan" in _said(prov)
    assert "PLAN MODE ACTIVE" in str(prov.requests[0]) and "PLAN MODE ACTIVE" not in _said(prov)


def test_the_default_mode_still_asks_before_each_change(workspace: Path) -> None:
    agent, _prov, asked = _agent(workspace, before="default")
    agent.run_turn("plan it")
    assert asked == ["ExitPlanMode", "Write"] and agent.settings.mode == "default"


def test_no_with_a_comment_keeps_planning(workspace: Path) -> None:
    agent, prov, asked = _agent(workspace, answers=Answer("deny", "use two files"))
    agent.run_turn("plan it")
    assert asked == ["ExitPlanMode"] and agent.settings.mode == "plan"
    assert not (workspace / "new.txt").exists() and "use two files" in _said(prov)


@pytest.mark.parametrize("answer", ["always", "rule"])
def test_a_yes_is_for_one_plan(workspace: Path, answer: str) -> None:
    agent, prov, asked = _agent(workspace, answers=answer)
    agent.run_turn("plan it")
    agent.set_mode("plan")
    prov._turns[:] = [_call("ExitPlanMode", plan="2. Another"), scripted("done")[0]]
    agent.run_turn("another plan")
    assert asked.count("ExitPlanMode") == 2


def test_an_allow_rule_does_not_approve_a_plan(workspace: Path) -> None:
    from axon.permissions.rules import parse_rule
    agent, _prov, asked = _agent(workspace)
    agent.permissions.allow_rules.append(parse_rule("ExitPlanMode"))
    agent.run_turn("plan it")
    assert asked[0] == "ExitPlanMode"


@pytest.mark.parametrize("subagent", [False, True])
def test_where_nobody_can_answer_the_plan_is_the_result(workspace: Path, subagent: bool) -> None:
    agent, prov, asked = _agent(workspace)
    agent.is_subagent = subagent
    if not subagent:
        agent.on_approval = None
    agent.run_turn("plan it")
    assert not asked and agent.settings.mode == "plan" and not (workspace / "new.txt").exists()
    assert "plan mode stays on" in _said(prov)


def test_an_approved_plan_is_not_shown_a_second_time() -> None:
    from axon.ui.render import tool_result_rows
    from axon.ui.tool_cards import CardCall, output_rows
    said = f"The user approved the plan. Plan mode is off (permission mode: default); go.\n\n{PLAN}"
    assert output_rows(CardCall(1, "ExitPlanMode", {"plan": PLAN}, content=said), 100) == ["Plan approved"]
    shown = "\n".join(tool_result_rows("ExitPlanMode", {"plan": PLAN}, said, False, 100))
    assert "Plan approved" in shown and "new.txt" not in shown
