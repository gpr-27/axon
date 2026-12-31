"""The app side of Compare models, the cost forecast and the project budgets: routes, script and styles.

Routes (all behind the dashboard's Host, cookie, Origin and CSRF checks):
  GET  /api/compare/models?session=    the models this chat's provider offers (and which have a known price)
  GET  /api/compare/state?id=&offs=    columns of one comparison; ``offs`` is how much text of each column the page has
  POST /api/compare/start              {session, prompt, models[], context}
  POST /api/compare/stop               {id, column?}  one column, or all of them
  POST /api/compare/continue           {id, column}  fork the chat with that model and its answer
  GET  /api/cost/forecast?session=&chars=   the estimate under the message box (null when nothing should show)
  GET  /api/cost/budget                the project's daily and monthly budgets with what was spent
  POST /api/cost/budget                {scope: day|month, amount}  set or (amount "off") clear one

The data lives in compare_models.py and cost_forecast.py; nothing here decides money or models.
"""
from __future__ import annotations

from axon.features.dash_web_files import web_file  # noqa: E402

import contextlib
import copy
import io
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axon.features.dash_common import DashError

if TYPE_CHECKING:  # pragma: no cover
    from axon.features.dashboard import DashServer

PREFIXES = ("/api/compare/", "/api/cost/")


def _s(body: dict[str, Any], key: str, limit: int = 100_000) -> str:
    v = body.get(key, "")
    if not isinstance(v, str):
        raise DashError(f"'{key}' must be a string")
    if len(v) > limit:
        raise DashError(f"'{key}' is too long", 413)
    return v


def _int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v))) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _clean(text: Any, limit: int = 200_000) -> str:
    from axon.features.dashboard import redact_text
    return redact_text(str(text or ""))[:limit]


def _view(snap: dict[str, Any]) -> dict[str, Any]:
    """The comparison as the page gets it: secrets removed from every text the models or providers wrote."""
    for c in snap["columns"]:
        c["delta"] = _clean(c["delta"])
        c["error"] = _clean(c["error"], 400)
        c["tools"] = [{"name": _clean(t["name"], 60), "summary": _clean(t["summary"], 120)} for t in c["tools"]]
    return snap


def _runtime(srv: "DashServer", sid: str) -> Any:
    rt = srv.runtime(sid, create=False)
    if rt is None:
        raise DashError("Open a chat first: a comparison starts from a chat.", 404)
    return rt


def models_view(srv: "DashServer", qs: dict[str, str]) -> dict[str, Any]:
    from axon.features import dash_providers as dp
    from axon.providers.pricing import is_priced
    rt = srv.runtime(qs.get("session", ""), create=False)
    data = dp.current_models(srv, rt)
    models = list(data.get("models") or [])
    return {"models": models, "current": data.get("current", ""), "live": bool(data.get("live")),
            "priced": {m: bool(is_priced(m)) for m in models[:400]}, "min": 2, "max": 4}


def start(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    from axon.features import compare_models as cm
    from axon.features import dash_providers as dp
    rt = _runtime(srv, _s(body, "session", 300))
    ready, why = dp.provider_ready(srv, rt)
    if not ready:
        raise DashError(why, 412)
    try:
        run = cm.start_compare(rt.agent, _s(body, "prompt", 60_000), body.get("models"), with_context=body.get("context") is not False,
                               session=rt.session_id)
    except ValueError as e:
        raise DashError(str(e)) from None
    return _view(run.snapshot())


def state(srv: "DashServer", qs: dict[str, str]) -> dict[str, Any]:
    from axon.features import compare_models as cm
    run = cm.get_run(qs.get("id", ""))
    if run is None:
        raise DashError("That comparison is gone (the app was restarted). Start it again.", 404)
    offs = [_int(x, 0, 0, 10**9) for x in (qs.get("offs") or "").split(",") if x != ""]
    return _view(run.snapshot(offs))


def stop(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    from axon.features import compare_models as cm
    run = cm.get_run(_s(body, "id", 40))
    if run is None:
        raise DashError("That comparison is gone.", 404)
    col = body.get("column")
    if col is None:
        run.stop_all()
        return {"ok": True}
    if isinstance(col, bool) or not isinstance(col, int):
        raise DashError("column must be a number")
    return {"ok": run.stop(col)}


def continue_with(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    """Fork the chat the comparison started from: its messages, the prompt, and the chosen model's answer, with that model."""
    from axon.agent.state import Conversation
    from axon.commands.model_cmds import switch_model
    from axon.features import compare_models as cm
    from axon.features import dash_providers as dp
    from axon.session.interactive import handle_branch
    run = cm.get_run(_s(body, "id", 40))
    if run is None:
        raise DashError("That comparison is gone.", 404)
    col = body.get("column")
    if isinstance(col, bool) or not isinstance(col, int):
        raise DashError("column must be a number")
    if not 0 <= col < len(run.columns):
        raise DashError("There is no such column.")
    try:
        model, prompt, reply = cm.continuation(run, col)
    except ValueError as e:
        raise DashError(str(e), 409) from None
    parent_ws = Path(getattr(run.parent.settings, "workspace", srv.workspace))
    rt = srv._build_runtime(parent_ws if parent_ws.is_dir() else srv.workspace, None)
    try:
        messages = copy.deepcopy(list(run.base))
        messages += [{"role": "user", "content": prompt}, {"role": "assistant", "content": reply}]
        rt.agent.conversation = Conversation(messages)
        dp.go_on_with(rt.agent, run.parent)
        with contextlib.redirect_stdout(io.StringIO()):
            if switch_model(rt.agent, model, persist=False) is False:
                raise DashError(f"Could not switch to {model}.", 409)
            handle_branch(rt.agent, f"{model} (from a comparison)")
    except Exception:
        rt.close()
        raise
    rt.key = rt.session_id
    with srv.lock:
        srv.rts[rt.key] = rt
        srv.default_rt = rt
    return rt.state()


def forecast(srv: "DashServer", qs: dict[str, str]) -> dict[str, Any]:
    from axon.features import cost_forecast as cf
    rt = srv.runtime(qs.get("session", ""), create=False)
    if rt is None:
        return {"forecast": None, "none": True}
    try:
        f = cf.forecast_for_agent(rt.agent, _int(qs.get("chars"), 0, 0, 10**7))
    except Exception:
        f = None
    return {"forecast": f if f and f["show"] else None, "threshold": cf.threshold_usd(rt.agent.settings)}


def budget_view(srv: "DashServer") -> dict[str, Any]:
    from axon.features import cost_forecast as cf
    return {"project": srv.workspace.name, **cf.budget_status(srv.workspace), "spend": cf.spend_summary(srv.workspace)}


def budget_set(srv: "DashServer", body: dict[str, Any]) -> dict[str, Any]:
    from axon.features import cost_forecast as cf
    scope = _s(body, "scope", 10)
    if scope not in cf.SCOPES:
        raise DashError("scope must be day or month")
    try:
        cf.set_project_budget(srv.workspace, scope, body.get("amount"))
    except ValueError as e:
        raise DashError(str(e)) from None
    except OSError as e:
        raise DashError(str(e), 500) from None
    return {"ok": True, **budget_view(srv)}


def handle_get(srv: "DashServer", route: str, qs: dict[str, str]) -> Any:
    if route == "/api/compare/models":
        return models_view(srv, qs)
    if route == "/api/compare/state":
        return state(srv, qs)
    if route == "/api/cost/forecast":
        return forecast(srv, qs)
    if route == "/api/cost/budget":
        return budget_view(srv)
    raise DashError("not found", 404)


def handle_post(srv: "DashServer", route: str, body: dict[str, Any]) -> Any:
    if route == "/api/compare/start":
        return start(srv, body)
    if route == "/api/compare/stop":
        return stop(srv, body)
    if route == "/api/compare/continue":
        return continue_with(srv, body)
    if route == "/api/cost/budget":
        return budget_set(srv, body)
    raise DashError("not found", 404)


COMPARE_CSS = web_file("css/compare.css")


JS_COMPARE = web_file("js/compare.js")
