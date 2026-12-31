"""
Axon top-level CLI: argument parsing, print mode, subcommands and the interactive REPL.
"""
from __future__ import annotations
import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from axon.config import ConfigError, PermissionConfig, Settings
from axon.errors import AxonError

SUBCOMMANDS = ("mcp", "doctor", "purge", "agents", "daemon")
_FAILED_STOPS = {"error", "blocked", "interrupted", "budget_exceeded", "token_budget", "max_iterations", "loop", "declined"}
_ESCAPE_FRAGMENTS = {"[A", "[B", "[C", "[D", "OA", "OB", "OC", "OD", "\x1b"}


# ─── console / stdin helpers ───────────────────────────────────────────────

def _setup_console() -> None:
    """Enable VT + UTF-8 output (Windows) before anything prints."""
    try:
        from axon.platform import setup_console
        setup_console()
        return
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if enc != "utf8":
                stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            import colorama  # type: ignore[import-not-found]
            colorama.just_fix_windows_console()
        except Exception:
            pass


def _eof_hint() -> str:
    try:
        from axon.platform import eof_hint
        return str(eof_hint())
    except Exception:
        return "Ctrl+Z Enter" if sys.platform == "win32" else "Ctrl+D"


def read_piped_stdin() -> str:
    """Read stdin only when it is a pipe or a redirected file (never block on a TTY/console)."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        import stat
        mode = os.fstat(sys.stdin.fileno()).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISREG(mode)):
            return ""
        return sys.stdin.read().strip()
    except Exception:
        return ""


def _split_tool_list(values: list[str] | None) -> list[str]:
    """Accept `--allowedTools "Read,Grep" "Bash(git *)"` style lists (comma or space separated)."""
    out: list[str] = []
    for v in values or []:
        depth = 0
        buf = ""
        for ch in v:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            if ch in ", " and depth == 0:
                if buf.strip():
                    out.append(buf.strip())
                buf = ""
                continue
            buf += ch
        if buf.strip():
            out.append(buf.strip())
    return out


# ─── parser ────────────────────────────────────────────────────────────────

def _plural(n: int, word: str) -> str:
    from axon.tools.base import plural        # axon.tools is slow to import: `axon --help` must not wait for it
    return plural(n, word)


class _Parser(argparse.ArgumentParser):
    """A wrong option says what is wrong in two lines, not after thirty lines of usage."""

    def error(self, message: str) -> Any:
        found = re.match(r"unrecognized arguments: (-[\w-]+)", message)
        known = [o for a in self._actions for o in a.option_strings if o.startswith("--")]
        near = _nearest(found.group(1), known, 2) if found else ""
        message = message.replace("unrecognized arguments:", "there is no option")
        self.exit(2, f"axon: error: {message}\n{f'Did you mean {near}? ' if near else ''}`axon --help` lists every option.\n")


def _nearest(word: str, known: Any, n: int = 1) -> str:
    import difflib
    return " or ".join(difflib.get_close_matches(word.lower(), sorted(known), n=n, cutoff=0.75))


# What people type for things that are an option, or have another name.
_OTHER_NAMES = {
    "sessions": "axon -r", "session": "axon -r", "resume": "axon -r", "continue": "axon -c", "history": "axon activity",
    "help": "axon --help", "version": "axon --version", "login": "axon setup", "init": 'axon "/init"', "web": "axon dash",
    "dashboard": "axon dash", "provider": "axon setup", "config": "axon setup",
}


def _not_a_prompt(argv: list[str], subcommands: Any) -> str:
    """Why these arguments are a mistyped or unknown subcommand rather than words for the model, "" when they are a
    prompt. Only one bare word typed at a terminal, or a near miss of a subcommand with one more word, is held back."""
    words = [a for a in argv if not a.startswith("-")]
    word = argv[0].lower() if argv else ""
    if not re.fullmatch(r"[a-z][a-z-]+", word) or len(words) > 2 or not (sys.stdin and sys.stdin.isatty()):
        return ""
    near = _nearest(word, subcommands)
    use = f"axon {near}" if near else ""
    if len(argv) == 1:
        from axon.commands.registry import resolve_builtin
        command = resolve_builtin(word)
        use = _OTHER_NAMES.get(word) or use or (f'axon "/{command.name.lstrip("/")}"' if command else "")
    if not use:
        return ""
    return f"axon: there is no `axon {word}`. Did you mean `{use}`?\nTo send it to the model as a prompt: axon -p {' '.join(argv)!r}\n"


def build_parser() -> argparse.ArgumentParser:
    import axon
    parser = _Parser(
        prog="axon",
        description="A terminal-native agentic coding assistant.",
        epilog="Subcommands: `axon mcp <list|add|remove|...>` MCP servers, `axon doctor` checks your setup, "
               "`axon setup` guided provider setup, `axon purge` deletes stored sessions, "
               "`axon new <template>` starter project, `axon map` repository map, `axon stats` / "
               "`axon report` usage analytics, `axon serve` local HTTP/SSE API, `axon activity` the journal "
               "of everything you did, `axon projects` every project and its data folder, `axon keys` API keys "
               "(add, replace, test, remove), `axon endpoint` base URLs and custom endpoints, `axon chrome` sets up "
               "Axon in Chrome.",
    )
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s v{getattr(axon, '__version__', '?')}")
    parser.add_argument("prompt", nargs="*", default=[], help="Prompt to run (starts the REPL when omitted)")
    parser.add_argument("--daemon", action="store_true", help="Run the chat in the background service (it survives this terminal)")
    parser.add_argument("--no-daemon", dest="daemon", action="store_false", help="Run the chat in this process (the default)")
    parser.add_argument("-p", "--print", dest="print_mode", action="store_true", help="Run one prompt non-interactively and exit")
    parser.add_argument("--output-format", choices=["text", "json", "stream-json"], default="text", help="Print-mode output format")
    parser.add_argument("--model", help="Model to use")
    parser.add_argument("--context-limit", metavar="SIZE",
                        help="How much of the model's context window to use: auto (default: the model's full window), 128k, 256k or 1m")
    parser.add_argument("--provider", help="Provider preset id (e.g. anthropic, openai, openrouter, ollama)")
    parser.add_argument("--base-url", dest="base_url", help="Provider API base URL")
    parser.add_argument("--mode", "--permission-mode", dest="mode", type=_permission_mode, metavar="MODE",
                        help="Permission mode: default, acceptEdits, plan, auto, bypass (also bypassPermissions, manual)")
    parser.add_argument("--effort", choices=["reflex", "balanced", "synapse", "quantum", "low", "medium", "high", "xhigh", "max"], help="Reasoning effort tier")
    parser.add_argument("--workspace", help="Workspace root directory")
    parser.add_argument("-c", "--continue", dest="continue_session", action="store_true", help="Resume the latest session")
    parser.add_argument("-r", "--resume", dest="resume_id", nargs="?", const="", default=None,
                        help="Resume a session by ID or name (no value: open the session picker)")
    parser.add_argument("--fork-session", action="store_true", help="With --continue/--resume: copy the history to a new session")
    parser.add_argument("-n", "--name", dest="session_name", help="Name the session")
    parser.add_argument("--trace", choices=["compact", "normal", "detailed", "debug"], help="Trace detail level")
    parser.add_argument("--max-budget-usd", dest="max_budget_usd", type=float, help="Session budget guard in USD")
    parser.add_argument("--settings", dest="settings_file", help="Extra settings JSON file or inline JSON (highest file layer)")
    parser.add_argument("--max-turns", dest="max_turns", type=int, help="Maximum agent iterations per prompt")
    parser.add_argument("--allowedTools", "--allowed-tools", dest="allowed_tools", nargs="+", metavar="RULE",
                        help='Tools/rules to allow without asking, e.g. "Read" "Bash(git *)"')
    parser.add_argument("--disallowedTools", "--disallowed-tools", dest="disallowed_tools", nargs="+", metavar="RULE",
                        help='Tools to remove or rules to deny, e.g. "WebFetch" "Bash(rm *)"')
    parser.add_argument("--append-system-prompt", dest="append_system_prompt", help="Extra text appended to the system prompt")
    parser.add_argument("--verbose", action="store_true", help="Verbose output (hook warnings, full events)")
    parser.add_argument("--no-thinking", action="store_true", help="Disable extended reasoning")
    parser.add_argument("--dangerously-skip-permissions", action="store_true",
                        help="Run every tool without asking (forces bypass mode)")
    parser.add_argument("--add-dir", dest="add_dirs", metavar="DIR", action="append",
                        help="Extra directory the session may read and edit (repeat for more)")
    parser.add_argument("--system-prompt", dest="system_prompt", help="Replace Axon's core system prompt")
    parser.add_argument("--system-prompt-file", dest="system_prompt_file", help="Read the replacement system prompt from a file")
    parser.add_argument("--append-system-prompt-file", dest="append_system_prompt_file",
                        help="File whose text is appended to the system prompt (before --append-system-prompt)")
    parser.add_argument("--agent", dest="agent_name", help="Run the main session as this subagent definition")
    parser.add_argument("--agents", dest="agents_json", help="JSON object of session-scoped subagent definitions")
    parser.add_argument("--tools", dest="tools", help='Restrict built-in tools: "Bash,Edit,Read", "" for none, "default" for all')
    parser.add_argument("--mcp-config", dest="mcp_config", nargs="+", metavar="FILE_OR_JSON", action="extend",
                        help="Load MCP servers from JSON files or inline JSON strings")
    parser.add_argument("--strict-mcp-config", action="store_true", help="Only use servers from --mcp-config")
    parser.add_argument("--fallback-model", dest="fallback_model", help="Comma list of models to fail over to on 429/5xx/overload")
    parser.add_argument("--debug", dest="debug", nargs="?", const="all", default=None, metavar="FILTER",
                        help='Debug log to ~/.axon/debug/<session>.log; optional filter e.g. "api,hooks" or "!mcp"')
    parser.add_argument("--debug-file", dest="debug_file", help="Write the debug log to this file")
    parser.add_argument("-w", "--worktree", dest="worktree", nargs="?", const="", default=None, metavar="NAME",
                        help="Run the session in a git worktree (created or reused)")
    return parser


def _permission_mode(value: str) -> str:
    from axon.config import normalize_mode
    mode = normalize_mode(value)
    if mode is None:
        raise argparse.ArgumentTypeError(
            f"invalid permission mode '{value}' (choose default, acceptEdits, plan, dontAsk, auto, bypass, bypassPermissions, manual)")
    return mode


def _provider_override(provider: str | None, base_url: str | None) -> str | None:
    """``--base-url`` alone: when the URL belongs to a known provider, switch to that provider (a saved
    provider would otherwise win in routing). An unknown URL keeps the saved provider, so its key is used
    through that proxy or gateway."""
    if provider or not base_url:
        return provider
    try:
        from axon.providers.catalog import find_preset_by_url
        preset = find_preset_by_url(base_url)
    except Exception:
        preset = None
    return preset.id if preset else None


def _overrides_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "model": args.model,
        "context_limit": _context_limit_arg(getattr(args, "context_limit", None)),
        "provider": _provider_override(args.provider, args.base_url),
        "base_url": args.base_url,
        "mode": args.mode,
        "effort": args.effort,
        "workspace": Path(args.workspace).expanduser().resolve() if args.workspace else None,
        "thinking": False if args.no_thinking else None,
        "dangerously_skip_permissions": True if args.dangerously_skip_permissions else None,
        "max_iterations": args.max_turns if args.max_turns and args.max_turns > 0 else None,
        # --max-turns N means exactly N, and -p (scripts) always stops at the limit: auto_continue is for a person watching
        "auto_continue": 0 if (args.max_turns and args.max_turns > 0) or getattr(args, "print_mode", False) else None,
        "append_system_prompt": args.append_system_prompt,
        "verbose": True if args.verbose else None,
        "trace_level": args.trace,
        "budget_session_usd": args.max_budget_usd if args.max_budget_usd and args.max_budget_usd > 0 else None,
        "settings_file": args.settings_file,
        "fallback_model": getattr(args, "fallback_model", None) or None,
    }


def _read_text_arg(path: str, label: str) -> str:
    p = Path(os.path.expanduser(path))
    try:
        from axon.config import decode_config_bytes
        return decode_config_bytes(p.read_bytes()).strip()
    except OSError as e:
        raise ConfigError(f"{label}: cannot read {p}: {e}") from e


def _apply_prompt_flags(settings: Settings, args: argparse.Namespace) -> Settings:
    """--system-prompt(-file), --append-system-prompt-file and --add-dir onto the loaded settings."""
    updates: dict[str, Any] = {}
    override = getattr(args, "system_prompt", None)
    if getattr(args, "system_prompt_file", None):
        override = _read_text_arg(args.system_prompt_file, "--system-prompt-file")
    if override:
        updates["system_prompt_override"] = override
    if getattr(args, "append_system_prompt_file", None):
        file_text = _read_text_arg(args.append_system_prompt_file, "--append-system-prompt-file")
        tail = settings.append_system_prompt or ""
        updates["append_system_prompt"] = (file_text + ("\n\n" + tail if tail else "")).strip()
    if getattr(args, "add_dirs", None):
        dirs = list(settings.additional_dirs)
        for raw in args.add_dirs:
            d = Path(os.path.expanduser(raw)).resolve()
            if not d.is_dir():
                raise ConfigError(f"--add-dir: not a directory: {raw}")
            if d not in dirs:
                dirs.append(d)
        updates["additional_dirs"] = dirs
    return settings.model_copy(update=updates) if updates else settings


def _apply_agent_flag(settings: Settings, name: str, explicit_mode: bool = False) -> tuple[Settings, Any]:
    """--agent <name>: the main session takes that agent's prompt, model and tool list."""
    from axon.agent.subagent import get_agent_definition, load_agent_definitions
    d = get_agent_definition(settings.workspace, name)
    if d is None:
        names = ", ".join(sorted(x.name for x in load_agent_definitions(settings.workspace)))
        raise ConfigError(f"--agent: unknown agent '{name}'. Available: {names}")
    updates: dict[str, Any] = {}
    model = (d.model or "").strip()
    if model and model.lower() not in ("inherit", "default", "sonnet", "opus", "haiku"):
        updates["model"] = model
    if d.max_turns:
        updates["max_iterations"] = int(d.max_turns)
    if d.permission_mode and not explicit_mode:
        from axon.agent.subagent import granted_mode
        from axon.config import normalize_mode
        mode = normalize_mode(granted_mode(d, settings.workspace))
        if mode and mode != "bypass":
            updates["mode"] = mode
    if d.effort:
        try:
            updates["effort"] = Settings.normalize_effort(d.effort)
        except Exception:
            pass
    return (settings.model_copy(update=updates) if updates else settings), d


class _DebugFileHandler(logging.FileHandler):
    """File handler whose file can be moved (see :func:`rehome_debug_log`) while logging continues."""
    rehomable = False

    def retarget(self, path: Path) -> None:
        self.acquire()
        try:
            old = Path(self.baseFilename)
            if self.stream is not None:
                self.stream.flush()
                self.stream.close()
                self.stream = None  # type: ignore[assignment]
            path.parent.mkdir(parents=True, exist_ok=True)
            if old.is_file() and old != path:
                with open(old, "rb") as src, open(path, "ab") as dst:  # append: never clobber an earlier run
                    shutil.copyfileobj(src, dst)
                old.unlink()
            self.baseFilename = os.path.abspath(path)
            self.stream = self._open()
        finally:
            self.release()


def rehome_debug_log(agent: Any) -> Path | None:
    """Move the boot-time --debug log into the settled session's folder (``<session>/debug.log``)."""
    import logging
    from axon import storage
    for h in logging.getLogger("axon").handlers:
        if isinstance(h, _DebugFileHandler) and h.rehomable:
            try:
                dest = storage.session_file(Path(agent.settings.workspace), str(agent.session.active_session_id), "debug.log")
                h.retarget(dest)
                h.rehomable = False
                return dest
            except Exception:
                return None
    return None


def setup_debug_logging(filter_spec: str | None, file: str | None, session_id: str = "") -> Path | None:
    """--debug[=filter] / --debug-file: stdlib logging of axon.* loggers to a file.
    Categories: api (providers), hooks, mcp, permissions, agent, tools; "!cat" excludes."""
    import logging
    if filter_spec is None and not file:
        return None
    if file:
        path = Path(os.path.expanduser(file))
    else:
        from axon import storage
        # The session is not known yet at boot: log next to the unattached artifacts and let
        # rehome_debug_log() move it into <session>/debug.log once the session is settled.
        path = (storage.session_file(Path.cwd(), session_id, "debug.log") if session_id
                else storage.session_subdir(Path.cwd(), storage.UNATTACHED, "debug") / f"{time.strftime('%Y%m%d-%H%M%S')}.log")
    path.parent.mkdir(parents=True, exist_ok=True)
    api = ("axon.providers", "axon.agent.api")  # provider modules + the agent's LLM-call events
    cats: dict[str, tuple[str, ...]] = {
        "api": api, "providers": api, "hooks": ("axon.hooks",), "mcp": ("axon.mcp",),
        "permissions": ("axon.permissions",), "agent": ("axon.agent",), "tools": ("axon.tools",),
        "session": ("axon.session",)}
    spec = [c.strip().lower() for c in (filter_spec or "all").split(",") if c.strip()]
    include = [x for c in spec if c in cats for x in cats[c]]
    exclude = [x for c in spec if c.startswith("!") and c[1:] in cats for x in cats[c[1:]]]

    class _Filter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            name = record.name
            if name == "axon":  # the log's own header line
                return True
            if any(name.startswith(x) for x in exclude):
                return False
            return not include or any(name.startswith(x) for x in include)

    handler = _DebugFileHandler(path, encoding="utf-8")
    handler.rehomable = not file and not session_id
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(_Filter())
    root = logging.getLogger("axon")
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    root.debug("debug logging started (filter=%s)", filter_spec or "all")
    return path


MCP_CONFIG_ERRORS: list[dict[str, str]] = []     # --mcp-config entries that were skipped (stream-json init event)


def _mcp_specs_from_args(values: list[str], workspace: Path) -> dict[str, Any]:
    """--mcp-config values (files or inline JSON) -> {name: ServerSpec}."""
    from axon.mcp.config import ServerSpec, _servers_in
    specs: dict[str, Any] = {}
    MCP_CONFIG_ERRORS.clear()
    for raw in values:
        text = raw.strip()
        source: Path | None = None
        if not text.startswith("{"):
            source = Path(os.path.expanduser(text))
            if not source.is_absolute():
                source = workspace / source
            text = _read_text_arg(str(source), "--mcp-config")
        try:
            data = json.loads(text)
        except ValueError as e:
            raise ConfigError(f"--mcp-config: invalid JSON ({raw[:60]}): {e}") from e
        servers = _servers_in(data) if isinstance(data, dict) else {}
        for name, spec in servers.items():
            try:
                specs[str(name)] = ServerSpec.from_dict(str(name), spec, "cli", source)
            except ValueError as e:  # one bad entry skips that server; the run goes on and reports it
                MCP_CONFIG_ERRORS.append({"name": str(name), "error": str(e)})
                sys.stderr.write(f"axon: --mcp-config: {e}\n")
    return specs


def _settings_arg_data(value: str | None) -> dict[str, Any]:
    """The JSON given to ``--settings`` (a file or inline), for the MCP approval rules."""
    if not value:
        return {}
    try:
        text = value if value.lstrip().startswith("{") else Path(os.path.expanduser(value)).read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _skip_dangerous_prompt() -> bool:
    """``skipDangerousModePermissionPrompt`` from your user settings or managed settings (never a project file)."""
    from axon.mcp.policy import _first_file, _read_json as read_settings
    from axon.storage import user_file
    managed = _first_file("managed-settings.json")
    sources = [user_file("settings.json"), *([managed] if managed else [])]
    return any(read_settings(p).get("skipDangerousModePermissionPrompt") is True for p in sources)


def _apply_tool_rules(settings: Settings, allowed: list[str], disallowed: list[str]) -> Settings:
    if not allowed and not disallowed:
        return settings
    deny_rules = [r for r in disallowed]
    perms = PermissionConfig(
        allow=list(dict.fromkeys(list(settings.permissions.allow) + allowed)),
        deny=list(dict.fromkeys(list(settings.permissions.deny) + deny_rules)),
        ask=list(settings.permissions.ask),
    )
    return settings.model_copy(update={"permissions": perms})


def _tool_search_denied(settings: Settings, tools_spec: Any, disallowed: Any) -> bool:
    """A deny rule on ToolSearch, or leaving it out of ``--tools``: MCP tools load upfront instead."""
    deny = {str(r) for r in (settings.permissions.deny or [])} | {str(r) for r in (disallowed or [])}
    if "ToolSearch" in deny:
        return True
    if tools_spec is None:
        return False
    named = [t.strip() for t in tools_spec.split(",")] if isinstance(tools_spec, str) else [str(t) for t in tools_spec]
    return tools_spec != "default" and "ToolSearch" not in named


# ─── agent construction ────────────────────────────────────────────────────

def _calls_waiting(agent: Any) -> int:
    """How many calls want an answer now: the one that asks, and those of running subagents behind it."""
    from axon.runtime import states
    children = [t.live_agent for t in agent.subagents.all_tasks() if t.live_agent is not None]
    return sum(a.run_state.state == states.WAITING for a in (agent, *children))


def build_agent(
    settings: Settings,
    *,
    on_event: Callable[[Any], None] | None = None,
    on_approval: Callable[[str, dict[str, Any], Any], str] | None = None,
    connect_mcp: bool = True,
    disallowed_tools: list[str] | None = None,
    announce: Callable[[str], None] | None = None,
    provider: Any = None,
    tools_spec: str | None = None,
    mcp_specs: dict[str, Any] | None = None,
    strict_mcp: bool = False,
    agent_def: Any = None,
) -> Any:
    from axon.agent.context import ContextManager
    from axon.agent.loop import Agent
    from axon.permissions.engine import PermissionEngine
    from axon.providers.registry import provider_for
    from axon.session.ledger import Ledger
    from axon.session.store import SessionStore
    from axon.tools import create_default_registry, restrict_tools

    provider_given = provider is not None
    if provider is None:
        provider = provider_for(settings.model, settings)
    tools = create_default_registry()
    if tools_spec is not None:
        tools = restrict_tools(tools, tools_spec)
    if agent_def is not None and getattr(agent_def, "tools", None):
        tools = restrict_tools(tools, list(agent_def.tools) + ["TodoWrite"])

    if connect_mcp and (mcp_specs or not strict_mcp):
        try:
            from axon.mcp.bridge import get_bridge, initialize_mcp_bridge, shutdown_mcp_bridge
            import atexit
            atexit.register(shutdown_mcp_bridge)
            # With registry=, servers that finish connecting later register their tools live.
            mcp_tools = [] if strict_mcp else initialize_mcp_bridge(
                settings.workspace, registry=tools, extra_roots=list(settings.additional_dirs or []))
            if mcp_specs:
                bridge = get_bridge(settings.workspace)
                bridge.extra_roots = [Path(d) for d in (settings.additional_dirs or [])]
                bridge.attach_registry(tools)
                mcp_tools = list(mcp_tools) + list(bridge.connect_all(mcp_specs) or [])
            for mcp_tool in mcp_tools:
                if mcp_tool.name not in tools.tools:
                    tools.register(mcp_tool)
            if announce:
                try:
                    # One line per server: which loaded, how many tools each, which did not and why.
                    report = get_bridge().startup_report()
                    if report:
                        announce(report)
                except Exception:
                    pass
        except Exception as e:
            if settings.verbose and announce:
                announce(f"MCP bridge unavailable: {e}")

    bare = {d for d in (disallowed_tools or []) if "(" not in d}
    _gate = PermissionEngine(settings)
    _gate.warn_unknown_rule_tools(t.name for t in tools.all_tools())
    bare |= {t.name for t in tools.all_tools() if _gate.removes_tool(t.name)}  # a bare deny rule removes the tool from what the model sees
    if agent_def is not None:
        bare |= {str(t) for t in getattr(agent_def, "disallowed_tools", []) or []}
    # A read-only definition (explore, plan, ...) keeps only read-only tools, exactly as it does when
    # it runs as a Task subagent (agent/subagent.py) - `--agent explore` must not be able to edit files.
    readonly_def = agent_def is not None and bool(getattr(agent_def, "readonly", False))
    if bare or readonly_def:
        keep = [t.name for t in tools.all_tools() if t.name not in bare]
        tools = tools.subset(names=keep, readonly_only=readonly_def)

    context = ContextManager(settings)
    try:
        from axon.tools.interactive import defer_mcp_tools
        window = context.context_window(settings.model)
        try:
            from axon.mcp.bridge import get_bridge
            get_bridge().context_window = window   # servers that connect later use the same rule
        except Exception:
            pass
        no_search = _tool_search_denied(settings, tools_spec, disallowed_tools)
        try:
            from axon.mcp.bridge import get_bridge
            get_bridge().no_tool_search = no_search
        except Exception:
            pass
        search = None if no_search else defer_mcp_tools(tools, window)
        if search is not None and announce and search.deferred:
            announce(f"MCP: {_plural(len(search.deferred), 'tool schema')} deferred behind ToolSearch "
                     "(the model loads one when it needs it)")
    except Exception:
        pass

    agent = Agent(
        provider=provider,
        tools=tools,
        permissions=PermissionEngine(settings),
        context=context,
        session=SessionStore(workspace=settings.workspace),
        ledger=Ledger(),
        settings=settings,
        on_event=on_event,
        on_approval=on_approval,
        extra_system=str(getattr(agent_def, "system_prompt", "") or "") if agent_def is not None else "",
    )
    if agent_def is not None:
        agent.main_agent_name = agent_def.name
        if getattr(agent_def, "spawn_types", None):
            agent.allowed_subagent_types = list(agent_def.spawn_types)     # tools: Agent(a, b)
        try:   # preloaded skills, persistent memory and the agent's own hooks apply to the main session too
            from axon.agent.subagent import _role_prompt, _scoped_hooks
            agent.extra_system = _role_prompt(agent, agent_def, settings.workspace) or agent.extra_system
            agent.hooks = _scoped_hooks(agent, agent_def)
        except Exception:
            pass
    if getattr(settings, "auto_title", True) and getattr(settings, "title_llm", True) and not provider_given:
        try:
            from axon.agent.loop import make_provider
            agent.title_provider = make_provider(settings.model, settings, role="title")   # a short call on the session's model
        except Exception:
            agent.title_provider = None
    try:   # OpenTelemetry trace export: a no-op unless settings.json "telemetry.enabled" (or AXON_ENABLE_TELEMETRY) is on
        from axon.features.otel import attach as _otel_attach
        _otel_attach(agent)
    except Exception:
        pass
    return agent


def find_session(agent: Any, query: str) -> tuple[str | None, list[str]]:
    """Resolve a session by exact ID, unique ID prefix, exact name, or unique name substring.
    Returns (session_id or None, candidates when ambiguous)."""
    q = query.strip()
    if q.endswith(".jsonl"):
        q = Path(q).stem
    try:
        metas = agent.session.list_recent()
    except Exception:
        metas = []
    ids = [m.session_id for m in metas]
    if q in ids:
        return q, []
    if agent.session.exists(q):
        return q, []
    pref = [i for i in ids if i.startswith(q)]
    if len(pref) == 1:
        return pref[0], []
    names = [(m.session_id, (m.first_prompt or "").strip()) for m in metas]
    exact = [sid for sid, name in names if name.lower() == q.lower()]
    if len(exact) == 1:
        return exact[0], []
    sub = [sid for sid, name in names if q.lower() in name.lower()]
    if len(sub) == 1:
        return sub[0], []
    return None, (exact or sub or pref)


def fork_session(agent: Any, say: Callable[[str], None]) -> str:
    """Copy the active session's transcript to a new session ID and switch to it."""
    import shutil
    from axon.session.crypto import rebind
    old_id = agent.session.active_session_id
    old_file = agent.session._file(old_id)
    new_id = agent.session._generate_session_id() if hasattr(agent.session, "_generate_session_id") else None
    new_id = agent.session.open(new_id)
    try:
        if old_file.is_file():
            dest = agent.session.path_for(new_id)
            dest.parent.mkdir(parents=True, exist_ok=True)
            rebind(old_file, dest)
            # Its subagents' transcripts, traces and meta files too, or /subagents in the fork has nothing to open.
            old_subs = old_file.parent / "subagents"
            if old_file.name == "session.jsonl" and old_subs.is_dir():
                shutil.copytree(old_subs, dest.parent / "subagents", dirs_exist_ok=True)
                for sub in old_subs.glob("[0-9]*.jsonl"):
                    if sub.stem.isdigit():
                        rebind(sub, dest.parent / "subagents" / sub.name)
        from axon.agent.trace import trace_file
        old_traces = trace_file(agent.settings.workspace, old_id)
        if old_traces.is_file():
            new_traces = trace_file(agent.settings.workspace, new_id)
            new_traces.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(old_traces, new_traces)
    except OSError as e:
        say(f"Could not copy transcript: {e}")
    say(f"Forked session {old_id} -> {new_id}")
    return new_id


def session_state(agent: Any, session_id: str) -> dict[str, Any]:
    """Scan a transcript for state to restore: last permission mode, custom title, turn count,
    last user prompt and last assistant text."""
    state: dict[str, Any] = {"mode": None, "title": None, "turns": 0, "last_prompt": "", "last_answer": ""}
    try:
        from axon.session.store import iter_records
        path = agent.session._file(session_id) if hasattr(agent.session, "_file") else agent.session.session_dir / f"{session_id}.jsonl"
        for rec in iter_records(path):
            kind, data = rec.get("type"), rec.get("data")
            if kind == "permission_mode" and isinstance(data, dict):
                state["mode"] = data.get("mode")
            elif kind == "session_rename" and isinstance(data, dict):
                state["title"] = data.get("title")
            elif kind == "user_message" and isinstance(data, dict) and isinstance(data.get("content"), str):
                text = data["content"]
                if not text.startswith("[") or not text.endswith("hook feedback]"):
                    state["turns"] += 1
                    state["last_prompt"] = text
            elif kind == "assistant_turn" and isinstance(data, dict) and str(data.get("text") or "").strip():
                state["last_answer"] = str(data["text"])
    except Exception:
        pass
    return state


def _journal(kind: str, data: Any, agent: Any = None, sync: bool = False) -> None:
    """Activity journal (axon.session.activity); never raises."""
    try:
        from axon.session import activity
        activity.record(kind, data, agent=agent, sync=sync)
    except Exception:
        pass


def _one_line(text: str, limit: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= limit else t[: limit - 1] + "…"



def _context_limit_arg(value: str | None) -> int | None:
    if not value:
        return None
    from axon.providers.registry import parse_token_count
    try:
        return parse_token_count(value)
    except ValueError as e:
        raise SystemExit(f"axon: --context-limit: {e} (use auto, 128k, 256k or 1m)")


def _session_file(agent: Any, session_id: str) -> Any:
    """Transcript file of a session (the full record the restored view is drawn from)."""
    from axon.ui.history_view import session_file
    return session_file(agent, session_id)

def _take_over_session(agent: Any) -> None:
    """Continue in a session another process holds: that one can no longer write to it. Read again, because it may have
    added something since."""
    take_over = getattr(agent.session, "take_over", None)
    if not callable(take_over):
        return
    take_over()
    agent.conversation = agent.session.load(agent.session.active_session_id)
    agent.conversation.repair()


def _session_in_use(agent: Any, say: Callable[[str], None]) -> bool | None:
    """Another live process is writing this session. Interactively, ask; otherwise warn and take it over, since a
    script chose this session on purpose. True: forked into a new session. False: continue. None: cancelled."""
    holder = getattr(agent.session, "conflict", None)
    if not holder:
        return False
    who = f"the {holder.get('owner', 'terminal')} (process {holder.get('pid', '?')})"
    if not (sys.stdin and sys.stdin.isatty() and sys.stdout.isatty()):
        # stderr, not `say`: the json output formats mute `say`, and a script should still see the warning.
        sys.stderr.write(f"Warning: this session is also open in {who}. It continues here; the other one can no longer "
                         "add to it until it resumes it again.\n")
        _take_over_session(agent)
        return False
    say(f"This session is open in {who}. Writing from two places would mix their histories.")
    try:
        answer = input("  [f]ork into a new session (recommended), [c]ontinue here anyway, [q]uit? ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None
    if answer.startswith("q"):
        return None
    if answer.startswith("c"):
        _take_over_session(agent)
        return False
    fork_session(agent, say)
    return True


def _recall_context(agent: Any) -> None:
    """The `ctx N%` of a chat that was taken up again starts at what its last model call held; the messages alone would
    leave out the system prompt and the tools."""
    from axon.agent.exact_count import prompt_tokens
    last = next((e for e in reversed(getattr(agent.ledger, "entries", ())) if e.source in ("main", "compaction")), None)
    if last is not None and last.source == "main" and hasattr(getattr(agent, "renderer", None), "last_context"):
        agent.renderer.last_context = (prompt_tokens(agent.provider, last.usage) + int(last.usage.output or 0), 0)


def _resume(agent: Any, session_id: str, say: Callable[[str], None], restore_mode: bool = True,
            replay: bool = False) -> bool:
    """Open a saved session. *replay*: the prompt that follows draws its conversation (under the banner), so only a
    problem is said here."""
    try:
        agent.session.open(session_id)
        agent.conversation = agent.session.load(session_id)
        agent.conversation.repair()
        agent.ledger = agent.session.load_ledger(session_id, agent.settings.model)
        _recall_context(agent)
    except Exception as e:
        say(f"Could not resume session {session_id}: {e}")
        return False
    if _session_in_use(agent, say) is None:
        return False
    from axon.session.store import restore_retry_state
    restore_retry_state(agent, session_id)
    from axon.commands.workspace_cmds import restore_cron_jobs
    restore_cron_jobs(agent, session_id)
    bind = getattr(agent, "_bind_checkpoints", None)
    if callable(bind):
        bind()
    _stop_leftovers(agent, say)
    state = session_state(agent, session_id)
    restored_mode = ""
    from axon.config import normalize_mode
    mode = normalize_mode(state.get("mode"))
    from axon.hooks import trust
    if trust._loosens(mode) and not (trust.full_access_everywhere() or trust.folder_trusted(agent.settings.workspace)):
        mode = None                              # only a folder you trusted goes back to a mode that does not ask
    if restore_mode and mode and mode != agent.settings.mode and not getattr(agent.settings, "dangerously_skip_permissions", False):
        agent.settings = agent.settings.model_copy(update={"mode": mode})
        try:
            agent.permissions.settings = agent.settings
        except Exception:
            pass
        restored_mode = mode
    if hasattr(agent, "reload_title"):
        agent.reload_title()
    _journal("resume", {"session": session_id, "title": state.get("title") or "",
                        "messages": len(agent.conversation.messages)}, agent=agent)
    name = f" \"{state['title']}\"" if state.get("title") else ""
    if replay:
        agent._resumed_note = f"Permission mode restored: {restored_mode}" if restored_mode else ""
        return True
    from axon.ui.render import cost_note
    tot_tok = agent.ledger.total_input_tokens + agent.ledger.total_output_tokens
    say(f"Resumed session {session_id}{name} ({len(agent.conversation.messages)} msgs · {tot_tok:,} tokens{cost_note(agent.ledger.total(), 5)})")
    if state.get("turns"):
        say(f"  Recap: {_plural(state['turns'], 'prompt')}. Last: \"{_one_line(state['last_prompt'], 90)}\"")
        if state.get("last_answer"):
            say(f"  Last answer: {_one_line(state['last_answer'], 110)}")
    if restored_mode:
        say(f"  Permission mode restored: {restored_mode}")
    return True


# ─── shell shortcut ────────────────────────────────────────────────────────

class _UnderEcho:
    """What a `!command` prints, set under its echo like the result of a call: `  ⎿  ` before the first line, then spaces."""

    def __init__(self) -> None:
        from axon.ui.theme import RST, SUBTLE, glyph
        self.lead, self.fresh = f"  {SUBTLE}{glyph('result')}{RST}  ", True

    def __call__(self, text: str) -> str:
        out = []
        for part in re.split(r"([\r\n]+)", text):
            if part and part[0] in "\r\n":
                out.append(part)
                self.fresh = True
                if "\n" in part:
                    self.lead = " " * 5
            elif part:
                out.append((self.lead if self.fresh else "") + part)
                self.fresh = False
        return "".join(out)


def run_shell_shortcut(cmd_shell: str, sink: list[str] | None = None) -> int:
    """Run a `!command` line in the platform shell (PowerShell/cmd on Windows, bash/sh elsewhere).

    Output streams to the terminal; with ``sink`` it is also captured (stdout+stderr merged)
    so the caller can add it to the conversation."""
    from axon.ui.theme import MUTED, ROSE, RST
    cmd_shell = cmd_shell.strip()
    if not cmd_shell:
        return 0
    under = _UnderEcho()
    if cmd_shell == "cd" or cmd_shell.startswith("cd "):
        target_dir = cmd_shell[2:].strip().strip('"').strip("'") or str(Path.home())
        target_path = Path(os.path.expandvars(target_dir)).expanduser()
        if not target_path.is_absolute():
            target_path = Path.cwd() / target_path
        if target_path.is_dir():
            os.chdir(target_path)
            msg = f"Changed directory to {target_path.resolve()}"
            print(under(f"{MUTED}{msg}{RST}\n"))
            if sink is not None:
                sink.append(msg)
            return 0
        print(under(f"{ROSE}Directory not found: {target_dir}{RST}\n"))
        if sink is not None:
            sink.append(f"Directory not found: {target_dir}")
        return 1
    from axon.hooks.manager import platform_shell_argv
    try:
        proc = subprocess.Popen(
            platform_shell_argv(cmd_shell), cwd=os.getcwd(),
            stdout=subprocess.PIPE if sink is not None else None,
            stderr=subprocess.STDOUT if sink is not None else None,
            stdin=subprocess.DEVNULL if sink is not None else None,
        )
    except Exception as e:
        print(under(f"{ROSE}Command failed to start: {e}{RST}\n"))
        if sink is not None:
            sink.append(f"Command failed to start: {e}")
        return 1
    chunks: list[str] = []
    try:
        if sink is not None and proc.stdout is not None:
            total = 0
            while True:
                data = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                try:
                    sys.stdout.write(under(text))
                    sys.stdout.flush()
                except Exception:
                    pass
                if total < 64_000_000:   # everything (the full text is saved to the project's outputs/)
                    chunks.append(text)
                    total += len(text)
            sink.append("".join(chunks))
        code = proc.wait()
    except KeyboardInterrupt:
        try:
            from axon.platform import kill_process_tree
            kill_process_tree(proc)
        except Exception:
            proc.kill()
        print(("" if under.fresh else "\n") + under(f"{ROSE}Interrupted.{RST}\n"))
        if sink is not None:   # what it printed before the interrupt still reaches the model
            sink.append("".join(chunks) + ("\n" if chunks and not chunks[-1].endswith("\n") else "")
                        + "[interrupted by user]")
        return 130
    end = "" if under.fresh else "\n"                 # its last line may lack the line break
    if code:
        end += under(f"{ROSE}exit code {code}{RST}\n")
    elif sink is not None and not any(chunks):
        end += under(f"{MUTED}(no output){RST}\n")
    print(end)
    return code


def _shell_into_context(agent: Any, renderer: Any, command: str) -> None:
    """`!cmd`: run it, then hand command + output to the model as context for the next prompt
    (and run a turn now when settings.respond_to_bash_commands)."""
    from axon.ui.theme import RST, SLATE
    sink: list[str] = []
    cwd_before = os.getcwd()
    t0 = time.time()
    from axon.ui.fullscreen import output_block
    with output_block(command.strip()):
        code = run_shell_shortcut(command, sink=sink)
    output = "".join(sink)
    shell_rec: dict[str, Any] = {"command": command.strip(), "exit_code": code, "cwd": os.getcwd(),
                                 "output_chars": len(output), "duration_s": round(time.time() - t0, 3),
                                 "respond": bool(getattr(agent.settings, "respond_to_bash_commands", True)),
                                 "output": output[:4000]}
    if os.getcwd() != cwd_before:
        hook = getattr(agent, "_hook", None)
        if callable(hook):
            hook("CwdChanged", {"old_cwd": cwd_before, "new_cwd": os.getcwd()})
    add = getattr(agent, "add_shell_context", None)
    if not callable(add):
        _journal("shell", shell_rec, agent=agent)
        return
    add(command, output, code)
    full = getattr(agent, "_last_shell_full_output", "") or ""
    if not full and len(output) > 4000:
        try:
            from axon import storage
            saved = storage.save_full_output(agent.settings.workspace, str(agent.session.active_session_id),
                                             f"shell {command}", output)
            full = str(saved) if saved else ""
        except Exception:
            full = ""
    if full:
        shell_rec["full_output"] = full
    _journal("shell", shell_rec, agent=agent)
    cmd = command.strip()
    if not getattr(agent.settings, "respond_to_bash_commands", True) or not cmd or cmd == "cd" or cmd.startswith("cd "):
        print(f"     {SLATE}added to the context of your next message{RST}\n")
        return
    # The model answers right away: the captured output reaches it as context with this instruction.
    status = "it failed" if code else "it succeeded"
    _run_agent_turn(agent, renderer, f"I ran `{_one_line(cmd, 200)}` in my terminal ({status}, exit code {code}). "
                    "Respond to its output: say briefly what it shows, explain any error and how to fix it, "
                    "and answer any question it raises. Don't re-run the command unless that is needed.",
                    "Shell follow-up")


# ─── prompt preprocessing ──────────────────────────────────────────────────

_MENTION_RE = re.compile(r"(?<![\w@])@([\w\-./\\~]+[\w/\\])")
_RESOURCE_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_\-]+):(\S+)")
MENTION_MAX_BYTES = 256 * 1024
_DIR_LIST_MAX = 200


def _dir_listing(p: Path, limit: int = _DIR_LIST_MAX) -> str:
    entries: list[str] = []
    try:
        items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except OSError:
        return ""
    for x in items:
        if x.name in (".git", "__pycache__", "node_modules", ".venv"):
            continue
        entries.append(x.name + ("/" if x.is_dir() else ""))
        if len(entries) >= limit:
            entries.append(f"... ({len(items) - limit} more)")
            break
    return "\n".join(entries) or "(empty directory)"


def _expand_resources(line: str, limit: int) -> str:
    """`@server:uri` -> the MCP resource's content (connected servers only)."""
    try:
        from axon.mcp.bridge import get_bridge
        bridge = get_bridge()
    except Exception:
        return line
    for server, uri in sorted(set(_RESOURCE_RE.findall(line)), key=lambda t: -len(t[0]) - len(t[1])):
        try:
            conn = bridge.get_connection(server)
            text = conn.read_resource(uri)
        except Exception:
            continue
        note = ""
        if len(text) > limit:
            text, note = text[:limit], f"\n[... truncated at {limit:,} characters ...]"
        line = line.replace(f"@{server}:{uri}", f"\n\n[Resource: {server}:{uri}]\n```\n{text}{note}\n```\n")
    return line


_AGENT_MENTION_RE = re.compile(r'@agent-([\w:.\-]+)|@"([^"\n]+?) \(agent\)"')


def expand_agent_mentions(line: str, workspace: Path) -> str:
    """``@agent-<name>`` / ``@"name (agent)"``: the named subagent is guaranteed to run. The mention reads as the
    plain name and a note tells the model to delegate to that subagent with the Task tool."""
    if "@" not in line or line.startswith("/"):
        return line
    found: list[str] = []

    def repl(m: re.Match[str]) -> str:
        name = (m.group(1) or m.group(2) or "").strip()
        try:
            from axon.agent.subagent import get_agent_definition
            d = get_agent_definition(workspace, name)
        except Exception:
            d = None
        if d is None or d.fork:
            return m.group(0)
        if d.name not in found:
            found.append(d.name)
        return f"the {d.name} subagent"

    out = _AGENT_MENTION_RE.sub(repl, line)
    if not found:
        return line
    note = "; ".join(f'subagent_type="{n}"' for n in found)
    return f"{out}\n\n[The user @-mentioned a subagent: delegate the relevant work to it with the Task tool ({note}).]"


def _warn_secret_in_mention(name: str, labels: list[str]) -> bool:
    """Terminal: say that a mentioned file holds what looks like a secret, and let the person leave it out.
    Never blocks: Enter (or a non-interactive run) sends it as written. True = keep the file in the message."""
    from axon.ui.theme import GOLD, RST, SLATE, WHITE
    what = ", ".join(labels[:3])
    print(f"  {GOLD}Warning:{RST} {WHITE}{name}{RST} {SLATE}looks like it holds a secret ({what}). Its text will be sent to the model.{RST}")
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return True
        answer = input(f"  {SLATE}Send it anyway? [Y/n] {RST}").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return True
    return answer not in ("n", "no")


def expand_file_mentions(line: str, workspace: Path, limit: int = 20_000, warn_secrets: Any = None) -> str:
    """Inline `@path` mentions: files as fenced context, directories as a listing, and
    `@server:uri` MCP resources. Files over 256 KB are skipped; AXON_DISABLE_FILE_MENTIONS=1 disables it.
    *warn_secrets*, when given, is called as ``warn_secrets(name, labels)`` for a file whose text looks like it holds
    a secret; it returns False to leave that file out. The text is never changed."""
    if "@" not in line or line.startswith("/"):
        return line
    if os.environ.get("AXON_DISABLE_FILE_MENTIONS", "").strip().lower() in ("1", "true", "yes"):
        return line
    if ":" in line:
        line = _expand_resources(line, limit)
    for m in sorted(set(_MENTION_RE.findall(line)), key=len, reverse=True):
        p = Path(m).expanduser()
        if not p.is_absolute():
            p = workspace / m
        try:
            if p.is_dir():
                line = line.replace(f"@{m}", f"\n\n[Directory: {m}]\n```\n{_dir_listing(p)}\n```\n")
                continue
            if not p.is_file():
                continue
            from axon.permissions.paths import is_protected_path
            from axon.features.dash_fs import is_secret_file
            if is_protected_path(p) or is_secret_file(p.name):
                line = line.replace(f"@{m}", f"[{m}: protected file, not sent to the model]")
                continue
            from axon.agent.images import MODEL_IMAGE_EXTENSIONS
            if p.suffix.lower() in MODEL_IMAGE_EXTENSIONS and not re.search(r"[\s\]]", str(p.resolve())):
                # A picture goes to the model as a picture, the same as a dragged one: name it by its full path (the
                # folder this process runs in is not always the workspace) and the turn turns it into one image block.
                line = line.replace(f"@{m}", f"[Image: {p.resolve()}]")
                continue
            from axon.tools.file_formats import detect_kind, extract
            if detect_kind(p) not in ("text", "csv", "json", "jsonl", "yaml", "toml", "xml", "html", "svg", "log"):
                text = extract(p, limit=2000).text      # Word, Excel, PDF, images, binaries: readable text, never bytes
            elif p.stat().st_size > MENTION_MAX_BYTES:
                continue
            else:
                text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if warn_secrets is not None:
            from axon.features.memory_files import scan_secrets
            labels = scan_secrets(text)
            if labels and not warn_secrets(m, labels):
                line = line.replace(f"@{m}", f"[{m}: left out at your request]")
                continue
        note = ""
        if len(text) > limit:
            text, note = text[:limit], f"\n[... truncated at {limit:,} characters ...]"
        line = line.replace(f"@{m}", f"\n\n[File: {m}]\n```\n{text}{note}\n```\n")
        _note_mention(m, p)
    return line


def _note_mention(name: str, path: Path) -> None:
    """List an @mentioned file with what the chat was given (no copy: the file is part of the project)."""
    from axon import storage
    from axon.agent.attachments import keep
    if storage.active_session_id():
        with contextlib.suppress(OSError):
            keep("mention", "", name, came_from=str(path.resolve()), size=path.stat().st_size, chip=f"@{name}")


# ─── print mode ────────────────────────────────────────────────────────────

class _StreamJsonEmitter:
    """--output-format stream-json: one JSON object per line."""

    def __init__(self, out: Any = None) -> None:
        self.out = out or sys.stdout

    def emit(self, obj: dict[str, Any]) -> None:
        try:
            self.out.write(json.dumps(obj, default=str, ensure_ascii=False) + "\n")
            self.out.flush()
        except Exception:
            pass

    def on_event(self, e: Any) -> None:
        try:
            from axon.features.sdk import event_to_dict  # type: ignore[import-not-found]
            d = event_to_dict(e)
            if d:
                self.emit(d)
            return
        except (ImportError, AttributeError):
            pass
        except Exception:
            return
        from axon.providers.base import LLMCallStart, TextDelta, ThinkingDelta, ToolExecutionResult, ToolExecutionStart
        if isinstance(e, TextDelta):
            self.emit({"type": "text_delta", "text": e.text})
        elif isinstance(e, ThinkingDelta):
            self.emit({"type": "thinking_delta", "text": e.text})
        elif isinstance(e, ToolExecutionStart):
            self.emit({"type": "tool_use", "id": e.id, "name": e.name, "input": e.input})
        elif isinstance(e, ToolExecutionResult):
            self.emit({"type": "tool_result", "tool_use_id": e.id, "name": e.name, "content": e.content, "is_error": e.is_error})
        elif isinstance(e, LLMCallStart):
            self.emit({"type": "llm_call", "iteration": e.iteration, "model": e.model, "tokens_in": e.tokens_in})


def _result_payload(agent: Any, result: Any, elapsed: float) -> dict[str, Any]:
    return {
        "type": "result",
        "result": result.final_text or (getattr(result, "error", None) or ""),    # a stop with no answer says why
        "is_error": result.stop_reason in _FAILED_STOPS,
        "stop_reason": result.stop_reason,
        "session_id": getattr(agent.session, "active_session_id", ""),
        "cost_usd": float(agent.ledger.total()),
        "iterations": result.iterations,
        "tool_calls": result.tool_calls_count,
        "usage": {
            "input_tokens": result.usage.input,
            "output_tokens": result.usage.output,
            "cache_read_tokens": result.usage.cache_read,
            "cache_write_tokens": result.usage.cache_write,
        },
        "elapsed_seconds": round(elapsed, 3),
        "verification": getattr(result, "verification", None),
    }


def run_print_mode(agent: Any, prompt: str, fmt: str, renderer: Any = None, typed_text: str | None = None) -> int:
    """Headless single-prompt execution. ``typed_text``: the part of the prompt given on the command line, without piped
    input; only that is read by automatic memory. Slash commands and '#' quick memories are dispatched like
    in the REPL; prompts they queue (e.g. /loop 2x) run before exit, within --max-turns and the budget."""
    if not prompt.strip():
        return _print_error(fmt, "no prompt given (pass it as an argument or pipe it on stdin)", 2, "no_prompt")
    if prompt.startswith(("/", "#")):
        from axon.commands.builtin import dispatch_command
        turns = _write_command_turns(agent) if fmt == "text" and renderer is None else []
        res = dispatch_command(prompt, agent)
        if res is not None:
            code = max([0 if getattr(res, "success", True) else 1, *turns])
            try:
                return _drain_print_queue(agent, fmt, renderer, code)
            finally:
                _stop_loops(agent)
    return _print_turn(agent, prompt, fmt, renderer, typed_text=typed_text)


def _write_answer(text: str) -> None:
    """The bare answer on stdout. A console that cannot encode a character gets '?' instead of a crash."""
    from axon.ui.theme import sanitize, strip_ansi
    text = sanitize(strip_ansi(text))        # the pipe may end at a terminal: no escape sequences from the model
    text = text if text.endswith("\n") else text + "\n"
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "ascii"
        sys.stdout.write(text.encode(encoding, "replace").decode(encoding))
    sys.stdout.flush()


def _print_error(fmt: str, message: str, code: int, subtype: str) -> int:
    """A print-mode failure: text on stderr, plus one JSON error object on stdout for --output-format
    json / stream-json, so scripts always get parseable output."""
    sys.stderr.write(f"axon: {message}\n")
    if fmt in ("json", "stream-json"):
        payload = {"type": "error", "subtype": subtype, "is_error": True, "error": message, "exit_code": code}
        try:
            sys.stdout.write(json.dumps(payload, indent=2 if fmt == "json" else None, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except Exception:
            pass
    return code


def _drain_print_queue(agent: Any, fmt: str, renderer: Any, code: int) -> int:
    from axon.agent.state import queued_turn_text
    queue = getattr(agent, "message_queue", None)
    limit = max(1, int(getattr(agent.settings, "max_iterations", 50) or 50))
    ran = 0
    while queue is not None and ran < limit:
        _wait_for_subagents(agent)           # a command may have started some; their reports are queued too
        items = queue.pop_turn()
        if not items:
            break
        ran += 1
        code = _print_turn(agent, queued_turn_text(agent, items), fmt, renderer, plain=items[0].plain,
                           typed_text=getattr(items[0], "typed_text", None))
        if code == 130 or getattr(agent, "_last_print_stop", "") in ("budget_exceeded", "blocked"):
            break
    return code


def _stop_loops(agent: Any) -> None:
    for job in list(getattr(agent, "loops", None) or []):
        try:
            job.stop.set()
        except Exception:
            pass


def _wait_for_subagents(agent: Any) -> None:
    """Until no background subagent runs any more (each has its own step limit) and its report is queued."""
    tasks = getattr(getattr(agent, "subagents", None), "all_tasks", None)
    while callable(tasks) and any(t.status in ("running", "queued") or t.reporting for t in tasks()):
        time.sleep(0.05)


def _answer_subagents(agent: Any, result: Any) -> Any:
    """``-p`` ends with its subagents: wait for the ones still running, give the lead their reports in one more turn
    and return its answer, all within the run's step limit and budget. The result counts every turn."""
    from axon.agent.loop import TurnResult
    from axon.agent.state import queued_turn_text
    limit = max(1, int(getattr(agent.settings, "max_iterations", 50) or 50))
    while result.stop_reason not in _FAILED_STOPS:
        _wait_for_subagents(agent)
        take = getattr(getattr(agent, "message_queue", None), "take_agent_items", None)
        items = take() if callable(take) else []
        if not items:
            return result
        left = limit - result.iterations
        notices = [it for it in items if it.origin == "system"]
        if left < 1 and len(notices) == len(items):
            return result                    # no step left to read a notice with: the answer stands
        if left < 1:
            return TurnResult(result.final_text, "max_iterations", result.iterations, result.tool_calls_count, result.usage,
                              error=f"the step limit ({limit}) was reached before {_plural(len(items), 'subagent report')} could be read")
        if notices:                          # -p shows nothing else between the turns
            from axon.agent.state import agents_heard
            sys.stderr.write(agents_heard(notices) + "\n")
            if getattr(agent, "_print_format", "") == "stream-json":
                _StreamJsonEmitter().emit({"type": "background_notice", "text": agents_heard(notices)})
        text, before = queued_turn_text(agent, items), agent.settings
        agent._model_written_prompt = True
        agent.settings = agent.settings.model_copy(update={"max_iterations": left})
        try:
            more = agent.run_turn(text)
        finally:
            agent.settings = agent.settings.model_copy(update={"max_iterations": before.max_iterations})
        usage = type(result.usage)(**{f: (getattr(result.usage, f) or 0) + (getattr(more.usage, f) or 0)
                                      for f in ("input", "output", "cache_read", "cache_write", "reasoning")})
        result = TurnResult(more.final_text or result.final_text, more.stop_reason, result.iterations + more.iterations,
                            result.tool_calls_count + more.tool_calls_count, usage, error=more.error)
    if callable(getattr(getattr(agent, "subagents", None), "cancel_all", None)):
        agent.subagents.cancel_all(by="axon")         # the run failed or hit a limit: nobody is left to read them
        _wait_for_subagents(agent)
    return result


def _print_turn(agent: Any, prompt: str, fmt: str, renderer: Any = None, plain: bool = False,
                typed_text: str | None = None) -> int:
    _journal("prompt", {"text": prompt, "source": "print", "format": fmt}, agent=agent)
    agent._print_format = fmt
    if plain:
        agent._model_written_prompt = True
    else:
        prompt = expand_file_mentions(expand_agent_mentions(prompt, agent.settings.workspace), agent.settings.workspace,
                                      warn_secrets=_warn_secret_in_mention)
    t0 = time.time()
    answer_only = fmt == "text" and renderer is None
    try:
        with contextlib.redirect_stdout(sys.stderr) if answer_only else contextlib.nullcontext():
            result = _answer_subagents(agent, agent.run_turn(prompt, **_typed(typed_text)))
    except KeyboardInterrupt:
        if callable(getattr(getattr(agent, "subagents", None), "cancel_all", None)):
            agent.subagents.cancel_all()
            _wait_for_subagents(agent)
        sys.stderr.write("\n")
        return _print_error(fmt, "interrupted", 130, "interrupted")
    elapsed = time.time() - t0
    try:
        agent._last_print_stop = result.stop_reason
    except Exception:
        pass

    if fmt in ("json", "stream-json"):
        payload = _result_payload(agent, result, elapsed)
        if fmt == "json":
            print(json.dumps(payload, indent=2, default=str))
        else:
            _StreamJsonEmitter().emit(payload)
    elif renderer is not None:
        shown = render_turn_footer(renderer, agent, result, elapsed)
        if result.stop_reason in _FAILED_STOPS and result.final_text and not (shown and sys.stderr.isatty()):
            sys.stderr.write(f"\n{result.final_text}\n")
    else:
        return _write_result(agent, result)
    if fmt not in ("json", "stream-json") and renderer is None:
        _print_verification(result, sys.stderr)        # stderr: piped output stays the answer alone
    return 1 if result.stop_reason in _FAILED_STOPS else 0


def _write_result(agent: Any, result: Any) -> int:
    """An answer-only turn: the answer on stdout, a failure and the verification on stderr."""
    if result.stop_reason in _FAILED_STOPS:       # stdout holds answers only: the error is said once, on stderr
        if result.stop_reason == "declined":
            why = "stopped: an action was declined"
        else:
            from axon.ui.render import error_lines
            why = "\n  ".join(error_lines(_with_way_out(agent, result, str(result.error or result.final_text or "")))) or f"stopped: {result.stop_reason}"
        sys.stderr.write(f"axon: {why}\n")
    elif result.final_text:
        _write_answer(result.final_text)
    _print_verification(result, sys.stderr)
    return 1 if result.stop_reason in _FAILED_STOPS else 0


def _write_command_turns(agent: Any) -> list[int]:
    """``-p`` answer-only: a slash command that runs its own turn has no renderer to show it, so write that answer
    like any other. Returns the exit codes of those turns."""
    run = agent.run_turn
    codes: list[int] = []

    def run_turn(*a: Any, **k: Any) -> Any:
        agent.run_turn = run                      # the turns that read subagent reports are part of this one
        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = _answer_subagents(agent, run(*a, **k))
        finally:
            agent.run_turn = run_turn
        codes.append(_write_result(agent, result))
        return result

    agent.run_turn = run_turn
    return codes


# ─── REPL ──────────────────────────────────────────────────────────────────

def _print_banner(agent: Any, renderer: Any, clear: bool = False) -> None:
    import axon
    if clear and sys.stdin.isatty() and sys.stdout.isatty():
        from axon.ui.theme import term_height
        # a fresh screen without erasing the scrollback (what was shown stays reachable by scrolling up)
        sys.stdout.write("\n" * max(1, term_height()) + "\033[H\033[2J")
        sys.stdout.flush()
    renderer.print_banner(
        version=getattr(axon, "__version__", ""),
        model=agent.settings.model,
        effort=agent.settings.effort,
        workspace=str(agent.settings.workspace),
        mode=agent.settings.mode,
        base_url=agent.settings.base_url,
    )


def _title(agent: Any) -> str:
    title = getattr(agent, "session_title", None)
    return str((title() if callable(title) else title) or "")


def _open_session_switcher(agent: Any, renderer: Any) -> str | None:
    """Run the session dashboard. Returns a prompt to run in a new session, if any."""
    from axon.ui.switcher import run_session_dashboard
    from axon.ui.theme import MINT, ROSE, RST
    from axon.session.interactive import forget_deleted_chat
    before = agent.session.active_session_id
    selected = run_session_dashboard(agent)
    gone = forget_deleted_chat(agent, before)
    if not selected and not gone:
        return None                 # nothing changed: the screen that the list covered comes back by itself
    _print_banner(agent, renderer, clear=True)
    if not selected:
        return None
    if selected.startswith("__NEW_SESSION__:"):
        prompt_buf = selected.split(":", 1)[1].strip()
        new_id = agent.reset_for_new_session()
        if not prompt_buf:
            _say(f"  {MINT}Started fresh session ({new_id}){RST}\n")
        return prompt_buf or None
    try:
        agent.session.open(selected)
        agent._titled, agent._title = None, None
        if callable(getattr(agent, "_bind_checkpoints", None)):
            agent._bind_checkpoints()
        _stop_leftovers(agent, lambda text: _say(f"  {text}"))
        agent.conversation = agent.session.load(selected)
        agent.conversation.repair()
        if _session_in_use(agent, print) is None:
            agent.reset_for_new_session()
            return None
        selected = agent.session.active_session_id        # a fork has a new id
        agent.ledger = agent.session.load_ledger(selected, agent.settings.model)
        from axon.session.store import restore_retry_state
        restore_retry_state(agent, selected)
        from axon.commands.workspace_cmds import restore_cron_jobs
        restore_cron_jobs(agent, selected)
        from axon.agent.subagent import sync_subagents_for_session
        sync_subagents_for_session(agent)
        _journal("resume", {"session": selected, "via": "switcher", "messages": len(agent.conversation.messages)}, agent=agent)
        from axon.session.interactive import render_restored_conversation
        render_restored_conversation(agent.conversation, selected, ledger=agent.ledger, path=_session_file(agent, selected), title=_title(agent))
    except Exception as e:
        _say(f"\n  {ROSE}Failed to switch session: {e}{RST}\n")
    return None


def _say(text: str) -> None:
    """Print a message; a row wider than the window breaks at a space, under its own text."""
    from axon.commands.common import folded_output
    with folded_output():
        print(text)


def _quick_memory(agent: Any, line: str) -> None:
    """`# note` saves a project memory; `#global note` (or `#~ note`) a user memory; `#local note` a private one (AXON.local.md)."""
    from axon.agent.memory import MemoryStore
    from axon.features.memory_history import writing_as
    from axon.session.guide import chat_id
    from axon.ui.theme import MINT, ROSE, RST, SLATE
    body = line[1:]
    scope = "project"
    if body.startswith("~"):
        scope, body = "global", body[1:]
    elif body.lower().startswith(("user ", "global ")):
        scope, body = "global", body.split(" ", 1)[1]
    elif body.lower().startswith(("local ", "~l ")):          # personal note for this project: AXON.local.md, git-ignored
        text = body.split(" ", 1)[1].strip()
        try:
            from axon.features import memory_hub
            with writing_as("user (# quick-add)", chat_id(agent)):
                res = memory_hub.append_line(agent.settings.workspace, "local", text)
        except Exception as e:
            _say(f"  {ROSE}Could not save memory: {e}{RST}\n")
            return
        _journal("memory", {"scope": "local", "text": text}, agent=agent)
        _say(f"  {MINT}Saved local memory:{RST} {text[:80]} {SLATE}(AXON.local.md, private" + (", added to .gitignore" if res.get("gitignored") else "") + f"){RST}\n")
        getattr(agent, "reload_memory", lambda: None)()
        return
    try:
        with writing_as("user (# quick-add)", chat_id(agent)):
            item = MemoryStore(agent.settings.workspace).add(body, scope=scope)
    except Exception as e:
        _journal("memory", {"scope": scope, "text": body.strip(), "success": False, "error": str(e)}, agent=agent)
        _say(f"  {ROSE}Could not save memory: {e}{RST}\n")
        return
    _journal("memory", {"scope": scope, "text": body.strip(), "id": getattr(item, "id", ""),
                        "title": getattr(item, "title", "")}, agent=agent)
    where = "~/.axon/memory" if scope == "global" else ".axon/memory"
    _say(f"  {MINT}Saved {'user' if scope == 'global' else 'project'} memory:{RST} {item.title} {SLATE}({where}/{item.id}.md){RST}\n")
    getattr(agent, "reload_memory", lambda: None)()     # the next turn's system prompt carries it


def _with_way_out(agent: Any, res: Any, error: str) -> str:
    """*error*; when the local model server is not running and another provider has a key, with the exact line that
    switches to that one."""
    from axon.providers.transport import is_local_url
    if res.stop_reason != "error" or not error.startswith("Cannot connect to") \
            or not is_local_url(str(agent.settings.base_url or "")):
        return error
    from axon.features.onboarding import detect_env_keys
    from axon.providers.catalog import get_preset_by_id
    preset = next((p for pid in detect_env_keys() if pid != agent.settings.provider and (p := get_preset_by_id(pid))), None)
    if preset is None:
        return error
    how = (f"`axon --provider {preset.id} --model {preset.default_model} ...`" if getattr(agent, "_print_format", "")
           else f"`/provider {preset.id}`, then /retry")
    error = re.sub(r", or run `/provider` to switch to cloud|\n[^\n]*Or switch back to cloud AI[^\n]*", "", error)
    number = "2. " if "1. " in error else ""
    return f"{error}\n     {number}Or use {preset.name}, which has a key here: {how}"


def render_turn_footer(renderer: Any, agent: Any, res: Any, elapsed: float) -> bool:
    """Turn footer that never claims success for a failed turn. The renderer shows the ✗ line and
    the error (stop_reason/error keywords); a duck-typed renderer without them gets a ✗ line here.
    Returns True when the failure detail was shown."""
    import inspect
    if renderer is None:
        return False
    kwargs: dict[str, Any] = dict(tool_count=res.tool_calls_count, usage=res.usage, cost=float(agent.get_combined_cost()),
                                  elapsed=elapsed, llm_calls=res.iterations)
    if res.stop_reason not in _FAILED_STOPS:
        renderer.turn_footer(**kwargs)
        _print_verification(res)
        return False
    from axon.ui.render import footer_error
    error = _with_way_out(agent, res, footer_error(res.stop_reason, res.error, res.final_text))
    if getattr(agent, "budget_pause", None) is not None:
        error = ""            # the paused-budget line was already shown once (BudgetEvent); not again under the footer
    try:
        params = inspect.signature(renderer.turn_footer).parameters
    except (TypeError, ValueError, AttributeError):
        params = {}
    if "stop_reason" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        renderer.turn_footer(**kwargs, stop_reason=res.stop_reason, error=error)
        _print_verification(res)
        return True
    try:
        spinner = getattr(renderer, "spinner", None)
        if spinner is not None:
            spinner.stop()
    except Exception:
        pass
    from axon.ui.theme import ROSE, RST, SLATE
    detail = " ".join(error.split())[:160]
    _say(f"  {ROSE}✗ Failed{RST} {SLATE}· {elapsed:.1f}s · {_plural(res.iterations, 'LLM call')} · "
          f"{_plural(res.tool_calls_count, 'tool call')}{(' · ' + detail) if detail else ''}{RST}\n")
    _print_verification(res)
    return True


def _print_verification(res: Any, out: Any = None) -> None:
    """The turn's one line about what checked its changes (agent/evidence.py); nothing for a turn without changes."""
    from axon.agent.evidence import line_text
    from axon.ui.theme import MUTED, RST
    text = line_text(getattr(res, "verification", None))
    if text:
        if out is None and res.verification.get("state") == "unchecked":
            text = f"{text.rstrip('.')} · /verify runs the checks"
        if out is None:
            _say(f"  {MUTED}{text}{RST}\n")
        else:
            print(f"  {MUTED}{text}{RST}\n", file=out)


def _turn_seconds(agent: Any, fallback: float) -> float:
    """The time the turn saved in its record, so a redraw prints the same figure."""
    saved = getattr(agent, "_turn_seconds", None)
    return saved if isinstance(saved, float) else fallback


def show_suggestions(agent: Any, res: Any) -> str:
    """After the footer: one dim 'Next: ...' line from features.suggest (settings.suggestions)."""
    if not getattr(agent.settings, "suggestions", True):
        return ""
    try:
        from axon.features.suggest import render_suggestions, suggest_next
        line = render_suggestions(suggest_next(agent, res))
    except Exception:
        return ""
    if line:
        print(line)
    return line or ""


def _use_turn_thread(agent: Any) -> bool:
    if not callable(getattr(agent, "run_turn_threaded", None)):
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def _interrupted_result(agent: Any) -> Any:
    """A TurnResult for a turn that Esc stopped outside a model call (a tool, a hook, a back-off):
    what it did so far, taken from the turn's trace."""
    from axon.agent.loop import INTERRUPTED_NOTE, TurnResult
    from axon.providers.base import Usage
    traces = getattr(agent, "traces", None) or []
    trace = traces[-1] if traces else None
    usage = Usage(input=int(getattr(trace, "input_tokens", 0) or 0),
                  output=int(getattr(trace, "output_tokens", 0) or 0),
                  cache_read=int(getattr(trace, "cache_read_tokens", 0) or 0),
                  cache_write=int(getattr(trace, "cache_write_tokens", 0) or 0))
    from axon.agent.evidence import ledger, summary
    return TurnResult(final_text=INTERRUPTED_NOTE, stop_reason="interrupted", verification=summary(ledger(agent)),
                      iterations=int(getattr(trace, "llm_calls", 0) or 0),
                      tool_calls_count=int(getattr(trace, "tool_calls", 0) or 0), usage=usage)


def _report_interrupted_turn(agent: Any, renderer: Any, elapsed: float) -> None:
    """Close a turn stopped by Esc like any stopped turn: the ✗ Interrupted line and the usage so far."""
    from axon.ui.theme import RST, TEAL
    try:
        shown = render_turn_footer(renderer, agent, _interrupted_result(agent), _turn_seconds(agent, elapsed))
    except Exception:
        shown = False
    if not shown:
        print(f"\n\n  {TEAL}Stopped by user.{RST}\n")


def _typed(text: str | None) -> dict[str, Any]:
    """run_turn's arguments for words a person typed. Empty for a prompt that code, a file or a schedule wrote."""
    return {"typed_text": text, "origin": "user"} if text else {}


class PromptGate:
    """The terminal prompt and the background subagents share one screen. While the prompt is up it owns the screen:
    what subagents print is held until it steps aside, and a question of theirs is asked by the prompt's own thread.
    A report wakes the lead here, without taking the line the user is typing."""

    DRAFT_PAUSE_S = 1.5         # a draft that changed less than this ago is being typed: wait before stepping in

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.open = False               # the prompt is up (or about to be)
        self._asking = False            # a worker thread has a question on the screen
        self._lock = threading.Lock()

    # the prompt's side (main thread)
    def __enter__(self) -> PromptGate:
        self.open = True
        try:
            while self._asking:         # a subagent's question from during the turn is still on the screen
                time.sleep(0.05)
        except KeyboardInterrupt:
            self.open = False
            raise
        # A turn in the background prints nothing itself (its events go to its log), so there is nothing to hold.
        self.agent._held_events = None if getattr(self.agent, "_active_bg", None) is not None else []
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.open = False
        held, self.agent._held_events = self.agent._held_events or [], None
        while held:
            self.agent._deliver(held.pop(0), held=True)

    # the subagents' side (their threads)
    def ask(self, question: Any) -> tuple[bool, str]:
        """(True, the answer) when the prompt's thread asked it; (False, "") when a turn has the screen: the caller
        asks as usual and says so with ``answered`` when it is done."""
        from axon.agent.subagent import SCREEN_GATE
        from axon.ui.repl_inbox import INBOX
        req, state = None, {"taken": False, "withdrawn": False}

        def run(_ctx: Any) -> str:
            with self._lock:
                if state["withdrawn"]:
                    return "deny"           # the caller already asked it another way and ignores this
                state["taken"] = True
            return question()

        while True:
            if req is None and self.open and not SCREEN_GATE.attached():
                req = INBOX.post(run)
            if req is not None and req.done.wait(0.1):
                return True, req.result if req.error is None and req.result else "deny"
            if req is None:
                time.sleep(0.05)
            with self._lock:
                turn = getattr(self.agent, "busy", False) or getattr(self.agent, "_turn_on_main", False) or not INBOX.active
                if not state["taken"] and (SCREEN_GATE.attached() or (turn and not self.open)):
                    state["withdrawn"] = True
                    self._asking = True
                    return False, ""

    def answered(self) -> None:
        self._asking = False

    def wait_for_turn(self, turn: Any) -> None:
        """Until the background turn *turn* is over; then its answer is shown without waiting for a key."""
        turn.thread.join()
        if self.open and self.agent._held_events is None:
            self.agent._held_events = []        # events reach the screen again: the prompt owns it
        while not turn.reported:
            self.wake(lambda: not turn.reported)
            time.sleep(0.2)

    def wake(self, waiting: Callable[[], bool] | None = None) -> None:
        """A report waits. Bring the prompt back to the main loop, which gives it to the lead."""
        from axon.ui import input as prompt
        from axon.ui.repl_inbox import INBOX
        waiting = waiting or self.agent.message_queue.has_agent_items
        last, since = None, time.monotonic()
        while self.open and waiting():
            draft = getattr(prompt._ACTIVE_EDITOR, "buf", "")
            if draft != last:
                last, since = draft, time.monotonic()
            if not draft or time.monotonic() - since >= self.DRAFT_PAUSE_S:
                if not INBOX.has_pending():
                    INBOX.post(lambda _ctx: None)
                return
            time.sleep(0.2)


def _carry_draft(listener: Any) -> None:
    """What the user was typing when a turn started by itself goes on in the prompt under that turn, not after it."""
    from axon.ui import input as prompt
    draft = prompt._RESIZE_DRAFT
    if draft is None or not hasattr(listener, "_ed") or not sys.stdin.isatty():
        return
    prompt._RESIZE_DRAFT = None
    listener._ed.set_text(draft[0], draft[1])
    listener._ed.pastes = dict(draft[2])


def _run_agent_turn(agent: Any, renderer: Any, turn_input: str, label: str, typed_text: str | None = None) -> None:
    from axon.ui.theme import CYAN, ROSE, RST, SLATE
    try:
        from axon.ui.in_flight import InFlightInputListener
        listener: Any = InFlightInputListener(agent)
    except Exception:
        import contextlib
        listener = contextlib.nullcontext()
    _carry_draft(listener)
    t0 = time.time()
    agent._turn_seconds = None
    try:
        with listener:
            agent.message_queue.turn_due = True                 # until the prompt is in the transcript
            if _use_turn_thread(agent):
                res = agent.run_turn_threaded(turn_input, **_typed(typed_text))
            else:
                res = agent.run_turn(turn_input, **_typed(typed_text))
    except KeyboardInterrupt:
        _report_interrupted_turn(agent, renderer, time.time() - t0)
        return
    except AxonError as e:
        _journal("error", {"where": label, "error": str(e), "prompt": turn_input[:500]}, agent=agent)
        _say(f"\n  {ROSE}Error: {e}{RST}\n")
        return
    except Exception as e:
        _journal("error", {"where": label, "error": f"{type(e).__name__}: {e}", "prompt": turn_input[:500]}, agent=agent)
        _say(f"\n  {ROSE}Error during execution: {type(e).__name__}: {e}{RST}\n")
        return
    if res is None:  # moved to the background with Ctrl+B
        agent.message_queue.turn_due = False
        bg = getattr(agent, "_active_bg", None)
        tag = getattr(bg, "id", "background")
        from axon.ui.theme import layout_width, wrap_ansi
        if callable(getattr(renderer, "detach_turn", None)):
            renderer.detach_turn()
        text = (f"{CYAN}⇢ Turn moved to the background ({tag}).{RST} {SLATE}Messages you send now wait until it finishes; "
                f"its answer appears here. /tasks shows progress.{RST}")
        print("\n" + "\n".join(f"  {row}" for row in wrap_ansi(text, max(20, layout_width(4)))) + "\n")
        gate = getattr(agent, "prompt_gate", None)
        if gate is not None and bg is not None:
            threading.Thread(target=gate.wait_for_turn, args=(bg,), name="axon-bg-wake", daemon=True).start()
        return
    elapsed = _turn_seconds(agent, time.time() - t0)
    tot_cost = float(agent.get_combined_cost())
    try:   # one tip row after the turn: the most useful next step if there is one, else a usage tip
        from axon.features.suggest import next_step_tip
        renderer.pending_tip = "" if res.stop_reason in ("declined", "error") else next_step_tip(agent, res)   # the footer already says /retry
    except Exception:
        pass
    if not render_turn_footer(renderer, agent, res, elapsed) and res.stop_reason == "error" and res.final_text:
        _say(f"\n  {ROSE}{res.final_text}{RST}\n")
    try:
        from axon.features.tips import tip_engine
        tip_engine(agent).observe_turn(agent, res)
    except Exception:
        pass
    try:
        from axon.ui.notify import notify_event
        failed = getattr(res, "stop_reason", "") in ("error", "blocked", "budget_exceeded", "max_iterations", "loop")
        if failed:
            notify_event("turn_failed", f"{label} stopped ({getattr(res, 'stop_reason', '')})",   # the reason word only: never the model's text
                         settings=agent.settings, elapsed=elapsed)
        else:
            from axon.ui import render as _render
            spent = f" · ${tot_cost:.4f}" if _render.USAGE_SUMMARY else ""
            notify_event("turn_complete", f"{label} finished ({elapsed:.1f}s{spent})",
                         settings=agent.settings, elapsed=elapsed)
    except Exception:
        pass
    agent.notify(f"{label} finished", "turn_complete", desktop=False)   # hook only; desktop handled above


def _say_goodbye(agent: Any, word: str = "Goodbye!") -> None:
    """The last line of a session. The total cost is named only when ``usage_summary`` asks for it."""
    from axon.ui import render
    from axon.ui.theme import GOLD, RST, TEAL
    cost = f" Total cost: {GOLD}${agent.get_combined_cost():.5f}" if render.USAGE_SUMMARY else ""
    lead = "\n" * (len(word) - len(word.lstrip("\n")) + 1)
    print(f"{lead}  {TEAL}{word.lstrip()}{cost}{RST}\n")


_MODE_SAYS = {
    "bypass": "Axon runs commands and changes files without asking first",
    "default": "Axon asks before it changes files or runs commands",
    "acceptEdits": "Axon edits files without asking and asks before other commands",
    "plan": "Axon only reads and plans until you approve the plan",
    "auto": "a safety check decides which calls run without asking",
    "dontAsk": "Axon runs what your rules allow and refuses the rest",
}


def _first_run_mode_notice(agent: Any) -> None:
    """Once, the first time the terminal opens: which permission mode it starts in and how to change it, and (in full
    screen) what the mouse does."""
    from axon import storage
    from axon.ui import fullscreen
    from axon.ui.theme import RST, SLATE, WHITE, shorten_path, term_width
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    marker = storage.state_path("mode-notice-shown")
    if marker.exists():
        return
    mode = agent.settings.mode
    import textwrap
    other = "bypass" if mode == "default" else "default"
    lines = [(WHITE, f"Permission mode {mode}: {_MODE_SAYS.get(mode, '')}."),
             (SLATE, f"Shift+Tab changes it for now, mode = \"{other}\" in "
                     f"{shorten_path(str(storage.axon_home() / 'config.toml'), 200)} for good.")]
    if fullscreen.active() is not None:
        lines.append((SLATE, "Click a step to open it, scroll with the wheel, drag to copy. /fullscreen off goes back to plain scrolling."))
    for colour, text in lines:
        for row in textwrap.wrap(text, max(30, term_width() - 4), break_on_hyphens=False, break_long_words=False):
            print(f"  {colour}{row}{RST}")
    print()
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass        # a read-only home: it is said again next time


def report_background(agent: Any, renderer: Any) -> int:
    """Print the outcome of background turns that finished since the last prompt."""
    from axon.ui.render import STOP_LABELS, error_lines
    from axon.ui.theme import CYAN, ROSE, RST, SLATE
    shown = 0
    for rec in list(getattr(agent, "background_tasks", {}).values()):
        if not getattr(rec, "done", False) or getattr(rec, "reported", True):
            continue
        rec.reported = True
        shown += 1
        res = rec.result
        reason = str(getattr(res, "stop_reason", "") or "")
        failed = rec.status != "completed" or reason in _FAILED_STOPS
        status = STOP_LABELS.get(reason or rec.status, "failed").lower() if failed else "completed"
        color = ROSE if failed else CYAN
        print(f"\n  {color}⇠ Background turn {rec.id} {status}{RST} {SLATE}({rec.elapsed_s:.1f}s) · "
              f"{_one_line(rec.prompt, 70)}{RST}")
        if res is not None and reason == "error":
            why = _with_way_out(agent, res, str(res.error or res.final_text or ""))
            print("\n".join(f"  {ROSE}{line}{RST}" for line in error_lines(why)) + f"\n  {SLATE}/retry sends it again{RST}\n")
        elif res is not None and getattr(res, "final_text", ""):
            try:
                from axon.ui.markdown import format_markdown  # type: ignore[attr-defined]
                print(format_markdown(res.final_text))
            except Exception:
                print(res.final_text)
            print()
        elif rec.error:
            _say(f"  {ROSE}{rec.error}{RST}\n")
    return shown


_BUSY_BLOCKED = ("/clear", "/new", "/reset", "/compact", "/resume", "/rewind", "/branch", "/fork", "/model", "/provider", "/exit", "/quit")


def process_line(agent: Any, renderer: Any, line: str, from_queue: bool = False, plain: bool = False,
                 typed_text: str | None = None) -> bool:
    """Handle one REPL input line. Returns False when the session should end.

    *typed_text*: for a queued line, the words a person typed (None: code queued it). A line from the prompt is typed.

    *plain*: the text was not typed by the person (a scheduled prompt the model wrote, a loop.md from the repository).
    It goes to the model as it is: no shell, command, memory or @file handling, each of which would skip the
    permission check that a tool call gets."""
    from axon.commands.builtin import dispatch_command
    from axon.ui.theme import CYAN, RST, SLATE, WHITE

    line = line.strip()
    if not line or line in _ESCAPE_FRAGMENTS:
        return True

    if line == "__TRACE_CYCLE__":
        cycle = getattr(renderer, "cycle_trace_level", None)
        if callable(cycle):
            level = cycle()
            try:
                agent.settings = agent.settings.model_copy(update={"trace_level": level})
            except Exception:
                pass
            from axon.config import TRACE_LEVEL_SAYS
            _say(f"  {SLATE}Trace level {WHITE}{level}{RST}{SLATE}: {TRACE_LEVEL_SAYS.get(level, '')} (alt+l for the next level){RST}")
        return True
    if line == "__REWIND__":
        line = "/rewind"

    if not from_queue and (line == "__SWITCH_SESSION__" or line.lower() in ("/sessions", "/dashboard", "/switcher", "/chats")):
        new_prompt = _open_session_switcher(agent, renderer)
        if not new_prompt:
            return True
        line = new_prompt

    if plain:
        _journal("prompt", {"text": line, "source": "agent" if agent.__dict__.get("_turn_origin") == "agent" else "scheduled"}, agent=agent)
        agent._model_written_prompt = True          # image paths in it are not attachments either
        _run_agent_turn(agent, renderer, line, "Queued prompt")
        agent.__dict__.pop("_model_written_prompt", None)    # a hook blocked it before the turn read the flag
        agent.__dict__.pop("_turn_origin", None)
        return True

    if line.startswith("!"):
        _shell_into_context(agent, renderer, line[1:])
        return True

    if line.startswith("#") and "\n" not in line and len(line) > 1 and not line.startswith("#!"):
        _quick_memory(agent, line)
        return True

    if getattr(agent, "busy", False) and not from_queue:
        head = line.split(maxsplit=1)[0].lower() if line.startswith("/") else ""
        if not line.startswith("/") or head in _BUSY_BLOCKED:
            if head in ("/exit", "/quit"):
                _say(f"  {SLATE}A background turn is still running; press Ctrl+C twice to quit anyway.{RST}\n")
                return True
            item = agent.message_queue.push(line)
            item.typed_text = line
            _say(f"  {CYAN}Queued #{item.id}: it runs when the background turn finishes.{RST}\n")
            return True

    if line.startswith("/"):
        cmd_res = dispatch_command(line, agent)
        if cmd_res is not None:
            if cmd_res.should_exit:
                _say_goodbye(agent)
                return False
            return True

    return _run_line(agent, renderer, line, from_queue, typed_text)


def _run_line(agent: Any, renderer: Any, line: str, from_queue: bool, typed_text: str | None) -> bool:
    """Send *line* to the model as a message: no shell, command or memory handling."""
    from axon.ui.theme import CYAN, GOLD, MINT, RST, SLATE, WHITE, BOLD

    # Split ";;" follow-ups off the typed text first: a mentioned file's content may contain ";;" itself.
    follow_ups: list[str] = []
    if not from_queue and ";;" in line and not line.startswith("/"):
        parts = [p.strip() for p in line.split(";;") if p.strip()]
        if len(parts) > 1:
            line, follow_ups = parts[0], parts[1:]

    typed = typed_text if from_queue else line         # before the content of mentioned files becomes part of it
    _journal("prompt", {"text": line, "source": "queue" if from_queue else "typed"}, agent=agent)
    line = expand_file_mentions(expand_agent_mentions(line, agent.settings.workspace), agent.settings.workspace,
                                warn_secrets=_warn_secret_in_mention)

    if follow_ups:
        for extra in follow_ups:
            agent.message_queue.push(extra).typed_text = extra
        n = len(follow_ups)
        print(f"\n  {MINT}Queued {n} follow-up question{'s' if n > 1 else ''} (in queue: {len(agent.message_queue)}){RST}\n")

    try:
        from axon.agent.attachments import expand_file_chips
        from axon.agent.images import compact_image_paths
        line, attachments = compact_image_paths(expand_file_chips(line))
    except Exception:
        attachments = []
    if attachments:
        print(f"  {CYAN}Attached image{'s' if len(attachments) != 1 else ''} ({len(attachments)}):{RST}")
        for att in attachments:
            dim_str = f" · {att.width}x{att.height}" if att.width and att.height else ""
            print(f"    {GOLD}{att.label}{RST} {WHITE}{BOLD}{Path(att.original_path).name}{RST} {SLATE}({att.size_bytes / 1024:.1f} KB{dim_str}){RST}")
        print()

    _run_agent_turn(agent, renderer, line, "Queued prompt" if from_queue else "Turn", typed)
    return True


def drain_queue(agent: Any, renderer: Any) -> bool:
    """Process queued prompts in order. Returns False if a queued command ended the session."""
    from axon.ui.theme import CYAN, RST
    from axon.agent.state import queued_turn_text
    from axon.ui.render import print_notices
    while not getattr(agent, "busy", False) and (items := agent.message_queue.pop_turn()):
        nxt = items[0]
        if nxt.origin in ("agent", "system"):
            print_notices(items)
            try:
                process_line(agent, renderer, queued_turn_text(agent, items), from_queue=True, plain=True)
            except KeyboardInterrupt:
                print("\n  Stopped.\n")
                return True
            continue
        if not nxt.text.strip() or nxt.text.strip() in _ESCAPE_FRAGMENTS:
            continue
        remaining = len(agent.message_queue)
        rem_str = f" · {remaining} remaining" if remaining else ""
        try:
            from axon.ui.input import RESTORED_PROMPT_ROWS, format_user_prompt_banner
            banner = format_user_prompt_banner(nxt.echo or nxt.text, max_rows=RESTORED_PROMPT_ROWS)
        except Exception:
            banner = nxt.text
        print(f"\n  {CYAN}[Queued #{nxt.id}{rem_str}]{RST}\n{banner}\n")
        from axon.commands.workspace_cmds import after_queued_run, before_queued_run
        before_queued_run(agent, nxt.id)
        try:
            words = getattr(nxt, "typed_text", None)            # set only when a person typed the queued line
            if nxt.remote:                                      # from the web page or a phone: a message, whatever it starts with
                _run_line(agent, renderer, nxt.text.strip(), True, words)
            elif not process_line(agent, renderer, nxt.text, from_queue=True, plain=getattr(nxt, "plain", False),
                                **({"typed_text": words} if words else {})):
                return False
        except KeyboardInterrupt:
            print("\n  Stopped queued prompt.\n")
            return True
        finally:
            held = agent.message_queue.hold_unrecorded()
            agent.message_queue.commit()          # a queued command writes nothing that would commit it
            after_queued_run(agent, nxt.id)
            if held:
                _say("  Your queued message was not sent and is still waiting. /q send sends it, /q drop removes it.\n")
        if held:
            break
    return True


def _start_screen_log(agent: Any) -> Any:
    """Record everything shown in this REPL to ~/.axon/projects/<project>/sessions/<session>/screen.log."""
    if not sys.stdout.isatty():
        return None
    try:
        from axon.storage import session_file
        from axon.ui.screen_log import ScreenLog, click_expand_enabled
        from axon.session.crypto import passphrase
        # the screen copy cannot be encrypted as it is written, so a passphrase turns it off
        keep_file = bool(getattr(agent.settings, "screen_log", True)) and not passphrase()
        if not keep_file and not click_expand_enabled(agent.settings):
            return None
        sid = str(getattr(agent.session, "active_session_id", "") or "session")
        path = session_file(Path(agent.settings.workspace), sid, "screen.log")
        # without a file it still tracks which transcript entry each row shows (click-to-expand)
        log = ScreenLog(sys.stdout, path if keep_file else None)
        log.mark(f"Axon · {agent.settings.workspace} · session {sid}")
        sys.stdout = log  # type: ignore[assignment]
        return log
    except Exception:
        return None


def _stop_screen_log(log: Any) -> None:
    if log is None:
        return
    try:
        if sys.stdout is log:
            sys.stdout = log._real
        log.close()
    except Exception:
        pass


def _redraw_for_new_size(agent: Any, renderer: Any, log: Any = None, note: str = "") -> None:
    """The window changed width: the terminal has re-wrapped everything already printed into ragged rows.
    Clear the screen and draw the banner and the conversation again at the new width."""
    from axon.ui import fullscreen
    if fullscreen.active():
        fullscreen.redraw(agent, note)
        return
    from axon.ui.render import format_conversation_replay
    from axon.ui.theme import RST, SLATE, term_width
    if log is not None:
        log.pause()                   # the screen log already has all of it
    try:
        # Never erase the scrollback: push what is on screen up into it (like `clear -x`), then draw the
        # conversation again below, so scrolling up still reaches the very first messages.
        from axon.ui.theme import term_height
        sys.stdout.write("\n" * max(1, term_height()) + "\033[H\033[2J")
        _print_banner(agent, renderer)
        msgs = list(getattr(agent.conversation, "messages", []) or [])
        path = _session_file(agent, agent.session.active_session_id)
        if msgs or path:
            from axon.ui.theme import layout_width
            width = max(30, layout_width(4))
            tags: list[Any] = []
            rows: list[str] = []
            if path:   # the full record: earlier turns keep their thinking, tool calls and outputs
                try:
                    from axon.ui.history_view import format_session_history
                    from axon.ui.render import get_transcript
                    tool_tags = {e.id: e.uid for e in get_transcript() if e.kind == "tool" and e.id}
                    rows = format_session_history(path, registry=getattr(agent, "registry", None), width=width,
                                                  row_tags=tags, tool_tags=tool_tags,
                                                  trace_level=getattr(renderer, "trace_level", "normal"))
                except Exception:
                    rows, tags = [], []
            if not rows:
                tags = []
                rows = format_conversation_replay(msgs, registry=getattr(agent, "registry", None), width=width, tag="",
                                                  row_tags=tags, detail=max(1, getattr(renderer, "level", 1)))
            try:
                from axon.ui.screen_log import set_tag
            except ImportError:
                set_tag = None
            for row, uid in zip(rows, tags or [None] * len(rows)):
                if set_tag is not None:
                    set_tag(uid)        # tool blocks stay clickable after the redraw
                sys.stdout.write(row + "\n")
            if set_tag is not None:
                set_tag(None)
            why = note or f"Redrawn for the new window width ({term_width()} columns)"
            import textwrap
            text = f"{why} · earlier output is still above in your scrollback · Ctrl+O opens the full transcript"
            for row in textwrap.wrap(text, max(20, term_width() - 4)):
                print(f"  {SLATE}{row}{RST}")
            print()
        sys.stdout.flush()
    finally:
        if log is not None:
            log.resume()


def run_repl(agent: Any, renderer: Any) -> int:
    """Interactive terminal REPL (everything shown is also kept in the project's screen log)."""
    from axon.ui import fullscreen
    if fullscreen.wanted(agent.settings):
        fullscreen.start(agent)
    log = _start_screen_log(agent)
    from axon.ui.repl_inbox import INBOX
    if sys.stdin.isatty() and sys.stdout.isatty():
        INBOX.activate(str(getattr(agent.session, "active_session_id", "") or ""))
    try:
        return _run_repl(agent, renderer, log)
    finally:
        INBOX.deactivate()
        _stop_screen_log(log)
        fullscreen.stop()


def _serve_page_requests(agent: Any, renderer: Any, log: Any) -> bool:
    """Do what the web page asked of this terminal, on this thread, which owns the screen.
    Returns False if a queued prompt that followed ended the session."""
    from axon.ui.repl_inbox import INBOX, ReplContext
    from axon.ui.theme import RST, TEAL
    if not INBOX.has_pending():
        return True
    ctx = ReplContext(agent, lambda text, typed_text=None, origin="": _run_agent_turn(
                          agent, renderer, text, "Turn", typed_text if origin == "user" else None),
                      lambda: _redraw_for_new_size(agent, renderer, log, note="Chat opened from the web page"))
    try:
        INBOX.run_pending(ctx)
    except KeyboardInterrupt:
        print(f"\n\n  {TEAL}Stopped by user.{RST}\n")
    INBOX.note_session(str(agent.session.active_session_id or ""))
    return drain_queue(agent, renderer)


def _run_repl(agent: Any, renderer: Any, log: Any = None) -> int:
    from axon.ui.input import read_input
    from axon.ui.theme import RST, SLATE, TEAL

    if sys.stdin.isatty() and sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[H\n")
        sys.stdout.flush()
        if hasattr(agent, "suggestions"):
            agent.suggestions.live = True    # only a real terminal shows next-prompt ghost text
    _print_banner(agent, renderer)
    _first_run_mode_notice(agent)
    from axon.ui import fullscreen
    if (screen := fullscreen.active()) is not None:      # --resume: the conversation belongs in the window's timeline
        screen.show_history(agent.conversation, path=_session_file(agent, agent.session.active_session_id))
    elif (note := agent.__dict__.pop("_resumed_note", None)) is not None and agent.conversation.messages:
        from axon.session.interactive import render_restored_conversation
        render_restored_conversation(agent.conversation, agent.session.active_session_id, ledger=agent.ledger,
                                     path=_session_file(agent, agent.session.active_session_id), title=_title(agent))
        if note:
            _say(f"  {SLATE}{note}{RST}\n")
    try:
        from axon.agent.subagent import sync_subagents_for_session
        sync_subagents_for_session(agent)
    except Exception:
        pass

    try:
        from axon.commands.schedule_cmds import start_in_terminal
        start_in_terminal(agent)         # scheduled tasks run while this terminal is open
    except Exception:
        pass
    agent.fires_scheduled_tasks = True   # the prompt below wakes for prompts that CronCreate jobs queue
    agent.decline_ends_turn = True       # a person is answering: a plain No means stop and wait for them
    gate = PromptGate(agent)
    if sys.stdin.isatty() and sys.stdout.isatty():      # someone is here to talk to while subagents work
        agent.person_present, agent.prompt_gate, agent.on_agent_message = True, gate, gate.wake
    try:
        from axon.commands.workspace_cmds import restore_cron_jobs
        restore_cron_jobs(agent)         # --resume / --continue: the session's tasks come back
    except Exception:
        pass

    from axon.ui.input import RESIZE_REDRAW
    from axon.ui.theme import term_width
    last_interrupt = 0.0
    logged_session = str(getattr(agent.session, "active_session_id", "") or "")
    layout_width = term_width()
    drawn_level = getattr(renderer, "trace_level", "")
    while True:
        if term_width() != layout_width and sys.stdout.isatty():
            layout_width = term_width()   # resized while a turn was running: tidy up before the prompt
            _redraw_for_new_size(agent, renderer, log)
        if (level := getattr(renderer, "trace_level", "")) != drawn_level:       # /trace, alt+l, /config: the chat on screen follows
            drawn_level = level
            if agent.conversation.messages and sys.stdout.isatty():
                from axon.config import TRACE_LEVEL_SAYS
                _redraw_for_new_size(agent, renderer, log, note=f"Trace level {level}: {TRACE_LEVEL_SAYS.get(level, '')}")
        if not _serve_page_requests(agent, renderer, log):
            return 0
        from axon.ui.repl_inbox import INBOX
        INBOX.note_session(str(agent.session.active_session_id or ""))   # /resume or /clear typed here: the page follows
        if log is not None and str(agent.session.active_session_id or "") != logged_session:
            logged_session = str(agent.session.active_session_id or "")
            log.mark(f"session {logged_session}")
        if report_background(agent, renderer) and not getattr(agent, "busy", False):
            if not drain_queue(agent, renderer):
                return 0
        try:
            plan_summary = None
            if agent.todos.items:
                comp, tot, _pct = agent.todos.progress()
                if comp < tot:
                    plan_summary = f"Tasks: {comp}/{tot} done"
            waits = len(agent.message_queue.yours())            # not Axon's own notes to the model
            queue_summary = f"{waits} message{'s' if waits > 1 else ''} waiting" if waits else None
            curr_id = agent.session.active_session_id
            subagent_label = f"Subagent #{curr_id.split('_sub_')[-1]}" if "_sub_" in curr_id else None
            prefill = getattr(agent, "pending_input", None) or ""
            if prefill:
                agent.pending_input = None
            with gate:
                if agent.message_queue.has_agent_items() and not getattr(agent, "busy", False):
                    agent.pending_input = prefill or None
                    res_input = ("", None)      # it came in just before the prompt opened: run it first
                else:
                    if log is not None:
                        log.pause()          # the prompt editor redraws on every key; the submitted text is noted below
                    try:
                        res_input = read_input(
                            initial=prefill,
                            mode=agent.settings.mode,
                            effort=agent.settings.effort,
                            plan_summary=plan_summary,
                            queue_summary=queue_summary,
                            subagent_label=subagent_label,
                            session_id=curr_id,
                        )
                    finally:
                        if log is not None:
                            log.resume()
            line, toggled_mode = res_input[0], res_input[1]
            if line == RESIZE_REDRAW:
                layout_width = term_width()
                from axon.ui.input import take_redraw_note
                _redraw_for_new_size(agent, renderer, log, note=take_redraw_note())
                continue
            if log is not None and (line or "").strip() and not str(line).startswith("__"):
                log.note("\n".join(f"{'›' if i == 0 else ' '} {r}" for i, r in enumerate(str(line).strip().splitlines())))
            if toggled_mode:
                if callable(getattr(agent, "set_mode", None)):
                    agent.set_mode(toggled_mode)
                else:
                    agent.settings = agent.settings.model_copy(update={"mode": toggled_mode})
                    agent.permissions.settings = agent.settings
        except KeyboardInterrupt:
            now = time.time()
            if now - last_interrupt < 1.5:
                _say_goodbye(agent)
                return 0
            last_interrupt = now
            print(f"\n  {SLATE}Press Ctrl+C again to quit (or {_eof_hint()}, /exit){RST}\n")
            continue
        except EOFError:
            _say_goodbye(agent, "\nSession closed.")
            return 0

        line = (line or "").strip()
        if not line:
            # Woken with an empty prompt (/loop, a finished background turn): run what is queued, each
            # prompt echoed with its [Queued #N] banner like any other queued prompt.
            if not getattr(agent, "busy", False) and len(agent.message_queue):
                try:
                    if not drain_queue(agent, renderer):
                        return 0
                except KeyboardInterrupt:
                    print(f"\n\n  {TEAL}Stopped by user.{RST}\n")
            continue

        try:
            if not process_line(agent, renderer, line):
                return 0
            if not drain_queue(agent, renderer):
                return 0
        except KeyboardInterrupt:
            print(f"\n\n  {TEAL}Stopped by user.{RST}\n")
        except Exception as e:
            print(f"\n  Turn error: {type(e).__name__}: {e}\n")


# ─── subcommands ───────────────────────────────────────────────────────────

def _load_settings_lenient(workspace: str | None = None) -> Settings:
    overrides: dict[str, Any] = {"workspace": Path(workspace).resolve() if workspace else None}
    return Settings.load(overrides, require_api_key=False)


def run_mcp_subcommand(args: list[str]) -> int:
    try:
        from axon.mcp.commands import handle_mcp_command
    except (ImportError, AttributeError) as e:
        sys.stderr.write(f"axon: MCP support is unavailable: {e}\n")
        return 1
    if args and args[0] == "serve":  # stdout carries the protocol: no agent, no banners
        from axon.mcp.serve import serve_stdio
        try:
            return serve_stdio(Path.cwd())
        except KeyboardInterrupt:
            return 130
    try:
        settings = _load_settings_lenient()
        agent = build_agent(settings, connect_mcp=False)
    except ConfigError as e:
        sys.stderr.write(f"axon: {e}\n")
        return 2
    try:
        handle_mcp_command(agent, list(args))
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        sys.stderr.write(f"axon mcp: {type(e).__name__}: {e}\n")
        return 1
    return 0


def run_agents_subcommand(args: list[str]) -> int:
    """`axon agents [--json] [--workspace DIR]`: every subagent definition that would load (built-in, plugin, user,
    project), with its source, model and tools, and the files that were skipped and why."""
    ws = Path.cwd()
    as_json = "--json" in args
    if "--workspace" in args:
        i = args.index("--workspace")
        if i + 1 < len(args):
            ws = Path(args[i + 1]).expanduser().resolve()
    from axon.agent.subagent import load_agent_definitions
    problems: list[str] = []
    defs = sorted(load_agent_definitions(ws, report=problems), key=lambda d: (d.source != "builtin", d.name))
    if as_json:
        print(json.dumps({"agents": [
            {"name": d.name, "source": str(d.source), "description": d.description, "model": d.model or "inherit",
             "tools": d.tools, "disallowedTools": d.disallowed_tools, "permissionMode": d.permission_mode,
             "maxTurns": d.max_turns, "memory": d.memory, "background": d.background, "isolation": d.isolation,
             "path": str(d.path) if d.path else None} for d in defs], "skipped": problems}, indent=2))
        return 0
    width = max((len(d.name) for d in defs), default=4)
    for d in defs:
        src = "built-in" if d.source == "builtin" else str(d.source) if d.source in ("user", "project", "cli") or \
            str(d.source).startswith("plugin:") else "file"
        print(f"{d.name.ljust(width)}  {src.ljust(9)}  {(d.model or 'inherit').ljust(9)}  {d.description[:70]}")
    for line in problems:
        sys.stderr.write(f"axon agents: {line}\n")
    return 0


def run_purge_subcommand(args: list[str]) -> int:
    """`axon purge [project|caches|all] [--yes]` (implemented by commands.workspace_cmds)."""
    try:
        from axon.commands.workspace_cmds import purge_main
    except (ImportError, AttributeError) as e:
        sys.stderr.write(f"axon purge is unavailable: {e}\n")
        return 1
    return int(purge_main(args) or 0)


def run_doctor_subcommand(args: list[str]) -> int:
    """Environment diagnostics that work even without an API key: ONE report (the same one /doctor
    shows), printed as aligned plain rows so it is safe to pipe and on cp1252 consoles."""
    import axon
    print(f"\nAxon doctor (v{getattr(axon, '__version__', '?')})\n")
    try:
        settings = _load_settings_lenient()
    except ConfigError as e:
        print(f"  [!!] Configuration      {e}\n")
        return 1
    try:
        from axon.tools.doctor import WARN, run_diagnostics
        report = run_diagnostics(settings, settings.workspace)
    except Exception as e:
        print(f"  [!!] Diagnostics failed: {type(e).__name__}: {e}\n")
        return 1
    for line in report.splitlines():
        if line.startswith("==="):
            continue
        print(f"  {line}" if line else "")
    print()
    return 1 if any(WARN in ln for ln in report.splitlines() if not ln.startswith("Status")) else 0


# ─── entry point ───────────────────────────────────────────────────────────

def _startup_error(args: Any, message: str, code: int, subtype: str = "error") -> int:
    """Report a failure before the agent runs: plain text on stderr, plus one JSON error object on
    stdout for --output-format json / stream-json (so scripts always get parseable output)."""
    return _print_error(getattr(args, "output_format", "text"), message, code, subtype)


class _Terminated(SystemExit):
    """Raised by the SIGTERM handler so ``finally`` blocks flush and save everything."""


def _stop_leftovers(agent: Any, say: Callable[[str], Any]) -> None:
    """After a crash: end the commands the earlier Axon process of this session left running."""
    from axon import storage
    from axon.session.children import stop_orphans
    sid = str(agent.session.active_session_id or "")
    if sid:
        for child in stop_orphans(storage.session_dir(Path(agent.settings.workspace), sid, create=False)):
            say(f"Stopped a command the last run left behind: {child.command.splitlines()[0][:80] if child.command else child.pid}")


def _install_sigterm() -> Any:
    import signal
    if not hasattr(signal, "SIGTERM"):
        return None

    def _handler(signum: int, frame: Any) -> None:
        raise _Terminated(143)

    try:
        return signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError):  # not the main thread (embedded / tests)
        return None


def _restore_sigterm(prev: Any) -> None:
    if prev is None:
        return
    import signal
    try:
        signal.signal(signal.SIGTERM, prev)
    except (ValueError, OSError, TypeError):
        pass

def _answer_only(args: argparse.Namespace, settings: Settings) -> bool:
    """``-p`` into a pipe or a file: stdout gets the model's answer and nothing else (--verbose keeps the trace)."""
    return args.output_format == "text" and not (args.verbose or settings.verbose) and not sys.stdout.isatty()


def _on_stderr(ask: Callable[..., Any]) -> Callable[..., Any]:
    """A permission prompt that never writes into a piped answer."""
    def wrapped(*a: Any) -> Any:
        with contextlib.redirect_stdout(sys.stderr):
            return ask(*a)
    return wrapped


def _first_setup(args: argparse.Namespace) -> int:
    """No usable key for the configured provider: the guided setup, not a bare question for the key of a server the
    person never chose. Returns the exit code when it was cancelled or failed, 0 to go on."""
    from axon.features.onboarding import needs_setup, run_setup
    if not needs_setup(Settings.load(_overrides_from_args(args), require_api_key=False)):
        return 0
    chosen = [part for flag, value in (("--provider", args.provider), ("--model", args.model), ("--base-url", args.base_url))
              if value for part in (flag, value)]
    return run_setup(chosen)[0]


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] in ("dash", "open") and "--daemon" in argv:
        from axon.runtime.daemon import open_page
        return open_page([a for a in argv[1:] if a != "--daemon"])
    if argv and argv[0] in ("dash", "open"):
        argv = [a for a in argv if a != "--no-daemon"]

    if argv and not argv[0].startswith("-") and argv[0] not in SUBCOMMANDS:
        try:
            from axon.features import cli_subcommands
            feature_subs = cli_subcommands()
        except Exception:
            feature_subs = {}
        if argv[0] in feature_subs:
            try:
                return int(feature_subs[argv[0]](argv[1:]) or 0)
            except KeyboardInterrupt:
                return 130
            except Exception as e:
                sys.stderr.write(f"axon {argv[0]}: {type(e).__name__}: {e}\n")
                return 1
        why = _not_a_prompt(argv, (*SUBCOMMANDS, *feature_subs))
        if why:
            sys.stderr.write(why)
            return 2

    if argv and argv[0] in SUBCOMMANDS:
        try:
            if argv[0] == "mcp":
                return run_mcp_subcommand(argv[1:])
            if argv[0] == "purge":
                return run_purge_subcommand(argv[1:])
            if argv[0] == "agents":
                return run_agents_subcommand(argv[1:])
            if argv[0] == "daemon":
                from axon.runtime.daemon import main as daemon_main
                return daemon_main(argv[1:])
            return run_doctor_subcommand(argv[1:])
        except KeyboardInterrupt:
            return 130

    parser = build_parser()
    args = parser.parse_args(argv)

    prompt = typed_prompt = " ".join(args.prompt).strip()
    stdin_content = read_piped_stdin()
    if stdin_content:
        prompt = f"{stdin_content}\n\n{prompt}".strip() if prompt else stdin_content

    worktree_note = ""
    if args.worktree is not None:
        from axon.agent.worktree import create_session_worktree
        base = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd()
        info = create_session_worktree(base, args.worktree or None)
        if info is None:
            sys.stderr.write("axon: --worktree needs a git repository with at least one commit\n")
            return 2
        args.workspace = str(info.worktree_path)
        try:
            os.chdir(info.worktree_path)
        except OSError:
            pass
        worktree_note = f"Worktree: {info.worktree_path} (branch {info.branch_name}{', new' if info.created else ''})"

    if args.daemon:                                        # the turn runs in the background service; this terminal only shows it
        from axon.runtime.client import attach
        if args.resume_id == "":
            sys.stderr.write("axon: with --daemon, --resume needs an ID\n")
            return 2
        ignored = [f for f, v in (("--model", args.model), ("--mode", args.mode), ("--provider", args.provider)) if v]
        if ignored:
            sys.stderr.write(f"axon: {', '.join(ignored)} not used with --daemon; set it in the chat (/model, /mode)\n")
        return attach(workspace=Path(args.workspace or os.getcwd()).expanduser().resolve(), prompt=prompt,
                      resume="latest" if args.continue_session else args.resume_id or "",
                      headless=bool(args.print_mode or not sys.stdin.isatty()))

    if args.agents_json:
        try:
            from axon.agent.subagent import parse_agents_json, register_session_agents
            register_session_agents(parse_agents_json(args.agents_json))
        except ValueError as e:
            sys.stderr.write(f"axon: --agents: {e}\n")
            return 2

    if args.mcp_config or args.strict_mcp_config:
        # A managed-mcp.json policy conflict is reported before a missing API key, so it is never masked.
        try:
            from axon.mcp.policy import cli_conflict
            early = cli_conflict(Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd(),
                                 cli_servers=bool(args.mcp_config), strict=bool(args.strict_mcp_config))
        except Exception:
            early = None
        if early:
            return _startup_error(args, early, 2, "config_error")

    # Folder trust comes first: before it, the project's own files may only restrict (axon.hooks.trust).
    from axon.hooks import trust as _trust
    at_prompt = bool(sys.stdin and sys.stdin.isatty()) and not (args.print_mode or prompt)
    _trust.configure(at_prompt, ask=at_prompt)

    try:
        if at_prompt and (code := _first_setup(args)):
            return code
        settings = Settings.load(_overrides_from_args(args))
        settings = _apply_prompt_flags(settings, args)
        agent_def = None
        if args.agent_name:
            settings, agent_def = _apply_agent_flag(settings, args.agent_name, explicit_mode=args.mode is not None)
        mcp_specs = _mcp_specs_from_args(args.mcp_config, settings.workspace) if args.mcp_config else None
        if args.mcp_config or args.strict_mcp_config:
            from axon.mcp.policy import cli_conflict
            conflict = cli_conflict(settings.workspace, cli_servers=bool(args.mcp_config),
                                    strict=bool(args.strict_mcp_config))
            if conflict:
                raise ConfigError(conflict)
    except ConfigError as e:
        return _startup_error(args, str(e), 2, "config_error")
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        return 130

    try:
        from axon import storage
        storage.prune_on_startup(settings.cleanup_period_days)  # 0 (default) = keep everything
    except Exception:
        pass
    try:  # one-time legacy migration, project.json / index.json, generated READMEs
        from axon.session.layout import startup as _layout_startup
        _layout_startup(settings.workspace)
    except Exception:
        pass

    allowed = _split_tool_list(args.allowed_tools)
    disallowed = _split_tool_list(args.disallowed_tools)
    settings = _apply_tool_rules(settings, allowed, [d for d in disallowed if "(" in d])

    headless = bool(args.print_mode or prompt)
    fmt = args.output_format
    renderer: Any = None
    on_event: Callable[[Any], None] | None
    if headless and fmt == "stream-json":
        on_event = _StreamJsonEmitter().on_event
    elif headless and (fmt == "json" or _answer_only(args, settings)):
        on_event = None
    else:
        from axon.ui import render as _render_mod
        from axon.ui.render import Renderer
        _render_mod.ONE_SHOT = headless
        _render_mod.USAGE_SUMMARY = bool(getattr(settings, "usage_summary", False))
        renderer = Renderer(show_thinking=settings.thinking)
        on_event = renderer.on_event
        if headless:
            renderer.show_tips = False  # a script's output holds the turn, not usage tips for a person at the prompt

    interactive = sys.stdin.isatty() if sys.stdin else False
    from axon.ui.fullscreen import wanted as _fullscreen_wanted
    replay = not headless and sys.stdout.isatty() and not _fullscreen_wanted(settings)     # full screen draws a resumed conversation itself
    try:  # approval prompts and elicitation dialogs only in the REPL; -p and SDK runs never block on one
        from axon.mcp import state as _mcp_state
        _mcp_state.set_interactive(bool(interactive and not headless))
        _mcp_state.set_cli_settings(_settings_arg_data(args.settings_file))
        _mcp_state.set_skip_approval(settings.mode == "bypass" and _skip_dangerous_prompt())
    except Exception:
        pass
    on_approval = None
    if interactive:
        from axon.ui.approve import ask_approval
        on_approval = lambda tool, targs, dec: ask_approval(tool, targs, dec.reason, lambda: _calls_waiting(agent))  # noqa: E731
        if headless and _answer_only(args, settings):
            on_approval = _on_stderr(on_approval)

    def announce(msg: str) -> None:
        if fmt == "text":
            print(f"  {msg}", file=sys.stderr if headless and _answer_only(args, settings) else sys.stdout)

    # Before build_agent, so MCP server startup (and everything else at boot) reaches --debug logs.
    debug_path = setup_debug_logging(args.debug, args.debug_file, "")
    try:
        agent = build_agent(
            settings,
            on_event=on_event,
            on_approval=on_approval,
            disallowed_tools=disallowed,
            announce=announce,
            tools_spec=args.tools,
            mcp_specs=mcp_specs,
            strict_mcp=bool(args.strict_mcp_config),
            agent_def=agent_def,
        )
    except AxonError as e:
        return _startup_error(args, str(e), 2, "startup_error")
    except OSError as e:
        return _startup_error(args, f"failed to start: {e}", 2, "startup_error")
    agent.renderer = renderer
    if renderer is not None and hasattr(renderer, "attach"):
        try:
            renderer.attach(agent)
        except Exception:
            pass
    if worktree_note:
        announce(worktree_note)
    if settings.additional_dirs and fmt == "text" and settings.verbose:
        announce("Additional directories: " + ", ".join(str(d) for d in settings.additional_dirs))

    source = "startup"
    if args.continue_session:
        latest = agent.session.latest()
        if not latest:
            sys.stderr.write("No conversation found to continue\n")
            return 1
        if not _resume(agent, latest, announce, restore_mode=args.mode is None, replay=replay):
            return 1
        source = "resume"
    elif args.resume_id is not None:
        target: str | None = None
        if args.resume_id == "":
            if not interactive:
                sys.stderr.write("axon: --resume without an ID needs an interactive terminal\n")
                return 1
            from axon.ui.switcher import run_session_dashboard
            picked = run_session_dashboard(agent)
            target = picked if picked and not picked.startswith("__NEW_SESSION__") else None
        else:
            target, candidates = find_session(agent, args.resume_id)
            if target is None:
                if candidates:
                    sys.stderr.write(f"Ambiguous session name '{args.resume_id}': {', '.join(candidates[:8])}\n")
                else:
                    sys.stderr.write(f"No conversation found with session ID: {args.resume_id}\n")
                return 1
        if target:
            if not _resume(agent, target, announce, restore_mode=args.mode is None, replay=replay):
                return 1
            source = "resume"
    if args.fork_session and source == "resume":
        fork_session(agent, announce)
    if args.session_name:
        try:
            agent.session.rename_session(args.session_name)
            if hasattr(agent, "mark_titled"):
                agent.mark_titled(args.session_name)
            from axon.agent.loop import set_terminal_title
            set_terminal_title(args.session_name)
        except Exception:
            pass
    if debug_path is not None:
        debug_path = rehome_debug_log(agent) or debug_path
        import logging as _logging
        _logging.getLogger("axon").debug("session %s", getattr(agent.session, "active_session_id", ""))
    if debug_path is not None and fmt == "text":
        announce(f"Debug log: {debug_path}")
    try:
        from axon.agent.trace import load_traces
        agent.traces = load_traces(agent.settings.workspace, agent.session.active_session_id,
                                   legacy_session_dir=agent.session.session_dir) if source == "resume" else []
    except Exception:
        pass

    agent.start_session(source)
    initial = str(getattr(agent_def, "initial_prompt", "") or "").strip() if agent_def is not None else ""
    if initial and source == "startup":
        if headless:
            prompt = f"{initial}\n\n{prompt}".strip()
        else:
            agent.message_queue.push(initial)
    prev_term = _install_sigterm()
    if settings.additional_dirs:
        for d in settings.additional_dirs:
            agent._hook("DirectoryAdded", {"directory": str(d), "source": "cli"})
    exit_reason = "exit"
    try:
        if headless:
            return run_print_mode(agent, prompt, fmt, renderer, typed_text=typed_prompt)
        return run_repl(agent, renderer)
    except KeyboardInterrupt:
        exit_reason = "interrupt"
        return 130
    except _Terminated:
        exit_reason = "terminated"
        return 143
    except BaseException as e:
        exit_reason = f"crash: {type(e).__name__}: {e}"[:300]
        raise
    finally:
        try:  # stop a running turn (its partial answer is saved), journal unsent queue/draft, fsync
            from axon.session.activity import on_exit
            on_exit(agent, exit_reason)
        except Exception:
            pass
        _restore_sigterm(prev_term)
        try:
            agent.end_session(exit_reason)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
