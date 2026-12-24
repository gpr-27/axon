"""The app side of scheduled tasks and notifications.

* ``api_get`` / ``api_post``: the ``/api/tasks`` routes (called from dash_api.py after the Host, cookie, Origin and
  CSRF checks). All logic lives in ``axon.features.scheduler``; this only checks input and shapes the answers.
* ``JS_TASKS``: the Tasks panel (More menu) and the Notifications card in Settings. Server text is only ever put in
  with text nodes (``h`` children), never innerHTML.
* ``TASKS_CSS``: the few rules those two need.

Notifications never carry file contents or secrets: the words come from this file, plus a task name that has been
checked by ``scheduler.notice_name``.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

import time
from typing import TYPE_CHECKING, Any

from axon.features import scheduler as sch
from axon.features.dash_common import DashError

if TYPE_CHECKING:  # pragma: no cover
    from axon.features.dashboard import DashServer

_PUBLIC = ("id", "name", "prompt", "folder", "kind", "every_s", "at", "days", "once_at", "mode", "budget_usd", "catch_up",
           "enabled", "when", "state", "running", "next_at", "last_run", "last_status", "created", "cron", "tz", "cap_off", "max_tokens")
_RUN = ("run", "task", "name", "status", "reason", "started", "ended", "cost_usd", "session_id", "error", "missed", "mode", "outcome", "trigger", "failure", "duration_s", "tokens_in", "tokens_out")


def _task(t: dict[str, Any]) -> dict[str, Any]:
    return {k: t.get(k) for k in _PUBLIC}


def _run(r: dict[str, Any]) -> dict[str, Any]:
    return {k: r.get(k) for k in _RUN}


def _fields(body: dict[str, Any]) -> dict[str, Any]:
    f = {k: body[k] for k in sch._EDITABLE if k in body}
    if "name" in f and not isinstance(f["name"], str) or "prompt" in f and not isinstance(f["prompt"], str):
        raise DashError("name and prompt must be text")
    return f


def _id(body: dict[str, Any]) -> str:
    v = body.get("id")
    if not isinstance(v, str) or not v or len(v) > 40:
        raise DashError("id must be a task id")
    return v


def api_get(srv: "DashServer", route: str, qs: dict[str, str]) -> Any | None:
    s = sch.get_scheduler()
    if route == "/api/tasks":
        return {"tasks": [_task(t) for t in s.tasks()], "folder": str(srv.workspace), "loop": s.active,
                "modes": [{"id": k, "label": v[1], "help": v[2]} for k, v in sch.MODES.items()],
                "default_mode": sch.DEFAULT_MODE, "default_budget": sch.DEFAULT_BUDGET_USD, "max_budget": sch.MAX_BUDGET_USD,
                "min_interval_s": sch.MIN_INTERVAL_S, "now": time.time()}
    if route == "/api/tasks/history":
        try:
            limit = max(1, min(200, int(qs.get("limit") or 30)))
        except ValueError:
            limit = 30
        return {"runs": [_run(r) for r in s.history(qs.get("id") or None, limit)]}
    if route == "/api/tasks/next":
        from axon.features import schedule_ext as ext
        t = s.get(qs.get("id") or "")
        if t is None:
            raise DashError("No such task", 404)
        fires = ext.next_fires(t, time.time(), 3) if t.get("enabled", True) else []
        return {"fires": [{"at": f, "label": ext.local_wall(f, t.get("tz"))} for f in fires]}
    if route == "/api/tasks/recent":
        try:
            since = float(qs.get("since") or 0)
        except ValueError:
            since = 0.0
        runs = [r for r in s.history(None, 30) if r.get("status") not in ("running",) and float(r.get("ended") or 0) > since]
        return {"runs": [{"run": r["run"], "name": sch.notice_name(r.get("name")), "status": r.get("status"), "ended": r.get("ended")}
                         for r in runs], "now": time.time()}
    return None


def api_post(srv: "DashServer", route: str, body: dict[str, Any]) -> Any | None:
    s = sch.get_scheduler()
    try:
        if route == "/api/tasks/add":
            fields = _fields(body)
            fields.setdefault("folder", str(srv.workspace))
            return _task(s.get(s.add(fields)["id"]) or {})
        if route == "/api/tasks/update":
            tid = _id(body)
            s.update(tid, _fields(body))
            return _task(s.get(tid) or {})
        if route == "/api/tasks/pause":
            tid = _id(body)
            s.set_enabled(tid, body.get("paused") is not True)
            return _task(s.get(tid) or {})
        if route == "/api/tasks/delete":
            if body.get("confirm") is not True:
                raise DashError("Deleting a task needs confirm: true")
            return {"ok": s.delete(_id(body))}
        if route == "/api/tasks/run":
            return {"ok": True, "run": _run(s.run_now(_id(body)))}
        if route == "/api/tasks/stop":
            return {"ok": s.stop_run(_id(body))}
    except sch.ScheduleError as e:
        raise DashError(str(e), 400) from None
    return None


TASKS_CSS = web_file("css/tasks.css")

JS_TASKS = web_file("js/tasks.js")
