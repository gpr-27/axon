"""A running tool hands its output to the screen, and "don't ask again this session" passes on what was allowed."""
from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

from axon.tools import create_default_registry
from axon.tools.base import Tool
from fakes import FakeProvider, scripted
from test_core_helpers import make_agent


class Talks(Tool):
    name: ClassVar[str] = "Talks"
    description: ClassVar[str] = "says something while it runs"
    schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {"word": {"type": "string"}}}

    def run(self, args: dict[str, Any], ctx: Any) -> str:
        if ctx.on_output:
            ctx.on_output("half ")
            ctx.on_output("done")
        return "result"


def agent_with(ws: Path, **kw: Any) -> Any:
    registry = create_default_registry()
    registry.register(Talks())
    return make_agent(FakeProvider(scripted(("Talks", {"word": "a"}), "ok")), ws, registry=registry, **kw)


def test_output_reaches_the_screen_and_a_broken_screen_does_not_hurt_the_call(workspace: Path) -> None:
    agent, got = agent_with(workspace), []

    def show(call_id: str, text: str) -> None:
        got.append((call_id, text))
        raise RuntimeError("the screen is gone")
    agent.on_tool_output = show
    agent.run_turn("go")
    assert got == [("t0", "half "), ("t0", "done")]
    assert "result" in str(agent.conversation.messages) and "screen is gone" not in str(agent.conversation.messages)


def test_a_session_grant_carries_the_arguments_and_is_never_widened(workspace: Path) -> None:
    agent, asked = agent_with(workspace, mode="default", on_approval=lambda *a: "always"), []

    def grant(tool: str, args: dict[str, Any]) -> None:
        asked.append((tool, args))
        raise ValueError("no rule for this")
    agent.permissions.grant_session = grant
    agent.run_turn("go")
    assert asked == [("Talks", {"word": "a"})]
    tool = agent.registry.get("Talks")
    assert agent.permissions.check(tool, {"word": "b"}, "default").outcome == "ask"
