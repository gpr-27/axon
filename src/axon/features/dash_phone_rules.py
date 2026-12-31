"""What a paired phone may do, decided on the server.

:data:`ROUTES` names every route of the dashboard and the capability a phone needs for it. A route that is not in the
table is refused, so a new one starts out closed to phones; tests/test_phone_rules.py also fails until somebody decides.
On top of the route, :func:`gate_get` and :func:`gate_post` look at what a request asks for:

  * a phone sees and writes to the project that is open on the computer, not to chats of other projects;
  * a message must not turn into a shell line, a memory note, a command outside :data:`COMMANDS`, or the content of a file
    outside the project (a message sent to a terminal session is read there the way a typed line is);
  * a phone answers a permission request once or not at all; it makes no standing rules, and does not approve a change
    to the files that decide what Axon runs;
  * whatever a phone starts runs in ``default`` permission mode (tracker decision SEC-18), see :func:`lower_mode`.

"control" lifts these limits for one device, except for what is marked COMPUTER, which only this computer may do.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from axon.features.dash_common import DashError
from axon.features.dash_devices import CAPS, Device
from axon.features.dash_runtime import ARG_CAP
from axon.runtime.store import StoreError

COMPUTER = "computer"                    # never from a phone, whatever it was given

_READ = """
GET /api/info  GET /api/ws  GET /api/overview  GET /api/sessions  GET /api/session/<id>  GET /api/session/<id>/text
GET /api/session/<id>/events  GET /api/session/<id>/blob  GET /api/events  GET /api/chat/state
GET /api/tree  GET /api/files/search  GET /api/files/grep  GET /api/file  GET /api/file/preview  GET /api/file/extract  GET /api/file/raw
GET /api/attachment/image  GET /api/git/diff  GET /api/git/status
GET /api/workbench/changes  GET /api/workbench/diff  GET /api/workbench/worktrees  GET /api/workbench/hooks  GET /api/workbench/branches
GET /api/workbench/pr  GET /api/workbench/connectors  GET /api/workbench/context  GET /api/workbench/usage
GET /api/subagents  GET /api/subagent/detail  GET /api/shell/background
GET /api/commands  GET /api/command/job  GET /api/cmdcard
GET /api/insights/search  GET /api/insights/review  GET /api/insights/trail  GET /api/insights/timeline  GET /api/insights/ctxmap
GET /api/insights/ctxdiff  GET /api/insights/whatif  GET /api/insights/pins  GET /api/insights/compaction  GET /api/insights/receipts
POST /api/insights/ctxinspect
GET /api/chatx/map  GET /api/chatx/message  GET /api/chatx/search  GET /api/chatx/rewind_preview
GET /api/compare/models  GET /api/compare/state  GET /api/cost/forecast  GET /api/cost/budget
GET /api/manage/sessions  GET /api/manage/trash  GET /api/manage/export  GET /api/manage/usage  GET /api/manage/usage/csv
GET /api/manage/usage/clear  GET /api/manage/budget  GET /api/manage/memory  GET /api/manage/memory/scopes
GET /api/manage/memory/history  GET /api/manage/memory/dream  GET /api/memory
GET /api/library/prompts  GET /api/library/export  GET /api/library/checkpoints  GET /api/library/checkpoint_diff  GET /api/library/restore_plan
POST /api/library/prompt_fill
GET /api/tasks  GET /api/tasks/history  GET /api/tasks/next  GET /api/tasks/recent
GET /api/welcome  GET /api/project/overview  GET /api/project/starters  GET /api/project/recent
GET /api/extensions  GET /api/permissions  GET /api/providers  GET /api/provider/ready  GET /api/models  GET /api/settings/panel
GET /api/agentver/list  GET /api/agentver/diff  GET /api/i18n/state
POST /api/share/preview  GET /api/share/file
"""
_CHAT = """
POST /api/chat/send  POST /api/chat/new  POST /api/chat/stop  POST /api/chat/fork  POST /api/chat/queue/remove  POST /api/live/switch
POST /api/chat/queue/edit  POST /api/chat/queue/up  POST /api/chat/queue/down  POST /api/chat/queue/now  POST /api/chat/queue/send  POST /api/chat/queue/clear
POST /api/attach  POST /api/attach/text  POST /api/attach/paths  POST /api/attach/folder
POST /api/subagent/say  POST /api/subagent/tell  POST /api/subagent/stop
POST /api/commands/run  POST /api/cmdcard/confirm  POST /api/cancel
POST /api/chatx/bookmark  POST /api/chatx/bookmark/remove
POST /api/insights/pin  POST /api/insights/unpin  POST /api/insights/ctxmap_drop
POST /api/manage/sessions/update  POST /api/workbench/session_rename  POST /api/welcome/done
"""
_APPROVE = "POST /api/chat/approval  POST /api/chat/answer  POST /api/chat/elicit"
_FILES = """
POST /api/file/save  POST /api/workbench/stage  POST /api/insights/review_accept  POST /api/insights/review_reject
POST /api/chatx/rewind  POST /api/library/restore
"""
_CONTROL = """
POST /api/ws/set  GET /api/fs/dirs  POST /api/file/reveal
GET /api/provider/models  POST /api/provider/test  POST /api/provider/apply  POST /api/settings/set  POST /api/i18n/reply
GET /api/marketplace  POST /api/marketplace/install  POST /api/extensions/trust  POST /api/agentver/act
GET /api/workbench/ports  GET /api/workbench/preview_check
POST /api/workbench/checkout  POST /api/workbench/pr
POST /api/workbench/worktree_create  POST /api/workbench/worktree_remove  POST /api/workbench/connector
GET /api/shell/history  GET /api/shell/stream  POST /api/shell/run  POST /api/shell/kill  POST /api/shell/bg/kill
GET /api/term/list  GET /api/term/stream  POST /api/term/start  POST /api/term/input  POST /api/term/resize  POST /api/term/close
POST /api/session/<id>/reply  POST /api/approval
POST /api/compare/start  POST /api/compare/stop  POST /api/compare/continue  POST /api/cost/budget
POST /api/manage/sessions/delete  POST /api/manage/trash/restore  POST /api/manage/trash/delete  POST /api/manage/usage/clear
POST /api/manage/budget  POST /api/manage/memory/save  POST /api/manage/memory/update  POST /api/manage/memory/delete
POST /api/manage/memory/scope  POST /api/manage/memory/scope/add  POST /api/manage/memory/scope/delete  POST /api/manage/memory/auto
POST /api/manage/memory/restore  POST /api/manage/memory/redact  POST /api/manage/memory/dream/start
POST /api/manage/memory/dream/cancel  POST /api/manage/memory/dream/apply
GET /api/manage/memory/proposals  POST /api/manage/memory/proposals/decide  POST /api/manage/memory/erase
POST /api/library/prompt_save  POST /api/library/prompt_delete  POST /api/library/starters_restore  POST /api/library/prompts_import
POST /api/tasks/add  POST /api/tasks/update  POST /api/tasks/pause  POST /api/tasks/delete  POST /api/tasks/run  POST /api/tasks/stop
POST /api/project/recent/remove  POST /api/share/gist
"""
_COMPUTER = """
GET /api/phone  POST /api/phone  POST /api/signout  POST /api/provider/key  POST /api/provider/remove
GET /api/vault  POST /api/vault/set  POST /api/vault/rotate  POST /api/vault/archive  POST /api/vault/delete  POST /api/vault/validate
"""

ROUTES: dict[str, str] = {route: cap for cap, text in (("read", _READ), ("chat", _CHAT), ("approve", _APPROVE), ("files", _FILES),
                                                       ("control", _CONTROL), (COMPUTER, _COMPUTER))
                          for route in re.findall(r"(?:GET|POST) \S+", text)}

# Requests that start or steer work (an answer to a question is free text the model acts on). It runs in default permission mode.
WORK = frozenset({"/api/chat/send", "/api/chat/new", "/api/chat/fork", "/api/subagent/say", "/api/subagent/tell", "/api/commands/run",
                  "/api/chat/answer", "/api/chat/elicit", "/api/compare/start", "/api/compare/continue",
                  "/api/chat/queue/edit", "/api/chat/queue/now", "/api/chat/queue/send"})

_LINE = r"[^\n]*"
_NOT_A_FLAG = r"(?!-)[^\n]*"
# Slash commands a phone may send with the "chat" capability, and the arguments each one takes from there. They show
# something, or act on the conversation itself. Everything else, custom commands and skills included, needs "control".
COMMANDS: dict[str, str] = {
    "help": r"[\w\-/ ]*", "status": "", "cost": r"(calls( \d+)?|--project)?", "usage": r"(status|config|usage|stats|context)?",
    "context": r"(--why|all)?", "stats": r"(today|7d|30d|all)?", "overview": "", "project": "", "todos": "", "tasks": "", "list-agents": "",
    "changes": "", "diff": r"(staged|commit|[Tt]\d+)?", "git": "", "receipts": "", "history": r"\d*", "timeline": r"\d*",
    "explain": r"(\d+|last)?", "search": _NOT_A_FLAG, "bookmarks": r"(show \d+)?", "bookmark": _LINE, "star": "", "tag": _LINE,
    "rename": _NOT_A_FLAG, "recap": "", "btw": _LINE, "compact": r"(--last|--cancel|(?!-)[^\n]*)", "clear": _NOT_A_FLAG, "resume": "",
    "stop": r"[\w\-]*", "effort": r"(reflex|balanced|synapse|quantum|low|medium|high|max|status)?",      # this chat only
}
# /model is not here on purpose: it saves the model and its provider as the default of every chat on the computer.
# Never from a phone: they decide who may use Axon, what it may do without asking, and which keys it has.
COMPUTER_COMMANDS = frozenset({"phone", "chrome", "vault", "open", "mode", "permissions", "trust", "login", "logout", "keys", "sandbox"})


# ─── routes ─────────────────────────────────────────────────────────────────

def pattern(route: str) -> str:
    """The table's name for a requested path."""
    m = re.fullmatch(r"/api/session/[^/]+(/(?:text|events|blob|reply))?", route)
    return f"/api/session/<id>{m.group(1) or ''}" if m else route


def capability(method: str, route: str) -> str | None:
    """What a phone needs for a route; None when nobody has decided, which means no."""
    return ROUTES.get(f"{'GET' if method == 'HEAD' else method} {pattern(route)}")


def check_route(device: Device, method: str, route: str) -> None:
    need = capability(method, route)
    if need is None or need == COMPUTER:
        raise DashError("This works only on the computer, not from a phone.", 403)
    if need not in device.caps:
        raise DashError(refusal(need), 403)


def refusal(need: str) -> str:
    return (f"This phone may not do that. To allow it, open More > Open on your phone in the web page on the computer, "
            f"and turn on \"{CAPS[need]}\" for this phone.")


def _has_control(device: Device) -> bool:
    return "control" in device.caps


# ─── chats of other projects ────────────────────────────────────────────────

def _own_project(srv: Any, sid: Any) -> None:
    """Refuse a chat that belongs to a project which is not the open one. An unknown id is left to the route."""
    sid = str(sid or "").strip()
    if not sid or sid == "live" or srv.runtime(sid, create=False) is not None:
        return
    top = re.sub(r"_sub_\d{1,4}$", "", sid)
    if top in srv.index.refs("project") or top in srv.index.refs("project", fresh=True):
        return
    try:
        srv.index.lookup(top)
    except DashError:
        return                           # no such chat anywhere: the route says so
    raise DashError("That chat belongs to another project. Open that project on the computer first; this phone then sees its chats.", 403)


def _one_project(scope: Any) -> None:
    if scope == "all":
        raise DashError("This phone sees the project that is open on the computer, not all projects.", 403)


def gate_get(srv: Any, device: Device, route: str, qs: dict[str, str]) -> None:
    check_route(device, "GET", route)
    if _has_control(device):
        return
    _one_project(qs.get("scope"))
    _own_project(srv, qs.get("session"))
    if route == "/api/manage/export":
        _own_project(srv, qs.get("id"))
    if route == "/api/cmdcard" and (qs.get("line") or "").strip():
        check_command(device, qs["line"])
    m = re.match(r"/api/session/([^/]+)", route)
    if m:
        _own_project(srv, unquote(m.group(1)))


def gate_post(srv: Any, device: Device, route: str, body: dict[str, Any]) -> None:
    """Checked with the body, before the route runs. :func:`check_route` has already passed."""
    if route == "/api/settings/set" and body.get("key") == "mode":
        raise DashError("The permission mode is changed on the computer, not from a phone.", 403)
    if route == "/api/provider/apply" and str(body.get("key") or "").strip():      # it saves a typed key, as /api/provider/key does
        raise DashError("Keys are added on the computer, not from a phone.", 403)
    if route in ("/api/chat/send", "/api/chat/queue/edit", "/api/subagent/say", "/api/subagent/tell"):
        check_text(srv, device, str(body.get("text") or ""))
    if route == "/api/chat/send" and body.get("input"):        # a resent message: what runs is the stored text
        try:
            rows = srv.core.store.rows("SELECT text FROM inputs WHERE id = ?", (str(body["input"]),))
        except StoreError:
            raise DashError("Axon could not read this message, so it was not sent. Try again.", 503) from None
        for row in rows:
            check_text(srv, device, str(row["text"]))
    if route in ("/api/commands/run", "/api/cmdcard/confirm"):
        check_command(device, str(body.get("line") or ""))
        if not _has_control(device):
            _inside_project(srv, str(body.get("line") or ""))      # what a command asks the model is read like a message
    if route == "/api/chat/approval":
        _check_answer(srv, device, body)
    if route.endswith("/reply"):
        check_text(srv, device, str(body.get("text") or ""))
        lower_mode(srv.runtime(unquote(route.split("/")[3]), create=False))
    if _has_control(device):
        return
    _one_project(body.get("scope"))
    _own_project(srv, body.get("session"))
    if route in ("/api/manage/sessions/update", "/api/share/preview"):
        _own_project(srv, body.get("id"))


# ─── commands and messages ──────────────────────────────────────────────────

def check_command(device: Device, line: str) -> None:
    line = str(line).strip()
    if line.startswith("#"):
        if _has_control(device):
            return
        raise DashError("Saving a memory note is done on the computer, not from a phone.", 403)
    if not line.startswith("/") or any(ord(c) < 32 for c in line):
        raise DashError("a slash command starts with /", 400)
    from axon.commands.registry import resolve_builtin
    word, _, rest = line.partition(" ")
    cmd = resolve_builtin(word)          # resolves aliases, and any number of leading slashes, like the runner does
    name, arg = (cmd.name.lstrip("/") if cmd is not None else ""), rest.strip()
    if name in COMPUTER_COMMANDS:
        raise DashError(f"/{name} works only on the computer, not from a phone.", 403)
    if _has_control(device):
        return
    if name not in COMMANDS:
        raise DashError(f"{word[:40]} can't be used from this phone. It can use: "
                        + ", ".join("/" + n for n in sorted(COMMANDS)) + ".", 403)
    if arg not in ("-h", "--help") and not re.fullmatch(COMMANDS[name], arg):
        raise DashError(f"/{name} can't be used with \"{arg[:60]}\" from this phone.", 403)


def usable_commands(device: Device, payload: dict[str, Any]) -> dict[str, Any]:
    names = {str(c.get("name") or "").lstrip("/"): c for c in payload["commands"]}
    return {**payload, "commands": [c for n, c in names.items()
                                    if n not in COMPUTER_COMMANDS and (n in COMMANDS or _has_control(device))]}


def check_text(srv: Any, device: Device, text: str) -> None:
    """A message from a phone is a message. In a terminal session it goes through the same reader as a typed line, where
    ``!`` runs a shell command, ``#`` writes memory, ``/`` runs a command and ``@path`` copies a file into the message."""
    pastes = srv.attach.pastes
    full = re.sub(r"\[Pasted text #\d+: [^\]]*\]", lambda m: str((pastes.get(m.group(0)) or {}).get("text", m.group(0))), text).strip()
    start = re.sub(r"^[│┃•|\s]+", "", full)                    # the command reader ignores these in front
    if start.startswith("/"):
        check_command(device, start)
    if _has_control(device):
        return
    # No return for a command-like line: chat_send may still send it to the model as text, files and all.
    if start.startswith("!"):
        raise DashError("A message from this phone can't start with !, which runs a shell command. Ask Axon to run it instead.", 403)
    if re.fullmatch(r"__[A-Z_]+__", start) or (start.startswith("#") and "\n" not in start and len(start) > 1):
        raise DashError("A message from this phone can't start with #, which saves a memory note. Start it with a word.", 403)
    _inside_project(srv, full)


def _inside_project(srv: Any, text: str) -> None:
    """Refuse a message that names a file outside the project: naming one puts its content into the message."""
    from axon.features import dash_fs
    ws, extra = srv.workspace, srv.extra_dirs()

    def check(raw: str) -> None:
        p = Path(raw).expanduser()
        p = p if p.is_absolute() else Path(ws) / raw
        try:
            if not p.exists():
                return
            dash_fs.jail(ws, extra, str(p))
        except DashError:
            raise DashError(f"{Path(raw).name[:80]} is outside the project, so a message from this phone can't include it.", 403) from None
        except (OSError, ValueError):
            return                       # not a path after all

    if "@" in text:
        from axon.cli import _MENTION_RE
        for raw in dict.fromkeys(_MENTION_RE.findall(text)):
            check(raw)
    from axon.agent import images
    for raw in re.findall(r"\[Image:\s*([^\s\]]+)\]", text, re.IGNORECASE):
        check(raw)
    if len(text) <= images.MAX_PATH_SCAN_CHARS:
        for raw in _picture_paths(text):
            check(raw)


def _picture_paths(text: str) -> list[str]:
    """Paths of existing pictures the text names, found the way axon.agent.images.compact_image_paths finds them."""
    from axon.agent import images
    out: list[str] = []
    for ext in images.IMAGE_EXTENSIONS:
        for m in re.finditer(re.escape(ext), text, re.IGNORECASE):
            line_start = max(text.rfind("\n", 0, m.start()) + 1, text.rfind("\r", 0, m.start()) + 1, m.end() - 400)
            for start in range(m.start(), line_start - 1, -1):
                found = images.resolve_fuzzy_image_path(text[start:m.end()].strip("\"' "))
                if found and str(found) not in out:
                    out.append(str(found))
    return out


# ─── permission requests ────────────────────────────────────────────────────

def _check_answer(srv: Any, device: Device, body: dict[str, Any]) -> None:
    choice = str(body.get("choice") or "")
    if choice == "deny":
        return
    rt = srv.runtime(str(body.get("session") or ""), create=False)
    slot = rt.pending.get(str(body.get("id") or "")) if rt is not None else None
    if slot is not None and slot.ask.get("tool") == "ExitPlanMode":
        lower_mode(rt)                   # carrying the plan out is work started from a phone
    if _has_control(device):
        return
    if choice != "once":
        raise DashError("From this phone you can allow this one time or say no. A standing rule is made on the computer.", 403)
    if slot is None:
        return                           # answered already, or unknown: the route says which
    target = protected_target(srv, slot.ask)
    if target:
        raise DashError(f"This would change {target}, which decides what Axon may run. Answer it on the computer.", 403)


def protected_target(srv: Any, ask: dict[str, Any]) -> str:
    """The protected file or folder a waiting tool call would write to, or "". What cannot be read in full counts as one."""
    from axon.permissions.paths import clean_path_arg, protected_write
    from axon.permissions.rules import EDIT_TOOLS, bash_file_targets, patch_paths
    tool, args = str(ask.get("tool") or ""), ask.get("args") or {}
    unreadable = "a file that can't be shown in full"
    paths: list[str] = []
    if tool in EDIT_TOOLS:
        # the request keeps 600 characters of a path and ARG_CAP of a patch: the rest is unknown
        paths = [str(args[k]) for k in ("file_path", "notebook_path", "path") if args.get(k)]
        if any(len(p) >= 600 for p in paths):
            return unreadable
        patch = str(args.get("patch") or args.get("diff") or "")
        if patch:
            if len(patch) >= ARG_CAP:
                return unreadable
            paths += patch_paths(patch, keep_prefixed=True)
        if not paths:
            return unreadable
    elif args.get("command"):            # Bash, Monitor and whatever else runs a line
        command = str(args["command"])
        if len(command) >= ARG_CAP:
            return "something that can't be shown in full"
        try:
            paths = bash_file_targets(command)[1]
        except Exception:                # a line that cannot be read: the person sees it in full and decides
            paths = []
    return next((hit for p in paths if (hit := protected_write(clean_path_arg(p) or p, srv.workspace))), "")


# ─── permission mode ────────────────────────────────────────────────────────

STRICT_MODES = ("default", "plan", "dontAsk")

LOWERED = "A phone sent work to this chat, so its permission mode is now default: Axon asks before edits and commands. Change it on the computer."


def lower_mode(rt: Any) -> bool:
    """Put a chat, and the subagents working in it, in ``default`` mode unless its mode is as strict. True when it changed."""
    agent = getattr(rt, "agent", None)
    if agent is None:
        return False
    if getattr(agent, "_mode_before_plan", "") not in ("", *STRICT_MODES):
        agent._mode_before_plan = "default"                    # where approving a plan would go back to
    try:
        tasks = list(agent.subagents.all_tasks())
    except AttributeError:               # a chat that never started a subagent
        tasks = []
    for t in tasks:
        sub = getattr(t, "live_agent", None)
        if sub is not None and getattr(sub.settings, "mode", "default") not in STRICT_MODES:
            sub.settings = sub.settings.model_copy(update={"mode": "default"})
    if getattr(agent.settings, "mode", "default") in STRICT_MODES:
        return False
    agent.set_mode("default")
    rt.hub.emit("note", {"message": LOWERED})
    return True
