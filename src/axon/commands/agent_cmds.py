"""Agents, skills & tools: /agents /subagents /main /tasks /skills /hooks /mcp /plugin /tools
/inspect /explain /stats, plus skill and MCP-prompt invocation."""
from __future__ import annotations

import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from axon.storage import axon_home as _axon_home
from axon.commands.common import (
    clip, confirm, err, fmt_tokens, fmt_usd, header, info, is_tty, kv, ok, open_in_editor, section,
    table, usage, ws_of,
    typed_hint,
    typed_only,
)
from axon.commands.registry import CommandResult, command
from axon.tools.base import plural
from axon.ui.theme import BOLD, CYAN, DARK_SLATE, GOLD, MINT, PURPLE, ROSE, RST, SLATE, TEAL, WHITE

CAT = "Agents, Skills & Tools"


# ─── Skills & MCP prompts as commands ───────────────────────────────────────

def run_skill(agent: Any, name: str, arguments: str) -> None:
    """Run a skill typed as ``/name args``. Several inline skills can be stacked at the start of the
    message (``/write-tests /fix-issue 123``): up to five more are expanded into the same turn and the
    trailing text becomes ``$ARGUMENTS`` of each. ``context: fork`` skills run in a subagent."""
    from axon.commands.custom import make_shell_gate, run_forked, run_with_overrides, session_id_of
    from axon.skills.manager import SkillShellError
    mgr = agent.skills
    skill = mgr.get(name) if hasattr(mgr, "get") else mgr.skills.get(name)
    if skill is None:
        err(f"Skill '{name}' not found.")
        return
    if getattr(skill, "user_invocable", True) is False:
        err(f"Skill '{skill.name}' is background knowledge for the model and cannot be run as a command.")
        return
    stack = [skill]
    args = arguments
    if getattr(skill, "context", "") != "fork":
        while len(stack) < 6 and args.startswith("/"):
            tok, _, rest = args.partition(" ")
            other = mgr.get(tok[1:]) if hasattr(mgr, "get") else None
            if (other is None or getattr(other, "context", "") == "fork" or getattr(other, "user_invocable", True) is False
                    or other in stack):
                break
            stack.append(other)
            args = rest.strip()
    sid = session_id_of(agent)
    effort = str(getattr(agent.settings, "effort", "") or "")
    allowed: list[str] = []
    for sk in stack:
        for t in (mgr.allowed_tools_for(sk, sid) if hasattr(mgr, "allowed_tools_for") else list(getattr(sk, "allowed_tools", []) or [])):
            if t not in allowed:
                allowed.append(t)
    parts: list[str] = []
    try:
        for sk in stack:
            sk_allowed = mgr.allowed_tools_for(sk, sid) if hasattr(mgr, "allowed_tools_for") else list(getattr(sk, "allowed_tools", []) or [])
            try:
                parts.append(mgr.execute_skill(sk.name, args, allow_shell=make_shell_gate(agent, sk_allowed),
                                               session_id=sid, effort=effort))
            except TypeError:  # very old SkillManager signature
                text = mgr.execute_skill(sk.name)
                parts.append(text + (f"\n\nARGUMENTS: {args}" if args else ""))
    except SkillShellError as e:
        err(f"/{skill.name} not run: {e}")
        return
    prompt = "\n\n".join(parts)
    hooks = getattr(agent, "hooks", None)
    for sk in stack:  # `hooks:` frontmatter: registered when the skill is invoked, kept for the session
        if getattr(sk, "hooks", None) and hasattr(hooks, "add_scoped") and (not hasattr(mgr, "grants_apply") or mgr.grants_apply(sk)):
            try:
                hooks.remove_scoped(f"skill:{sk.name}")
                hooks.add_scoped(sk.hooks, f"skill:{sk.name}")
            except Exception:
                pass
    names = " ".join(f"/{sk.name}" for sk in stack)
    print(f"\n  {TEAL}▸ Skill {names}{RST} {SLATE}{getattr(skill, 'scope', '')}{RST}\n")
    result = None
    if getattr(skill, "context", "") == "fork":
        run_forked(agent, prompt, label=f"/{skill.name}", agent_type=getattr(skill, "agent", None),
                   background=bool(getattr(skill, "background", True)))
    else:
        result = run_with_overrides(agent, prompt, model=getattr(skill, "model", None), allowed_tools=allowed,
                                    disallowed_tools=list(getattr(skill, "disallowed_tools", []) or []),
                                    effort=getattr(skill, "effort", None),
                                    skills=[{"name": sk.name, "args": args, "text": part} for sk, part in zip(stack, parts)])
    record_invocation(agent, "skill_run", skill.name, arguments, result, scope=getattr(skill, "scope", ""),
                      path="" if getattr(skill, "scope", "") == "bundled" else str(getattr(skill, "path", "")),
                      source="user")


def record_invocation(agent: Any, record_type: str, name: str, arguments: str, result: Any, **extra: Any) -> None:
    """Save a skill / custom command / MCP prompt run and its result (never raises)."""
    try:
        from axon.session.library import preview, record_run
        record_run(record_type, {
            "name": name, "args": arguments, **extra,
            "stop_reason": str(getattr(result, "stop_reason", "") or ""),
            "error": getattr(result, "error", None),
            "result": preview(getattr(result, "final_text", "") or ""),
        }, agent=agent)
    except Exception:
        pass


def _parse_prompt_args(spec: list[dict[str, Any]], raw: str) -> dict[str, str]:
    from axon import platform
    try:
        tokens = platform.split_words(raw)
    except ValueError:
        tokens = raw.split()
    out: dict[str, str] = {}
    positional = []
    for t in tokens:
        if "=" in t and re.match(r"^[A-Za-z_][\w-]*=", t):
            k, v = t.split("=", 1)
            out[k] = v
        else:
            positional.append(t)
    names = [str(a.get("name")) for a in spec if isinstance(a, dict) and a.get("name")]
    for n in names:
        if n not in out and positional:
            out[n] = positional.pop(0)
    if positional and names:
        out[names[-1]] = (out.get(names[-1], "") + " " + " ".join(positional)).strip()
    return out


def run_mcp_prompt(agent: Any, p: dict[str, Any], arguments: str) -> None:
    from axon.mcp.bridge import get_prompt
    spec = list(p.get("arguments") or [])
    args = _parse_prompt_args(spec, arguments)
    for a in spec:
        if isinstance(a, dict) and a.get("required") and a.get("name") not in args:
            if not is_tty():
                err(f"Missing required argument '{a.get('name')}' for /{p['command']}")
                return
            from axon.commands.common import ask_text
            val = ask_text(f"{a.get('name')} ({a.get('description', '')}):")
            if not val:
                info("Cancelled.")
                return
            args[str(a["name"])] = val
    text = get_prompt(p["server"], p["name"], args)
    print(f"\n  {PURPLE}▸ MCP prompt{RST} {WHITE}{p['server']}/{p['name']}{RST}\n")
    result = agent.run_turn(text)
    record_invocation(agent, "command_run", f"{p['server']}:{p['name']}", arguments, result, kind="mcp_prompt")


# ─── /agents ────────────────────────────────────────────────────────────────

def render_agent_file(name: str, description: str, tools: list[str] | None, model: str | None,
                      system_prompt: str = "") -> str:
    """Agent definition Markdown (Claude-Code compatible frontmatter). ``tools=None`` inherits all tools."""
    fm = [f"name: {name}", f"description: {' '.join(description.split())}"]
    if tools:
        fm.append(f"tools: {', '.join(tools)}")
    fm.append(f"model: {model or 'inherit'}")
    body = system_prompt.strip() or (
        f"You are the {name} subagent. Describe the role, the process to follow and the exact\n"
        "format of the final report here. Keep it focused on one kind of task.")
    return "---\n" + "\n".join(fm) + "\n---\n\n" + body + "\n"


def agent_file_path(ws: Path, name: str, scope: str) -> Path:
    root = (_axon_home() / "agents") if scope == "user" else (Path(ws) / ".axon" / "agents")
    return root / f"{name}.md"


def create_agent_file(ws: Path, name: str, description: str, tools: list[str] | None, model: str | None,
                      scope: str = "project", system_prompt: str = "") -> Path:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-").lower()
    if not slug:
        raise ValueError("agent name must contain letters or digits")
    path = agent_file_path(ws, slug, scope)
    if path.exists():
        raise FileExistsError(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    from axon.session.store import atomic_write_text
    atomic_write_text(path, render_agent_file(slug, description or f"Use for {slug.replace('-', ' ')} tasks.", tools, model, system_prompt))
    from axon.session.library import record_saved
    record_saved(path, action="created", source="/agents create", workspace=ws)
    try:
        from axon.agent import agent_history as _ah
        _sc = _ah.scope_for("user" if scope == "user" else "project", path)
        if _sc:
            _ah.record(_sc, slug, path.read_text(encoding="utf-8"), path, "edit-command")
    except Exception:
        pass
    return path


_READONLY_SET = ("Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch")


def _select_tools(agent: Any) -> list[str] | None | bool:
    """Multi-select tools. Returns a list, None for "all tools", or False when cancelled."""
    from axon.ui.picker import SelectItem, Selector
    reg = getattr(agent, "registry", None)
    names = sorted(t.name for t in reg) if reg is not None else []
    names = [n for n in names if n != "Task"]
    chosen: set[str] = {n for n in names if n in _READONLY_SET}
    state = {"all": False}

    def items() -> list[SelectItem]:
        out = [SelectItem(label="Done", value="__done__", badge=f"{MINT}✓{RST}"),
               SelectItem(label="All tools (inherit from the main agent)", value="__all__",
                          badge="[x]" if state["all"] else "[ ]"),
               SelectItem(label="Read-only preset", value="__ro__", badge=" ", hint=", ".join(_READONLY_SET))]
        for n in names:
            out.append(SelectItem(label=n, value=n, badge="[x]" if (state["all"] or n in chosen) else "[ ]"))
        return out

    def on_key(sel: Any, key: str) -> bool:
        cur = sel.current()
        if cur is None:
            return False
        if key == "enter" and cur.value == "__done__":
            sel.finish("__done__")
            return True
        if key in (" ", "enter"):
            if cur.value == "__all__":
                state["all"] = not state["all"]
            elif cur.value == "__ro__":
                chosen.clear()
                chosen.update(n for n in names if n in _READONLY_SET)
                state["all"] = False
            elif cur.value in chosen:
                chosen.discard(cur.value)
            else:
                chosen.add(cur.value)
                state["all"] = False
            sel.set_items(items())
            return True
        return False

    res = Selector(items(), title="Tools for this agent", subtitle="Space toggles · Enter on Done confirms",
                   on_key=on_key, max_visible=14).run()
    if res != "__done__":
        return False
    if state["all"]:
        return None
    return [n for n in names if n in chosen]


def agent_wizard(agent: Any, name: str = "", scope: str | None = None) -> Path | None:
    """Interactive /agents create: name, description, tools, model, scope, optional generated prompt."""
    from axon.commands.common import ask_text
    from axon.ui.picker import SelectItem, Selector
    ws = ws_of(agent)
    name = name or ask_text("Agent name (e.g. test-runner):")
    if not name:
        return None
    desc = ask_text("When should it be used? (description):") or f"Use for {name} tasks."
    tools = _select_tools(agent)
    if tools is False:
        return None
    small = getattr(agent.settings, "small_model", None)
    model_items = [SelectItem(label="inherit", value=None, hint="same model as the main agent")]
    if small:
        model_items.append(SelectItem(label=str(small), value=str(small), hint="small/fast model"))
    model_items.append(SelectItem(label=str(agent.settings.model), value=str(agent.settings.model), hint="current model"))
    model_items.append(SelectItem(label="Other…", value="__other__"))
    m = Selector(model_items, title="Model").run()
    if m is None:
        return None
    model = m.value
    if model == "__other__":
        model = ask_text("Model id:") or None
    if scope is None:
        sc = Selector([SelectItem(label="Project", value="project", hint=str(ws / ".axon" / "agents")),
                       SelectItem(label="User (all projects)", value="user", hint=str(_axon_home() / "agents"))],
                      title="Save to").run()
        if sc is None:
            return None
        scope = sc.value
    prompt = ""
    if getattr(agent, "provider", None) is not None and confirm("Draft the system prompt with the model?", default=True):
        try:
            from axon.commands.common import one_shot
            prompt = one_shot(agent, "Write the system prompt for a focused coding subagent. Second person, concise: "
                                     "role, step-by-step process, constraints, exact final report format. Max 250 words. "
                                     "Output only the prompt.",
                              f"Agent name: {name}\nPurpose: {desc}\nTools: {', '.join(tools) if tools else 'all'}",
                              max_tokens=600, source="agent_wizard")
        except Exception as e:
            print(f"  {GOLD}!{RST} Could not draft the prompt ({e}); using a template.")
    return create_agent_file(ws, name, desc, tools, model, scope or "project", prompt)


def _load_agent_defs(ws: Path) -> list[Any]:
    from axon.agent.subagent import load_agent_definitions
    return list(load_agent_definitions(ws))


@command("agents", category=CAT, description="List, show, create or edit subagent definitions",
         usage="/agents                         list built-in and custom agents\n/agents show <name>\n/agents check                   files that were skipped or have unrecognized fields\n/agents create [name] [--global] [description]   (wizard on a terminal)\n/agents edit <name>\n/agents delete <name>\n/agents history|diff|rollback|pin <name> ...   versions of an agent file")
def handle_agents(agent: Any, arg: str) -> CommandResult:
    ws = ws_of(agent)
    parts = arg.strip().split(maxsplit=1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    try:
        defs = _load_agent_defs(ws)
    except (ImportError, AttributeError) as e:
        err(f"Agent definitions are not available in this build ({e}).")
        return CommandResult(handled=True)
    by_name = {d.name.lower(): d for d in defs}

    if sub in ("history", "diff", "rollback", "pin"):
        from axon.commands.agent_history_cmds import run as _history_run
        _history_run(agent, sub, rest)
        return CommandResult(handled=True)

    if sub in ("check", "validate", "doctor"):
        from axon.agent.subagent import extra_agent_dirs, load_agent_definitions
        problems: list[str] = []
        load_agent_definitions(ws, report=problems, extra_dirs=extra_agent_dirs(agent.settings))
        header("Agent files", f"{len(defs)} loaded")
        if not problems:
            ok("Every agent file loaded; no unrecognized fields.")
        for line in problems:
            print(f"    {GOLD}!{RST} {line}")
        return CommandResult(handled=True)

    if sub in ("create", "new", "add"):
        glob = "--global" in rest.split()
        words = [w for w in rest.split() if w != "--global"]
        if is_tty() and len(words) <= 1:
            try:
                path = agent_wizard(agent, words[0] if words else "", "user" if glob else None)
            except (FileExistsError, ValueError) as e:
                err(f"{e} already exists." if isinstance(e, FileExistsError) else str(e))
                return CommandResult(handled=True)
            if path is None:
                info("Agent creation cancelled.")
            else:
                ok(f"Created agent at {WHITE}{path}{RST}")
                if confirm("Open it in your editor now?", default=False):
                    open_in_editor(path)
            return CommandResult(handled=True)
        if not words:
            usage("/agents create <name> [--global] [description]")
            return CommandResult(handled=True)
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", words[0]).strip("-").lower()
        desc = " ".join(words[1:]) or f"Use for {name.replace('-', ' ')} tasks."
        if not name:
            usage("/agents create <name>")
            return CommandResult(handled=True)
        try:
            path = create_agent_file(ws, name, desc, ["Read", "Grep", "Glob"], None, "user" if glob else "project")
        except FileExistsError:
            err(f"{agent_file_path(ws, name, 'user' if glob else 'project')} already exists. Use /agents edit {name}.")
            return CommandResult(handled=True)
        ok(f"Created agent {BOLD}{name}{RST} at {WHITE}{path}{RST}")
        if is_tty() and confirm("Open it in your editor now?", default=True):
            open_in_editor(path)
        return CommandResult(handled=True)

    if sub in ("show", "info", "edit", "delete", "rm", "remove"):
        d = by_name.get(rest.lower())
        if d is None:
            err(f"No agent named '{rest}'.")
            return CommandResult(handled=True)
        src = Path(d.path) if getattr(d, "path", None) else (Path(str(d.source)) if str(d.source).endswith(".md") else None)
        if sub in ("show", "info"):
            header(d.name, str(d.source))
            kv("Description", d.description)
            kv("Tools", ", ".join(d.tools) if d.tools else "all parent tools (minus Task)")
            kv("Model", d.model or "inherit")
            if getattr(d, "version", 0):
                from axon.agent.agent_history import pin_note
                kv("Version", f"v{d.version}" + (f" · {pin_note(ws, d)}" if pin_note(ws, d) else ""))
            if d.disallowed_tools:
                kv("Disallowed", ", ".join(d.disallowed_tools))
            if d.spawn_types:
                kv("May start", ", ".join(d.spawn_types))
            for label, val in (("Permission mode", d.permission_mode), ("Max turns", d.max_turns), ("Effort", d.effort),
                               ("Isolation", d.isolation), ("Memory", d.memory), ("Color", d.color),
                               ("Skills", ", ".join(d.skills)), ("Background", "yes" if d.background else ""),
                               ("MCP servers", ", ".join(next(iter(e)) if isinstance(e, dict) else str(e) for e in d.mcp_servers)),
                               ("Hooks", ", ".join(d.hooks)), ("Initial prompt", d.initial_prompt)):
                if val:
                    kv(label, str(val))
            if d.system_prompt:
                section("System prompt")
                for ln in str(d.system_prompt).splitlines()[:40]:
                    print(f"    {SLATE}{ln}{RST}")
            print()
            return CommandResult(handled=True)
        if src is None or not src.exists():
            err(f"'{d.name}' is built in; create an override with /agents create {d.name}.")
            return CommandResult(handled=True)
        if sub == "edit":
            open_in_editor(src)
            return CommandResult(handled=True)
        if confirm(f"Delete {src}?", default=not is_tty()):
            from axon.session.library import record_saved
            record_saved(src, action="deleted", source="/agents delete", workspace=ws)  # keep a last copy
            src.unlink()
            ok(f"Deleted agent {d.name}")
        return CommandResult(handled=True)

    if not sub and is_tty():
        from axon.commands.browse_menus import agents_menu
        agents_menu(agent)
        return CommandResult(handled=True)
    header("Subagents", f"{len(defs)} available · used by the Task tool")
    rows = []
    for d in sorted(defs, key=lambda x: (str(x.source) != "builtin", x.name)):
        src = str(d.source)
        scope = "built-in" if src == "builtin" else ("project" if str(ws) in src or src == "project" else ("user" if src != "builtin" else src))
        tools = ", ".join(d.tools[:4]) + ("…" if d.tools and len(d.tools) > 4 else "") if d.tools else "all"
        flags = "".join(f" {c}" for c in (("bg" if d.background else ""), (d.isolation or ""), (f"mem:{d.memory}" if d.memory else "")) if c)
        rows.append([f"{WHITE}{d.name}{RST}", f"{SLATE}{scope}{RST}", f"{DARK_SLATE}{tools}{RST}",
                     f"{SLATE}{d.model or 'inherit'}{RST}", (d.description or "")[:52] + (f"{DARK_SLATE}{flags}{RST}" if flags else "")])
    table(rows, ["Name", "Source", "Tools", "Model", "Description"])
    typed_hint("\n    /agents create <name> · /agents show <name> · running tasks: /tasks")
    print()
    return CommandResult(handled=True)


# ─── /subagents & /main (open subagent transcripts as chats) ───────────────

def _model_name(agent: Any) -> str:
    m = getattr(getattr(agent, "settings", None), "model", None)
    return m if isinstance(m, str) else "unknown"


def _parent_tasks(agent: Any, curr_id: str, parent_id: str) -> list[Any]:
    from axon.agent.subagent import SubagentManager, sync_subagents_for_session
    if not isinstance(getattr(agent, "subagents", None), SubagentManager):
        agent.subagents = SubagentManager()
    if "_sub_" in curr_id:
        class _ParentView:
            def __init__(self, conv: Any, sess: Any) -> None:
                self.conversation = conv
                self.session = sess
                self.subagents = SubagentManager()
        try:
            view = _ParentView(agent.session.read_conversation(parent_id), agent.session)
            sync_subagents_for_session(view)  # type: ignore[arg-type]
            return view.subagents.all_tasks()
        except Exception:
            return []
    if not agent.subagents.all_tasks():
        sync_subagents_for_session(agent)
    return agent.subagents.all_tasks()


def _clear_screen() -> None:
    if is_tty():
        sys.stdout.write("\033[3J\033[H\033[2J")
        sys.stdout.flush()


def _open_subagent(agent: Any, task: Any, parent_id: str) -> None:
    from axon.agent.state import Conversation
    from axon.providers.base import AssistantTurn, TextBlock, Usage
    from axon.session.ledger import Ledger
    sub_id = f"{parent_id}_sub_{task.index}"
    store = agent.session
    store.open(sub_id)
    if store.exists(sub_id):
        agent.conversation = store.load(sub_id)
    else:
        msgs = list(task.conversation.messages) if getattr(task, "conversation", None) and task.conversation.messages else [
            {"role": "user", "content": task.prompt},
            {"role": "assistant", "content": task.result_text or "Subagent completed task."},
        ]
        agent.conversation = Conversation(msgs)
        for m in msgs:
            c = m.get("content", "")
            if m.get("role") == "user":
                store.append_user(c if isinstance(c, str) else json.dumps(c, default=str))
            elif m.get("role") == "assistant":
                store.append_turn(AssistantTurn(blocks=[TextBlock(text=c if isinstance(c, str) else json.dumps(c, default=str))],
                                                stop_reason="end_turn", usage=Usage(input=task.input_tokens, output=task.output_tokens)))
    model = getattr(task, "model", "") or _model_name(agent)
    try:
        agent.ledger = store.load_ledger(sub_id, model)
    except Exception:
        agent.ledger = Ledger()
    if hasattr(agent, "subagents"):
        agent.subagents.clear()
    _clear_screen()
    from axon.session.interactive import render_restored_conversation
    render_restored_conversation(agent.conversation, sub_id, ledger=agent.ledger, path=_session_file(agent, sub_id))
    print(f"  {CYAN}⚡ Viewing subagent #{task.index} ({task.title}){RST}{typed_only(f' · {SLATE}/main returns to the main session{RST}')}")
    if getattr(task, "status", "") == "error":
        reason = " ".join(str(getattr(task, "error_msg", "") or "the model call failed").split())
        print(f"  {ROSE}✗ This subagent failed:{RST} {WHITE}{reason}{RST}")
    print()


SUBAGENTS_USAGE = """/subagents                       the agent list: ↑↓ select, ⏎ open, x stop or clear, esc back
/subagents <name|n>              open its live transcript; what you type there goes to that agent
/subagents send <name|n> <text>  message it: a running agent reads it before its next step, a finished one resumes
/subagents stop <name|n>         stop it
/subagents info <name|n>         type, model, cost, what it was asked, its report, permission decisions, what is recorded
/subagents log <name|n>          print its whole transcript into the scrollback
/subagents chat <n>              continue its transcript as your own chat (/main returns)
/subagents edit <n>              edit a finished subagent's report (the main conversation sees the edit)
/subagents main | queue"""


def _agent_list_table(tasks: list[Any]) -> None:
    from axon.ui.subagent_monitor import agent_table
    from axon.ui.theme import term_width
    for line in agent_table(tasks, max(50, min(160, term_width() - 2))):
        print(line)
    print()


def _subagent_send(agent: Any, query: str, text: str) -> CommandResult:
    from axon.agent.subagent import user_message
    from axon.errors import ToolError
    try:
        kind, task = user_message(agent, query, text)
    except ToolError as e:
        err(str(e))
        return CommandResult(handled=True, success=False)
    ok(f"Sent to {task.id} ({clip(task.title, 40)}): it reads this before its next step" if kind == "queued"
       else f"Resumed {task.id} ({clip(task.title, 40)}) with your message: its report goes to the main agent")
    return CommandResult(handled=True)


def _subagent_stop(agent: Any, query: str) -> CommandResult:
    mgr = getattr(agent, "subagents", None)
    task = mgr.get_task(query) if mgr is not None else None
    if task is None:
        err(f"No subagent '{query}'.")
        return CommandResult(handled=True, success=False)
    if task.status == "queued" and mgr.cancel(task.id):
        ok(f"Removed {task.id} ({clip(task.title, 50)}) from the queue: it had not started")
        return CommandResult(handled=True)
    if task.status != "running":
        info(f"{task.id} is not running ({task.status}).")
        return CommandResult(handled=True)
    if not mgr.cancel(task.id):
        err(f"{task.id} cannot be stopped right now.")
        return CommandResult(handled=True, success=False)
    ok(f"Stopping {task.id} ({clip(task.title, 50)})")
    return CommandResult(handled=True)


def _subagent_log(task: Any) -> None:
    from axon.ui.subagent_monitor import _detail_head, transcript_lines
    from axon.ui.theme import term_width
    width = max(50, min(160, term_width() - 2))
    for line in _detail_head(task, width, time.time(), width - 13, True) + transcript_lines(task, width, expanded=True):
        print(line)
    print()


def _subagent_records(agent: Any, parent_id: str, index: int) -> tuple[dict[str, int], list[dict[str, Any]], Path | None]:
    """(record counts, permission decisions, file) of a subagent's transcript, as far as it was saved."""
    from axon.session.store import iter_records
    counts: dict[str, int] = {}
    perms: list[dict[str, Any]] = []
    try:
        path = Path(agent.session._file(f"{parent_id}_sub_{index}"))
    except Exception:
        return counts, perms, None
    if not path.exists():
        return counts, perms, path
    names: dict[str, str] = {}
    for rec in iter_records(path):
        kind, data = str(rec.get("type")), rec.get("data")
        counts[kind] = counts.get(kind, 0) + 1
        if kind == "assistant_turn" and isinstance(data, dict):
            for tu in data.get("tool_uses") or []:
                if isinstance(tu, dict):
                    names[str(tu.get("id"))] = str(tu.get("name") or "")
        elif kind == "permission" and isinstance(data, dict):
            perms.append({"tool": str(data.get("tool") or names.get(str(data.get("tool_use_id")), "")),
                          "outcome": str(data.get("outcome") or ""), "source": str(data.get("source") or ""),
                          "reason": str(data.get("reason") or "")})
    return counts, perms, path


def _parent_step(agent: Any, call_id: str) -> int | None:
    """Which step of the parent's conversation made this Task call (None when the call id is unknown)."""
    if not call_id:
        return None
    steps = 0
    for m in getattr(getattr(agent, "conversation", None), "messages", None) or []:
        if m.get("role") != "assistant":
            continue
        steps += 1
        content = m.get("content")
        ids = [(b.get("id") if isinstance(b, dict) else getattr(b, "id", None)) for b in content] if isinstance(content, list) else []
        ids += [c.get("id") for c in m.get("tool_calls") or [] if isinstance(c, dict)]
        if call_id in ids:
            return steps
    return None


def _subagent_info(agent: Any, parent_id: str, t: Any) -> None:
    from axon.ui.subagent_monitor import _clock, _elapsed, _one_line
    header(f"Subagent {t.id}" + (f" · {t.name}" if t.name else ""), clip(t.title, 70))
    kv("Status", t.status + (f" · {t.error_msg}" if t.error_msg else ""))
    kv("Type", t.agent_type)
    kv("Model", t.model or "not recorded")
    kv("Runs", str(t.runs) + (" · in the background" if t.background else ""))
    kv("Steps", f"{t.steps} of {t.max_steps}")
    kv("Tool calls", str(t.tool_calls))
    kv("Tokens", f"{fmt_tokens(t.tokens_consumed)} ({fmt_tokens(t.input_tokens)} in · {fmt_tokens(t.output_tokens)} out)")
    kv("Cost", fmt_usd(t.cost) if t.cost else "not recorded")
    kv("Time", _clock(_elapsed(t, time.time())))
    if t.isolation:
        kv("Isolation", t.isolation)
    step = _parent_step(agent, t.call_id)
    kv("Started by", f"Task call in step {step} of the main session" if step else "not recorded")
    if t.worktree_note:
        kv("Worktree", _one_line(t.worktree_note))
    section("Task given", CYAN)
    print(f"    {WHITE}{t.prompt or 'not recorded'}{RST}")
    if t.result_text:
        section("Final report", MINT)
        print(f"    {WHITE}{t.result_text}{RST}")
    counts, perms, path = _subagent_records(agent, parent_id, t.index)
    section(f"Permission decisions ({len(perms)})", GOLD)
    for p in perms[:100]:
        print(f"    {WHITE}{p['tool'] or 'tool'}{RST} {p['outcome']} {SLATE}{' · '.join(x for x in (p['source'], p['reason'][:120]) if x)}{RST}")
    if not perms:
        print(f"    {SLATE}No permission decision was recorded for this subagent.{RST}")
    section("What is recorded", SLATE)
    print(f"    {SLATE}Saved in its transcript: {', '.join(f'{k} ×{v}' for k, v in counts.items()) or 'nothing yet'}.{RST}")
    if path is not None:
        print(f"    {SLATE}{path}{RST}")
    try:
        from axon.features.dash_subagents import NOT_RECORDED
        for line in NOT_RECORDED:
            print(f"    {DARK_SLATE}Not recorded: {line}{RST}")
    except Exception:
        pass
    print()


@command("subagents", category=CAT, description="List subagents, open their live transcripts, message and stop them",
         aliases=("sub", "subagent"), usage=SUBAGENTS_USAGE)
def handle_subagents(agent: Any, arg: str) -> CommandResult:
    curr_id = agent.session.active_session_id
    parent_id = curr_id.rsplit("_sub_", 1)[0]
    tasks = _parent_tasks(agent, curr_id, parent_id)
    a = arg.strip()
    words = a.split(maxsplit=2)
    verb = words[0].lower() if words else ""
    if verb == "send":
        if len(words) < 3:
            usage("/subagents send <name|n> <message>")
            return CommandResult(handled=True)
        return _subagent_send(agent, words[1], words[2])
    if verb == "stop":
        if len(words) < 2:
            usage("/subagents stop <name|n>")
            return CommandResult(handled=True)
        return _subagent_stop(agent, words[1])
    if verb in ("info", "log") and len(words) > 1:
        mgr = getattr(agent, "subagents", None)
        found = mgr.get_task(words[1]) if mgr is not None else None
        if found is None:
            err(f"Subagent '{words[1]}' not found.")
            return CommandResult(handled=True, success=False)
        if verb == "info":
            _subagent_info(agent, parent_id, found)
        else:
            _subagent_log(found)
        return CommandResult(handled=True)
    if verb == "chat" and len(words) > 1:
        chat = next((t for t in tasks if str(t.index) == words[1] or t.id == words[1] or t.name.lower() == words[1].lower()), None)
        if chat is None:
            err(f"Subagent '{words[1]}' not found.")
            return CommandResult(handled=True, success=False)
        if f"{parent_id}_sub_{chat.index}" == curr_id:
            info(f"Already viewing subagent #{chat.index}.")
            return CommandResult(handled=True)
        _open_subagent(agent, chat, parent_id)
        return CommandResult(handled=True)
    if a.lower() in ("main", "root", "parent", "0"):
        return handle_main(agent, "")
    if a.lower().split(maxsplit=1)[:1] == ["edit"]:   # the word "edit", not a title that starts with "edit..."
        from axon.commands.parity_cmds import edit_subagent_result
        return edit_subagent_result(agent, a[4:].strip())
    if a.lower() in ("q", "queue"):
        from axon.commands.code_cmds import handle_queue
        return handle_queue(agent, "")
    if not tasks:
        info("No subagents have run in this session yet.")
        return CommandResult(handled=True)
    target = None
    if a:
        q = a.lstrip("#@").lower()
        target = next((t for t in tasks if str(t.index) == q or t.id == q or t.name.lower() == q or t.title.lower().startswith(q)), None)
        if target is None:
            err(f"Subagent '{a}' not found.")
            return CommandResult(handled=True)
    from axon.ui.agent_panel import open_console
    if "_sub_" not in curr_id and open_console(agent, target=target):
        return CommandResult(handled=True)
    if not a and is_tty() and "_sub_" not in curr_id:       # the console cannot open beside a running turn
        _agent_list_table(tasks)
        return CommandResult(handled=True)
    if not a and not is_tty() and "_sub_" not in curr_id:
        _agent_list_table(tasks)
        typed_hint("    /subagents send <name|n> <message> · /subagents stop <name|n> · /subagents log <name|n>")
        return CommandResult(handled=True)
    if not a:
        from axon.ui.picker import pick
        icons = {"completed": "✓", "exhausted": "!", "error": "✗", "queued": "○", "cancelled": "⊘"}
        options = [f"[Main] {parent_id}"] + [
            f"[{t.index}] {icons.get(t.status, '▶')} {t.title} ({t.steps} steps)" + (" · viewing" if f"{parent_id}_sub_{t.index}" == curr_id else "")
            for t in tasks
        ]
        sel = pick(options, title="Open subagent", current=options[0])
        if not sel:
            return CommandResult(handled=True)
        if sel.startswith("[Main"):
            return handle_main(agent, "")
        m = re.match(r"\[(\d+)\]", sel)
        target = next((t for t in tasks if m and t.index == int(m.group(1))), None)
    if target is None:
        return CommandResult(handled=True)
    if f"{parent_id}_sub_{target.index}" == curr_id:
        info(f"Already viewing subagent #{target.index}.")
        return CommandResult(handled=True)
    _open_subagent(agent, target, parent_id)
    return CommandResult(handled=True)


@command("main", category=CAT, description="Return from a subagent transcript to the main session",
         aliases=("root", "parent"))
def handle_main(agent: Any, arg: str) -> CommandResult:
    curr_id = agent.session.active_session_id
    if "_sub_" not in curr_id:
        info(f"Already in the main session ({len(agent.conversation.messages)} messages).")
        return CommandResult(handled=True)
    parent_id = curr_id.rsplit("_sub_", 1)[0]
    from axon.session.ledger import Ledger
    agent.conversation = agent.session.load(parent_id)
    try:
        agent.ledger = agent.session.load_ledger(parent_id, _model_name(agent), include_subagents=True)
    except Exception:
        agent.ledger = Ledger()
    try:
        from axon.agent.subagent import sync_subagents_for_session
        sync_subagents_for_session(agent)
    except Exception:
        pass
    _clear_screen()
    from axon.session.interactive import render_restored_conversation
    render_restored_conversation(agent.conversation, parent_id, ledger=agent.ledger, path=_session_file(agent, parent_id))
    print(f"  {MINT}✓ Back in the main session ({parent_id}){RST}\n")
    return CommandResult(handled=True)


def _background_shells() -> list[Any]:
    try:
        from axon.tools.shell import BACKGROUND
        return list(BACKGROUND.all())
    except Exception:
        return []


def _tail(text: str, n: int = 15) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip()][-n:]


TASKS_USAGE = """/tasks                   background shells, background turns (Ctrl+B) and subagents together:
                         ↑↓ select, ⏎ open, x stop, esc back
/tasks log <id|name|n>   last output lines of a shell (bash_1), a background turn or a subagent's transcript
/tasks kill <id|name|n>  stop a background shell or a subagent
/tasks send <name|n> <text>   message a subagent"""


@command("tasks", category=CAT, description="Background shells, background turns and subagent tasks",
         aliases=("bashes", "jobs"), usage=TASKS_USAGE)
def handle_tasks(agent: Any, arg: str) -> CommandResult:
    words = arg.split()
    sub = words[0].lower() if words else ""
    shells = {sh.id: sh for sh in _background_shells()}
    turns = getattr(agent, "background_tasks", None)
    turns = turns if isinstance(turns, dict) else {}
    mgr = getattr(agent, "subagents", None)
    has_mgr = mgr is not None and hasattr(mgr, "get_task") and hasattr(mgr, "all_tasks")
    if sub == "send" and len(words) > 2:
        return _subagent_send(agent, words[1], arg.split(maxsplit=2)[2])
    from axon.mcp import background as mcp_background
    if sub in ("kill", "stop") and len(words) > 1 and mcp_background.get(words[1]) is not None:
        task = mcp_background.stop(words[1])
        ok(f"Stopped {words[1]} ({task.server}/{task.tool}); the server may still finish the work.")
        return CommandResult(handled=True)
    if sub in ("log", "logs", "tail", "output") and len(words) > 1 and mcp_background.get(words[1]) is not None:
        task = mcp_background.get(words[1])
        header(f"{task.id} · {task.status}", f"{task.server}/{task.tool}")
        print(f"    {SLATE}{task.result or task.latest_progress() or '(no progress reported yet)'}{RST}\n")
        return CommandResult(handled=True)
    if sub in ("kill", "stop") and len(words) > 1:
        sid = words[1]
        if sid not in shells and has_mgr and mgr.get_task(sid) is not None:
            return _subagent_stop(agent, sid)
        if sid not in shells:
            err(f"No background shell '{sid}'. Known: {', '.join(shells) or 'none'}")
            return CommandResult(handled=True)
        from axon.tools.shell import BACKGROUND
        BACKGROUND.kill(sid)
        ok(f"Stopped {sid} ({clip(shells[sid].command, 60)})")
        return CommandResult(handled=True)
    if sub in ("log", "logs", "tail", "output") and len(words) > 1:
        tid = words[1]
        if tid in shells:
            sh = shells[tid]
            with sh.stream.lock:
                text = sh.stream.buf
            header(f"{tid} · {sh.status}", clip(sh.command, 70))
            lines = _tail(text, 40)
        elif tid in turns:
            rec = turns[tid]
            header(f"Background turn {tid} · {getattr(rec, 'status', '?')}", clip(getattr(rec, "prompt", ""), 70))
            lines = list(getattr(rec, "log", []) or [])[-40:]
            res = getattr(rec, "result", None)
            final = str(getattr(res, "final_text", "") or getattr(rec, "error", "") or "")
            if final.strip():
                lines += ["", f"{getattr(rec, 'status', 'done')} after {float(getattr(rec, 'elapsed_s', 0.0) or 0.0):.1f}s:"]
                lines += _tail(final, 25)
        elif has_mgr and mgr.get_task(tid) is not None:
            _subagent_log(mgr.get_task(tid))
            return CommandResult(handled=True)
        else:
            err(f"No task '{tid}'.")
            return CommandResult(handled=True)
        for ln in lines or ["(no output yet)"]:
            print(f"    {SLATE}{ln}{RST}")
        print()
        return CommandResult(handled=True)
    if sub:
        usage(TASKS_USAGE)
        return CommandResult(handled=True)

    tasks = mgr.all_tasks() if mgr is not None and hasattr(mgr, "all_tasks") else []
    mcp_calls = mcp_background.tasks()
    if mcp_calls:
        section("MCP tool calls", TEAL)
        for task in mcp_calls:
            note = task.latest_progress() if task.status == "running" else ""
            print(f"    {WHITE}{task.id}{RST} {task.status} {SLATE}{task.server}/{task.tool} {note}{RST}")
        print()
    if (shells or turns or tasks) and not mcp_calls:
        from axon.ui.agent_panel import open_console
        if open_console(agent, everything=True):
            return CommandResult(handled=True)
    header("Tasks", f"{plural(len(shells), 'shell')} · {plural(len(turns), 'background turn')} · {plural(len(tasks), 'subagent task')}")
    colors = {"running": GOLD, "completed": MINT, "error": ROSE, "exhausted": ROSE, "pending": SLATE, "queued": SLATE, "interrupted": ROSE}
    if shells:
        section("Background shells", TEAL)
        rows = []
        for sh in shells.values():
            st = sh.status
            c = GOLD if st == "running" else (MINT if st.endswith("code 0") else ROSE)
            with sh.stream.lock:
                last = (_tail(sh.stream.buf, 1) or [""])[0]
            rows.append([f"{WHITE}{sh.id}{RST}", f"{c}{st}{RST}", clip(sh.command, 40), f"{time.time() - sh.started:.0f}s",
                         f"{DARK_SLATE}{clip(last, 40)}{RST}"])
        table(rows, ["Id", "Status", "Command", "Age", "Last output"])
    if turns:
        section("Background turns (Ctrl+B)", PURPLE)
        rows = []
        for tid, rec in turns.items():
            st = str(getattr(rec, "status", "?"))
            rows.append([f"{WHITE}{tid}{RST}", f"{colors.get(st, WHITE)}{st}{RST}", clip(getattr(rec, "prompt", ""), 50),
                         f"{float(getattr(rec, 'elapsed_s', 0.0) or 0.0):.1f}s"])
        table(rows, ["Id", "Status", "Prompt", "Time"])
    if tasks:
        section("Subagent tasks", CYAN)
        rows = []
        for t in tasks:
            elapsed = getattr(t, "elapsed_s", 0.0) or ((time.time() - t.start_time) if getattr(t, "start_time", 0) and t.status == "running" else 0.0)
            c = colors.get(t.status, WHITE)
            rows.append([f"#{t.index}", f"{c}{t.status}{RST}", f"{WHITE}{t.title[:40]}{RST}", getattr(t, "agent_type", ""),
                         f"{t.steps} steps", fmt_tokens(getattr(t, "input_tokens", 0) + getattr(t, "output_tokens", 0)), f"{elapsed:.1f}s"])
        table(rows, ["#", "Status", "Title", "Agent", "Steps", "Tokens", "Time"])
    if not (shells or turns or tasks):
        print(f"    {SLATE}No background work. Shells start with Bash run_in_background; Ctrl+B backgrounds a turn.{typed_only(' Checklist: /todos')}{RST}\n")
        return CommandResult(handled=True)
    typed_hint("\n    /tasks log <id> · /tasks kill <id> · /tasks send <name|n> <text> · /subagents <n> opens a subagent transcript")
    print()
    return CommandResult(handled=True)


# ─── /skills ────────────────────────────────────────────────────────────────

@command("skills", category=CAT, description="Browse, create, install and manage skills", aliases=("skill",),
         usage="/skills                         list\n/skills show <name>\n/skills create <name> [template] [--global]\n/skills install <github-url> [--global] [--force]\n/skills edit <name> · /skills delete <name> · /skills reload\n/skills enable|disable <name> · /skills test <name> · /skills scope <name> user|project · /skills status")
def handle_skills(agent: Any, arg: str) -> CommandResult:
    from axon.skills.interactive import handle_skills_command
    if not arg.strip() and is_tty():
        from axon.commands.browse_menus import skills_menu
        skills_menu(agent)
        return CommandResult(handled=True)
    handle_skills_command(agent.skills, ws_of(agent), arg)
    return CommandResult(handled=True)


# ─── /hooks ─────────────────────────────────────────────────────────────────

def _hook_source(raw: str) -> tuple[str, str]:
    """(label, location) of a hook's ``source`` for /hooks."""
    kind, _, rest = str(raw or "").partition(":")
    if kind in ("user", "project", "local"):
        return f"{kind} settings", rest
    if kind == "plugin":
        return f"plugin {rest}", ""
    if kind == "scoped":
        return f"session ({rest})", ""
    return ("config.toml" if kind == "config.toml" else kind or "settings"), ""


def _hook_summary(h: dict[str, Any]) -> str:
    text = str(h.get("command", "")).replace("\n", " ")
    if h.get("args"):
        text += " " + " ".join(str(a) for a in h["args"])
    return text if len(text) <= 90 else text[:87] + "..."


@command("hooks", category=CAT, description="Browse configured lifecycle hooks (PreToolUse, Stop, ...)",
         usage="/hooks                  list every configured hook, grouped by event\n"
               "/hooks <n>              full text and origin of hook number n\n"
               "/hooks <Event>          hooks of one event with what it can do\n"
               "/hooks events           all events (also those with no hook) and their matcher\n"
               "/hooks reload           re-read the settings files")
def handle_hooks(agent: Any, arg: str) -> CommandResult:
    import os
    try:
        from axon.hooks import HookManager
        from axon.hooks.manager import CAN_BLOCK, EVENTS, _MATCH_FIELD, normalize_event
        live = getattr(agent, "hooks", None)
        mgr = live if isinstance(live, HookManager) else HookManager(agent.settings, ws_of(agent))
        if arg.strip().lower() == "reload":
            mgr.reload()
        hooks = mgr.describe()
    except (ImportError, AttributeError) as e:
        err(f"Hooks are not available in this build ({e}).")
        return CommandResult(handled=True)
    word = arg.strip()
    if word.lower() == "reload":
        ok(f"Hooks reloaded: {len(hooks)} configured")
        return CommandResult(handled=True)
    if not word and hooks and is_tty():
        from axon.commands.browse_menus import hooks_menu
        hooks_menu(agent, hooks)
        return CommandResult(handled=True)
    if word.lower() == "events":
        header("Hook events", f"{len(EVENTS)} events")
        counts: dict[str, int] = defaultdict(int)
        for h in hooks:
            counts[str(h.get("event"))] += 1
        for ev in EVENTS:
            field = _MATCH_FIELD.get(ev)
            note = f"matcher: {field}" if field else "no matcher"
            block = "can block" if ev in CAN_BLOCK else ""
            n = counts.get(ev, 0)
            print(f"    {GOLD}{ev:<20}{RST} {WHITE}{n or '-':>3}{RST}  {DARK_SLATE}{note}{', ' + block if block else ''}{RST}")
        print()
        return CommandResult(handled=True)
    if word.isdigit():
        idx = int(word)
        if not 1 <= idx <= len(hooks):
            err(f"No hook number {idx}; /hooks lists {len(hooks)}.")
            return CommandResult(handled=True)
        h = hooks[idx - 1]
        label, where = _hook_source(str(h.get("source")))
        header(f"Hook {idx}", str(h.get("event")))
        rows = [("event", h.get("event")), ("matcher", h.get("matcher")), ("type", h.get("type")),
                ("handler", h.get("command")), ("args", h.get("args")), ("if", h.get("if") or None),
                ("shell", h.get("shell") or None), ("timeout", f"{h.get('timeout')}s"),
                ("async", "yes" if h.get("async") else None), ("onFailure", h.get("onFailure") or None),
                ("model", h.get("model") or None), ("origin", label), ("file", where or None)]
        for k, v in rows:
            if v not in (None, "", []):
                print(f"    {GOLD}{k:<10}{RST} {WHITE}{v}{RST}")
        print()
        return CommandResult(handled=True)
    only = normalize_event(word) if word else ""
    if only and only not in EVENTS:
        err(f"Unknown event or hook number '{word}'. Try /hooks events.")
        return CommandResult(handled=True)
    shown = [(i, h) for i, h in enumerate(hooks, 1) if not only or h.get("event") == only]
    header("Hooks", f"{len(shown)} configured" + (f" for {only}" if only else ""))
    for note in getattr(mgr, "load_errors", []) or []:
        print(f"    {GOLD}!{RST} {SLATE}{note}{RST}")
    if os.environ.get("AXON_DISABLE_ALL_HOOKS") or (not hooks and mgr._all_disabled()):
        print(f"    {SLATE}All hooks are disabled (disableAllHooks).{RST}")
    if not shown:
        print(f"    {SLATE}No hooks configured. Add them to .axon/settings.json (or .claude/settings.json), e.g.:{RST}")
        print(f"    {DARK_SLATE}{{\"hooks\": {{\"PostToolUse\": [{{\"matcher\": \"Edit|Write\", \"hooks\": [{{\"type\": \"command\", \"command\": \"ruff format .\"}}]}}]}}}}{RST}")
        typed_hint("    /hooks events lists every event.")
        print()
        return CommandResult(handled=True)
    by_event: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for i, h in shown:
        by_event[str(h.get("event", "?"))].append((i, h))
    for ev, items in by_event.items():
        section(ev, CYAN)
        for i, h in items:
            label, _where = _hook_source(str(h.get("source")))
            extra = "".join([f" if {h['if']}" if h.get("if") else "", " async" if h.get("async") else "",
                             f" [{h.get('type')}]" if h.get("type") != "command" else ""])
            print(f"    {DARK_SLATE}{i:>2}{RST} {GOLD}{str(h.get('matcher') or '*'):<14}{RST} {WHITE}{_hook_summary(h)}{RST}"
                  f"{SLATE}{extra}{RST}  {DARK_SLATE}{label}{RST}")
    print(f"\n    {DARK_SLATE}/hooks <n> shows one hook in full - /hooks events lists all events.{RST}\n")
    return CommandResult(handled=True)


# ─── /mcp ───────────────────────────────────────────────────────────────────

@command("mcp", category=CAT, description="MCP servers: list, add, remove, connect, tools, prompts",
         usage="/mcp [list|get|add|remove|enable|disable|reconnect|login|logout|approve|tools|resources|prompts|logs|test|scope|env|timeout|tool|dashboard|export|import|auto|suggest|updates|help]")
def handle_mcp(agent: Any, arg: str) -> CommandResult:
    try:
        from axon.mcp.commands import handle_mcp_command
    except (ImportError, AttributeError) as e:
        err(f"MCP support is not available in this build ({e}).")
        return CommandResult(handled=True)
    handle_mcp_command(agent, arg)
    return CommandResult(handled=True)


# ─── /plugin ────────────────────────────────────────────────────────────────

@command("plugin", category=CAT, description="Plugins bundling commands, skills, agents, hooks and MCP",
         aliases=("plugins",), usage="/plugin                         installed plugins and marketplaces\n"
         "/plugin discover [marketplace]\n"
         "/plugin install <name>@<marketplace> [--scope user|project|local]\n"
         "/plugin install <name> --marketplace <source>\n"
         "/plugin install <folder | https git URL> [--project]\n"
         "/plugin marketplace add|list|update|remove [<source|name>]\n"
         "/plugin enable|disable <name> [--scope …] · uninstall|update|info <name>\n"
         "/plugin configure <name> [KEY=VALUE …]\n"
         "/plugin validate <path> · create <name> [--global] · reload\n"
         "/plugin status · test <name> · scope <name> user|project · export [file] · import <file>")
def handle_plugin(agent: Any, arg: str) -> CommandResult:
    from axon.commands.plugin_cmds import run_plugin_command
    if not arg.strip() and is_tty():
        from axon.commands.browse_menus import plugins_menu
        plugins_menu(agent)
        return CommandResult(handled=True)
    run_plugin_command(agent, arg, _refresh_extensions, handle_reload_plugins)
    return CommandResult(handled=True)


def _refresh_extensions(agent: Any) -> None:
    try:
        from axon.commands.custom import invalidate_cache
        invalidate_cache()
    except Exception:
        pass
    mgr = getattr(agent, "skills", None)
    if mgr is not None and hasattr(mgr, "discover"):
        mgr.discover()
    hooks = getattr(agent, "hooks", None)      # a plugin's hooks and servers follow install / enable / remove at once
    if hooks is not None and hasattr(hooks, "reload"):
        try:
            hooks.reload()
        except Exception:
            pass
    _resync_plugin_servers(agent)


def _resync_plugin_servers(agent: Any) -> None:
    """Connect the MCP servers a plugin change added and drop the ones a removed or disabled plugin owned."""
    try:
        from axon.mcp import bridge as bridge_mod
        from axon.mcp.config import MCPConfig
        live = bridge_mod._bridge
        if live is None:
            return
        specs = MCPConfig(ws_of(agent)).load_specs()
        for name, conn in list(live.connections.items()):
            if name not in specs and getattr(getattr(conn, "spec", None), "scope", "") == "plugin":
                live.disconnect_server(name)
        new = {n: s for n, s in specs.items() if s.scope == "plugin" and n not in live.connections}
        if new:
            live.connect_all(new)
    except Exception:
        pass


@command("reload-plugins", category=CAT, description="Re-scan plugins, custom commands and skills", aliases=("reload",))
def handle_reload_plugins(agent: Any, arg: str) -> CommandResult:
    _refresh_extensions(agent)
    try:
        agent.permissions.reload()
    except Exception:
        pass
    from axon.commands.custom import load_custom_commands
    n_cmd = len(load_custom_commands(ws_of(agent)))
    n_sk = len(getattr(agent.skills, "skills", {}) or {})
    ok(f"Reloaded: {n_cmd} custom command(s), {n_sk} skill(s), permission rules")
    return CommandResult(handled=True)


# ─── /tools ─────────────────────────────────────────────────────────────────

_TOOL_GROUPS = [
    ("Files", ["Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Patch"]),
    ("Search", ["Glob", "Grep", "Ls", "CodeSearch"]),
    ("Shell", ["Bash"]),
    ("Web", ["WebFetch", "WebSearch"]),
    ("Planning & agents", ["TaskCreate", "TaskUpdate", "TaskGet", "TaskList", "Task", "ExitPlanMode"]),
]


def _deferred_tools(agent: Any) -> dict[str, Any]:
    """MCP tools hidden behind ToolSearch (name -> tool); empty when nothing is deferred."""
    try:
        from axon.tools.interactive import ToolSearchTool
        search = agent.registry.tools.get("ToolSearch")
        return dict(search.deferred) if isinstance(search, ToolSearchTool) else {}
    except Exception:
        return {}


def tool_table(agent: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """(every tool by name, the deferred ones by name). MCP tools behind ToolSearch are tools too."""
    tools = {t.name: t for t in agent.registry.all_tools() if not getattr(t, "hidden", False)}
    deferred = _deferred_tools(agent)
    tools.update(deferred)
    return tools, deferred


def tool_groups(tools: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """The tools in display groups: Files, Search, Shell, Web, Planning & agents, MCP, Other."""
    groups = list(_TOOL_GROUPS)
    mcp = sorted(n for n in tools if n.startswith("mcp__"))
    if mcp:
        groups.append(("MCP", mcp))
    other = sorted(n for n in tools if n not in {x for _, g in groups for x in g})
    if other:
        groups.append(("Other", other))
    return [(title, [n for n in names if n in tools]) for title, names in groups]


def tool_permission(agent: Any, tool: Any) -> str:
    """allow / ask / deny for the tool in the current mode."""
    try:
        return agent.permissions.check(tool, {}, agent.settings.mode).outcome
    except Exception:
        return tool.default_permission


@command("tools", category=CAT, description="Tools the model can use and their permission",
         aliases=("tool",), usage="/tools [name]")
def handle_tools(agent: Any, arg: str) -> CommandResult:
    tools, deferred = tool_table(agent)
    q = arg.strip().lower()
    if not q and is_tty():
        from axon.commands.tools_menu import tools_menu
        tools_menu(agent)
        return CommandResult(handled=True)
    if q:
        # exact name first; otherwise prefix matches; otherwise substring matches
        hits = ([t for t in tools.values() if t.name.lower() == q]
                or [t for t in tools.values() if t.name.lower().startswith(q)]
                or [t for t in tools.values() if q in t.name.lower()])
        if not hits:
            err(f"No tool matching '{arg.strip()}'.")
            return CommandResult(handled=True)
        for t in hits:
            note = " · deferred: the model fetches this definition with ToolSearch when it needs it" if t.name in deferred else ""
            header(t.name, ("read-only" if t.readonly else "can modify") + f" · default {t.default_permission}{note}")
            print(f"    {SLATE}{t.description}{RST}")
            props = t.schema.get("properties") or {}
            req = set(t.schema.get("required") or [])
            if props:
                section("Parameters")
                for pn, ps in props.items():
                    ps = ps if isinstance(ps, dict) else {}
                    mark = f"{ROSE}*{RST}" if pn in req else " "
                    text = str(ps.get("description", ""))
                    text = text if len(hits) == 1 else text[:80]   # one tool: the full text; a list: one line each
                    print(f"    {mark}{WHITE}{pn:<16}{RST} {DARK_SLATE}{param_type(ps):<8}{RST} {SLATE}{text}{RST}")
            print()
        return CommandResult(handled=True)
    header("Tools", f"{len(tools)} available · mode {agent.settings.mode}")
    for title, names in tool_groups(tools):
        if not names:
            continue
        section(title)
        for name in names:
            t = tools[name]
            d = tool_permission(agent, t)
            dc = {"allow": MINT, "ask": GOLD, "deny": ROSE}.get(d, SLATE)
            print(f"    {WHITE}{t.name:<14}{RST} {dc}{d:<6}{RST} {SLATE}{clip((t.description.splitlines() or [''])[0], 66)}{RST}")
    print()
    typed_hint("    /tools <name> for parameters · rules: /permissions")
    print()
    return CommandResult(handled=True)


def param_type(schema: dict[str, Any]) -> str:
    """"string", "integer", "string|null" ... for one parameter schema."""
    ptype = schema.get("type", "any")
    return "|".join(map(str, ptype)) if isinstance(ptype, list) else str(ptype)


# ─── Traces: /inspect /explain /stats ───────────────────────────────────────

def _traces(agent: Any) -> list[Any]:
    tr = getattr(agent, "traces", None)
    if isinstance(tr, list) and tr:
        return tr
    try:
        from axon.agent.trace import load_traces
        return load_traces(ws_of(agent), agent.session.active_session_id,
                           legacy_session_dir=getattr(agent.session, "session_dir", None))
    except Exception:
        return []


def _pick_trace(agent: Any, arg: str) -> Any:
    traces = _traces(agent)
    if not traces:
        info("No turn traces yet - run a prompt first.")
        return None
    a = arg.strip().lower()
    if not a or a == "last":
        return traces[-1]
    try:
        n = int(a)
    except ValueError:
        usage("/inspect [n|last]")
        return None
    t = next((x for x in traces if getattr(x, "turn", None) == n), None)
    if t is None and 1 <= n <= len(traces):
        t = traces[n - 1]
    if t is None:
        err(f"No turn {n} (have {len(traces)}).")
    return t


@command("inspect", category=CAT, description="Re-print the detailed timeline of a turn (default: last)",
         usage="/inspect [n|last]")
def handle_inspect(agent: Any, arg: str) -> CommandResult:
    t = _pick_trace(agent, arg)
    if t is None:
        return CommandResult(handled=True)
    r = getattr(agent, "renderer", None)
    if r is not None and callable(getattr(r, "render_trace", None)):
        r.render_trace(t)
        return CommandResult(handled=True)
    try:
        from axon.ui.render import format_trace
        print(format_trace(t, "detailed"))
        return CommandResult(handled=True)
    except Exception:
        pass
    print(f"\n  {GOLD}{BOLD}Turn {t.turn}{RST} {SLATE}{t.model} · {t.duration_s:.1f}s · {fmt_usd(t.cost, 5)}{RST}")
    for s in t.steps:
        print(f"    {CYAN}{s.index:>2}{RST} {s.kind:<10} {SLATE}{json.dumps(s.data, default=str)[:110]}{RST}")
    print()
    return CommandResult(handled=True)


def _tool_target(data: dict[str, Any]) -> str:
    inp = data.get("input") if isinstance(data.get("input"), dict) else {}
    for k in ("path", "file_path", "notebook_path", "pattern", "query", "url", "command", "description"):
        v = inp.get(k)
        if v:
            s = str(v)
            return s if len(s) <= 60 else s[:57] + "…"
    return ""


def explain_trace(t: Any) -> str:
    """Deterministic, LLM-free narrative of a turn built from its trace."""
    tools = [s for s in t.steps if s.kind == "tool"]
    reads: list[str] = []
    edits: list[str] = []
    cmds: list[str] = []
    searches: list[str] = []
    web: list[str] = []
    other: list[str] = []
    read_tok = 0
    errors = []
    for s in tools:
        d = s.data
        name = str(d.get("name", "?"))
        target = _tool_target(d)
        if d.get("is_error"):
            errors.append(f"{name} {target}".strip())
        if name in ("Read", "Ls"):
            reads.append(Path(target).name if target else name)
            read_tok += int(d.get("est_tokens", 0) or 0)
        elif name in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Patch"):
            edits.append(Path(target).name if target else name)
        elif name == "Bash":
            cmds.append(target or "a command")
        elif name in ("Grep", "Glob", "CodeSearch"):
            searches.append(target or name)
        elif name in ("WebFetch", "WebSearch"):
            web.append(target or name)
        else:
            other.append(name)
    def uniq(xs: list[str]) -> list[str]:
        return list(dict.fromkeys(xs))
    parts: list[str] = []
    if reads:
        parts.append(f"read {len(uniq(reads))} file(s) ({', '.join(uniq(reads)[:5])}{', …' if len(uniq(reads)) > 5 else ''}" + (f", ~{fmt_tokens(read_tok)} tok)" if read_tok else ")"))
    if searches:
        parts.append(f"searched {len(searches)} time(s) ({', '.join(uniq(searches)[:3])})")
    if edits:
        parts.append(f"edited {', '.join(uniq(edits)[:6])}")
    if cmds:
        parts.append(f"ran {len(cmds)} command(s) ({'; '.join(uniq(cmds)[:3])})")
    if web:
        parts.append(f"used the web {len(web)} time(s)")
    if other:
        parts.append("also used " + ", ".join(uniq(other)))
    action = "; ".join(parts) if parts else "answered without using tools"
    cache_pct = (t.cache_read_tokens / t.input_tokens * 100) if t.input_tokens else 0.0
    prompt = " ".join(str(t.prompt).split())
    prompt = prompt if len(prompt) <= 70 else prompt[:67] + "…"
    lines = [
        f'Turn {t.turn} ("{prompt}"): {action}.',
        f"{t.llm_calls} model call(s) on {t.model}, {fmt_tokens(t.input_tokens)} input tokens ({cache_pct:.0f}% cached), "
        f"{fmt_tokens(t.output_tokens)} output, {t.duration_s:.1f}s, {fmt_usd(t.cost, 4)}.",
    ]
    if errors:
        lines.append(f"{len(errors)} tool call(s) failed: {', '.join(errors[:4])}.")
    denied = [s for s in tools if isinstance(s.data.get("permission"), dict) and s.data["permission"].get("outcome") == "deny"]
    if denied:
        lines.append(f"{len(denied)} call(s) were blocked by permissions.")
    for kind, label in (("retry", "provider retry"), ("compaction", "context compaction"), ("subagent", "subagent event")):
        n = sum(1 for s in t.steps if s.kind == kind)
        if n:
            lines.append(f"{n} {label}(s).")
    if t.stop_reason and t.stop_reason not in ("end_turn", "stop"):
        lines.append(f"Stopped because: {t.stop_reason}.")
    return " ".join(lines)


@command("explain", category=CAT, description="Plain-language summary of a turn (no LLM call)",
         usage="/explain [n|last]")
def handle_explain(agent: Any, arg: str) -> CommandResult:
    t = _pick_trace(agent, arg)
    if t is None:
        return CommandResult(handled=True)
    print(f"\n  {TEAL}{BOLD}What happened{RST}\n")
    import textwrap
    for ln in textwrap.wrap(explain_trace(t), width=min(100, max(60, __import__('shutil').get_terminal_size((100, 20)).columns - 6))):
        print(f"    {WHITE}{ln}{RST}")
    print()
    return CommandResult(handled=True)


def _session_file(agent: Any, session_id: str) -> Any:
    """Transcript file of a session (the full record the restored view is drawn from)."""
    from axon.ui.history_view import session_file
    return session_file(agent, session_id)
