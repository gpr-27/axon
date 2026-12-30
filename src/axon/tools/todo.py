"""
The task list: TaskCreate, TaskUpdate, TaskGet, TaskList, and the older TodoWrite (callable, not advertised).

The list is persisted per session to ``axon.storage.todos_path(ws, session_id)`` (``sessions/<id>/todos.json``) (see
``TodoState.bind``) so ``--continue`` / ``--resume`` restore it.
"""
from __future__ import annotations
import json
from typing import Any, ClassVar
from axon.errors import ToolError
from axon.tools.base import Tool, ToolContext

def _bind_persistence(ctx: ToolContext) -> None:
    """Attach session persistence to the todo list (no-op when already bound or no session)."""
    todos = ctx.todos
    if getattr(todos, "bound", True) or not hasattr(todos, "bind"):
        return
    session = getattr(getattr(ctx, "agent", None), "session", None)
    if session is None or not hasattr(session, "active_session_id"):
        return
    todos.bind(ctx.workspace, lambda: getattr(session, "active_session_id", "") or "")


def _status(raw: Any) -> str:
    status = str(raw).strip().lower().replace("-", "_").replace(" ", "_")
    return {"done": "completed", "complete": "completed", "todo": "pending", "doing": "in_progress",
            "active": "in_progress"}.get(status, status)


def _actor(ctx: ToolContext) -> str:
    """The name a subagent works under in the list; "" for the lead."""
    agent = getattr(ctx, "agent", None)
    if not getattr(agent, "is_subagent", False):
        return ""
    task = getattr(agent, "subagent_task", None)
    return str(getattr(task, "owner", "") or getattr(task, "id", "") or getattr(agent, "agent_name", "") or "subagent")


def _blocked_by_hook(ctx: ToolContext, event: str, task: Any) -> str:
    """Run the person's TaskCreated / TaskCompleted hooks; the message of one that refuses, else ""."""
    hook = getattr(getattr(ctx, "agent", None), "_hook", None)
    if not callable(hook):
        return ""
    res = hook(event, {"task_id": task.id, "task_type": "todo", "task_subject": task.content,
                       "task_description": task.description})
    return (getattr(res, "message", "") or "no reason given") if getattr(res, "blocked", False) else ""


def _line(todos: Any, t: Any) -> str:
    blockers = [] if t.status == "completed" else todos.open_blockers(t)
    return (f"#{t.id} [{t.status}] {t.content}" + (f" (owner: {t.owner})" if t.owner else "")
            + (f" (blocked by {', '.join('#' + b for b in blockers)})" if blockers else ""))


class _TaskTool(Tool):
    readonly: ClassVar[bool] = False
    default_permission: ClassVar[str] = "allow"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        _bind_persistence(ctx)
        try:
            return self.apply(args, ctx)
        except ValueError as e:
            raise ToolError(str(e)) from e

    def apply(self, args: dict[str, Any], ctx: ToolContext) -> str:
        raise NotImplementedError

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        first = output.splitlines()[0] if output else ""
        return f"error: {first}" if is_error else first


class TaskCreateTool(_TaskTool):
    name: ClassVar[str] = "TaskCreate"
    description: ClassVar[str] = (
        "Add one task to the visible task list and get its id. Use the list for multi-step work (3+ steps, or when the "
        "user gives several tasks); skip it for a single simple request. Call it once per task, then link them with "
        "TaskUpdate (addBlockedBy) when one must wait for another. The list is shared with your subagents."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "subject": {"type": "string", "description": "Short imperative title"},
            "description": {"type": "string", "description": "What has to be done, enough for another agent to do it"},
            "activeForm": {"type": "string", "description": "Shown while in progress, e.g. \"Running tests\""},
            "metadata": {"type": "object", "description": "Any extra keys to keep with the task"},
        },
        "required": ["subject", "description"],
        "additionalProperties": False,
    }

    def apply(self, args: dict[str, Any], ctx: ToolContext) -> str:
        subject = str(args.get("subject") or "").strip()
        if not subject:
            raise ToolError("TaskCreate needs a 'subject'.")
        task = ctx.todos.create(subject, str(args.get("description") or ""), str(args.get("activeForm") or "").strip(),
                                args.get("metadata"))
        refused = _blocked_by_hook(ctx, "TaskCreated", task)
        if refused:
            ctx.todos.update(task.id, status="deleted")
            raise ToolError(f"A TaskCreated hook refused this task: {refused}")
        return f"Created task #{task.id}: {subject}"


class TaskUpdateTool(_TaskTool):
    name: ClassVar[str] = "TaskUpdate"
    description: ClassVar[str] = (
        "Change one task. Set status to in_progress before you start it and completed as soon as it is fully done (not "
        "when tests fail or part is left); deleted removes it. Each agent has at most one task in_progress. A task "
        "cannot start while a task it is blocked by is open."
    )
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "taskId": {"type": "string", "description": "The task's id"},
            "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "deleted"]},
            "subject": {"type": "string"},
            "description": {"type": "string"},
            "activeForm": {"type": "string"},
            "addBlocks": {"type": "array", "items": {"type": "string"}, "description": "Ids that must wait for this task"},
            "addBlockedBy": {"type": "array", "items": {"type": "string"}, "description": "Ids this task must wait for"},
            "owner": {"type": "string", "description": "Name of the subagent it is for; \"\" for nobody"},
            "metadata": {"type": "object", "description": "Keys to set; a key set to null is removed"},
        },
        "required": ["taskId"],
        "additionalProperties": False,
    }

    def apply(self, args: dict[str, Any], ctx: ToolContext) -> str:
        task = ctx.todos.get(args.get("taskId"))
        status = _status(args["status"]) if args.get("status") else None
        if status not in (None, "pending", "in_progress", "completed", "deleted"):
            raise ToolError(f"Status '{status}' is not one of pending, in_progress, completed or deleted.")
        if status == "completed" and task.status != "completed":
            refused = _blocked_by_hook(ctx, "TaskCompleted", task)
            if refused:
                raise ToolError(f"A TaskCompleted hook kept task #{task.id} open: {refused}")
        owner = args.get("owner")
        task, freed = ctx.todos.update(
            task.id, status=status, content=str(args.get("subject") or "").strip() or None,
            description=args.get("description"), active_form=args.get("activeForm"),
            add_blocks=args.get("addBlocks") or [], add_blocked_by=args.get("addBlockedBy") or [],
            owner=None if owner is None else ("" if str(owner).strip().lower() in ("lead", "main") else str(owner).strip()),
            metadata=args.get("metadata"), actor=_actor(ctx))
        out = f"Deleted task #{task.id}: {task.content}" if status == "deleted" else f"Updated task {_line(ctx.todos, task)}"
        if freed:
            out += f"\nNow free to start: {', '.join('#' + i for i in freed)}"
        return out


class TaskGetTool(_TaskTool):
    name: ClassVar[str] = "TaskGet"
    description: ClassVar[str] = "Everything about one task: description, status, owner, what it waits for and what waits for it."
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"taskId": {"type": "string", "description": "The task's id"}},
        "required": ["taskId"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = True

    def apply(self, args: dict[str, Any], ctx: ToolContext) -> str:
        t = ctx.todos.get(args.get("taskId"))
        ids = lambda found: ", ".join("#" + i for i in found) or "nothing"  # noqa: E731
        lines = [f"#{t.id} {t.content}", f"Status: {t.status}", f"Owner: {t.owner or 'nobody'}",
                 f"Blocked by: {ids(t.blocked_by)}", f"Blocks: {ids(ctx.todos.blocks(t.id))}"]
        if t.metadata:
            lines.append(f"Metadata: {json.dumps(t.metadata, ensure_ascii=False, default=str)}")
        return "\n".join(lines + ([f"Description:\n{t.description}"] if t.description else []))


class TaskListTool(_TaskTool):
    name: ClassVar[str] = "TaskList"
    description: ClassVar[str] = "Every task, one line each: id, status, subject, owner and what still blocks it."
    schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}, "additionalProperties": False}
    readonly: ClassVar[bool] = True

    def apply(self, args: dict[str, Any], ctx: ToolContext) -> str:
        return "\n".join(_line(ctx.todos, t) for t in ctx.todos.items) or "No tasks yet."


class TodoWriteTool(Tool):
    name: ClassVar[str] = "TodoWrite"
    description: ClassVar[str] = (
        "Create/update the visible task list for multi-step work (3+ steps, or when the user gives several tasks). "
        "Send the COMPLETE list every time (it replaces the previous one). Status is 'pending', 'in_progress' or "
        "'completed'; keep exactly one item in_progress while working and mark items completed as soon as they are "
        "done. Skip it for trivial single-step requests."
    )
    hidden: ClassVar[bool] = True        # the model is offered TaskCreate and friends; old sessions still call this
    schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "todos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "content": {"type": "string", "minLength": 1},
                        "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
                        "activeForm": {"type": "string"},
                    },
                    "required": ["content", "status"],
                },
                "description": "The complete replacement list of todos",
            }
        },
        "required": ["todos"],
        "additionalProperties": False,
    }
    readonly: ClassVar[bool] = False
    default_permission: ClassVar[str] = "allow"

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        if _actor(ctx):
            raise ToolError("TodoWrite would replace the lead agent's list. Use TaskCreate and TaskUpdate instead.")
        todos = args.get("todos")
        if not isinstance(todos, list):
            raise ToolError("TodoWrite requires 'todos': a list of {content, status} objects.")
        valid = {"pending", "in_progress", "completed"}
        clean = []
        for i, it in enumerate(todos, 1):
            if isinstance(it, str):
                it = {"content": it}
            if not isinstance(it, dict):
                raise ToolError(f"Todo #{i} must be an object with 'content' and 'status'.")
            content = str(it.get("content") or "").strip()
            status = _status(it.get("status") or "pending")
            if not content:
                raise ToolError(f"Todo #{i} has empty 'content'.")
            if status not in valid:
                raise ToolError(f"Todo #{i} has invalid status '{status}'. Use pending, in_progress or completed.")
            entry = {"id": str(it.get("id") or ""), "content": content, "status": status}
            active = str(it.get("activeForm") or "").strip()
            if active:
                entry["activeForm"] = active
            clean.append(entry)
        todos = clean
        _bind_persistence(ctx)
        try:
            ctx.todos.replace(todos)
        except ValueError as e:
            raise ToolError(f"TodoWrite failed: {e}") from e
        return f"Updated todos ({len(ctx.todos.items)} items):\n{ctx.todos.render()}"

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        if is_error:
            return f"error: {output.splitlines()[0] if output else ''}"
        items = args.get("todos") or []
        done = sum(1 for t in items if isinstance(t, dict) and t.get("status") == "completed")
        active = sum(1 for t in items if isinstance(t, dict) and t.get("status") == "in_progress")
        return f"{done}/{len(items)} completed" + (f" · {active} in progress" if active else "")
