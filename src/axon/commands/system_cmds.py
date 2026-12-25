"""System commands: /help /status /doctor /config /env /keybindings /notify /bug /statusbar /recap /autocompact."""
from __future__ import annotations

import os
import platform
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from axon.storage import axon_home as _axon_home
from axon.commands.common import (
    err, estimate_tokens, fmt_tokens, fmt_usd, git, header, hint, info, kv, ok, one_shot, update_global_config, update_settings, usage, ws_of,
    typed_only,
)
from axon.commands.registry import CommandResult, command, render_help
from axon.tools.base import plural
from axon.ui.theme import BOLD, CYAN, DARK_SLATE, GOLD, MINT, ROSE, RST, SLATE, WHITE, term_height, term_width

CAT = "System"


@command("help", category=CAT, description="Browse every command with the arrow keys (or list them as text)",
         usage="/help [command]")
def handle_help(agent: Any, arg: str) -> CommandResult:
    from axon.commands.common import is_tty
    if not arg.strip() and is_tty():
        from axon.commands.browse_menus import navigator
        navigator(agent)
        return CommandResult(handled=True)
    render_help(agent, arg)
    return CommandResult(handled=True)


@command("menu", category="Getting started", description="Walk through every command with the arrow keys",
         aliases=("commands",), usage="/menu")
def handle_menu(agent: Any, arg: str) -> CommandResult:
    from axon.commands.common import is_tty
    if is_tty():
        from axon.commands.browse_menus import navigator
        navigator(agent)
    else:
        render_help(agent, "")
    return CommandResult(handled=True)


def _version() -> str:
    try:
        import axon
        return str(getattr(axon, "__version__", "")) or "dev"
    except Exception:
        return "dev"


def _setting_sources(agent: Any) -> list[str]:
    ws = ws_of(agent)
    Path.home()
    cands = [
        ("user config", _axon_home() / "config.toml"),
        ("user settings", _axon_home() / "settings.json"),
        ("project config", ws / ".axon" / "config.toml"),
        ("project settings", ws / ".axon" / "settings.json"),
        ("local settings", ws / ".axon" / "settings.local.json"),
        (".claude settings", ws / ".claude" / "settings.json"),
    ]
    return [label for label, p in cands if p.is_file()]


@command("status", category=CAT, description="Version, model, mode, trace, session, cost, storage")
def handle_status(agent: Any, arg: str) -> CommandResult:
    from axon.commands.model_cmds import current_trace_level
    from axon.commands.common import width as _width
    from axon.ui.theme import kv_lines, shorten_path

    def kv(label: str, value: Any, label_w: int = 18, color: str = WHITE) -> None:
        """Label column aligned; a long value (a path) wraps under itself instead of running off the row."""
        for line in kv_lines(f"{SLATE}{label}{RST}", f"{color}{value}{RST}", _width() + 2, label_w=label_w, indent=4):
            print(line)

    s = agent.settings
    header("Axon status", f"v{_version()}")
    kv("Model", f"{CYAN}{s.model}{RST} {SLATE}· effort {s.effort} · thinking {'on' if s.thinking else 'off'}{RST}")
    kv("Endpoint", s.base_url)
    kv("Mode", s.mode)
    kv("Trace level", current_trace_level(agent))
    style = getattr(s, "output_style", "default") or "default"
    if style != "default":
        kv("Output style", style)
    if getattr(agent, "fast_mode", False) or getattr(agent, "fast_speed", False):
        from axon.agent.speed import status_line as _fast_status
        kv("Fast mode", f"{GOLD}on{RST} {SLATE}({_fast_status(agent)}){RST}")
    goal = getattr(agent, "goal", None) or getattr(s, "goal", None)
    if goal:
        kv("Goal", f"{WHITE}{goal}{RST}")
    perms = getattr(agent, "permissions", None)
    dirs = perms.working_dirs() if hasattr(perms, "working_dirs") else []
    if dirs:
        kv("Extra dirs", ", ".join(str(d) for d in dirs))
    loops = [j for j in (getattr(agent, "loops", None) or []) if getattr(j, "active", False)]
    if loops:
        kv("Loops", f"{len(loops)} active (/loop)")
    sess = agent.session
    kv("Session", f"{sess.active_session_id}")
    msgs = len(agent.conversation.messages)
    kv("Context", f"{msgs} messages · ~{fmt_tokens(sum(estimate_tokens(m.get('content', '')) for m in agent.conversation.messages))} tokens")
    try:
        from axon.ui import render
        if render.USAGE_SUMMARY:
            kv("Cost", f"{GOLD}{fmt_usd(agent.ledger.total(), 5)}{RST} {SLATE}({plural(len(agent.ledger.entries), 'call')}){RST}")
    except Exception:
        pass
    q = getattr(agent, "message_queue", None)
    subs = getattr(agent, "subagents", None)
    todos = getattr(agent, "todos", None)
    extras = []
    if q is not None and len(q):
        extras.append(f"{len(q)} queued")
    if subs is not None and hasattr(subs, "all_tasks") and subs.all_tasks():
        extras.append(plural(len(subs.all_tasks()), 'subagent task'))
    if todos is not None and hasattr(todos, "progress"):
        try:
            done, total, _ = todos.progress()
            if total:
                extras.append(f"todos {done}/{total}")
        except Exception:
            pass
    if extras:
        kv("Activity", " · ".join(extras))
    ws = ws_of(agent)
    code, branch = git(ws, "rev-parse", "--abbrev-ref", "HEAD", timeout=3)
    kv("Workspace", f"{ws}" + (f" {SLATE}(git: {branch.strip()}){RST}" if code == 0 else ""))
    kv("Setting sources", ", ".join(_setting_sources(agent)) or "defaults only")
    try:
        from axon.agent.memory import discover_instruction_files
        files = discover_instruction_files(ws)
        big = [(f.path, estimate_tokens(f.content)) for f in files if estimate_tokens(f.content) > 5000]
        kv("Memory files", f"{len(files)} loaded")
        for p, t in big:
            print(f"    {GOLD}!{RST} {SLATE}{shorten_path(str(p), max(20, _width() - 50))} is ~{fmt_tokens(t)} tokens - consider trimming (sent every turn){RST}")
    except Exception:
        pass
    try:
        from axon import storage
        rows = storage.storage_summary()
        total = sum(int(r.get("bytes", 0)) for r in rows)
        kv("Storage", f"{storage.axon_home()} · {total / 1_048_576:.1f} MB")
        kv("Sessions dir", sess.session_dir)
    except Exception:
        pass
    print()
    return CommandResult(handled=True)


@command("storage", category=CAT, description="Show everything Axon stores in ~/.axon, with sizes and leftovers")
def handle_storage(agent: Any, arg: str = "") -> CommandResult:
    from axon.storage import render_storage_tree
    print()
    print(render_storage_tree())
    print()
    return CommandResult(handled=True)


@command("doctor", category=CAT, description="Diagnose installation, keys, tools and environment",
         usage="/doctor                 installation, keys, tools, terminal\n/doctor prompt-audit    conflicting, duplicated or stale instructions across AXON.md, rules, skills, agents")
def handle_doctor(agent: Any, arg: str) -> CommandResult:
    if arg.strip().lower().startswith(("prompt-audit", "prompts", "audit")):
        from axon.commands.insight_cmds import render_prompt_audit
        render_prompt_audit(agent)
        return CommandResult(handled=True)
    try:
        from axon.tools.doctor import run_diagnostics
        report = run_diagnostics(agent.settings, ws_of(agent))
    except (ImportError, AttributeError):
        tool = agent.registry.get("Doctor")
        from axon.tools.base import ToolContext
        report = tool.run({}, ToolContext(workspace=ws_of(agent), file_state=agent.file_state, todos=agent.todos,
                                          settings=agent.settings, ledger=agent.ledger, agent=agent))
    try:
        from axon.ui.render import render_doctor_box
        print(f"\n{render_doctor_box(report)}\n")
    except Exception:
        print(f"\n{report}\n")
    return CommandResult(handled=True)


_CONFIG_KEYS: dict[str, str] = {
    "model": "active model (/model)",
    "effort": "reasoning effort (/effort)",
    "mode": "permission mode (/mode)",
    "thinking": "stream reasoning (true/false)",
    "steer_interrupts": "a message typed mid-answer interrupts the answer and is read at once (true/false)",
    "context_editing": "clear old tool results from what the model sees in long sessions (true/false; the Anthropic API does it itself, every other provider gets the same clearing from Axon)",
    "context_edit_trigger": "input tokens at which context editing starts clearing (default 100000)",
    "context_edit_keep": "newest tool results context editing always keeps (default 6)",
    "context_edit_clear_at_least": "context editing skips a clear that frees fewer tokens than this (default 25000)",
    "refusal_fallback_model": "model to retry once on when the answer is declined (empty = off; works with any provider)",
    "server_tool_search": "Anthropic server-side tool search for deferred tools: auto | on | off (other providers use the client-side ToolSearch)",
    "exact_token_count": "ask the Anthropic count-tokens endpoint for the exact prompt size near the compact threshold (true/false)",
    "inference_geo": "data residency: global | us | empty for the workspace default; sent on the official Anthropic API only, every other provider ignores it",
    "max_tokens": "max output tokens per call",
    "max_iterations": "max LLM calls per turn",
    "compact_at": "auto-compact threshold (0.85, 85% or 500k tokens)",
    "compact_keep_turns": "newest user turns kept word for word after the compaction summary (default 2, minimum 1)",
    "compact_background": "summarize in the background near the threshold while you keep working (true/false)",
    "compact_background_at": "background compaction starts at this share of the auto-compact point (default 0.8)",
    "compact_server_side": "let the Anthropic API write the compaction summary (official API and supported models only; other providers compact client-side) (true/false)",
    "max_history_turns": "sliding window in turns (0 = unlimited)",
    "parallel_tools": "max read-only tools run at once (1 = one at a time, and the model is asked for one call per reply)",
    "bash_timeout_s": "Bash timeout in seconds",
    "tool_output_cap": "max chars of tool output fed back",
    "base_url": "provider endpoint",
    "small_model": "cheap model for compaction, /fast and side tasks",
    "tips_refresh_turns": "min turns between model-written tip refreshes",
    "tips_refresh_minutes": "min minutes between model-written tip refreshes",
}


def _coerce(current: Any, raw: str) -> Any:
    if isinstance(current, bool):
        if raw.lower() in ("on", "true", "1", "yes"):
            return True
        if raw.lower() in ("off", "false", "0", "no"):
            return False
        raise ValueError("expected true/false")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    return raw


# Interactive /config panel: key -> (label, choices | None for free text | "bool", settings.json key)
def _offered_efforts(agent: Any, names: Any) -> list[str]:
    """The effort names the current model takes (its published capabilities, else a built-in table)."""
    try:
        from axon.providers.model_caps import offered_efforts
        return offered_efforts(str(agent.settings.model), tuple(names))
    except Exception:
        return list(names)


def _panel_keys(agent: Any) -> list[tuple[str, str, Any, str]]:
    from axon.commands.model_cmds import TRACE_LEVELS, _EFFORTS, _MODES
    from axon.commands.prefs_cmds import THEMES
    try:
        from axon.commands.output_styles import list_styles
        styles = [st.name for st in list_styles(ws_of(agent))]
    except Exception:
        styles = ["default"]
    return [
        ("model", "Model", None, "model"),
        ("mode", "Permission mode", list(_MODES), "permissions.defaultMode"),
        ("effort", "Reasoning effort", _offered_efforts(agent, _EFFORTS), "effortLevel"),
        ("auto_effort", "Auto effort per message (low for routine follow-ups)", "bool", "autoEffort"),
        ("thinking", "Show thinking", "bool", "alwaysThinkingEnabled"),
        ("steer_interrupts", "Typing mid-answer interrupts it", "bool", "steerInterrupts"),
        ("context_editing", "Clear old tool results", "bool", "contextEditing"),
        ("exact_token_count", "Exact token counts", "bool", "exactTokenCount"),
        ("parallel_tools", "Parallel tools (1 = off)", ["1", "2", "4", "6", "8"], "parallelTools"),
        ("trace_level", "Trace level", list(TRACE_LEVELS), "traceLevel"),
        ("output_style", "Output style", styles, "outputStyle"),
        ("theme", "Theme", [n for n, _ in THEMES], "theme"),
        ("vim_mode", "Vim mode", "bool", "editorMode"),
        ("suggestions", "Prompt suggestions", "bool", "promptSuggestionEnabled"),
        ("prompt_suggestions", "Next-prompt ghost text", "bool", "promptSuggestions"),
        ("tips", "Usage tips", "bool", "tips"),
        ("tips_llm", "Model-written tips", "bool", "tipsLlm"),
        ("forecast_threshold_usd", "Cost estimate above (USD, 0 = off)", None, "budget.forecast_usd"),
    ]


def _json_value(key: str, value: Any) -> Any:
    if key == "mode":
        return "bypassPermissions" if value == "bypass" else value
    if key == "vim_mode":
        return "vim" if value else "normal"
    return value


def set_config_value(agent: Any, key: str, raw: Any, persist: bool = True) -> str:
    """Apply one panel setting quietly (all side effects of its command) and save it to ~/.axon/settings.json.
    Returns a short confirmation; raises ValueError for invalid values."""
    import contextlib
    import io
    spec = {k: (label, choices, jkey) for k, label, choices, jkey in _panel_keys(agent)}
    if key not in spec:
        raise ValueError(f"not a panel setting: {key}")
    _label, choices, jkey = spec[key]
    if choices == "bool":
        value: Any = raw if isinstance(raw, bool) else _coerce(False, str(raw))
    else:
        value = str(raw).strip()
        if isinstance(choices, list):
            low = {c.lower(): c for c in choices}
            if value.lower() not in low:
                raise ValueError(f"expected one of {', '.join(choices)}")
            value = low[value.lower()]
        elif not value:
            raise ValueError("value required")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        if key == "model":
            from axon.commands.model_cmds import switch_model
            if switch_model(agent, value) is False:
                raise ValueError(f"could not switch to {value}")
        elif key == "mode":
            from axon.commands.model_cmds import set_mode
            set_mode(agent, value)
        elif key == "trace_level":
            from axon.commands.model_cmds import handle_trace
            handle_trace(agent, value)
        elif key == "theme":
            from axon.commands.prefs_cmds import handle_theme
            handle_theme(agent, value)
        elif key == "vim_mode":
            from axon.commands.prefs_cmds import handle_vim
            handle_vim(agent, "on" if value else "off")
        elif key == "prompt_suggestions":
            from axon.commands.prefs_cmds import handle_suggestions
            handle_suggestions(agent, "on" if value else "off")
        elif key == "output_style":
            from axon.commands.prefs_cmds import handle_output_style
            handle_output_style(agent, value)
        elif key == "parallel_tools":
            update_settings(agent, parallel_tools=int(value))   # how many read-only tools run at once; 1 also asks the model for one call per reply
        elif key == "forecast_threshold_usd":
            try:
                value = max(0.0, float(str(value).strip().lstrip("$")))
            except ValueError:
                raise ValueError("expected a number of dollars, like 0.25 (0 turns estimates off)") from None
            update_settings(agent, forecast_threshold_usd=value)
        else:
            update_settings(agent, **{key: value})
    if persist:
        from axon.commands.common import update_settings_file
        if update_settings_file({jkey: _json_value(key, value)}) is None:
            raise ValueError(f"applied for this session, but ~/.axon/settings.json could not be updated "
                             f"(is it valid JSON?); {key} was not saved")
    return f"{key} = {value}"


def _config_panel(agent: Any) -> CommandResult:
    from axon.ui.picker import SelectItem, Selector
    keys = _panel_keys(agent)
    room = max(len(label.split(" (")[0]) for _, label, _, _ in keys)       # the note in brackets does not fit a row

    def items() -> list[SelectItem]:
        out = []
        for k, label, choices, _ in keys:
            val = getattr(agent.settings, k, "")
            shown = ("on" if val else "off") if choices == "bool" else str(val)
            kind = "toggle" if choices == "bool" else ("type a value" if choices is None else "cycle")
            out.append(SelectItem(label=f"{label.split(' (')[0]:<{room}}  {shown}", value=k, hint=kind))
        return out

    def on_key(sel: Any, key: str) -> bool:
        cur = sel.current()
        if cur is None or key not in ("enter", " ", "right", "left"):
            return False
        k = cur.value
        _, _label, choices, _ = next(x for x in keys if x[0] == k)
        val = getattr(agent.settings, k, "")
        try:
            if choices == "bool":
                msg = set_config_value(agent, k, not bool(val))
            elif choices is None:
                if key != "enter":
                    return True
                text = sel.prompt_line(f"{k}: ", default=str(val))
                if not text:
                    return True
                msg = set_config_value(agent, k, text)
            else:
                i = choices.index(str(val)) if str(val) in choices else -1
                step = -1 if key == "left" else 1
                msg = set_config_value(agent, k, choices[(i + step) % len(choices)])
            sel.flash(f"✓ {msg} (saved to ~/.axon/settings.json)")
        except ValueError as e:
            sel.flash(f"✗ {e}", ROSE)
        sel.set_items(items())
        return True

    Selector(items(), title="Settings", subtitle="Enter/Space change · ←/→ cycle · Esc close",
             on_key=on_key, footer="changes apply now and are saved to ~/.axon/settings.json").run()
    return CommandResult(handled=True)


@command("config", category=CAT, description="Settings panel, or show/change one setting",
         aliases=("set",), usage="/config                          interactive panel (list without a terminal)\n/config <key> <value> [--save]\n/config <key>=<value>")
def handle_config(agent: Any, arg: str) -> CommandResult:
    from axon.commands.common import is_tty
    words = arg.split()
    save = "--save" in words
    words = [w for w in words if w != "--save"]
    if len(words) == 1 and "=" in words[0]:
        k, _, v = words[0].partition("=")
        words = [k] + ([v] if v else [])
    if not words and is_tty():
        return _config_panel(agent)
    panel = {k: label for k, label, _, _ in _panel_keys(agent)}
    if not words:
        header("Configuration", "/config <key> <value> · panel settings are saved to ~/.axon/settings.json")
        shown = set()
        for k, label in panel.items():
            print(f"    {WHITE}{k:<18}{RST} {CYAN}{str(getattr(agent.settings, k, '')):<28}{RST} {DARK_SLATE}{label}{RST}")
            shown.add(k)
        for k, desc in _CONFIG_KEYS.items():
            if k not in shown:
                print(f"    {WHITE}{k:<18}{RST} {CYAN}{str(getattr(agent.settings, k, '')):<28}{RST} {DARK_SLATE}{desc}{RST}")
        print()
        return CommandResult(handled=True)
    key = words[0].lower()
    value = " ".join(words[1:])
    if key in panel and key not in ("model", "mode", "effort"):
        if not value:
            kv(key, getattr(agent.settings, key, ""))
            print()
            return CommandResult(handled=True)
        try:
            msg = set_config_value(agent, key, value)
        except ValueError as e:
            err(f"Invalid value for {key}: {e}")
            return CommandResult(handled=True)
        ok(f"{msg} {SLATE}(saved to ~/.axon/settings.json){RST}")
        return CommandResult(handled=True)
    if key not in _CONFIG_KEYS:
        err(f"Unknown key '{key}'. Keys: {', '.join(list(panel) + [k for k in _CONFIG_KEYS if k not in panel])}")
        return CommandResult(handled=True)
    if not value:
        kv(key, getattr(agent.settings, key, ""))
        print()
        return CommandResult(handled=True)
    if key == "model":
        from axon.commands.model_cmds import handle_model
        return handle_model(agent, value)
    if key == "effort":
        from axon.commands.model_cmds import handle_effort
        return handle_effort(agent, value)
    if key == "mode":
        from axon.commands.model_cmds import handle_mode
        return handle_mode(agent, value)
    try:
        if key == "compact_at":  # same forms as /autocompact: 0.85, 85, 85%, 500k
            try:
                window = int(agent.context.context_window(agent.settings.model))
            except Exception:
                window = 200_000
            new_val = parse_compact_threshold(value, window)
        elif key == "small_model" and value.lower() in ("-", "none", "off", "clear", "unset"):
            new_val = None       # same words as /settings; the text 'none' would be sent to the provider as a model name
        elif key == "base_url" and not re.match(r"https?://\S+$", value):
            raise ValueError("expected an address that starts with http:// or https://")
        else:
            try:
                new_val = _coerce(getattr(agent.settings, key), value)
            except ValueError:
                if isinstance(getattr(agent.settings, key), bool):
                    raise
                kind = "a whole number" if isinstance(getattr(agent.settings, key), int) else "a number"
                raise ValueError(f"expected {kind}, got '{value}'") from None
        if isinstance(new_val, int) and not isinstance(new_val, bool) and new_val < 0:
            raise ValueError("must be >= 0")
    except ValueError as e:
        err(f"Invalid value for {key}: {e}")
        return CommandResult(handled=True)
    update_settings(agent, **{key: new_val})
    if key == "base_url":
        try:
            from axon.providers.registry import provider_for
            agent.provider = provider_for(agent.settings.model, agent.settings)
        except Exception:
            pass
    if new_val is None:
        ok(f"{key} cleared {SLATE}(the main model is used){RST}")
        return CommandResult(handled=True)
    saved = ""
    if save:
        saved = " (saved to ~/.axon/config.toml)" if update_global_config({key: new_val}) else " (could not save)"
    ok(f"{key} = {BOLD}{new_val}{RST}{SLATE}{saved}{RST}")
    return CommandResult(handled=True)


def parse_compact_threshold(raw: str, window: int) -> float:
    """'85' / '85%' / '0.85' -> fraction; '500k' / '1.2m' / '150000' tokens -> fraction of ``window``;
    'auto' -> the default. Raises ValueError outside 10-99%."""
    a = raw.strip().lower().rstrip("%")
    if a in ("auto", "default", "reset"):
        return float(type_default("compact_at"))
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km])", a)
    if m:
        tokens = float(m.group(1)) * (1000 if m.group(2) == "k" else 1_000_000)
        pct = tokens / window if window else 0.0
    else:
        pct = float(a)
        if pct > 1000:  # a raw token count
            pct = pct / window if window else 0.0
        elif pct > 1:
            pct /= 100
    if not 0.1 <= pct <= 0.99:
        raise ValueError("threshold must be between 10% and 99% of the context window")
    return round(pct, 3)


def type_default(field: str) -> Any:
    from axon.config import Settings
    return Settings.model_fields[field].default


@command("autocompact", category="Context & Cost", description="Set the auto-compact threshold (percent or tokens)",
         usage="/autocompact <percent 10-99>\n/autocompact <tokens>   e.g. 500k (fraction of the model's window)\n/autocompact auto       back to the default")
def handle_autocompact(agent: Any, arg: str) -> CommandResult:
    a = arg.strip()
    try:
        window = int(agent.context.context_window(agent.settings.model))
    except Exception:
        window = 200_000
    if not a:
        pct_now = float(agent.settings.compact_at)
        kv("Auto-compact at", f"{int(pct_now * 100)}% of the context limit (~{fmt_tokens(int(pct_now * window))} of {fmt_tokens(window)} tokens{typed_only('; /context limit changes the size')})")
        print()
        return CommandResult(handled=True)
    try:
        pct = parse_compact_threshold(a, window)
    except ValueError as e:
        usage(f"/autocompact <10-99 | 500k | auto>   ({e})")
        return CommandResult(handled=True)
    update_settings(agent, compact_at=pct)
    ok(f"Auto-compact at {BOLD}{int(pct * 100)}%{RST} of the context limit (~{fmt_tokens(int(pct * window))} of {fmt_tokens(window)} tokens)")
    return CommandResult(handled=True)


@command("env", category=CAT, description="OS, Python, shell, paths and toolchains",
         aliases=("environment",))
def handle_env(agent: Any, arg: str) -> CommandResult:
    header("Environment")
    kv("OS", f"{platform.system()} {platform.release()} ({platform.machine()})")
    kv("Python", f"{sys.version.split()[0]} · {sys.executable}")
    shell = os.environ.get("SHELL") or os.environ.get("COMSPEC") or "unknown"
    try:
        from axon.platform import default_shell  # type: ignore[import-not-found]
        shell = " ".join(default_shell()) or shell
    except Exception:
        pass
    kv("Shell", shell)
    kv("Terminal", f"{term_width()}×{term_height()} · tty {sys.stdin.isatty()} · encoding {getattr(sys.stdout, 'encoding', '?')}")
    kv("Workspace", ws_of(agent))
    try:
        from axon import storage
        kv("Axon home", storage.axon_home())
    except Exception:
        kv("Axon home", _axon_home())
    tools = []
    for t in ("git", "python", "python3", "node", "npm", "pytest", "rg", "docker", "gh", "uv"):
        tools.append(f"{MINT}✓ {t}{RST}" if shutil.which(t) else f"{DARK_SLATE}○ {t}{RST}")
    kv("Toolchains", "  ".join(tools))
    print()
    return CommandResult(handled=True)


# What "?" shows: the keys worth knowing, as (action or fixed keys, what it does).
_MAIN_KEYS: list[list[tuple[str, str]]] = [
    [("/", "commands"), ("@", "add a file"), ("!", "run a shell command yourself"), ("#", "save something to memory")],
    [("chat:newline", "new line"), ("esc", "stop Axon, close a list"), ("esc esc", "clear the text, or go back to an earlier message"),
     ("ctrl-c ctrl-c", "leave Axon"), ("chat:cycleMode", "what Axon may do without asking")],
    [("history:search", "search earlier prompts"), ("chat:stash", "put the text aside, and back"),
     ("chat:externalEditor", "write in your editor"), ("chat:paste", "paste an image"), ("edit:undo", "undo typing")],
    [("app:transcript", "everything in this chat, step by step"), ("app:todos", "the task list"),
     ("ctrl-b", "let the running work go on in the background"), ("app:suspend", "back to the shell, fg returns")],
    [("app:modelPicker", "change the model"), ("app:effortUp", "think harder"), ("app:effortDown", "think less"),
     ("app:thinkingToggle", "show the thinking or not"), ("app:traceCycle", "how much of each step is shown")],
]


def _key_name(key: str) -> str:
    return "+".join(part.capitalize() if len(part) > 1 else part.upper() for part in key.split("-")) if len(key) > 2 else key


def _main_keys(bindings: dict[str, list[str]]) -> None:
    rows = [[(" or ".join(" ".join(map(_key_name, k.split())) for k in bindings[a][:2]) if a in bindings else
              " ".join(map(_key_name, a.split())), text) for a, text in group if a not in bindings or bindings[a]]
            for group in _MAIN_KEYS]
    room = max(len(keys) for group in rows for keys, _ in group)
    for group in rows:
        for keys, text in group:
            print(f"    {WHITE}{keys:<{room}}{RST}  {SLATE}{text}{RST}")
        print()
    hint("  /keybindings all lists every key, with the names to change them in ~/.axon/keybindings.json")


@command("keybindings", category=CAT, description="Keyboard shortcuts in effect (remap in ~/.axon/keybindings.json)",
         aliases=("shortcuts", "kb"), usage="/keybindings        the keys worth knowing\n/keybindings all    every key and its action name")
def handle_keybindings(agent: Any, arg: str) -> CommandResult:
    every = arg.strip().lower() == "all"
    if arg.strip() and not every:
        usage("/keybindings [all]")
        return CommandResult(handled=True)
    header("Keyboard shortcuts", "defaults merged with ~/.axon/keybindings.json" if every else "")
    try:
        from axon.ui.keybindings import describe_action, effective_keybindings, keybinding_errors
        bindings = effective_keybindings()
        errors = keybinding_errors()
    except (ImportError, AttributeError):
        from axon.ui.render import render_shortcuts_footer
        print(render_shortcuts_footer())
        print()
        return CommandResult(handled=True)
    if not every:
        _main_keys(bindings)
        for e in errors:
            print(f"    {ROSE}✗{RST} {SLATE}{e}{RST}")
        print()
        return CommandResult(handled=True)
    shown = {action: ", ".join(keys) or "(no key)" for action, keys in sorted(bindings.items())}
    room = max(map(len, shown.values()), default=0)
    for action, keys in shown.items():
        print(f"    {CYAN if bindings[action] else DARK_SLATE}{keys:<{room}}{RST}  {WHITE}{describe_action(action)}{RST} {DARK_SLATE}{action}{RST}")
    for e in errors:
        print(f"    {ROSE}✗{RST} {SLATE}{e}{RST}")
    print()
    return CommandResult(handled=True)


@command("notify", category=CAT, description="Desktop notifications: when they fire (important/all/off), or send a test",
         usage="/notify [status|important|all|off|after <seconds>|terminal <off|bell|osc9|osc777>|webhook <url>|test [message]]")
def handle_notify(agent: Any, arg: str) -> CommandResult:
    from axon.commands.common import update_settings, update_settings_file
    from axon.ui.notify import NOTIFY_MODES, configure, send_desktop_notification
    words = arg.split()
    sub = words[0].lower() if words else ""
    s = agent.settings
    from axon.features import notify as sinks_
    if sinks_.handle_command(agent, arg):          # status, test, webhook, off: every sink, not only the desktop
        configure(agent.settings)
        return CommandResult(handled=True)
    if sub in NOTIFY_MODES:
        sinks_.persist_mode(agent, sub)
        configure(agent.settings)
        ok(f"Desktop notifications: {sub}")
        return CommandResult(handled=True)
    if sub == "after" and len(words) > 1:
        try:
            secs = max(0.0, float(words[1].rstrip("s")))
        except ValueError:
            err("Usage: /notify after <seconds>")
            return CommandResult(handled=True)
        update_settings(agent, notify_after_seconds=secs)
        update_settings_file({"notifyAfterSeconds": secs}, workspace=ws_of(agent))
        configure(agent.settings)
        ok(f"Finished turns notify only after running {secs:g}s or longer")
        return CommandResult(handled=True)
    if sub == "terminal":
        from axon.ui.notify import TERMINAL_MODES, emit_terminal_notice
        mode = words[1].lower() if len(words) > 1 else ""
        if mode not in TERMINAL_MODES:
            err("Usage: /notify terminal off|bell|osc9|osc777")
            return CommandResult(handled=True)
        update_settings(agent, terminal_notify=mode)
        update_settings_file({"terminalNotify": mode}, workspace=ws_of(agent))
        configure(agent.settings)
        ok(f"Terminal signal: {mode}" + ("" if mode == "off" else " (sent when a long turn finishes or Axon needs you)"))
        if mode != "off":
            emit_terminal_notice("Axon", "Terminal notifications work.", mode)
        return CommandResult(handled=True)
    if sub == "test":      # only "test" sends one; any other word is a mistake, not a message
        msg = " ".join(words[1:]).strip() or "Axon notifications work."
        if send_desktop_notification("Axon", msg):
            ok(f"Notification sent: {msg}")
        else:
            info("Desktop notifications are not available here.")
        return CommandResult(handled=True)
    if sub:
        usage("/notify [important|all|off|after <seconds>|terminal <off|bell|osc9|osc777>|test [message]]")
        return CommandResult(handled=True)
    mode = getattr(s, "notifications", "important")
    after = float(getattr(s, "notify_after_seconds", 30.0))
    header("Desktop notifications", f"mode: {mode}")
    rows = {
        "important": ["Axon needs your permission for a tool (default / acceptEdits / plan mode)",
                      "Axon asked you a question and is waiting", "a turn failed",
                      f"a turn finished after running {after:g}s or longer", "a background turn finished"],
        "all": ["after every turn, plus everything in 'important'"],
        "off": ["never"],
    }.get(mode, [])
    for r in rows:
        print(f"    {SLATE}·{RST} {WHITE}{r}{RST}")
    print(f"    {SLATE}Terminal signal (bell or notification code, any time the terminal is a terminal): {getattr(s, 'terminal_notify', 'off')}{RST}")
    print(f"\n  {SLATE}Only while you are in another app.{typed_only(' /notify important|all|off · /notify after <seconds> · /notify test')}{RST}\n")
    return CommandResult(handled=True)


@command("statusbar", category=CAT, description="Show the live status bar, or toggle it", usage="/statusbar [toggle]")
def handle_statusbar(agent: Any, arg: str) -> CommandResult:
    from axon.ui.statusbar import StatusBar
    word = arg.strip().lower()
    if word in ("toggle", "on", "off"):
        now = StatusBar.toggle()
        if word != "toggle" and now != (word == "on"):
            now = StatusBar.toggle()      # "/statusbar off" on a bar that is already off keeps it off
        ok(f"Status bar {'enabled' if now else 'disabled'}")
    else:
        StatusBar.print_live_status(agent)
    return CommandResult(handled=True)


@command("bug", category=CAT, description="Save a bug report with diagnostics", aliases=("feedback",),
         usage="/bug <what went wrong>")
def handle_bug(agent: Any, arg: str) -> CommandResult:
    desc = arg.strip()
    if not desc:
        usage("/bug <what went wrong>")
        return CommandResult(handled=True)
    s = agent.settings
    lines = [
        "# Axon bug report", "", desc, "",
        "## Environment",
        f"- Axon: {_version()}",
        f"- OS: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- Python: {sys.version.split()[0]}",
        f"- Terminal: {term_width()}x{term_height()}, encoding {getattr(sys.stdout, 'encoding', '?')}",
        f"- Model: {s.model} · mode {s.mode} · effort {s.effort}",
        f"- Endpoint host: {s.base_url.split('/')[2] if '://' in s.base_url else s.base_url}",
        f"- Session: {agent.session.active_session_id}",
        "",
    ]
    try:
        from axon.commands.agent_cmds import _traces, explain_trace
        traces = _traces(agent)
        if traces:
            lines += ["## Last turn", "", explain_trace(traces[-1]), ""]
            errs = [st for st in traces[-1].steps if st.data.get("is_error") or st.data.get("error")]
            for st in errs[:5]:
                lines.append(f"- {st.kind} {st.data.get('name', '')}: {str(st.data.get('error') or st.data.get('result_preview', ''))[:300]}")
    except Exception:
        pass
    root = _axon_home() / "bug-reports"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"bug-{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    from axon.session.activity import redact_text
    path.write_text(redact_text("\n".join(lines) + "\n"), encoding="utf-8")   # tool output and errors can quote keys
    ok(f"Bug report saved to {WHITE}{path}{RST}")
    hint("    Keys and tokens are masked, but it quotes the start of your last prompt and tool names: read it before you attach it to an issue.")
    print()
    return CommandResult(handled=True)


@command("recap", category="Context & Cost", description="Short summary of the session so far (one LLM call)")
def handle_recap(agent: Any, arg: str) -> CommandResult:
    msgs = agent.conversation.messages
    if not msgs:
        info("Nothing to recap yet.")
        return CommandResult(handled=True)
    try:
        from axon.agent.context import _render_for_summary
        transcript = _render_for_summary(msgs, limit_chars=60_000)
    except Exception:
        transcript = "\n".join(f"{m.get('role')}: {str(m.get('content'))[:500]}" for m in msgs[-30:])
    try:
        text = one_shot(agent, "Summarise coding sessions in at most 400 characters: goal, what was done, what is pending.",
                        transcript, max_tokens=300, source="recap")
    except Exception as e:
        err(f"Recap failed: {e}")
        return CommandResult(handled=True)
    header("Recap")
    print(f"    {WHITE}{text[:400]}{RST}\n")
    return CommandResult(handled=True)
