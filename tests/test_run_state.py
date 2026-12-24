from pathlib import Path
from typing import Any

import pytest

from axon.agent.run_state import IllegalMove, RunState
from axon.runtime import states as S
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent


def test_illegal_move_raises_in_tests() -> None:
    run = RunState()
    run.finish("end_turn")
    run.cancel()                        # a late Stop changes nothing
    assert run.state == S.COMPLETED
    with pytest.raises(IllegalMove):
        run.to(S.RUNNING)


def test_stop_while_waiting_ends_cancelled() -> None:
    run = RunState()
    with run.waiting():
        run.cancel()
    assert run.state == S.CANCELLING
    run.finish("end_turn")
    assert run.state == S.CANCELLED


def test_a_turn_waits_for_approval_and_ends_completed(workspace: Path) -> None:
    seen: list[str] = []
    agent: Any = None

    def approve(tool: str, args: dict[str, Any], decision: Any) -> str:
        seen.append(agent.run_state.state)
        return "once"

    agent = make_agent(FakeProvider(scripted(("Write", {"path": "y.txt", "content": "hi"}), "ok")), workspace,
                       mode="default", on_approval=approve)
    agent.run_turn("write")
    assert seen == [S.WAITING] and agent.run_state.state == S.COMPLETED
