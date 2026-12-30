"""The task list: TaskCreate/Update/Get/List, shared with subagents."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from axon.agent.state import FileState, TodoState
from axon.agent.subagent import run_subagent
from axon.errors import ToolError
from axon.permissions.rules import parse_rule
from axon.tools import create_default_registry, restrict_tools
from axon.tools.base import ToolContext
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent
from tests.test_core_subagents import _names

FAMILY = {"TaskCreate", "TaskUpdate", "TaskGet", "TaskList"}


def _ctx(tmp_path, todos=None, agent=None):
    return ToolContext(workspace=tmp_path, file_state=FileState(), todos=todos or TodoState().bind(tmp_path, "s1"),
                       settings=None, agent=agent)


def _call(ctx, name, **args):
    return create_default_registry().get(name).run(args, ctx)


def test_create_link_start_complete(tmp_path):
    ctx = _ctx(tmp_path)
    assert _call(ctx, "TaskCreate", subject="read", description="d").startswith("Created task #1")
    _call(ctx, "TaskCreate", subject="write", description="d")
    _call(ctx, "TaskUpdate", taskId="2", addBlockedBy=["1"])
    with pytest.raises(ToolError, match="waits for #1"):
        _call(ctx, "TaskUpdate", taskId="2", status="in_progress")
    with pytest.raises(ToolError, match="wait for each other"):
        _call(ctx, "TaskUpdate", taskId="1", addBlockedBy=["2"])
    with pytest.raises(ToolError, match="no task #9"):
        _call(ctx, "TaskUpdate", taskId="9", status="completed")
    _call(ctx, "TaskUpdate", taskId="1", status="in_progress", metadata={"a": 1, "b": 2})
    _call(ctx, "TaskUpdate", taskId="1", metadata={"a": None})
    assert ctx.todos.get("1").metadata == {"b": 2}
    assert "Now free to start: #2" in _call(ctx, "TaskUpdate", taskId="1", status="completed")
    assert "Blocks: #2" in _call(ctx, "TaskGet", taskId="1")
    assert _call(ctx, "TaskList").splitlines()[1] == "#2 [pending] write"


def test_ids_are_not_reused_and_old_files_load(tmp_path):
    state = TodoState().bind(tmp_path, "s1")
    state.create("a")
    state.update(state.create("b").id, status="deleted")
    state.wipe()
    assert TodoState().bind(tmp_path, "s1").create("c").id == "3"
    path = state.path()
    path.write_text(json.dumps([{"id": "1", "content": "old", "status": "in_progress", "activeForm": "Doing"}]))
    old = TodoState().bind(tmp_path, "s1")
    assert [(t.id, t.content, t.status, t.active_form, t.owner, t.blocked_by) for t in old.items] == \
        [("1", "old", "in_progress", "Doing", "", [])]
    assert old.create("new").id == "2"


def test_todowrite_keeps_what_it_cannot_say(tmp_path):
    state = TodoState().bind(tmp_path, "s1")
    state.create("a", description="long")
    _call(_ctx(tmp_path, state), "TodoWrite", todos=[{"content": "a", "status": "completed"}, {"content": "b", "status": "pending"}])
    assert [(t.id, t.description) for t in state.items] == [("1", "long"), ("2", "")]


def test_one_in_progress_per_owner_and_release(tmp_path):
    todos = TodoState().bind(tmp_path, "s1")
    for n in "abc":
        todos.create(n)
    sub = SimpleNamespace(is_subagent=True, subagent_task=SimpleNamespace(owner="scout", id="sub-1"), _hook=lambda *a: None)
    _call(_ctx(tmp_path, todos), "TaskUpdate", taskId="1", status="in_progress")
    _call(_ctx(tmp_path, todos, sub), "TaskUpdate", taskId="2", status="in_progress")
    assert [t.owner for t in todos.items] == ["", "scout", ""]
    with pytest.raises(ToolError, match="already in progress for scout"):
        _call(_ctx(tmp_path, todos, sub), "TaskUpdate", taskId="3", status="in_progress")
    with pytest.raises(ToolError, match="TodoWrite would replace"):
        _call(_ctx(tmp_path, todos, sub), "TodoWrite", todos=[])
    assert todos.release("scout") == ["2"] and todos.release("") == []
    assert [(t.status, t.owner) for t in todos.items[:2]] == [("in_progress", ""), ("pending", "")]


def test_hook_keeps_a_task_open(tmp_path):
    hook = lambda event, payload: SimpleNamespace(blocked=event == "TaskCompleted", message="tests fail")  # noqa: E731
    ctx = _ctx(tmp_path, agent=SimpleNamespace(is_subagent=False, _hook=hook))
    _call(ctx, "TaskCreate", subject="a", description="d")
    with pytest.raises(ToolError, match="tests fail"):
        _call(ctx, "TaskUpdate", taskId="1", status="completed")
    assert ctx.todos.get("1").status == "pending"


def test_many_agents_write_at_once(tmp_path):
    todos = TodoState().bind(tmp_path, "s1")
    errors: list[BaseException] = []

    def work(who: str) -> None:
        try:
            for i in range(15):
                task = todos.create(f"{who}-{i}")
                todos.update(task.id, status="in_progress", actor=who)
                todos.update(task.id, status="completed", actor=who)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=work, args=(f"a{n}",)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    again = TodoState().bind(tmp_path, "s1")
    assert sorted(int(t.id) for t in again.items) == list(range(1, 91))
    assert {t.status for t in again.items} == {"completed"}


def test_rules_and_tool_lists_cover_the_family():
    reg = create_default_registry()
    assert FAMILY <= set(reg.visible_names()) and "TodoWrite" not in reg.visible_names() and reg.has("TodoWrite")
    for name in FAMILY:
        for kind in ("allow", "deny"):
            assert parse_rule("TodoWrite").matches(name, {}, kind=kind)
    assert FAMILY <= set(restrict_tools(reg, "Read,TodoWrite").visible_names())
    assert not FAMILY & set(reg.filtered(deny=["TodoWrite"]).names())
    assert "TaskCreate" not in reg.subset(names=[n for n in reg.names() if n != "TaskCreate"]).names()


def test_subagent_uses_the_lead_list_and_gives_tasks_back(workspace):
    prov = FakeProvider(scripted(("TaskUpdate", {"taskId": "1", "status": "in_progress"}), "stopping here"))
    parent = make_agent(prov, workspace)
    parent.session.open("sess_p")
    parent.todos.create("port the lexer")
    seen: list[tuple[str, str]] = []
    release = parent.todos.release
    parent.todos.release = lambda owner: (seen.extend((t.status, t.owner) for t in parent.todos.items), release(owner))[1]
    run_subagent("do task 1", parent, subagent_type="general-purpose", name="scout")
    assert seen == [("in_progress", "scout")]
    assert [(t.status, t.owner) for t in parent.todos.items] == [("pending", "")]
    assert FAMILY <= _names(prov.requests[0]["tools"]) and "TodoWrite" not in _names(prov.requests[0]["tools"])
