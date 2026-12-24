"""Client script and routes for the first-run welcome, starter prompts, "?" help, the project overview and recent projects.

The data comes from ``axon.features.project_overview`` (shared with the terminal's ``/overview``). This module is the web
side: the routes under ``/api/welcome`` and ``/api/project``, and the page script. Everything is drawn with text nodes.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

from pathlib import Path
from typing import TYPE_CHECKING, Any

from axon.features.dash_common import DashError

if TYPE_CHECKING:  # pragma: no cover
    from axon.features.dashboard import DashServer


def _redact(v: Any) -> Any:
    """Commit subjects, chat titles and note names may mention a key: run every string through the dashboard's redactor."""
    from axon.features.dashboard import redact_text
    if isinstance(v, str):
        return redact_text(v)
    if isinstance(v, list):
        return [_redact(x) for x in v]
    if isinstance(v, dict):
        return {k: _redact(x) for k, x in v.items()}
    return v


def _same(a: str, b: Path) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return a == str(b)


def recent_view(srv: "DashServer") -> dict[str, Any]:
    from axon.features import project_overview as po
    rows = po.recent_projects(limit=12)
    for r in rows:
        r["current"] = _same(r["path"], srv.workspace)
    return {"projects": _redact(rows), "can_switch": srv.can_switch, "workspace": str(srv.workspace)}


def handle_get(srv: "DashServer", route: str, qs: dict[str, str]) -> Any:
    from axon.features import dash_providers as dp
    from axon.features import project_overview as po
    if route == "/api/welcome":
        ready, why = dp.provider_ready(srv, None)
        return {**po.welcome_state(), "ready": ready, "reason": why}
    if route == "/api/project/overview":
        return _redact(po.overview(srv.workspace))
    if route == "/api/project/starters":
        return {"prompts": _redact(po.starter_prompts(srv.workspace))}
    if route == "/api/project/recent":
        return recent_view(srv)
    raise DashError("not found", 404)


def handle_post(srv: "DashServer", route: str, body: dict[str, Any]) -> Any:
    from axon.features import project_overview as po
    if route == "/api/welcome/done":
        return po.mark_welcome(skipped=body.get("skipped") is True)
    if route == "/api/project/recent/remove":
        path = body.get("path")
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise DashError("'path' must be a project folder from the list")
        if not po.remove_recent(path):
            raise DashError("that project is not in the recent list", 404)
        return {"ok": True, **recent_view(srv)}
    raise DashError("not found", 404)


WELCOME_CSS = web_file("css/welcome.css")

JS_WELCOME = web_file("js/welcome.js")
