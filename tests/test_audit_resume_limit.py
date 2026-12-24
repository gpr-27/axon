"""A turn that stops at max_iterations can be resumed with /retry instead of being lost."""
from __future__ import annotations

from pathlib import Path

from axon.commands.session_cmds import RETRY_RESUME_PROMPT, handle_retry
from axon.providers.base import AssistantTurn, ToolUseBlock
from tests.fakes import FakeProvider
from tests.test_core_helpers import make_agent


def _tool_turns(n: int) -> list[AssistantTurn]:
    # A different call each time: the same call with the same result is stopped by the loop guard, not by the step limit.
    return [AssistantTurn(blocks=[ToolUseBlock(id=f"c{i}", name="Ls", input={"path": "." + "/." * i})], stop_reason="tool_use")
            for i in range(n)]


def test_iteration_cap_leaves_the_turn_resumable(workspace: Path) -> None:
    agent = make_agent(FakeProvider(_tool_turns(10)), workspace, max_iterations=3)
    res = agent.run_turn("loop")
    assert res.stop_reason == "max_iterations"
    assert agent.last_failed_turn == {"prompt": "loop", "resume": True}
    assert "/retry" in res.final_text


def test_retry_resumes_with_the_resume_prompt(workspace: Path, monkeypatch) -> None:
    agent = make_agent(FakeProvider(_tool_turns(10)), workspace, max_iterations=3)
    agent.run_turn("loop")
    sent: list[str] = []
    monkeypatch.setattr(agent, "run_turn", lambda text: sent.append(text))
    handle_retry(agent, "")
    assert sent == [RETRY_RESUME_PROMPT]


# ─── auto_continue: the step limit is a checkpoint, not a wall ──────────────

def test_the_main_agent_keeps_going_past_the_step_limit_and_says_so(workspace: Path) -> None:
    from axon.agent.trace import AutoContinueEvent
    from tests.fakes import scripted
    events: list = []
    turns = _tool_turns(7) + scripted("all done")
    agent = make_agent(FakeProvider(turns), workspace, events=events, max_iterations=3, auto_continue=2)
    res = agent.run_turn("long job")
    assert res.stop_reason == "end_turn" and "all done" in res.final_text
    conts = [e for e in events if isinstance(e, AutoContinueEvent)]
    assert [(e.round, e.max_rounds, e.steps, e.total_steps) for e in conts] == [(1, 2, 3, 3), (2, 2, 3, 6)]


def test_after_the_last_automatic_round_it_stops_and_is_resumable(workspace: Path) -> None:
    agent = make_agent(FakeProvider(_tool_turns(20)), workspace, max_iterations=2, auto_continue=1)
    res = agent.run_turn("forever")
    assert res.stop_reason == "max_iterations" and res.iterations == 4
    assert "4 steps" in res.final_text and "1 automatic continuation" in res.final_text
    assert agent.last_failed_turn == {"prompt": "forever", "resume": True}


def test_the_wrap_up_warning_comes_only_before_the_real_stop(workspace: Path) -> None:
    prov = FakeProvider(_tool_turns(20))
    agent = make_agent(prov, workspace, max_iterations=4, auto_continue=1)
    agent.run_turn("go")
    warned = [i for i, r in enumerate(prov.requests) if "step limit" in str(r["messages"][-1])]
    assert warned and min(warned) >= 4          # nothing in the first round of 4, a warning in the last one


def test_max_turns_means_exactly_n_and_subagents_stop_at_their_limit(workspace: Path) -> None:
    from axon.cli import _overrides_from_args, build_parser
    o = _overrides_from_args(build_parser().parse_args(["--max-turns", "5", "-p", "x"]))
    assert o["max_iterations"] == 5 and o["auto_continue"] == 0
    assert _overrides_from_args(build_parser().parse_args(["-p", "x"]))["auto_continue"] == 0     # scripts: exact
    assert _overrides_from_args(build_parser().parse_args([]))["auto_continue"] is None            # interactive: setting
    from axon.agent.trace import AutoContinueEvent
    events: list = []
    sub = make_agent(FakeProvider(_tool_turns(20)), workspace, events=events, max_iterations=2, auto_continue=3)
    sub.is_subagent = True
    sub.run_turn("explore")
    assert not any(isinstance(e, AutoContinueEvent) for e in events)    # a subagent writes its report at its limit
    assert len(sub.provider.requests) <= 3                               # 2 steps + the wrap-up report
