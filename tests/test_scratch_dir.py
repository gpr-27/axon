"""Every session has a folder for temporary files that needs no permission question."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from axon import storage
from axon.agent.child_guard import ChildPermissions
from axon.permissions import sandbox
from axon.permissions.engine import PermissionEngine
from axon.tools import create_default_registry
from axon.tools.base import ToolContext
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent


@pytest.fixture
def agent(workspace: Path):
    return make_agent(FakeProvider([]), workspace)


def _engine(agent) -> PermissionEngine:
    engine = PermissionEngine(agent.settings)
    engine.scratch = agent.scratch_dir
    return engine


def _check(engine, tool, mode="default", **args):
    return engine.check(create_default_registry().get(tool), args, mode).outcome


def test_path_is_in_the_session_folder_and_in_the_prompt(agent):
    path = agent.scratch_dir()
    assert path == storage.session_dir(agent.settings.workspace, agent.session.active_session_id, create=False) / "scratch"
    assert not path.exists()
    prompt = "\n".join(b["text"] for b in agent.system_blocks())
    assert "$AXON_SCRATCH_DIR" in prompt
    assert str(path) not in prompt                                # every chat would have a prompt no cache knows
    assert agent.scratch_dir(create=True).is_dir() and agent.scratch_dir() == path


def test_no_question_for_scratch_but_links_and_deny_rules_still_count(agent, tmp_path):
    engine = _engine(agent)
    root = agent.scratch_dir(create=True)
    for mode in ("default", "plan", "acceptEdits", "dontAsk"):
        assert _check(engine, "Write", mode, path=str(root / "a.py"), content="") == "allow", mode
        assert _check(engine, "Read", mode, path=str(root / "a.py")) == "allow", mode
    assert _check(engine, "Write", path=str(root / ".." / "todos.json"), content="") == "ask"
    assert _check(engine, "Write", "plan", path=str(root / ".." / "x"), content="") == "deny"
    if sys.platform != "win32":
        (root / "out").symlink_to(tmp_path)
        assert _check(engine, "Write", path=str(root / "out" / "x"), content="") == "ask"
    engine.seen.note("external", "a page")                       # outside text was read: still no question
    assert _check(engine, "Write", path=str(root / "a.py"), content="") == "allow"
    engine.add_session_rule("deny", f"Edit(/{root}/**)")
    assert _check(engine, "Write", path=str(root / "a.py"), content="") == "deny"


def test_a_link_in_place_of_the_folder_is_not_scratch(agent, tmp_path):
    if sys.platform == "win32":
        pytest.skip("links need rights on Windows")
    path = agent.scratch_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(tmp_path)
    assert not _engine(agent).in_scratch(str(path / "x"))


def test_shell_redirects_into_scratch_fit_an_allow_rule(agent):
    engine = _engine(agent)
    engine.add_session_rule("allow", "Bash(git diff *)")
    agent.scratch_dir(create=True)
    assert _check(engine, "Bash", command='git diff HEAD > "$AXON_SCRATCH_DIR/d.txt"') == "allow"
    assert _check(engine, "Bash", command="git diff HEAD > $AXON_SCRATCH_DIR/../d.txt") == "ask"
    engine.add_session_rule("allow", "Bash(wc *)")
    assert _check(engine, "Bash", command="wc -l < $AXON_SCRATCH_DIR/d.txt") == "allow"
    assert _check(engine, "Bash", command="wc -l < $AXON_SCRATCH_DIR/../chat.json") == "ask"
    engine.add_session_rule("allow", "Bash(AXON_SCRATCH_DIR=* )")
    assert _check(engine, "Bash", command="AXON_SCRATCH_DIR=/etc git diff HEAD > $AXON_SCRATCH_DIR/d") == "ask"
    engine.seen.note("external", "a page")
    assert _check(engine, "Bash", command="git diff HEAD > $AXON_SCRATCH_DIR/d.txt") == "allow"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")
def test_shell_commands_get_the_folder_and_subagents_share_it(agent, workspace):
    ctx = ToolContext(workspace=workspace, file_state=agent.file_state, todos=agent.todos, settings=agent.settings, agent=agent)
    out = create_default_registry().get("Bash").run({"command": 'echo "$AXON_SCRATCH_DIR"; echo hi > "$AXON_SCRATCH_DIR/f"'}, ctx)
    assert str(agent.scratch_dir()) in out and (agent.scratch_dir() / "f").read_text() == "hi\n"
    child = make_agent(FakeProvider([]), workspace)
    child.parent_agent = agent
    assert child.scratch_dir() == agent.scratch_dir()


def test_a_file_tool_finds_the_folder_by_its_name(workspace):
    agent = make_agent(FakeProvider(scripted(("Write", {"path": "$AXON_SCRATCH_DIR/a.txt", "content": "hi\n"}),
                                             ("Read", {"file_path": "${AXON_SCRATCH_DIR}/a.txt"}), "done")), workspace)
    agent.permissions = _engine(agent)
    agent.settings = agent.settings.model_copy(update={"mode": "default"})          # nobody is there to answer a question
    agent.run_turn("x")
    assert (agent.scratch_dir() / "a.txt").read_text() == "hi\n"
    assert "hi" in str(agent.conversation.messages[-2]["content"])
    assert not (workspace / "$AXON_SCRATCH_DIR").exists()


def test_an_isolated_subagent_may_write_there(agent, workspace, tmp_path):
    agent.permissions = _engine(agent)
    agent.scratch_dir(create=True)
    copy = tmp_path / "copy"
    copy.mkdir()
    child = ChildPermissions(agent, copy=copy, cwd=copy)
    reg = create_default_registry()
    assert child.check(reg.get("Write"), {"path": str(agent.scratch_dir() / "a"), "content": ""}).outcome == "allow"
    child.add_session_rule("allow", "Bash(echo *)")
    assert child.check(reg.get("Bash"), {"command": "echo x > $AXON_SCRATCH_DIR/a"}).outcome == "allow"


@pytest.mark.skipif(sandbox.backend()[0] is None, reason="no OS sandbox here")
def test_the_sandbox_lets_commands_write_there(agent, workspace):
    agent.settings = agent.settings.model_copy(update={"sandbox_enabled": True})
    ctx = ToolContext(workspace=workspace, file_state=agent.file_state, todos=agent.todos, settings=agent.settings, agent=agent)
    bash = create_default_registry().get("Bash")
    bash.run({"command": 'echo hi > "$AXON_SCRATCH_DIR/f"'}, ctx)
    assert (agent.scratch_dir() / "f").read_text() == "hi\n"
