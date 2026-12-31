"""App API of the dashboard (workspace, files, chat, commands, shell, attachments, memory).

Every handler runs after the Host, cookie and (for POST) Origin checks done by the HTTP layer."""
from __future__ import annotations

import contextlib
import re
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axon.features import dash_fs, worktree_view
from axon.features.dash_common import DashError
from axon.runtime import states as S
from axon.runtime.api import KEY_RE, RuntimeCore
from axon.runtime.store import KeyReused, StoreError

if TYPE_CHECKING:  # pragma: no cover
    from axon.features.dashboard import DashServer


def _int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v))) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _s(body: dict[str, Any], key: str, limit: int = 100_000) -> str:
    v = body.get(key, "")
    if not isinstance(v, str):
        raise DashError(f"'{key}' must be a string")
    if len(v) > limit:
        raise DashError(f"'{key}' is too long", 413)
    return v


# ─── GET ────────────────────────────────────────────────────────────────────

def api_get(srv: "DashServer", route: str, qs: dict[str, str]) -> Any | None:
    """JSON-able payload for *route*, or None when the route is not an app route."""
    ws = srv.workspace
    if route == "/api/welcome" or route.startswith("/api/project/"):     # welcome, starter prompts, project overview, recent projects
        from axon.features import dash_js_welcome
        return dash_js_welcome.handle_get(srv, route, qs)
    if route.startswith("/api/manage/"):          # Sessions and Usage controls (dash_manage.py)
        from axon.features import dash_manage
        return dash_manage.get(srv, route, qs)
    if route == "/api/vault":                     # secret vault, metadata only (dash_vault.py; never on the phone listener)
        from axon.features import dash_vault
        return dash_vault.get(srv, route, qs)
    if route.startswith("/api/chatx/"):           # message actions, find, bookmarks (dash_js_chatx.py)
        from axon.features import dash_js_chatx
        return dash_js_chatx.handle_get(srv, route, qs)
    if route.startswith(("/api/compare/", "/api/cost/")):      # Compare models, cost forecast, project budgets (dash_js_compare.py)
        from axon.features import dash_js_compare
        return dash_js_compare.handle_get(srv, route, qs)
    if route == "/api/ws":
        info = dash_fs.git_info(ws)
        return {"workspace": str(ws), "name": ws.name, "home": str(Path.home()), "recent": dash_fs.recent_projects(),
                "git": {"repo": info["repo"], "branch": info["branch"], "changed": worktree_view.changed_count(ws) if info["repo"] else 0},
                "live": srv.live is not None, "can_switch": srv.can_switch,
                "extra_dirs": [str(p) for p in srv.extra_dirs()]}
    if route == "/api/fs/dirs":
        return dash_fs.list_subdirs(qs.get("path", ""), qs.get("hidden") == "1")
    if route == "/api/tree":
        return dash_fs.list_dir(ws, srv.extra_dirs(), qs.get("path", ""), qs.get("ignored") == "1")
    if route == "/api/files/search":
        return {"files": dash_fs.search_files(ws, qs.get("q", ""))}
    if route == "/api/files/grep":
        return dash_fs.grep_files(ws, qs.get("q", ""))
    if route == "/api/file/preview":
        p = dash_fs.jail(ws, srv.extra_dirs(), qs.get("path", ""))
        if not p.is_file() or p.stat().st_size > 2_000_000:
            raise DashError("file not found or too large to preview", 404)
        from axon.features.dashboard import render_markdown
        return {"html": render_markdown(dash_fs.safe_text(p.name, p.read_text(encoding="utf-8", errors="replace"))), "path": dash_fs.rel_to(ws, p)}
    if route == "/api/file/extract":
        return dash_fs.extract_file(ws, srv.extra_dirs(), qs.get("path", ""), qs.get("pages"), qs.get("sheet"),
                                    _int(qs.get("offset"), 0, 0, 10**9), _int(qs.get("limit"), 500, 1, 5000))
    if route == "/api/file":
        return dash_fs.read_file(ws, srv.extra_dirs(), qs.get("path", ""), _int(qs.get("offset"), 0, 0, 10**9),
                                 _int(qs.get("limit"), 1200, 1, dash_fs.MAX_PAGE_LINES), as_text=qs.get("as_text") == "1")
    if route == "/api/git/diff":
        p = dash_fs.jail(ws, srv.extra_dirs(), qs.get("path", ""))
        return dash_fs.git_diff(ws, p)
    if route == "/api/git/status":
        info = dash_fs.git_info(ws, fresh=True)
        return {"repo": info["repo"], "branch": info["branch"], "files": info["files"]}
    if route.startswith("/api/workbench/"):
        from axon.features import dash_workbench
        return dash_workbench.handle_get(srv, route, qs)
    if route.startswith("/api/tasks"):            # scheduled tasks (dash_js_tasks.py)
        from axon.features import dash_js_tasks
        return dash_js_tasks.api_get(srv, route, qs)
    if route.startswith("/api/library/"):          # prompt library and checkpoint timeline (dash_library.py)
        from axon.features import dash_library
        return dash_library.handle_get(srv, route, qs)
    if route == "/api/chat/state":
        rt = srv.runtime(qs.get("session", ""), create=qs.get("create") != "0")
        return rt.state() if rt else {"key": "", "busy": False, "none": True, "unsent": _unsent(srv, qs.get("session", ""))}
    m = re.fullmatch(r"/api/session/([^/]+)/(events|blob)", route)
    if m:
        return session_events(srv, urllib.parse.unquote(m.group(1)), m.group(2), qs)
    if route == "/api/term/list":
        ok, why = srv.pty.available()
        return {"available": ok, "reason": why, "terminals": [t.summary() for t in srv.pty.sessions.values()], "cwd": str(ws)}
    m2 = re.fullmatch(r"/api/insights/([a-z_]+)", route)
    if m2:
        return insights_get(srv, m2.group(1), qs)
    if route == "/api/providers":
        from axon.features import dash_providers as dp
        return dp.providers_view(srv)
    if route == "/api/provider/ready":
        from axon.features import dash_providers as dp
        ready, why = dp.provider_ready(srv, srv.runtime(qs.get("session", ""), create=False))
        return {"ready": ready, "reason": why, "current": dp.current_choice(srv) if ready or True else {}}
    if route == "/api/provider/models":
        from axon.features import dash_providers as dp
        return dp.list_models(qs.get("preset", ""), qs.get("base_url", ""))
    if route.startswith("/api/i18n/"):
        from axon.features import dash_js_i18n
        return dash_js_i18n.get(srv, route, qs)
    if route == "/api/settings/panel":
        from axon.features import dash_providers as dp
        return dp.settings_panel(srv, srv.runtime(qs.get("session", ""), create=False))
    if route == "/api/subagents":
        from axon.features import dash_subagents
        return dash_subagents.roster(srv, qs.get("session", ""))
    if route == "/api/subagent/detail":
        from axon.features import dash_subagents
        try:
            num = int(qs.get("n", ""))
        except ValueError:
            raise DashError("n must be a subagent number") from None
        return dash_subagents.detail(srv, qs.get("session", ""), num)
    if route == "/api/models":
        from axon.features import dash_providers as dp
        return dp.current_models(srv, srv.runtime(qs.get("session", ""), create=False))
    if route == "/api/cmdcard":                  # structured command cards (dash_cmdcards.py)
        from axon.features import dash_cmdcards
        return dash_cmdcards.get(srv, qs)
    if route == "/api/commands":
        rt = srv.runtime(qs.get("session", ""), create=False)
        return {"commands": srv.commands.list_commands(rt)}
    if route == "/api/command/job":
        job = srv.commands.jobs.get(qs.get("id", ""))
        if job is None:
            raise DashError("no such command job", 404)
        return {"done": job.done.is_set(), **(job.result if job.done.is_set() else {})}
    if route == "/api/shell/history":
        jobs = [j.summary() for j in srv.shell.jobs.values()]
        return {"history": srv.shell.history[-60:], "jobs": jobs, "cwd": str(srv.shell.current_cwd(ws))}
    if route == "/api/shell/background":
        return {"shells": _background(qs.get("tail", "") == "1")}
    if route == "/api/memory":
        return memory_list(srv)
    if route == "/api/marketplace":
        return marketplace(qs.get("tab", "connectors"), qs.get("q", ""), ws)
    if route == "/api/permissions":
        return permissions_view(srv, qs.get("session", ""))
    return None


def _background(tail: bool) -> list[dict[str, Any]]:
    try:
        from axon.tools import shell as shell_mod
    except Exception:
        return []
    rows = []
    for b in shell_mod.BACKGROUND.all():
        row = {"id": b.id, "command": b.command[:400], "status": b.status, "pid": b.proc.pid, "started": b.started}
        with b.stream.lock:
            text = b.stream.buf[-60_000:] if tail else ""
        from axon.features.dash_ansi import ansi_to_html
        row["html"] = ansi_to_html(text)
        rows.append(row)
    return rows


def instruction_files(ws: Path) -> list[dict[str, Any]]:
    """The AXON.md style files the model reads at the start, found the way the terminal finds them (the Axon home
    folder and the project's folders, not the real home folder), each with where it lives and whether the page can edit it."""
    rows: list[dict[str, Any]] = []
    try:
        from axon.agent.memory import discover_instruction_files
        nodes = discover_instruction_files(ws)
    except Exception:
        return rows
    wsr = Path(ws).resolve()
    for n in nodes:
        if n.scope in ("auto", "global-memory", "repo-memory"):      # the saved-memory indexes are listed as notes below
            continue
        p = Path(n.path)
        try:
            rel = p.resolve().relative_to(wsr).as_posix()
        except (ValueError, OSError):
            rel = ""
        try:
            size = p.stat().st_size
        except OSError:
            size = len(n.content)
        rows.append({"name": p.name, "scope": "project" if rel else n.scope, "path": str(p), "rel": rel, "size": size, "editable": bool(rel)})
    return rows


def memory_list(srv: "DashServer") -> dict[str, Any]:
    ws = srv.workspace
    files = instruction_files(ws)
    notes: list[dict[str, Any]] = []
    try:
        from axon.features import memory_files as mf
        for m in mf.list_memories(ws):
            notes.append({"name": getattr(m, "name", ""), "scope": getattr(m, "scope", ""), "type": getattr(m, "type", ""),
                          "description": getattr(m, "description", ""), "body": str(getattr(m, "body", ""))[:6000]})
    except Exception:
        pass
    return {"files": files, "memories": notes, "workspace": str(ws)}


def marketplace(tab: str, q: str, workspace: Path | None = None) -> dict[str, Any]:
    """The catalog the terminal's /marketplace shows: the built-in one plus the marketplaces you added, with what is installed."""
    from axon.features import browser_library
    try:
        return browser_library.listing(Path(workspace) if workspace else Path.cwd(), tab, q)
    except browser_library.LibraryError as e:
        raise DashError(str(e)) from None
    except Exception as e:
        raise DashError(f"could not load the catalog: {type(e).__name__}", 500) from None


def install_with_keys(ws: Path, body: dict[str, Any]) -> dict[str, Any]:
    """Install a connector with the values typed in the page's form, and connect it."""
    from axon.features import browser_library, dash_workbench
    try:
        done = browser_library.install(ws, body)
    except browser_library.LibraryError as e:
        raise DashError(str(e)) from None
    for name in done["installed"]:
        with contextlib.suppress(DashError):        # installed all the same; its row says what is wrong
            dash_workbench.connector_action(ws, name, "reconnect")
    return done


def _unsent(srv: "DashServer", sid: str) -> list[dict[str, Any]]:
    """Messages a crash left behind in a chat that is not open here."""
    try:
        return srv.core.waiting(sid) if sid else []
    except StoreError:
        return []


def permissions_view(srv: "DashServer", session: str) -> dict[str, Any]:
    rt = srv.runtime(session, create=False)
    s = rt.agent.settings if rt else srv.settings_obj()
    # The engine holds every rule in force (settings files, project and local files, this session), which the plain
    # settings object does not: a rule added with /permissions never showed up here.
    try:
        from axon.marketplace.control import permission_engine
        entries = permission_engine(srv.workspace, rt.agent.permissions if rt else None).list_rules()
        rules = [{"kind": e.kind, "rule": str(e.rule), "source": str(e.source)} for e in entries]
    except Exception:
        perms = s.permissions
        rules = ([{"kind": "allow", "rule": str(r), "source": "settings"} for r in perms.allow]
                 + [{"kind": "ask", "rule": str(r), "source": "settings"} for r in getattr(perms, "ask", [])]
                 + [{"kind": "deny", "rule": str(r), "source": "settings"} for r in perms.deny])
    by = {k: [r["rule"] for r in rules if r["kind"] == k] for k in ("allow", "ask", "deny")}
    return {"mode": s.mode, **by, "rules": rules,
            "additional_dirs": [str(p) for p in srv.extra_dirs()], "sandbox": bool(getattr(s, "sandbox_enabled", False))}


# ─── POST ───────────────────────────────────────────────────────────────────

def api_post(srv: "DashServer", route: str, body: dict[str, Any], client: str = "this computer") -> Any | None:
    """*client* says who asks: "this computer", or "a phone" on the phone listener."""
    ws = srv.workspace
    if route.startswith(("/api/welcome/", "/api/project/")):
        from axon.features import dash_js_welcome
        return dash_js_welcome.handle_post(srv, route, body)
    if route.startswith("/api/manage/"):          # Sessions and Usage controls (dash_manage.py)
        from axon.features import dash_manage
        return dash_manage.post(srv, route, body)
    if route.startswith("/api/vault/"):
        from axon.features import dash_vault
        return dash_vault.post(srv, route, body)
    if route.startswith("/api/chatx/"):
        from axon.features import dash_js_chatx
        return dash_js_chatx.handle_post(srv, route, body)
    if route.startswith(("/api/compare/", "/api/cost/")):
        from axon.features import dash_js_compare
        return dash_js_compare.handle_post(srv, route, body)
    if route == "/api/extensions/trust":
        from axon.features import dash_ext
        return dash_ext.trust_post(srv, body)
    if route == "/api/marketplace/install":
        return install_with_keys(ws, body)
    if route == "/api/ws/set":
        return srv.set_workspace(_s(body, "path", 4096))
    if route == "/api/file/save":
        res = dash_fs.save_file(ws, srv.extra_dirs(), _s(body, "path", 4096), _s(body, "content", 3_000_000),
                                _s(body, "sha", 128) if body.get("sha") else "", create=body.get("create") is True,
                                lines=body["lines"] if isinstance(body.get("lines"), int) and not isinstance(body.get("lines"), bool) else None)
        for rt in srv.all_runtimes():           # the agent must re-read a file that changed under it
            try:
                rt.agent.file_state.invalidate(dash_fs.jail(ws, srv.extra_dirs(), body["path"]))
            except Exception:
                pass
        return res
    if route.startswith("/api/workbench/"):
        from axon.features import dash_workbench
        return dash_workbench.handle_post(srv, route, body)
    if route.startswith("/api/tasks/"):           # scheduled tasks (dash_js_tasks.py)
        from axon.features import dash_js_tasks
        return dash_js_tasks.api_post(srv, route, body)
    if route.startswith("/api/library/"):
        from axon.features import dash_library
        return dash_library.handle_post(srv, route, body)
    if route == "/api/chat/send":
        return chat_send(srv, body, client)
    if route == "/api/live/switch":
        return srv.switch_live(_s(body, "session", 300))
    if route == "/api/chat/new":
        if srv.live is not None and srv.can_switch and not srv.live.busy:
            return srv.new_live_chat()
        rt = srv.new_runtime()
        return rt.state()
    if route == "/api/chat/stop":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            raise DashError("no running session", 404)
        stopped = rt.cancel()
        rt.hub.emit("stop_requested", {"stopped": stopped})
        return {"ok": True, "stopped": stopped}
    if route == "/api/chat/approval":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            raise _settled_before(srv, _s(body, "id", 64))
        rt.answer(_s(body, "id", 64), _s(body, "choice", 16), by=client, args_hash=_s(body, "args_hash", 64) or None)
        return {"ok": True}
    if route == "/api/chat/answer":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            raise DashError("no such session", 404)
        labels = body.get("labels")
        if labels is not None and not (isinstance(labels, list) and all(isinstance(x, str) for x in labels)):
            raise DashError("labels must be a list of strings or null")
        rt.answer_question(_s(body, "id", 64), labels, by=client)
        return {"ok": True}
    if route == "/api/chat/elicit":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            raise DashError("no such session", 404)
        action = _s(body, "action", 16)
        if action not in ("accept", "decline", "cancel"):
            raise DashError("action must be accept, decline or cancel")
        content = body.get("content")
        if content is not None and not isinstance(content, dict):
            raise DashError("content must be an object")
        rt.answer_elicit(_s(body, "id", 64), action, content, by=client)
        return {"ok": True}
    if route == "/api/subagent/stop":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        mgr = getattr(rt.agent, "subagents", None) if rt else None
        if mgr is None:
            raise DashError("no running subagents in this session", 404)
        return {"ok": bool(mgr.cancel(_s(body, "task", 40)))}
    if route == "/api/subagent/say":
        from axon.features import dash_subagents
        return dash_subagents.say(srv, _s(body, "session", 300), _int(body.get("n"), 0, 1, 10**6), _s(body, "text", 20_000))
    if route == "/api/subagent/tell":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        mgr = getattr(rt.agent, "subagents", None) if rt else None
        if mgr is None:
            raise DashError("no running subagents in this session", 404)
        task = mgr.send(_s(body, "task", 40), _s(body, "text", 20_000))
        if task is None:
            raise DashError("that subagent is not running, so it cannot be told anything", 409)
        return {"ok": True}
    if route == "/api/chat/fork":
        return chat_fork(srv, _s(body, "session", 300), str(body.get("name") or "")[:40], _int(body.get("upto"), 0, 0, 10**6))
    if route == "/api/term/start":
        kind = "axon" if body.get("kind") == "axon" else "shell"
        cwd = dash_fs.jail(ws, srv.extra_dirs(), str(body.get("cwd") or "."))
        sess = srv.pty.start(kind, cwd, _int(body.get("cols"), 100, 20, 400), _int(body.get("rows"), 30, 5, 200), str(body.get("initial") or "")[:2000], str(body.get("theme") or "dark"))
        return sess.summary()
    if route == "/api/term/input":
        data = _s(body, "data", 262144)
        srv.pty.get(_s(body, "id", 32)).write(data.encode("utf-8"))
        return {"ok": True}
    if route == "/api/term/resize":
        srv.pty.get(_s(body, "id", 32)).resize(_int(body.get("cols"), 80, 20, 400), _int(body.get("rows"), 24, 5, 200))
        return {"ok": True}
    if route == "/api/term/close":
        srv.pty.close(_s(body, "id", 32))
        return {"ok": True}
    m2 = re.fullmatch(r"/api/insights/([a-z_]+)", route)
    if m2:
        return insights_post(srv, m2.group(1), body)
    if route == "/api/provider/key":
        from axon.features import dash_providers as dp
        return dp.save_key(_s(body, "preset", 80), _s(body, "key", 4000))
    if route == "/api/provider/remove":
        from axon.features import dash_providers as dp
        return dp.remove(srv, body)
    if route == "/api/provider/test":
        from axon.features import dash_providers as dp
        return dp.test_key(_s(body, "preset", 80), str(body.get("key") or ""), str(body.get("base_url") or ""), str(body.get("model") or ""))
    if route == "/api/provider/apply":
        from axon.features import dash_providers as dp
        return dp.apply_choice(srv, body)
    if route.startswith("/api/i18n/"):
        from axon.features import dash_js_i18n
        return dash_js_i18n.post(srv, route, body)
    if route == "/api/settings/set":
        from axon.features import dash_providers as dp
        return dp.set_setting(srv, srv.runtime(str(body.get("session") or ""), create=False), _s(body, "key", 60), body.get("value"))
    if route == "/api/file/reveal":
        return dash_fs.reveal(ws, srv.extra_dirs(), _s(body, "path", 4096))
    if route == "/api/chat/queue/remove" and body.get("input"):          # one that a crash left behind
        try:
            return {"ok": srv.core.store.end_input(_s(body, "session", 300), _s(body, "input", 64), S.INPUT_REMOVED)}
        except StoreError as e:
            raise DashError(str(e), 503) from None
    if route == "/api/chat/queue/remove":
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            raise DashError("no such session", 404)
        return {"ok": rt.remove_queued(_int(body.get("id"), -1, -1, 10**9))}
    if route.startswith("/api/chat/queue/"):        # edit, up, down, now, send, clear
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            raise DashError("no such session", 404)
        op = route.rsplit("/", 1)[1]
        from axon.agent.queue_ops import OPS
        if op not in OPS:
            raise DashError("no such queue action", 404)
        item = None if body.get("id") is None else _int(body.get("id"), -1, -1, 10**9)
        return rt.queue_op(op, item, str(body.get("text") or "")[:100_000])
    if route.startswith("/api/cmdcard/"):
        from axon.features import dash_cmdcards
        return dash_cmdcards.post(srv, route, body)
    if route == "/api/commands/run":
        rt = srv.runtime(str(body.get("session") or ""), create=True)
        job = srv.commands.start(rt, _s(body, "line", 20_000), cards=body.get("cards") is True)
        job.done.wait(25)
        out = {"id": job.id, "done": job.done.is_set()}
        if job.done.is_set():
            out.update(job.result)
        out["state"] = rt.state()
        return out
    if route == "/api/shell/run":
        cmd = _s(body, "command", 20_000)
        # With no folder asked for, carry on where the last command ended, which `cd` may have left outside the project.
        cwd = dash_fs.jail(ws, srv.extra_dirs(), str(body["cwd"])) if body.get("cwd") else srv.shell.current_cwd(ws)
        if not cwd.is_dir():
            raise DashError("the working folder does not exist", 404)
        job = srv.shell.start(cmd, cwd, ws, srv.settings_obj(), on_done=srv.record_shell)
        return job.summary()
    if route == "/api/shell/kill":
        return {"ok": srv.shell.kill(_s(body, "id", 32))}
    if route == "/api/shell/bg/kill":
        from axon.tools import shell as shell_mod
        from axon.ui.agent_panel import other_rows
        rt = srv.runtime(str(body.get("session") or ""), create=False)
        row = next((r for r in other_rows(rt.agent) if r.id == body.get("id")), None) if rt is not None else None
        try:
            if row is not None:             # a monitor, an MCP call or a scheduled job
                row.stop()
            else:
                shell_mod.BACKGROUND.kill(_s(body, "id", 32))
        except Exception as e:
            raise DashError(str(e), 404) from None
        return {"ok": True}
    if route == "/api/attach/text":
        text = _s(body, "text", 80_000_000)
        from axon.agent.attachments import coming_from
        with _on_behalf(srv, body), coming_from("phone" if client == "a phone" else "web app"):
            return srv.attach.add_text(text)
    if route == "/api/attach/paths":
        from axon.features import dash_attach
        with _on_behalf(srv, body):
            return {"items": dash_attach.attach_paths(ws, srv.extra_dirs(), body.get("paths"))}
    if route == "/api/attach/folder":
        from axon.features import dash_attach
        with _on_behalf(srv, body):
            return dash_attach.attach_dropped_folder(body.get("name"), body.get("entries"), body.get("truncated"))
    return None


def _settled_before(srv: "DashServer", aid: str) -> DashError:
    """Why a request of a chat that is not open here cannot be answered: a restart ended it, or it never was."""
    from axon.features.dash_runtime import AlreadySettled
    try:
        row = srv.core.store.request(aid)
    except StoreError:
        row = None
    return AlreadySettled(row) if row is not None and row["choice"] else DashError("no such session", 404)


def _on_behalf(srv: "DashServer", body: dict[str, Any]) -> Any:
    """What is stored for a request belongs to the chat that it names."""

    from axon import storage
    rt = srv.runtime(str(body.get("session") or ""), create=False)
    return storage.for_session(rt.workspace, rt.session_id) if rt is not None else contextlib.nullcontext()


def expand_mentions(text: str, workspace: Path) -> str:
    """@file, @folder, @agent-name and @server:uri mean the same in the page as in the terminal."""
    try:
        from axon.cli import expand_agent_mentions, expand_file_mentions
        return expand_file_mentions(expand_agent_mentions(text, Path(workspace)), Path(workspace))
    except Exception:
        return text


def chat_send(srv: "DashServer", body: dict[str, Any], client: str = "this computer") -> dict[str, Any]:
    """Send a message or a command. ``client_id`` is the page's own id for this send: when it comes again (the answer to the
    first one was lost), it gets the first answer and nothing runs twice. Pages without one work as before."""
    from axon.features import dash_providers as dp
    key = _s(body, "client_id", 100) or None
    if key and not KEY_RE.fullmatch(key):
        raise DashError("client_id must be 8 to 100 letters, digits, - or _")
    text = _s(body, "text", 1_000_000).strip()
    if key and (again := _sent_before(srv, body, key, text)) is not None:
        return again
    if body.get("input"):                   # a message that a crash left behind; the person sends it on
        rt = srv.runtime(_s(body, "session", 300), create=True)
        ready, why = dp.provider_ready(srv, rt)
        if not ready:
            raise DashError(why, 412)
        return {**rt.send_waiting(_s(body, "input", 64), client), "session": rt.session_id}
    plain = not text.startswith("/")
    if plain:
        ready, why = dp.provider_ready(srv, srv.runtime(str(body.get("session") or ""), create=False))
        if not ready:
            raise DashError(why, 412)
    sid = str(body.get("session") or "")
    if sid and srv.live is not None and srv.can_switch and sid != srv.live.session_id and not srv.live.busy \
            and srv.runtime(sid, create=False) is None:
        srv.switch_live(sid)           # continuing an older chat moves the terminal to it, so there is one writer
    rt = srv.runtime(sid, create=True)
    if not text:
        raise DashError("message is empty")
    from axon.features.dash_runtime import evict_idle
    evict_idle(srv)
    if text.startswith("/") and not text.startswith("//"):
        first = text.split(None, 1)[0]
        looks_like_path = first.count("/") > 1 or first[1:2] in (".", "~")
        if not looks_like_path:
            return _command_send(srv, rt, body, text, key, client)
    ready, why = dp.provider_ready(srv, rt)
    if not ready:
        raise DashError(why, 412)
    with _on_behalf(srv, {"session": rt.session_id}):
        line = srv.attach.expand(expand_mentions(text, rt.workspace))
    res = rt.send(line, display=text, steer=body.get("steer") is not False, client_id=key, client=client)
    res.setdefault("session", rt.session_id)
    return res


def _command_send(srv: "DashServer", rt: Any, body: dict[str, Any], text: str, key: str | None, client: str) -> dict[str, Any]:
    if rt.busy:
        from axon.ui.in_flight import is_instant_command
        # a side question touches nothing the turn uses, so it is answered beside it, as in the terminal
        if not (is_instant_command(text) or text.split(None, 1)[0].lower() in ("/btw", "/ptw")):
            raise DashError("A turn is running. Stop it first, or wait. Only /btw and commands that just show something run now.", 409)
    row = None
    if key:
        try:
            row, new = srv.core.store.accept_input(rt.session_id, "", boot=srv.core.boot_id, key=key, text_hash=S.args_hash("message", text),
                                                   kind="command", client=client)
        except KeyReused as e:
            raise DashError(str(e), 409) from None
        except StoreError:
            raise DashError("Axon could not save this command, so it did not run. Check that the disk is not full, then send it again.", 503) from None
        if not new:
            return _command_answer(srv, rt, row)
    try:
        job = srv.commands.start(rt, text, cards=body.get("cards") is True)
    except BaseException:
        if row is not None:
            srv.core.store.drop_input(row["id"])
        raise
    if row is not None:
        try:
            srv.core.store.set_result(row["id"], {"id": job.id})
        except StoreError:
            pass                            # a repeat is told that it was received, and runs nothing
    return _job_answer(rt, job)


def _job_answer(rt: Any, job: Any) -> dict[str, Any]:
    job.done.wait(25)
    out: dict[str, Any] = {"command": True, "id": job.id, "done": job.done.is_set()}
    if job.done.is_set():
        out.update(job.result)
    out["state"] = rt.state()
    return out


def _command_answer(srv: "DashServer", rt: Any, row: dict[str, Any]) -> dict[str, Any]:
    """A command that was sent before: the answer of its job, while the server still has it."""
    import json
    import time
    end = time.monotonic() + 10
    while row is not None and not row["result"] and row["boot_id"] == srv.core.boot_id and time.monotonic() < end:
        time.sleep(0.05)                    # the first request is just starting it
        row = srv.core.store.row("SELECT * FROM inputs WHERE id = ?", (row["id"],))
    if row is None:
        raise DashError("The command was refused. Send it again.", 409)
    job = srv.commands.jobs.get(json.loads(row["result"] or "{}").get("id", ""))
    if job is None:
        return {"command": True, "id": "", "done": True, "ok": True, "message": "This command was already received, so it was not run again.",
                "repeated": True, "state": rt.state()}
    return {**_job_answer(rt, job), "repeated": True}


def _sent_before(srv: "DashServer", body: dict[str, Any], key: str, text: str) -> dict[str, Any] | None:
    """The first answer, when this send came before. Asked before anything is built, switched or checked for it."""
    sid = str(body.get("session") or "")
    rt = srv.runtime(sid, create=False)
    try:
        row = srv.core.store.find_input([sid, *([rt.session_id, rt.key] if rt is not None else [])], key)
    except StoreError:
        raise DashError("Axon could not check whether this message was sent before, so it was not sent. Try again.", 503) from None
    if row is None:
        return None
    if row["text_hash"] != S.args_hash("message", text):
        raise DashError("This send key was already used for another message.", 409)
    if row["kind"] == "command":
        return _command_answer(srv, rt or srv.runtime(sid, create=True), row)
    return {**RuntimeCore.repeat(row), "session": row["session_id"]}


def subagents_view(srv: "DashServer", sid: str) -> dict[str, Any]:
    """Every subagent of a session, live and finished, with what is (and is not) recorded for each."""
    import re as _re
    from axon.features.dashboard import load_transcript
    rt = srv.runtime(sid, create=False)
    tasks: dict[int, dict[str, Any]] = {}
    notes: list[str] = []
    if rt is not None and getattr(rt.agent, "subagents", None) is not None:
        try:
            for t in rt.agent.subagents.all_tasks():
                tasks[t.index] = {"index": t.index, "task": t.id, "title": t.title, "type": t.agent_type, "model": t.model,
                                  "status": t.status, "steps": t.steps, "max_steps": t.max_steps, "elapsed": round(t.elapsed_s, 1),
                                  "tokens": t.tokens_consumed, "tool_calls": t.tool_calls, "activity": t.activity,
                                  "name": t.name, "background": t.background, "stopped": t.stopped, "live": t.status == "running", "queued": t.status == "queued",
                                  "error": t.error_msg or "", "prompt": (t.prompt or "")[:600], "source": "live"}
        except Exception:
            notes.append("The live subagent roster could not be read.")
    try:
        ref = srv.index.lookup(sid) if sid else None
    except DashError:
        ref = None
    if ref is None and rt is not None:
        try:
            class _R:
                path = rt.agent.session._file(rt.session_id)
            ref = _R()  # type: ignore[assignment]
        except Exception:
            ref = None
    files: dict[int, Path] = {}
    if ref is not None:
        folder = Path(ref.path).parent
        for f in (folder / "subagents").glob("*.jsonl"):
            m = _re.fullmatch(r"(\d+)", f.stem)
            if m and not f.name.endswith(".trace.jsonl"):
                files[int(m.group(1))] = f
    for n, f in sorted(files.items()):
        info = tasks.setdefault(n, {"index": n, "task": f"sub-{n}", "title": f"Subagent {n}", "type": "", "model": "", "status": "finished",
                                    "steps": 0, "elapsed": 0, "tokens": 0, "tool_calls": 0, "activity": "", "live": False,
                                    "source": "transcript"})
        try:
            tr = load_transcript(f)
        except Exception:
            notes.append(f"Subagent {n}: its transcript could not be read.")
            continue
        a = [e for e in tr.entries if e["kind"] == "assistant"]
        info["entries"] = len(tr.entries)
        info["cost"] = round(sum(float(e.get("cost") or 0) for e in a), 5)
        info["model"] = info.get("model") or tr.model
        if not info.get("tokens"):
            info["tokens"] = sum(int((e.get("usage") or {}).get("input", 0)) + int((e.get("usage") or {}).get("output", 0)) for e in a)
        info["tool_calls"] = info.get("tool_calls") or sum(len(e["tools"]) for e in a)
        first = next((e["text"] for e in tr.entries if e["kind"] == "user"), "")
        if first and not info.get("prompt"):
            info["prompt"] = first[:600]
        if info["title"].startswith("Subagent ") and first:
            info["title"] = " ".join(first.split())[:60]
        info["has_transcript"] = True
        info["mtime"] = f.stat().st_mtime
    for n, info in tasks.items():
        info.setdefault("has_transcript", False)
        if not info["has_transcript"] and not info.get("live"):
            notes.append(f"Subagent {n} ({info['title']}) has no transcript file on disk, so only its summary is shown.")
        info["parent"] = sid
        info["session_id"] = f"{sid}_sub_{n}" if info["has_transcript"] else ""
    if tasks and not any(i.get("source") == "live" for i in tasks.values()):
        notes.append("Type, status and step counts are only known for subagents started while this server was watching; "
                     "older ones show what their transcript recorded (model, cost, tokens, messages).")
    return {"session": sid, "subagents": [tasks[k] for k in sorted(tasks)], "notes": notes}


def chat_fork(srv: "DashServer", sid: str, name: str, upto: int = 0) -> dict[str, Any]:
    """Copy a session someone else holds into a new session (the original is never written). ``upto`` keeps the
    conversation only through the reply to that prompt number (Branch from here)."""
    import io
    ref = srv.index.lookup(sid)
    ws = Path(ref.workspace) if ref.workspace and Path(ref.workspace).is_dir() else srv.workspace
    rt = srv._build_runtime(ws, None)
    from axon.features import dash_providers as dp
    from axon.session.interactive import handle_branch
    from axon.session.store import SessionStore
    try:
        conv = SessionStore(ws, session_dir=ref.path.parent.parent).read_conversation(sid)
    except Exception as e:
        rt.close()
        raise DashError(f"could not read that session: {type(e).__name__}", 500) from None
    if upto:
        from axon.features.chat_export import messages_through_prompt
        try:
            conv.messages = messages_through_prompt(conv.messages, upto)
        except ValueError as e:
            rt.close()
            raise DashError(str(e), 404) from None
    rt.agent.conversation = conv
    was = srv.runtime(sid, create=False)
    if was is not None and was.agent is not None:
        dp.go_on_with(rt.agent, was.agent)
    with contextlib.redirect_stdout(io.StringIO()):
        handle_branch(rt.agent, name)
    rt.key = rt.session_id
    with srv.lock:
        srv.rts[rt.key] = rt
        srv.default_rt = rt
    return rt.state()


def session_events(srv: "DashServer", sid: str, what: str, qs: dict[str, str]) -> dict[str, Any]:
    """The ordered event log of a session (or one spilled body of it)."""
    from axon.features.dash_runtime import EventLog
    rt = srv.runtime(sid, create=False)
    log = rt.event_log() if rt is not None else None
    if log is None:
        ref = srv.index.lookup(sid)
        log = EventLog(ref.path.parent)
    if what == "blob":
        return log.blob(qs.get("id", ""), _int(qs.get("offset"), 0, 0, 10**10), _int(qs.get("limit"), 400_000, 1, 1_000_000))
    if "tail" in qs or "before" in qs:            # the newest turns, or those before a number; "seq" is where the live stream goes on
        before, limit = _int(qs.get("before"), 0, 0, 10**12), _int(qs.get("limit"), 3000, 1, 20_000)
        page = rt.snapshot(before, limit) if rt is not None else {**log.page(before, limit), "seq": log.seq, "epoch": ""}
        return {**page, "exists": log.path.exists()}
    evs = log.read(_int(qs.get("after"), 0, 0, 10**12), _int(qs.get("limit"), 4000, 1, 20_000))
    from axon.features.dash_js_chatx import apply_rewinds        # turns a rewind removed are not replayed
    evs = apply_rewinds(evs)
    return {"events": evs, "last": log.seq, "first_ts": evs[0]["ts"] if evs else None, "exists": log.path.exists()}


def _agent(srv: "DashServer", session: str) -> Any:
    rt = srv.runtime(session, create=False)
    if rt is None:
        raise DashError("Open or start a chat first: these views read the live session.", 404)
    return rt.agent


def _jsonable(obj: Any) -> Any:
    from axon.features.sdk import _jsonable as j
    return j(obj)


_EMPTY_VIEWS: dict[str, dict[str, Any]] = {
    "review": {"hunks": []}, "trail": {"calls": [], "trail": []}, "timeline": {"turns": 0, "timeline": None},
    "ctxmap": {}, "ctxdiff": {}, "whatif": {}, "pins": {"pins": []}, "compaction": {"receipt": None}, "receipts": {"receipts": []},
}


def insights_get(srv: "DashServer", name: str, qs: dict[str, str]) -> dict[str, Any]:
    """Read-only views over the live session (review, decision trail, timeline, context map, pins, what-if ...)."""
    from axon.features.dashboard import redact_text
    ws = srv.workspace
    if name == "search":
        from axon.features.session_search import search_sessions
        res = search_sessions(ws, qs.get("q", ""), qs.get("scope") == "all", _int(qs.get("limit"), 30, 1, 200))
        for h in res.get("hits", []):
            h["snippet"] = redact_text(h.get("snippet", ""))
            h.pop("path", None)                          # a session id is the handle; no filesystem paths leave the server
        return res
    if not (qs.get("session") or "").strip() and srv.runtime("", create=False) is None:
        empty = _EMPTY_VIEWS.get(name)            # no current session yet: an empty answer, not an error
        if empty is not None:
            return dict(empty)
    agent = _agent(srv, qs.get("session", ""))
    if name == "review":
        from axon.features import review
        hunks = review.list_hunks(agent.checkpoints)
        return {"hunks": [{**h.to_dict(), "path": h.rel,
                           "added": [redact_text(x) for x in h.added], "removed": [redact_text(x) for x in h.removed]} for h in hunks]}
    if name == "trail":
        from axon.features import trail
        n = _int(qs.get("n"), 0, 0, 10**6)
        return {"calls": trail.list_calls(agent.traces), "trail": _jsonable(trail.trail_for(agent.traces, n or None))}
    if name == "timeline":
        from axon.features.timeline import turn_timeline
        if not agent.traces:
            return {"turns": 0, "timeline": None}
        t = _int(qs.get("turn"), 0, 0, 10**6)
        tr = next((x for x in agent.traces if x.turn == t), agent.traces[-1]) if t else agent.traces[-1]
        return {"turns": len(agent.traces), "timeline": _jsonable(turn_timeline(tr))}
    if name == "ctxmap":
        from axon.features.ctxmap import ctxmap_data
        return _jsonable(ctxmap_data(agent))
    if name == "ctxdiff":
        from axon.features.insights import ctxdiff_data
        return _jsonable(ctxdiff_data(agent, _int(qs.get("n"), 0, 0, 10**6) or None))
    if name == "whatif":
        from axon.features.insights import whatif_data
        return _jsonable(whatif_data(agent, qs.get("models", "")))
    if name == "pins":
        from axon.features.insights import pins_data
        return _jsonable(pins_data(agent))
    if name == "compaction":
        from axon.features.insights import last_compaction
        return {"receipt": _jsonable(last_compaction(agent))}
    if name == "receipts":
        from axon.features.insights import receipts_data
        return _jsonable(receipts_data(agent))
    raise DashError("unknown view", 404)


def insights_post(srv: "DashServer", name: str, body: dict[str, Any]) -> dict[str, Any]:
    if name == "ctxinspect":                     # read-only: what is inside each part of the context window
        from axon.features import context_inspect as ci
        section = _s(body, "section", 40) or "overview"
        if section not in ci.KEYS:
            raise DashError("unknown section", 400)
        rt = srv.runtime(_s(body, "session", 300), create=False)
        if rt is None:
            return ci.empty_result(section)
        return ci.inspect_section(rt.agent, section)
    agent = _agent(srv, _s(body, "session", 300))
    if name == "review_accept" or name == "review_reject":
        from axon.features import review
        fn = review.accept_hunk if name == "review_accept" else review.reject_hunk
        res = fn(agent.checkpoints, _s(body, "id", 80))
        try:
            agent.file_state.clear()                     # the agent must re-read what a rejection changed on disk
        except Exception:
            pass
        return {"ok": res.ok, "message": res.message}
    if name == "ctxmap_drop":
        from axon.features.ctxmap import drop_result
        return _jsonable(drop_result(agent, _s(body, "id", 120)))
    if name == "pin":
        from axon.features.insights import pin_add
        return _jsonable(pin_add(agent, _s(body, "target", 400)))
    if name == "unpin":
        from axon.features.insights import pin_remove
        return _jsonable(pin_remove(agent, str(body.get("target") or "")))
    raise DashError("unknown action", 404)
