"""
The console: the agent list and transcripts of subagent_monitor.py, opened from the idle prompt (/subagents, /tasks).

/tasks lists everything that runs: background shells and turns, monitors, MCP calls that moved to the background,
scheduled jobs and subagents, with the same keys: Enter opens a row's output, x stops it. They appear as rows with the
fields of a subagent task, so the list and the transcript do not care what they show. What runs comes first; what ended
follows, newest first. ``open_console`` is also what a key at the prompt calls.
"""
from __future__ import annotations

import re
import time
import zlib
from typing import Any

from axon import platform as plat
from axon.ui.subagent_monitor import MonitorKeys, _keep_unsent, _visible, drive
from axon.ui.theme import sanitize, strip_ansi

_active = False
_cleared: set[str] = set()     # rows cleared from the list with x, subagents apart (the session keeps them)
LIVE = ("running", "queued", "pending")
_QUIET_EVENTS = ("SubagentEvent", "SubagentStep")     # a held retry is the main agent's own: it is printed on close


class _Row:
    """Something that is not a subagent, as a row of the list."""
    kind = "task"
    tool_calls = None
    tokens_consumed = 0
    steps = max_steps = retries = resumes = runs = 0
    agent_type = model = prompt = result_text = activity = stopped_by = state = title = id = label = ""
    status = "running"
    error_msg: str | None = None
    start_time = elapsed_s = ended_at = 0.0
    timeline: list[Any] = []

    def _times(self, started: float, ended: float) -> None:
        running = self.status in LIVE
        self.start_time = started
        self.ended_at = 0.0 if running else ended
        self.elapsed_s = max(0.0, (ended if ended and not running else time.time()) - started) if started else 0.0

    def clear(self) -> None:
        _cleared.add(self.id)


def _number(ident: str, other: int) -> int:
    found = re.search(r"\d+$", ident)
    return int(found.group()) if found else other


class ShellRow(_Row):
    """A background shell as a row of the list."""
    kind = agent_type = "shell"

    def __init__(self, shell: Any, number: int) -> None:
        self.shell = shell
        self.id = self.label = shell.id
        self.index = 10_000 + _number(self.id, number)     # never a subagent's number, so digit keys only open subagents
        self.title = getattr(shell, "title", "") or " ".join(str(shell.command).split())
        state = self.state = str(shell.status)
        by = str(getattr(shell, "stopped_by", "") or "")
        killed = bool(by) or state.endswith(("code -15", "code -9"))
        self.status = "running" if state == "running" else ("completed" if state.endswith("code 0") else "cancelled" if killed else "error")
        self.stopped_by = "lead" if by and by != "the user" else ""
        self._times(float(shell.started or 0.0), float(getattr(shell, "ended_at", 0.0) or 0.0))
        tail = self.transcript(4_000)
        self.activity = tail[-1] if tail else "no output yet"
        self.error_msg = f"{state.replace('exited with', 'exit')}{': ' + tail[-1] if tail else ''}" if self.status == "error" else None
        self.result_text = (tail[-1] if tail else "finished") if self.status == "completed" else ""

    def transcript(self, chars: int = 200_000) -> list[str]:
        """The newest lines it printed, out of the last *chars* characters: this is read for every frame."""
        with self.shell.stream.lock:
            text = str(self.shell.stream.buf[-chars:])
        return [ln for ln in text.splitlines() if ln.strip()][-400:]

    def stop(self) -> bool:
        from axon.tools.shell import BACKGROUND
        BACKGROUND.kill(self.shell.id)
        return True


class TurnRow(_Row):
    """A turn detached with Ctrl+B as a row of the list."""
    kind = agent_type = "turn"

    def __init__(self, tid: str, rec: Any, number: int) -> None:
        self.rec = rec
        self.id = self.label = str(tid)
        self.index = 20_000 + _number(self.id, number)
        self.prompt = str(getattr(rec, "prompt", ""))
        self.title = " ".join(self.prompt.split()) or self.id
        state = self.state = str(getattr(rec, "status", "running"))
        self.status = {"running": "running", "completed": "completed", "interrupted": "cancelled"}.get(state, "error")
        self.error_msg = str(getattr(rec, "error", "") or state) if self.status == "error" else None
        self._times(float(getattr(rec, "started_at", 0.0) or 0.0), float(getattr(rec, "ended_at", 0.0) or 0.0))
        self.elapsed_s = float(getattr(rec, "elapsed_s", 0.0) or 0.0)
        log = list(getattr(rec, "log", []) or [])
        self.activity = str(log[-1]) if log else ""
        final = str(getattr(getattr(rec, "result", None), "final_text", "") or "")
        if self.status == "completed":
            self.result_text = final or self.activity

    def transcript(self) -> list[str]:
        lines = list(getattr(self.rec, "log", []) or [])
        final = str(getattr(getattr(self.rec, "result", None), "final_text", "") or "")
        return lines + (["", *final.splitlines()] if final else [])


class WatchRow(_Row):
    """A Monitor watch on a background shell."""
    kind = agent_type = "monitor"

    def __init__(self, watch: Any) -> None:
        self.watch = watch
        self.id = self.label = watch.id
        self.index = 30_000 + _number(self.id, 0)
        self.title = f"watch {watch.shell.id} for {watch.rx.pattern}" if watch.rx else f"watch {watch.shell.id}"
        if watch.thread.is_alive() and not watch.stopped.is_set():
            self.status, self.state = "running", "watching"
        else:
            self.status = "cancelled" if watch.stopped.is_set() else "completed"
            self.state = self.result_text = watch.ended or "stopped"
        self.stopped_by = "" if watch.stopped_by == "the user" else "lead"
        self.activity = watch.output[-1] if watch.output else "no matching line yet"
        self._times(watch.started, watch.ended_at)

    def transcript(self) -> list[str]:
        return list(self.watch.output)

    def stop(self) -> bool:
        self.watch.stop("the user")
        return True


class McpRow(_Row):
    """An MCP tool call that moved to the background."""
    kind = agent_type = "mcp"

    def __init__(self, task: Any) -> None:
        self.task = task
        self.id = self.label = task.id
        self.index = 40_000 + _number(self.id, 0)
        self.title = f"{task.server}/{task.tool}"
        self.state = task.status
        self.status = {"running": "running", "completed": "completed", "stopped": "cancelled"}.get(task.status, "error")
        if self.status == "running":
            self.activity = task.latest_progress() or "no progress reported yet"
        elif self.status == "error":
            self.error_msg = task.result or "failed"
        else:
            self.result_text = task.result or "finished"
        self._times(task.started, task.ended_at)

    def transcript(self) -> list[str]:
        return sanitize(strip_ansi(self.task.result or self.activity)).splitlines()     # server text

    def stop(self) -> bool:
        from axon.mcp import background
        background.stop(self.task.id)
        return True


class JobRow(_Row):
    """A /loop or CronCreate job of this session."""
    kind = agent_type = "schedule"

    def __init__(self, job: Any, agent: Any) -> None:
        from axon.commands import workspace_cmds as w
        self.job, self.agent = job, agent
        self.id = self.label = job.uid
        self.index = 1_000_000 + zlib.crc32(job.uid.encode())     # uids are unique, job numbers are reused
        self.prompt = w.job_prompt(job)
        self.title = " ".join(self.prompt.split())
        when = w.job_schedule(job)
        runs = f"ran {job.runs} time{'s' if job.runs != 1 else ''}"
        if job.active:
            self.status, self.state = "pending", "scheduled"
            self.activity = f"{when} · next run {w.job_next(job)}"
        else:
            self.status = "cancelled" if job.ended == "cancelled" else "completed"
            self.state = job.ended or "finished"
            self.result_text = f"{self.state}: {when} · {runs}"
            self.activity = f"{when} · {runs}"
        self.ended_at = job.ended_at

    def transcript(self) -> list[str]:
        return [self.activity, "", *self.prompt.splitlines()]

    def stop(self) -> bool:
        from axon.commands import workspace_cmds as w
        stopped = w.stop_loops(self.agent, self.job.uid)
        if self.job.cron is not None:
            w.save_cron_jobs(self.agent)
        return bool(stopped)


# How the result of a call begins that goes on in the background. The rest of that text is for the model.
STARTED = re.compile(r"(?:Started background shell|Still running after \S+ so the command moved to the background as shell|"
                     r"This MCP call is still running, so it moved to background task) (\w+?_\d+)")


def started_by(result: str) -> Any:
    """The work a call left running, found by what its result says; None when this process does not know it."""
    found = STARTED.match(result or "")
    if found is None:
        return None
    ident = found.group(1)
    if ident.startswith("mcp_"):
        from axon.mcp import background
        task = background.get(ident)
        return McpRow(task) if task is not None else None
    from axon.tools.shell import BACKGROUND
    return next((ShellRow(s, 0) for s in BACKGROUND.all() if s.id == ident), None)


def _session(agent: Any) -> str:
    return str(getattr(getattr(agent, "session", None), "active_session_id", "") or "")


def shell_rows(shells: list[Any] | None = None) -> list[Any]:
    try:
        if shells is None:
            from axon.tools.shell import BACKGROUND
            shells = BACKGROUND.all()
        return [ShellRow(sh, i) for i, sh in enumerate(shells) if sh.id not in _cleared]
    except Exception:
        return []


def turn_rows(agent: Any) -> list[Any]:
    turns = getattr(agent, "background_tasks", None)
    if not isinstance(turns, dict):
        return []
    return [TurnRow(tid, rec, i) for i, (tid, rec) in enumerate(list(turns.items())) if str(tid) not in _cleared]


def other_rows(agent: Any) -> list[Any]:
    """Monitors, background MCP calls and scheduled jobs of this session."""
    from axon.mcp import background
    from axon.tools import monitor
    sid = _session(agent)
    jobs = [*(getattr(agent, "past_loops", None) or []), *(getattr(agent, "loops", None) or [])]
    return ([WatchRow(w) for w in list(monitor.history) if w.lead is agent and w.session_id == sid]
            + [McpRow(t) for t in background.tasks() if t.session_id in ("", sid)]
            + [JobRow(j, agent) for j in jobs if j.active or j.session_id in ("", sid)])


def subagent_rows(agent: Any) -> list[Any]:
    mgr = getattr(agent, "subagents", None)
    try:
        return _visible(list(mgr.all_tasks())) if mgr is not None else []
    except Exception:
        return []


def ended_at(row: Any) -> float:
    return getattr(row, "ended_at", 0.0) or (float(getattr(row, "start_time", 0.0) or 0.0) + float(getattr(row, "elapsed_s", 0.0) or 0.0))


def page_rows(agent: Any) -> list[dict[str, Any]]:
    """The background work for a page, subagents apart (they have a list of their own there)."""
    from axon.ui.subagent_monitor import _doing
    return [{"id": r.id, "kind": r.kind, "title": r.title[:300], "command": str(getattr(getattr(r, "shell", None), "command", ""))[:300],
             "status": r.status if r.status not in LIVE else "running", "state": r.state, "doing": _doing(r)[0][:200],
             "started": r.start_time} for r in task_rows(agent) if getattr(r, "kind", "agent") != "agent"]


def task_rows(agent: Any, shells: list[Any] | None = None) -> list[Any]:
    """Everything /tasks lists: what runs, in a stable order (a row must not jump while it is being selected),
    then what ended, newest first."""
    rows = shell_rows(shells) + turn_rows(agent) + [r for r in other_rows(agent) if r.id not in _cleared] + subagent_rows(agent)
    live = [r for r in rows if r.status in LIVE]
    return live + sorted((r for r in rows if r.status not in LIVE), key=ended_at, reverse=True)


def available() -> bool:
    """The console needs the whole terminal: not without one, not inside itself, not beside a running turn."""
    from axon.agent.subagent import SCREEN_GATE
    if _active or SCREEN_GATE.attached() or not plat.is_interactive():
        return False
    try:
        from axon.ui import in_flight
        return not list(getattr(in_flight, "_active", []) or [])
    except Exception:
        return True


def open_console(agent: Any, *, everything: bool = False, target: Any = None) -> bool:
    """Run the list until Esc. *everything* adds shells and background turns (/tasks); *target* opens that row's
    transcript first. False when the console cannot open here: the caller then prints a table instead."""
    global _active
    if not available():
        return False
    rows = (lambda: task_rows(agent)) if everything else (lambda: subagent_rows(agent))
    keys = MonitorKeys(agent, console=True, title="Tasks" if everything else "Subagents")
    if target is not None:
        keys.view = target.index
        current = rows()
        keys.selected = next((i for i, t in enumerate(current) if t.index == target.index), 0)
    _active = True
    held = getattr(agent, "_held_events", False) is None     # the main agent prints nothing while this owns the screen
    if held:
        agent._held_events = []
    try:
        with plat.raw_terminal(isig=True):
            try:
                drive(keys, rows, agent, lambda: True)
            except KeyboardInterrupt:
                pass
    finally:
        _active = False
        if held:
            events, agent._held_events = agent._held_events or [], None
            for ev in events:         # for the trace; their lines were this screen's rows
                agent._deliver(ev, show=type(ev).__name__ not in _QUIET_EVENTS, held=True)
    if keys.buf.strip():
        _keep_unsent(keys.buf)
    return True
