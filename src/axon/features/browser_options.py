"""What the person sets up in the Chrome panel itself: providers and keys, usage, memory, saved details and settings.

Built on the code behind the terminal's commands and the page, so a change made here is there too. A key goes in and
never comes back out: an answer says only that one is set and where it is kept. Nothing here is a tool of the agent;
only the panel, which holds the token, reaches these routes (``/browser/options/...`` in browser_bridge.py)."""
from __future__ import annotations

import contextlib
import io
import re
import types
from pathlib import Path
from typing import Any, Callable

from axon.features import browser_bridge as bb
from axon.features import dash_manage as dm
from axon.features import dash_providers as dp
from axon.features.dash_common import DashError

PERIODS = ("today", "7d", "30d", "all")
# The rows of the terminal's /config that change something in a panel chat. The others are about the terminal's look.
SETTINGS = ("thinking", "auto_effort", "output_style", "parallel_tools", "context_editing")
_DETAIL = re.compile(r"^(file:)?[\w][\w .,/()'-]{0,59}$")
_NEVER_FILLED = re.compile(r"passw|passcode|\bpin\b|\bcvv\b|\bcvc\b|card.?number|one.?time|\botp\b", re.I)


class _Here:
    """As much of the page's server as its functions ask for."""

    def __init__(self, server: Any) -> None:
        self.server = server
        self.workspace = Path(getattr(server.defaults, "workspace", None) or Path.home())
        self._settings_cache: dict[str, Any] = {}

    def all_runtimes(self) -> list[Any]:
        return [*self.server.chats.values(),
                *(types.SimpleNamespace(agent=e["session"].agent, busy=bool(e.get("busy"))) for e in self.server.sessions.values())]

    def settings_obj(self) -> Any:
        from axon.features.sdk import build_settings
        return build_settings(self.server.defaults)

    def effective_mode(self) -> str:
        return str(getattr(self.server.defaults, "mode", "") or "")


def _text(body: dict[str, Any], key: str, limit: int = 400) -> str:
    v = body.get(key)
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > limit:
        raise DashError(f"'{key}' is not valid.")
    return v.strip()


def _changed(server: Any) -> None:
    """The next look at the models reads them again, and chats that are not working start their next turn with it."""
    server._models_cache = None
    server.library_rev += 1


# ─── providers and keys ──────────────────────────────────────────────────────

def key_state(preset: Any) -> dict[str, Any]:
    """What the panel may know about a provider's key: never the key."""
    has, where = dp._key_source(preset)
    return {"needs_key": bool(preset.requires_key), "key_set": has, "key_from": where if preset.requires_key else "",
            "about": preset.description, "docs_url": preset.docs_url if str(preset.docs_url).startswith("https://") else "", "url": preset.base_url}


def key_save(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    """Try the key first; one that does not work is only saved when the person says so."""
    preset, key = dp._preset(_text(body, "provider", 80)), _text(body, "key", 4096)
    if not key:
        raise DashError("Paste the key first.")
    if body.get("anyway") is not True:
        got = dp.test_key(preset.id, key, "", "")
        if not got["ok"]:
            return {"ok": False, "message": got["message"], "can_save": True}
    dp.save_key(preset.id, key)
    _changed(server)
    return {"ok": True, "message": f"{preset.name} is ready."}


def key_test(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    return dp.test_key(_text(body, "provider", 80), "", "", "")


def key_remove(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    from axon.commands.keys_cmds import remove_key
    preset = dp._preset(_text(body, "provider", 80))
    with contextlib.redirect_stdout(io.StringIO()):
        for scope in ("user", "project"):
            remove_key(None, _Here(server).workspace, preset.id, scope=scope, assume_yes=True, interactive=False)
    _changed(server)
    has, where = dp._key_source(preset)
    if has:
        return {"ok": False, "message": f"This key comes from {where}, so Axon cannot remove it. Take it out there."}
    return {"ok": True, "message": f"The key of {preset.name} is removed."}


def endpoint_save(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    """Add a provider that is not on the list: an address, its key and a model. Checked before it is saved."""
    from axon.providers import endpoints as ep
    from axon.providers.catalog import get_preset_by_id, save_api_key
    from axon.providers.transport import is_local_url
    url, key, model = _text(body, "url", 500).rstrip("/"), _text(body, "key", 4096), _text(body, "model", 200)
    name, form = _text(body, "name", 60), "anthropic" if body.get("format") == "anthropic" else "openai"
    if not ep.valid_url(url):
        raise DashError("The address has to start with https:// (or http:// for a program on this computer).")
    eid = ep.slug(name) if name else ep.suggest_id(url)
    there = get_preset_by_id(eid)
    if there is not None and not ep.is_custom(there):
        raise DashError(f"{there.name} is on the list already. Choose it there, or give this one another name.")
    listed = ep.fetch_models(url, key, form)
    if not model and listed.models:
        model = listed.models[0]
    if listed.error and body.get("anyway") is not True:
        return {"ok": False, "can_save": bool(model), "message": dp._redact(listed.error.split("; ")[0], key)
                + (". Check the address and the key." if model else ". Check the address and the key, or type the name of a model.")}
    if not model:
        raise DashError("Type the name of the model that this address serves.")
    var = "" if is_local_url(url) and not key else ep.suggest_env_var(eid)
    try:
        ep.save_endpoint(eid, url, env_var=var, model=model, name=name, api_format=form)
        if key:
            save_api_key(var, key)
            dp._mask_everywhere(key)
    except (OSError, ValueError) as e:
        raise DashError(dp._redact(f"It could not be saved: {e}", key)) from None
    _changed(server)
    return {"ok": True, "id": eid, "model": model, "message": f"{name or eid} is ready."}


def endpoint_remove(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    from axon.providers import endpoints as ep
    preset = dp._preset(_text(body, "provider", 80))
    if not ep.is_custom(preset):
        raise DashError("Only a provider that you added can be removed.")
    key_remove(server, {"provider": preset.id})
    ep.reset_endpoint(preset.id)
    _changed(server)
    return {"ok": True, "message": f"{preset.name} is removed."}


# ─── usage and context ───────────────────────────────────────────────────────

def _chat_usage(chat_id: str) -> dict[str, Any] | None:
    """Every model call of one panel chat, with its subagents and titles, from the usage log."""
    from axon import storage
    from axon.features.analytics import fmt_usd
    sid = bb.ChatLog.session_id(chat_id) if bb.chat_path(chat_id) is not None else ""
    if not sid:
        return None
    models: dict[str, dict[str, Any]] = {}
    for r in storage.read_jsonl(storage.user_file("usage.jsonl")):
        if str(r.get("session") or "").rsplit("_sub_", 1)[0] != sid:
            continue
        u = r.get("usage") or {}
        m = models.setdefault(str(r.get("model")), {"calls": 0, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost": 0.0})
        m["calls"] += 1
        m["cost"] += float(r.get("cost") or 0)
        for k in ("input", "output", "cache_read", "cache_write"):
            m[k] += int(u.get(k) or 0)
    rows = [{"name": k, **v, "cost_text": fmt_usd(v["cost"])} for k, v in sorted(models.items(), key=lambda kv: -kv[1]["cost"])]
    return _sum(rows) if rows else None


def _sum(rows: list[dict[str, Any]]) -> dict[str, Any]:
    from axon.features.analytics import fmt_usd
    total = {k: sum(r[k] for r in rows) for k in ("calls", "input", "output", "cache_read", "cache_write", "cost")}
    return {**total, "cost_text": fmt_usd(total["cost"]), "models": rows}


def usage(server: Any, qs: dict[str, str]) -> dict[str, Any]:
    from axon.features.analytics import fmt_usd
    period = qs.get("period", "7d")
    if period not in PERIODS:
        raise DashError("Choose today, 7 days, 30 days or all time.")
    rep = dm.usage_report(_Here(server), {"period": period, "scope": "project" if qs.get("scope") == "chrome" else "all"})
    rows = [{**{k: r[k] for k in ("name", "calls", "input", "output", "cache_read", "cache_write", "cost")}, "cost_text": fmt_usd(r["cost"])}
            for r in rep.get("by_model", [])]
    return {"period": period, "total": _sum(rows), "days": [{"day": d["name"], "cost": d["cost"], "cost_text": fmt_usd(d["cost"])} for d in rep["by_day"]][-30:],
            "chat": _chat_usage(qs.get("chat_id", ""))}


def _live_agent(server: Any, chat_id: str) -> Any:
    rt = server.chats.get(chat_id)
    if rt is not None:
        return rt.agent
    entry = server.sessions.get(chat_id)
    return entry["session"].agent if entry else None


def context(server: Any, qs: dict[str, str]) -> dict[str, Any]:
    """How full the model's memory of this chat is. {} when the chat is not open in Axon."""
    from axon.features.ctxmap import ctxmap_data
    agent = _live_agent(server, qs.get("chat_id", ""))
    if agent is None:
        return {}
    d = ctxmap_data(agent)
    return {"window": d["window"], "threshold": d["threshold"], "total": d["total"], "groups": d["groups"]}


def compact(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    """Shorten the older part of a chat to a summary, like /compact in the terminal."""
    from axon.commands.context_cmds import handle_compact
    from axon.features.ctxmap import ctxmap_data
    cid = _text(body, "chat_id", 64)
    if bb.chat_path(cid) is None or not bb.ChatLog.session_id(cid):
        raise DashError("This chat has nothing to shorten yet.")
    turn = server.begin_turn(cid, "", wait=0)
    if turn is None or getattr(server.chats.get(cid), "busy", False):
        if turn is not None:
            server.end_turn(turn)
        raise DashError("Axon is still working in this chat. Try again when it has answered.", 409)
    try:
        choice = {k: _text(body, k, 200) or None for k in ("model", "effort", "provider")}
        if server.daemon is not None:
            from axon.features import browser_sessions
            agent = browser_sessions.runtime(server, cid, **choice).agent
        else:
            agent = server.chat_session(False, chat_id=cid, **choice).agent
        before = ctxmap_data(agent)["total"]
        with contextlib.redirect_stdout(io.StringIO()):
            handle_compact(agent, _text(body, "focus", 400))
        after = ctxmap_data(agent)["total"]
    finally:
        server.end_turn(turn)
    return {"ok": True, "before": before, "after": after,
            "message": "This chat is short already." if after >= before else "Older messages are now a summary. Axon keeps the important facts."}


# ─── memory, saved details, settings ─────────────────────────────────────────

def memory(server: Any, qs: dict[str, str]) -> dict[str, Any]:
    from axon.features import memory_hub as hub
    here = _Here(server)
    rows = [m for m in dm.memory_report(here, {"q": qs.get("q", "")})["memories"]]
    return {"memories": [{k: m[k] for k in ("scope", "id", "name", "body", "cut", "updated", "sha")} for m in rows], "auto": hub.auto_enabled(here.settings_obj())}


def _memory_write(run: Callable[[Any, dict[str, Any]], dict[str, Any]]) -> Callable[[Any, dict[str, Any]], dict[str, Any]]:
    def write(server: Any, body: dict[str, Any]) -> dict[str, Any]:
        from axon.features import memory_history
        here = _Here(server)
        with memory_history.writing_as("Chrome"):
            out = run(here, body)
        dm._reload_live(here)
        return out
    return write


def details(server: Any, qs: dict[str, str]) -> dict[str, Any]:
    return {"details": [{"key": k, "value": v} for k, v in sorted(bb.load_profile().items())],
            "kept": "in the password store of this computer" if bb._vault() is not None else "in a file only you can read"}


def details_save(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    """Change what forms are filled with. `file:` entries, which list the files Axon may upload, are added only here and
    in the terminal, by the person; the model cannot add one."""
    prof = bb.load_profile()
    for k in body.get("unset") or []:
        prof.pop(str(k), None)
    for k, v in (body.get("set") or {}).items():
        key, value = str(k).strip(), str(v).strip()
        if not _DETAIL.match(key) or not value or len(value) > 2000:
            raise DashError("Give it a short name (letters and numbers) and a value.")
        if _NEVER_FILLED.search(key):
            raise DashError("Axon never fills in passwords, codes or card numbers, so they are not saved here.")
        if key.startswith("file:"):
            path = Path(value.strip("'\"")).expanduser()
            if not path.is_file():
                raise DashError("There is no such file on this computer. Copy its full path.")
            value = str(path.resolve())
        prof[key] = value
    bb.save_profile(prof)
    return {"ok": True, **details(server, {})}


def settings(server: Any, qs: dict[str, str]) -> dict[str, Any]:
    here = _Here(server)
    rows = [r for r in dp.settings_panel(here)["settings"] if r["key"] in SETTINGS]
    s = here.settings_obj()
    limit = float(s.budget_session_usd or s.session_cost_ceiling or 0)
    return {"settings": [{k: r[k] for k in ("key", "label", "type", "choices", "value")} for r in rows]
            + [{"key": "budget", "label": "Stop a chat at this cost (US dollars, 0 = no limit)", "type": "number", "choices": None, "value": limit}]}


def setting_save(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    key, value = _text(body, "key", 60), body.get("value")
    if key == "budget":
        from axon.commands.common import update_settings_file
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100_000:
            raise DashError("The limit is a number of dollars, 0 for none.")
        if update_settings_file({"budget.session_usd": value or None}) is None:
            raise DashError("Axon could not save the setting.", 500)
    elif key in SETTINGS:
        dp.set_setting(_Here(server), None, key, value)
    else:
        raise DashError("That setting is not available here.")
    _changed(server)
    return {"ok": True, "message": "Saved. It counts from the next message."}


GET: dict[str, Callable[[Any, dict[str, str]], Any]] = {
    "usage": usage, "context": context, "memory": memory, "details": details, "settings": settings}
POST: dict[str, Callable[[Any, dict[str, Any]], Any]] = {
    "key": key_save, "key/test": key_test, "key/remove": key_remove, "endpoint": endpoint_save, "endpoint/remove": endpoint_remove,
    "compact": compact, "memory/save": _memory_write(dm.memory_save), "memory/update": _memory_write(dm.memory_update),
    "memory/delete": _memory_write(dm.memory_delete), "memory/auto": _memory_write(dm.memory_auto),
    "details": details_save, "settings": setting_save}
