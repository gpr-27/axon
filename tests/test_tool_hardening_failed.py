"""A command that failed is marked as failed in the result the model sees."""
from __future__ import annotations

import os

import pytest

from axon.providers.base import ToolUseBlock
from axon.untrusted import unwrap
from tests.fakes import FakeProvider
from tests.test_core_helpers import make_agent

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX commands")


@pytest.fixture
def run(workspace):
    agent = make_agent(FakeProvider([]), workspace, mode="bypass")
    return lambda name, **args: agent._run_one_inner(ToolUseBlock(id=f"id-{name}", name=name, input=args))


def test_a_failed_command_is_an_error_result_with_the_same_text(run):
    result = run("Bash", command="echo boom; exit 3")
    assert result.is_error and unwrap(result.content).startswith("Command exited with non-zero code 3.\nOutput:\nboom")
    assert run("Bash", command="exit 2").is_error
    assert not run("Bash", command="echo fine").is_error
    assert not run("Bash", command="grep nothing /dev/null").is_error     # exit 1 means "no match"


@pytest.mark.parametrize("tool", ["BashOutput", "Monitor"])
def test_a_failed_background_command_is_an_error_result(run, tool):
    started = run("Bash", command="sleep 0.2; echo boom; exit 4", run_in_background=True)
    shell_id = next(w for w in started.content.replace(".", " ").replace(":", " ").split() if w.startswith("bash_"))
    if tool == "BashOutput":
        from axon.tools.shell import BACKGROUND
        BACKGROUND.get(shell_id).proc.wait(timeout=10)
    result = run(tool, shell_id=shell_id)
    assert result.is_error and "exited with code 4" in result.content
