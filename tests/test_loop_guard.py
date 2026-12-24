"""A turn that repeats itself is told, then stopped; approvals fail closed; finished results survive a crash; Esc reaches tools."""
from __future__ import annotations

import _thread
import contextlib
import signal
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from axon.agent.loop_guard import STOP_AT, WARN_AT, LoopGuard
from axon.agent.state import INTERRUPTED_RESULT
from axon.providers.base import AssistantTurn, ToolResultBlock, ToolUseBlock
from axon.session.store import SessionStore
from axon.tools import create_default_registry
from axon.tools.base import Tool, ToolContext
from tests.fakes import FakeProvider, scripted
from tests.test_advisor_auto import auto_agent, bash, verdict
from tests.test_core_helpers import make_agent


def run_same(guard: LoopGuard, n: int, *call: Any) -> list[int]:
    return [guard.note([call])[1] for _ in range(n)]


def test_identical_calls_are_counted() -> None:
    assert run_same(LoopGuard(), 6, "Read", {"path": "x"}, "not found", True) == [0, 2, 3, 4, 5, 6]


def test_progress_starts_the_count_again() -> None:
    g = LoopGuard()
    run_same(g, 5, "Bash", {"command": "pytest"}, "1 failed", True)
    assert g.note([("Edit", {"path": "a", "new": "1"}, "ok", False)])[1] == 0
    assert run_same(g, 2, "Bash", {"command": "pytest"}, "1 failed", True) == [2, 3]


def test_changing_output_is_not_a_loop() -> None:
    g = LoopGuard()
    assert not any(g.note([("Http", {"url": "u"}, f"job at {i}%", False)])[1] for i in range(50))


def test_a_changed_duration_is_the_same_result() -> None:
    g = LoopGuard()
    assert [g.note([("Bash", {"command": "pytest"}, f"1 failed in 0.{i}2s", True)])[1] for i in range(6)][-1] == 6


def test_two_calls_taking_turns_are_a_loop() -> None:
    g = LoopGuard()
    last = [g.note([("Read", {"path": "ab"[i % 2]}, "x", False)])[1] for i in range(12)]
    assert last[-1] == 6


@pytest.mark.parametrize("name,args", [("BashOutput", {"shell_id": "1"}), ("Bash", {"command": "sleep 5; curl localhost"}),
                                       ("Bash", {"command": "gh run view --watch"})])
def test_waiting_is_not_a_loop(name: str, args: dict[str, Any]) -> None:
    assert set(run_same(LoopGuard(), 20, name, args, "still running", False)) == {0}


def test_one_batch_counts_once() -> None:
    assert LoopGuard().note([("Read", {"path": "a"}, "x", False)] * 8)[1] == 0


def test_the_turn_is_warned_then_stopped(workspace: Path) -> None:
    provider = FakeProvider(scripted(*[("Read", {"path": "missing.txt"})] * 50, "never"))
    agent = make_agent(provider, workspace)
    result = agent.run_turn("read it")
    assert result.stop_reason == "loop" and result.tool_calls_count == STOP_AT
    assert "same Read call was made 6 times" in result.final_text
    seen = json.dumps(provider.requests[WARN_AT]["messages"], default=str)
    assert "3 identical `Read` calls in a row" in seen


def test_auto_mode_asks_after_three_blocks(workspace: Path) -> None:
    calls = [bash(f"make x{i}") for i in range(4)]
    agent, _, approvals = auto_agent(workspace, scripted(*calls, "ok"), [verdict("deny", "no")] * 4)
    agent.run_turn("go")
    assert len(approvals) == 1 and "blocked 3 calls in a row" in approvals[0]


def test_auto_mode_ends_the_run_when_nobody_can_be_asked(workspace: Path) -> None:
    agent, _, _ = auto_agent(workspace, scripted(*[bash(f"make x{i}") for i in range(9)], "ok"), [verdict("deny", "no")] * 9)
    agent.on_approval = None
    result = agent.run_turn("go")
    assert result.stop_reason == "blocked" and result.tool_calls_count == 3 and "3 calls in a row" in result.final_text


@pytest.mark.parametrize("answer", [None, "", "maybe", True, "deny"])
def test_only_a_clear_yes_approves(workspace: Path, answer: Any) -> None:
    agent = make_agent(FakeProvider(scripted(("Write", {"path": "a.txt", "content": "x"}), "ok")), workspace, mode="default",
                       on_approval=lambda *_a: answer)
    agent.run_turn("write")
    assert not (workspace / "a.txt").exists()


# ── a crash in the middle of a batch, and Esc ───────────────────────────────

class _Do(Tool):
    name = "Do"
    description = "test"
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    default_permission = "allow"

    def __init__(self, on_run: Any) -> None:
        self.on_run = on_run

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        return str(self.on_run(args["n"], ctx))


class _Look(_Do):
    name = "Look"
    readonly = True


def batch(name: str, n: int) -> AssistantTurn:
    return AssistantTurn(blocks=[ToolUseBlock(id=f"t{i}", name=name, input={"n": i}) for i in range(1, n + 1)], stop_reason="tool_use")


def with_tool(workspace: Path, tool: Tool, turns: list[AssistantTurn], **kw: Any) -> Any:
    registry = create_default_registry()
    registry.register(tool)
    return make_agent(FakeProvider(turns), workspace, registry=registry, **kw)


def results_of(conv: Any) -> dict[str, str]:
    return {b["tool_use_id"]: b["content"] for m in conv.messages if isinstance(m.get("content"), list)
            for b in m["content"] if b.get("type") == "tool_result"}


def test_finished_results_of_a_cut_batch_come_back(workspace: Path) -> None:
    seen: list[Any] = []

    def do(n: int, ctx: ToolContext) -> str:
        if n == 3:        # what another process would load if this one were killed now
            seen.append(SessionStore(workspace).read_conversation(ctx.agent.session.active_session_id))
        return f"done {n}"
    agent = with_tool(workspace, _Do(do), [batch("Do", 3), *scripted("ok")])
    agent.run_turn("go")
    got = results_of(seen[0])
    assert got["t1"] == "done 1" and got["t2"] == "done 2" and got["t3"] == INTERRUPTED_RESULT
    assert seen[0].messages[-1]["role"] == "user" and seen[0].repair() == 0
    after = SessionStore(workspace).read_conversation(agent.session.active_session_id)
    assert results_of(after) == {f"t{i}": f"done {i}" for i in (1, 2, 3)}
    assert sum(1 for m in after.messages if m["role"] == "user") == 2          # the prompt and one message of results


def test_a_cut_batch_followed_by_more_talk_keeps_its_place(workspace: Path) -> None:
    store = SessionStore(workspace)
    store.open("s1")
    store.append_user("go")
    store.append_turn(batch("Do", 2))
    store.append_early_result(ToolResultBlock(tool_use_id="t1", content="done 1"))
    store.append_user("and now?")
    conv = store.read_conversation("s1")
    assert [m["role"] for m in conv.messages] == ["user", "assistant", "user", "user"]
    assert results_of(conv) == {"t1": "done 1", "t2": INTERRUPTED_RESULT}


def test_esc_reaches_tools_that_run_side_by_side(workspace: Path) -> None:
    stopped, started = [], threading.Barrier(3)

    def look(n: int, ctx: ToolContext) -> str:
        started.wait(5)
        stopped.append(ctx.cancelled.wait(5))
        return "late"
    agent = with_tool(workspace, _Look(look), [batch("Look", 2)], parallel_tools=2)

    def press_esc() -> None:
        started.wait(5)
        _thread.interrupt_main()
    # interrupt_main() does nothing while SIGINT is ignored, as it is for tests started from a background job
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        threading.Thread(target=press_esc, daemon=True).start()
        with contextlib.suppress(KeyboardInterrupt):
            agent.run_turn("go")
    finally:
        signal.signal(signal.SIGINT, before)
    end = time.monotonic() + 5
    while len(stopped) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    assert stopped == [True, True]


def test_esc_tells_the_mcp_server(workspace: Path) -> None:
    agent = make_agent(FakeProvider(scripted("ok")), workspace)
    told: list[tuple[int, str]] = []
    tool = _Look(lambda *_a: "")
    tool._connection = SimpleNamespace(client=SimpleNamespace(cancel_thread_call=lambda tid, why: told.append((tid, why))))  # type: ignore[attr-defined]
    agent.registry.register(tool)
    agent._batch_threads = {7: "Look", 8: "Read"}
    agent._cancel_server_calls()
    assert told == [(7, "interrupted by the user")]
