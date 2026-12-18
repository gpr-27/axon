"""Regression tests for bugs found reviewing src/axon/agent/."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

from axon.agent.compaction import BackgroundCompaction
from axon.agent.sidecall import parse_json_object
from axon.providers.base import AssistantTurn, TextBlock, Usage
from tests.test_core_helpers import make_agent
from tests.test_steer_interrupt import SlowProvider


def test_parse_json_object_ignores_braces_inside_strings() -> None:
    assert parse_json_object('Decision: {"decision": "deny", "reason": "writes } into config"}') == {
        "decision": "deny", "reason": "writes } into config"}
    assert parse_json_object('x {"a": "{"} y') == {"a": "{"}
    assert parse_json_object('{"decision": "allow"} trailing') == {"decision": "allow"}
    assert parse_json_object("no object here") is None


def test_background_compaction_step_survives_cancel_from_another_thread() -> None:
    """cancel() clears _thread from another thread between the alive check and the join."""
    agent = SimpleNamespace(
        conversation=SimpleNamespace(messages=[{"role": "user", "content": "x"}]),
        context=SimpleNamespace(needs_compaction=lambda *a, **k: True),
        settings=SimpleNamespace(model="m"),
    )
    bg = BackgroundCompaction(agent, summarize=lambda *a: (None, None, ""))

    class RacyThread:
        def is_alive(self) -> bool:
            bg._thread = None          # a /clear cancels right now
            return True

        def join(self, timeout: float | None = None) -> None:
            return None

    bg._thread = RacyThread()          # type: ignore[assignment]
    assert bg.step([], []) is False    # used to raise AttributeError: 'NoneType' object has no attribute 'join'
    bg._thread = RacyThread()          # type: ignore[assignment]
    assert bg.finish(0.01) is False


def test_steer_interrupted_call_is_billed(workspace: Path) -> None:
    """A model call cut by a typed message was processed by the provider: its usage reaches the ledger and the turn."""
    holder: dict[str, Any] = {}

    class Billing(SlowProvider):
        def stream(self, **kw: Any) -> Iterator[Any]:
            self._partial = AssistantTurn(blocks=[], stop_reason="end_turn", usage=Usage(input=1000, output=7))
            yield from super().stream(**kw)
            self._partial = None           # finished: finalize returns the whole turn

        def finalize(self) -> AssistantTurn:
            return self._partial if self._partial is not None else self._last

    def typed(call: int, chunk: int) -> None:
        if call == 1 and chunk == 2:
            holder["agent"].message_queue.push("actually do b", steer=True)

    turns = [AssistantTurn(blocks=[TextBlock(text="I will now do a long thing about a")], stop_reason="end_turn",
                           usage=Usage(input=1000, output=50)),
             AssistantTurn(blocks=[TextBlock(text="ok b")], stop_reason="end_turn", usage=Usage(input=10, output=5))]
    prov = Billing(turns, typed)
    agent = make_agent(prov, workspace)
    holder["agent"] = agent
    res = agent.run_turn("do a")
    assert res.final_text == "ok b" and prov.calls == 2
    assert res.usage.input >= 1010                 # the cut call's 1000 input tokens are counted
    assert agent.ledger.total_input_tokens >= 1010
