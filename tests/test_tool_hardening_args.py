"""Every call is checked against the tool's schema in one place before the tool runs."""
from __future__ import annotations

import pytest

from axon.errors import ToolError
from axon.providers.base import ToolUseBlock
from axon.tools import create_default_registry
from axon.tools.registry import check_args

REGISTRY = create_default_registry()


@pytest.mark.parametrize("name, args, words", [
    ("Read", {}, "missing required argument 'path'"),
    ("Read", {"path": "a", "lines": 3}, "unknown argument 'lines'"),
    ("Read", {"path": "a", "offset": "ten"}, "'offset' must be an integer"),
    ("Read", {"path": "a", "offset": True}, "'offset' must be an integer"),
    ("Read", {"path": ["a"]}, "'path' must be a string"),
    ("Read", {"path": "a\ud800"}, "'path' contains lone surrogate"),
    ("Grep", {"pattern": "a\x00b"}, "'pattern' must not contain NUL"),
    ("Bash", {"command": "echo \x00"}, "'command' must not contain NUL"),
    ("Edit", {"path": "a", "old_string": "x", "new_string": "y", "replace_all": "maybe"}, "'replace_all' must be true or false"),
    ("Write", {"path": "a", "content": {"k": 1}}, "'content' must be a string"),
    ("Write", {"path": "a", "content": 5}, "'content' must be a string"),
    ("Git", {"subcommand": "log", "args": "-n 1"}, "'args' must be a list"),
])
def test_bad_arguments_name_the_field(name, args, words):
    with pytest.raises(ToolError) as err:
        check_args(REGISTRY.get(name), args)
    assert words in str(err.value) and str(err.value).startswith(name)


@pytest.mark.parametrize("name, args, expected", [
    ("Read", {"path": "a", "offset": "5", "limit": 10.0, "pages": 3}, {"path": "a", "offset": 5, "limit": 10, "pages": "3"}),
    ("Read", {"file_path": "a", "offset": "", "limit": None}, {"file_path": "a"}),
    ("Bash", {"command": "ls", "run_in_background": "false"}, {"command": "ls", "run_in_background": False}),
    ("Patch", {"diff": "x"}, {"diff": "x"}),
    ("Ls", {"ignore": "*.pyc", "include_hidden": "no"}, {"ignore": "*.pyc", "include_hidden": "no"}),
    ("AskUserQuestion", {"question": "ok?", "options": ["y"]}, {"question": "ok?", "options": ["y"]}),
    ("read_file", {"file_path": "a"}, {"path": "a"}),
])
def test_forms_that_worked_before_still_work(name, args, expected):
    assert check_args(REGISTRY.get(name), args) == expected


def test_mcp_arguments_are_checked_but_not_rewritten():
    class Remote:
        name = "mcp__s__t"
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}

    assert check_args(Remote(), {"n": "5", "extra": 1}) == {"n": "5", "extra": 1}
    with pytest.raises(ToolError, match="missing required argument 'n'"):
        check_args(Remote(), {})


def test_the_agent_checks_before_the_tool_runs(workspace):
    from tests.fakes import FakeProvider
    from tests.test_core_helpers import make_agent

    agent = make_agent(FakeProvider([]), workspace, mode="auto")
    result = agent._run_one_inner(ToolUseBlock(id="t1", name="Grep", input={"pattern": "x", "head_limit": "lots"}))
    assert result.is_error and "'head_limit' must be an integer" in result.content
    assert "Unexpected" not in result.content


@pytest.mark.parametrize("called, args, expected", [
    ("Bash", {"command": "ls", "timeout": 90500}, {"command": "ls", "timeout_s": 91}),
    ("Grep", {"pattern": "x", "context": "2"}, {"pattern": "x", "-C": 2}),
    ("view_file", {"AbsolutePath": "a", "StartLine": 1, "EndLine": 9}, {"path": "a"}),
    ("run_command", {"command": "ls", "Cwd": "/x", "WaitMsBeforeAsync": 5}, {"command": "ls"}),
])
def test_arguments_that_used_to_be_ignored_are_taken_or_dropped(called, args, expected):
    assert check_args(REGISTRY.get(called), args, called) == expected
