"""A running command's output reaches ToolContext.on_output while it runs."""
import time

import pytest

from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.errors import ToolError
from axon.tools.base import ToolContext
from axon.tools.shell import BashTool, _Live


def _ctx(ws, sink):
    return ToolContext(workspace=ws, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=ws), on_output=sink)


def test_output_arrives_while_the_command_runs_and_never_after(tmp_path):
    got: list[tuple[float, str]] = []
    began = time.monotonic()
    BashTool().run({"command": r"printf '\033[31mfirst\033[0m\n'; sleep 0.8; echo last; (sleep 1.4; echo late) &"},
                   _ctx(tmp_path, lambda t: got.append((time.monotonic() - began, t))))
    ended = time.monotonic() - began
    text = "".join(t for _, t in got)
    assert text.split() == ["first", "last"]            # no colour codes, no line of Axon's own
    assert got[0][0] < 0.7
    time.sleep(1.2)
    assert "late" not in "".join(t for _, t in got) and got[-1][0] <= ended


def test_many_small_writes_are_joined_and_a_failing_screen_does_not_matter(tmp_path):
    got: list[str] = []
    BashTool().run({"command": "for i in $(seq 1 60); do echo $i; sleep 0.01; done"}, _ctx(tmp_path, got.append))
    assert "".join(got).split() == [str(i) for i in range(1, 61)]
    assert len(got) < 40

    def broken(_text):
        raise RuntimeError("no screen")
    assert BashTool().run({"command": "echo fine"}, _ctx(tmp_path, broken)).startswith("fine")
    with pytest.raises(ToolError):
        BashTool().run({"command": "echo x; exit 3"}, _ctx(tmp_path, got.append))
    assert got[-1].strip() == "x"


def test_a_colour_code_cut_in_half_is_held_back():
    got: list[str] = []
    live = _Live(got.append, "__MARK__")
    live.EVERY_S = 0
    for piece in ("a\x1b", "[3", "1mb\x1b[0", "mc\n__MA", "RK__/tmp\n"):
        live.add(piece)
    live.close()
    live.add("too late")
    assert "".join(got) == "abc\n"
