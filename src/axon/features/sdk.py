"""
Programmatic Python API for Axon (in the spirit of the Claude Agent SDK).

    from axon.features.sdk import AxonOptions, query, run

    for event in query("explain src/app.py", AxonOptions(mode="plan")):
        if event["type"] == "text_delta":
            print(event["text"], end="")

    result = run("fix the failing test", AxonOptions(mode="acceptEdits", max_turns=20))
    print(result.text, result.cost_usd, result.session_id)

Every event is a JSON-serializable dict with a ``type`` key:
``system/init``, ``llm_call_start``, ``llm_request``, ``text_delta``, ``thinking_delta``,
``tool_rationale``, ``tool_use``, ``permission``, ``hook``, ``tool_result``, ``tool_timing``,
``llm_call_end`` (usage + cost), ``cache_status``, ``retry``, ``compaction``, ``subagent``,
``budget``, ``memory_loaded`` and finally ``result``.

Approvals are non-interactive: the permission mode decides (``bypass`` / ``acceptEdits`` auto-allow
what they cover); anything that would need a human ("ask") is denied unless ``can_use_tool`` is given
and returns True for it. Nothing here reads stdin or prints.

A session another live process has open (a terminal, the web app) is never written: resuming it raises
:class:`SessionInUseError`, or continues in a copy with ``fork_if_busy=True`` (the result carries the new session id).
"""
from __future__ import annotations

import dataclasses
import inspect
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

PERMISSION_MODES = ("default", "acceptEdits", "plan", "dontAsk", "auto", "bypass")
INTERRUPTED_TEXT = "[Response interrupted]"
_FAILED_STOPS = {"error", "blocked", "interrupted", "budget_exceeded", "token_budget", "max_iterations", "loop"}
# Options that may come as JSON; code-only hooks are excluded. `axon serve` also limits their values: OptionLimits.
JSON_OPTION_FIELDS = (
    "model", "provider", "base_url", "workspace", "mode", "effort", "thinking", "allowed_tools",
    "disallowed_tools", "system_prompt", "append_system_prompt", "max_turns", "trace_level",
    "resume", "continue_session", "fork_if_busy", "connect_mcp", "max_budget_usd",
)


_OPTION_ALIASES = {
    "allowedTools": "allowed_tools", "disallowedTools": "disallowed_tools",
    "systemPrompt": "system_prompt", "appendSystemPrompt": "append_system_prompt",
    "maxTurns": "max_turns", "permissionMode": "mode", "permission_mode": "mode",
    "cwd": "workspace", "traceLevel": "trace_level", "baseUrl": "base_url",
    "continue": "continue_session", "forkIfBusy": "fork_if_busy", "maxBudgetUsd": "max_budget_usd",
}


class SDKError(Exception):
    """Invalid SDK options or a failure to assemble the agent."""


class RequestError(SDKError):
    """The caller asked for something wrong or not allowed. The message is written for the caller: it never holds the text
    of another exception, so `axon serve` can send it to a client. Other SDKErrors can hold one and stay on the server."""


class SessionInUseError(RequestError):
    """The session to resume is open in another live process. ``holder`` has its pid, host and owner."""

    def __init__(self, session_id: str, holder: dict[str, Any]) -> None:
        from axon.session.lease import describe
        self.session_id, self.holder = session_id, holder
        super().__init__(f"session {session_id} is open in {describe(holder)}. Close it there, "
                         "or set fork_if_busy to continue in a copy.")


@dataclass
class AxonOptions:
    model: str | None = None
    provider: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    workspace: str | Path | None = None
    mode: str | None = None                    # default | acceptEdits | plan | bypass (None: settings)
    effort: str | None = None
    thinking: bool | None = None
    allowed_tools: list[str] = field(default_factory=list)      # allow rules, e.g. "Read", "Bash(git *)"
    disallowed_tools: list[str] = field(default_factory=list)   # bare names remove tools; "X(...)" deny rules
    system_prompt: str | None = None           # replaces Axon's system prompt entirely
    append_system_prompt: str | None = None
    max_turns: int | None = None
    trace_level: str | None = None
    max_budget_usd: float | None = None
    resume: str | None = None                  # session id (or name) to continue
    continue_session: bool = False             # resume the latest session of the workspace
    fork_if_busy: bool = False                 # continue in a copy when another process has the session open
    connect_mcp: bool = False                  # connect configured MCP servers (slow; off by default)
    can_use_tool: Callable[[str, dict[str, Any]], bool] | None = None
    provider_instance: Any = None              # pre-built Provider (tests, custom backends)
    settings_overrides: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None, base: AxonOptions | None = None) -> AxonOptions:
        """Options from JSON (only :data:`JSON_OPTION_FIELDS`), layered over ``base``. Any value is taken, so this is for
        a program that acts for its own user. For somebody else's request use :meth:`OptionLimits.apply`."""
        opts = dataclasses.replace(base) if base is not None else cls()
        if not data:
            return opts
        if not isinstance(data, dict):
            raise SDKError("options must be a JSON object")
        for key, value in data.items():
            name = _OPTION_ALIASES.get(key, key)
            if name not in JSON_OPTION_FIELDS:
                raise SDKError(f"unknown or disallowed option: {key}")
            if name in ("allowed_tools", "disallowed_tools"):
                if isinstance(value, str):
                    value = [value]
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise SDKError(f"{key} must be a list of strings")
            setattr(opts, name, value)
        return opts


# ─── options from somebody else's request ──────────────────────────────────

# mode of the server -> modes that allow nothing more
_TIGHTER_MODES = {
    "bypass": ("bypass", "auto", "acceptEdits", "default", "dontAsk", "plan"),
    "auto": ("auto", "default", "dontAsk", "plan"),
    "acceptEdits": ("acceptEdits", "default", "dontAsk", "plan"),
    "default": ("default", "dontAsk", "plan"),
    "dontAsk": ("dontAsk", "plan"),
    "plan": ("plan",),
}
_EFFORT_ORDER = ("reflex", "balanced", "synapse", "quantum")
_EFFORT_NAMES = {"low": "reflex", "medium": "balanced", "high": "synapse", "xhigh": "quantum", "max": "quantum",
                 "hyper": "quantum", **{e: e for e in _EFFORT_ORDER}}


class OptionLimits:
    """What the options of a client's request may ask for: the owner's start options, or less.

    The limits are read once, when the server starts. Every option has its own rule (a ``_take_<option>`` method); an
    option without one is refused, so a new entry in :data:`JSON_OPTION_FIELDS` stays closed until somebody decides."""

    def __init__(self, base: AxonOptions, *, models: list[str] | None = None, workspaces: list[str | Path] | None = None,
                 system_prompt: bool = False) -> None:
        from axon.permissions.engine import PermissionEngine
        from axon.providers.registry import active_preset
        fixed = dict(base.settings_overrides or {})
        if base.mode is not None:           # a start mode counts, also when the settings say to skip permissions
            fixed["dangerously_skip_permissions"] = False
        if base.max_budget_usd:             # ... and a start budget stops the turn, whatever the settings do at their own cap
            fixed["budget_action"] = "stop"
        if base.max_turns:                  # ... and a start turn limit is exact, as with `axon --max-turns`
            fixed["auto_continue"] = 0
        settings = build_settings(dataclasses.replace(base, settings_overrides=fixed))
        self.settings = settings
        self.workspace = Path(settings.workspace).expanduser().resolve()
        self.workspaces = [self.workspace, *(Path(w).expanduser().resolve() for w in workspaces or [])]
        self.models = [str(settings.model), *([base.model] if base.model else []), *(models or [])]
        self.system_prompt = system_prompt
        self.mode = str(settings.mode)
        if self.mode == "bypass" and PermissionEngine(settings).bypass_disabled:
            self.mode = "default"           # the settings lock bypass: it already works like default, so nothing looser fits
        self.max_turns = int(settings.max_iterations)
        self.effort = _EFFORT_NAMES[str(settings.effort)]
        self.thinking = bool(settings.thinking)
        caps = [float(c) for c in (settings.budget_session_usd, settings.session_cost_ceiling) if c and float(c) > 0]
        self.max_budget_usd = min(caps) if caps else None
        self.connect_mcp = bool(base.connect_mcp)
        preset = active_preset(settings)
        self._providers = {str(p).lower() for p in (settings.provider, base.provider, getattr(preset, "id", None)) if p}
        self._base_url = str(settings.base_url or "").rstrip("/")
        self.base = dataclasses.replace(
            base, workspace=self.workspace, mode=self.mode, max_turns=self.max_turns,
            allowed_tools=_split_rules(base.allowed_tools), disallowed_tools=_split_rules(base.disallowed_tools),
            max_budget_usd=self.max_budget_usd,
            settings_overrides={**fixed, "dangerously_skip_permissions": False})

    def apply(self, data: Any) -> AxonOptions:
        """The options for one request. Raises :class:`RequestError` for anything the owner did not allow."""
        opts = dataclasses.replace(self.base)
        if data is None:
            return opts
        if not isinstance(data, dict):
            raise RequestError("options must be a JSON object")
        for key, value in data.items():
            name = _OPTION_ALIASES.get(key, key)
            take = getattr(self, f"_take_{name}", None) if name in JSON_OPTION_FIELDS else None
            if take is None:
                raise RequestError(f"unknown or disallowed option: {key}")
            if value is not None:           # null means "not given": it must not clear what the owner set
                take(opts, key, value)
        return opts

    @staticmethod
    def _text(key: str, value: Any) -> str:
        if not isinstance(value, str) or not value.strip():
            raise RequestError(f"{key} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _flag(key: str, value: Any) -> bool:
        if not isinstance(value, bool):
            raise RequestError(f"{key} must be true or false")
        return value

    @staticmethod
    def _rules(key: str, value: Any) -> list[str]:
        value = [value] if isinstance(value, str) else value
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise RequestError(f"{key} must be a list of strings")
        return _split_rules(value)

    def _take_mode(self, opts: AxonOptions, key: str, value: Any) -> None:
        mode = self._text(key, value)
        if mode not in PERMISSION_MODES:
            raise RequestError(f"invalid mode {mode!r} (expected one of {', '.join(PERMISSION_MODES)})")
        if mode not in _TIGHTER_MODES[self.mode]:
            raise RequestError(f"mode {mode!r} allows more than this server's mode {self.mode!r}. "
                               f"You can use: {', '.join(_TIGHTER_MODES[self.mode])}")
        opts.mode = mode

    def _take_allowed_tools(self, opts: AxonOptions, key: str, value: Any) -> None:
        from axon.permissions.rules import parse_rule
        rules = self._rules(key, value)
        extra = [r for r in rules if r not in self.base.allowed_tools]
        if extra:
            raise RequestError(f"{key}: this server does not allow {extra[0]!r}. A request can only pick from the rules the server "
                               "was started with (--allowed-tools)")
        kept = [r for r in self.base.allowed_tools if parse_rule(r).negated]      # the owner's exceptions always stay
        opts.allowed_tools = list(dict.fromkeys([*rules, *kept]))

    def _take_disallowed_tools(self, opts: AxonOptions, key: str, value: Any) -> None:
        from axon.permissions.rules import parse_rule
        rules = self._rules(key, value)
        if any(parse_rule(r).negated for r in rules):       # "!pattern" is an exception to the owner's own deny rules
            raise RequestError(f"{key}: a rule with ! makes an exception, and a request can only add restrictions")
        opts.disallowed_tools = list(dict.fromkeys([*opts.disallowed_tools, *rules]))

    def _take_workspace(self, opts: AxonOptions, key: str, value: Any) -> None:
        try:
            folder = Path(self._text(key, value)).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            folder = None
        # A subfolder is not simply "less": it has its own settings, and the deny rules of the folder above do not apply in it.
        if folder is None or folder not in self.workspaces:
            raise RequestError(f"{key}: this server does not serve that folder (the owner can add one with --allow-workspace)")
        opts.workspace = folder

    def _take_model(self, opts: AxonOptions, key: str, value: Any) -> None:
        from fnmatch import fnmatchcase
        model = self._text(key, value)
        if not any(model == m or fnmatchcase(model, m) for m in self.models):
            raise RequestError(f"{key}: this server does not allow {model!r} (the owner can add a model with --allow-model)")
        opts.model = model

    def _take_provider(self, opts: AxonOptions, key: str, value: Any) -> None:
        if self._text(key, value).lower() not in self._providers:
            raise RequestError(f"{key}: a request cannot change the provider of this server")

    def _take_base_url(self, opts: AxonOptions, key: str, value: Any) -> None:
        if self._text(key, value).rstrip("/") != self._base_url:
            raise RequestError(f"{key}: a request cannot change where this server sends its model calls")

    def _take_effort(self, opts: AxonOptions, key: str, value: Any) -> None:
        effort = _EFFORT_NAMES.get(self._text(key, value).lower())
        if effort is None:
            raise RequestError(f"invalid effort (expected one of {', '.join(_EFFORT_NAMES)})")
        if _EFFORT_ORDER.index(effort) > _EFFORT_ORDER.index(self.effort):
            raise RequestError(f"{key} is above this server's limit ({self.effort})")
        opts.effort = effort

    def _take_thinking(self, opts: AxonOptions, key: str, value: Any) -> None:
        if self._flag(key, value) and not self.thinking:
            raise RequestError(f"{key} is off on this server")
        opts.thinking = value

    def _take_max_turns(self, opts: AxonOptions, key: str, value: Any) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise RequestError(f"{key} must be a whole number of 1 or more")
        if value > self.max_turns:
            raise RequestError(f"{key} is above this server's limit ({self.max_turns})")
        opts.max_turns = value
        opts.settings_overrides = {**opts.settings_overrides, "auto_continue": 0}

    def _take_max_budget_usd(self, opts: AxonOptions, key: str, value: Any) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
            raise RequestError(f"{key} must be a number above 0")
        if self.max_budget_usd is not None and value > self.max_budget_usd:
            raise RequestError(f"{key} is above this server's limit ({self.max_budget_usd:g})")
        opts.max_budget_usd = float(value)
        opts.settings_overrides = {**opts.settings_overrides, "budget_action": "stop"}

    def _take_system_prompt(self, opts: AxonOptions, key: str, value: Any) -> None:
        if not self.system_prompt:
            raise RequestError(f"{key}: this server keeps its own system prompt (use append_system_prompt, or the owner can start it "
                               "with --allow-system-prompt)")
        opts.system_prompt = self._text(key, value)

    def _take_append_system_prompt(self, opts: AxonOptions, key: str, value: Any) -> None:
        own = self.settings.append_system_prompt        # the owner's text stays in front
        opts.append_system_prompt = "\n\n".join(t for t in (own, self._text(key, value)) if t)

    def _take_connect_mcp(self, opts: AxonOptions, key: str, value: Any) -> None:
        if self._flag(key, value) and not self.connect_mcp:
            raise RequestError(f"{key}: MCP servers are off on this server (the owner can start it with --mcp)")
        opts.connect_mcp = value

    def _take_resume(self, opts: AxonOptions, key: str, value: Any) -> None:
        name = self._text(key, value)
        # The id becomes part of a file path: it must not lead to the sessions of another folder.
        if name in (".", "..") or any(c in name for c in "/\\\0") or (os.name == "nt" and ":" in name):
            raise RequestError(f"{key} must be a session id or a session name without slashes")
        opts.resume = name

    def _take_continue_session(self, opts: AxonOptions, key: str, value: Any) -> None:
        opts.continue_session = self._flag(key, value)

    def _take_fork_if_busy(self, opts: AxonOptions, key: str, value: Any) -> None:
        opts.fork_if_busy = self._flag(key, value)

    def _take_trace_level(self, opts: AxonOptions, key: str, value: Any) -> None:
        level = self._text(key, value)          # only a label in the events: no level adds data to them
        if level not in ("compact", "normal", "detailed", "debug"):
            raise RequestError(f"invalid {key} (expected compact, normal, detailed or debug)")
        opts.trace_level = level

    def hold(self, agent: Any) -> None:
        """Limits that the options do not carry: words like "ultrathink" in a prompt do not raise effort or thinking here."""
        if self.effort != _EFFORT_ORDER[-1] or not self.thinking:
            agent._apply_thinking_boost = lambda _prompt: None


# ─── event serialization ───────────────────────────────────────────────────

_TYPE_NAMES = {
    "TextDelta": "text_delta", "ThinkingDelta": "thinking_delta", "LLMCallStart": "llm_call_start",
    "LLMRequestInfo": "llm_request", "LLMCallEnd": "llm_call_end", "ToolExecutionStart": "tool_use",
    "ToolExecutionResult": "tool_result", "ToolBatchStart": "tool_batch", "ToolTiming": "tool_timing",
    "PermissionDecisionEvent": "permission", "HookEvent": "hook", "RetryEvent": "retry",
    "ProviderRetry": "retry", "CompactionEvent": "compaction", "LargeInputEvent": "large_input", "SubagentEvent": "subagent",
    "ToolRationale": "tool_rationale", "CacheStatus": "cache_status", "BudgetEvent": "budget",
    "MemoryLoadedEvent": "memory_loaded",
}
# Raw provider stream fragments: redundant with tool_use / llm_call_end, so not surfaced.
_SKIP = {"ToolUseStart", "ToolArgsDelta", "ToolUseComplete", "TurnComplete"}


def _jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    try:
        from decimal import Decimal
        if isinstance(obj, Decimal):
            return float(obj)
    except Exception:
        pass
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def usage_to_dict(usage: Any) -> dict[str, int]:
    """Normalized token usage (same keys as `axon -p --output-format json`)."""
    def g(name: str) -> int:
        try:
            return int(getattr(usage, name, 0) or 0)
        except (TypeError, ValueError):
            return 0
    return {
        "input_tokens": g("input"),
        "output_tokens": g("output"),
        "cache_read_tokens": g("cache_read"),
        "cache_write_tokens": g("cache_write"),
        "reasoning_tokens": g("reasoning"),
    }


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower().removesuffix("_event")


def event_to_dict(ev: Any) -> dict[str, Any] | None:
    """Serialize an Agent.on_event object to a JSON-safe dict (``None`` for internal fragments).

    Used by :func:`query`, `axon serve` and `--output-format stream-json`."""
    if isinstance(ev, dict):
        return _jsonable(ev)
    cls = type(ev).__name__
    if cls in _SKIP or not (dataclasses.is_dataclass(ev) and not isinstance(ev, type)):
        return None
    kind = _TYPE_NAMES.get(cls) or _snake(cls)
    if cls in ("TextDelta", "ThinkingDelta"):
        return {"type": kind, "text": ev.text}
    if cls == "ToolExecutionStart":
        d = {"type": kind, "id": ev.id, "name": ev.name, "input": _jsonable(ev.input)}
        if getattr(ev, "server", ""):
            d["server"] = ev.server           # the MCP server the call goes to
        return d
    if cls == "ToolExecutionResult":
        d = {"type": kind, "tool_use_id": ev.id, "name": ev.name, "content": ev.content,
             "is_error": bool(ev.is_error)}
        if getattr(ev, "server", ""):
            d.update(server=ev.server, duration_ms=int(getattr(ev, "duration_ms", 0) or 0))
        return d
    if cls == "ToolBatchStart":
        return {"type": kind, "count": ev.total_count,
                "tools": [{"id": t.id, "name": t.name} for t in ev.tools]}
    if cls == "LLMCallStart":
        return {"type": kind, "iteration": ev.iteration, "max_iterations": ev.max_iterations,
                "model": ev.model, "message_count": ev.message_count, "tokens_in": ev.tokens_in,
                "fed_back": _jsonable(ev.tools_ingested)}
    data = _jsonable(ev)
    if cls in ("LLMCallEnd", "CompactionEvent", "GoalCheckEvent") and getattr(ev, "usage", None) is not None:
        data["usage"] = usage_to_dict(ev.usage)
    return {"type": kind, **data}


def result_to_dict(agent: Any, result: Any, elapsed: float, cost_usd: float | None = None) -> dict[str, Any]:
    """The final ``result`` event for a finished TurnResult."""
    session_cost = 0.0
    try:
        session_cost = float(agent.get_combined_cost())
    except Exception:
        try:
            session_cost = float(agent.ledger.total())
        except Exception:
            pass
    stop = str(getattr(result, "stop_reason", "") or "")
    return {
        "type": "result",
        "result": getattr(result, "final_text", "") or "",
        "is_error": stop in _FAILED_STOPS,
        "stop_reason": stop,
        "error": getattr(result, "error", None),
        "session_id": str(getattr(getattr(agent, "session", None), "active_session_id", "") or ""),
        "cost_usd": round(float(cost_usd if cost_usd is not None else session_cost), 8),
        "session_cost_usd": round(session_cost, 8),
        "iterations": int(getattr(result, "iterations", 0) or 0),
        "tool_calls": int(getattr(result, "tool_calls_count", 0) or 0),
        "usage": usage_to_dict(getattr(result, "usage", None)),
        "duration_s": round(float(elapsed), 3),
        "verification": getattr(result, "verification", None),
    }


# ─── agent assembly ────────────────────────────────────────────────────────

def _split_rules(values: list[str] | None) -> list[str]:
    try:
        from axon.cli import _split_tool_list
        return _split_tool_list(list(values or []))
    except Exception:
        return [v.strip() for v in values or [] if v and v.strip()]


def build_settings(options: AxonOptions) -> Any:
    """Load Settings like the CLI does (config files, env, then options) without any prompts."""
    from axon.config import ConfigError, PermissionConfig, Settings

    if options.mode is not None and options.mode not in PERMISSION_MODES:
        raise RequestError(f"invalid mode {options.mode!r} (expected one of {', '.join(PERMISSION_MODES)})")
    ws = Path(options.workspace).expanduser().resolve() if options.workspace else None
    if ws is not None and not ws.is_dir():
        raise RequestError(f"workspace does not exist: {ws}")
    overrides: dict[str, Any] = {
        "model": options.model,
        "provider": options.provider,
        "base_url": options.base_url,
        "api_key": options.api_key,
        "mode": options.mode,
        "effort": options.effort,
        "thinking": options.thinking,
        "workspace": ws,
        "max_iterations": options.max_turns if options.max_turns and options.max_turns > 0 else None,
        "append_system_prompt": options.append_system_prompt,
        "trace_level": options.trace_level,
        "budget_session_usd": options.max_budget_usd if options.max_budget_usd and options.max_budget_usd > 0 else None,
    }
    overrides.update(options.settings_overrides or {})
    if options.provider_instance is not None and not overrides.get("api_key"):
        overrides["api_key"] = "sdk-provider-instance"
    try:
        settings = Settings.load(overrides, require_api_key=False)
    except ConfigError as e:
        raise SDKError(str(e)) from e
    if ws is not None and getattr(settings, "workspace", None) != ws:
        settings = settings.model_copy(update={"workspace": ws})

    allowed = _split_rules(options.allowed_tools)
    deny_rules = [d for d in _split_rules(options.disallowed_tools) if "(" in d]
    if allowed or deny_rules:
        perms = settings.permissions
        new_perms = PermissionConfig(**{
            **perms.model_dump(),
            "allow": list(dict.fromkeys(list(perms.allow) + allowed)),
            "deny": list(dict.fromkeys(list(perms.deny) + deny_rules)),
        })
        settings = settings.model_copy(update={"permissions": new_perms})
    return settings


def _approver(options: AxonOptions) -> Callable[[str, dict[str, Any], Any], str] | None:
    """Agent.on_approval for headless use: ``can_use_tool`` decides, otherwise none (=> deny)."""
    cb = options.can_use_tool
    if cb is None:
        return None

    def on_approval(tool: str, args: dict[str, Any], _decision: Any) -> str:
        try:
            return "once" if cb(tool, dict(args or {})) else "deny"
        except Exception:
            return "deny"
    return on_approval


def _assemble_fallback(settings: Any, provider: Any, on_event: Any, on_approval: Any,
                       disallowed: list[str]) -> Any:
    """Agent assembly used only when cli.build_agent cannot take a pre-built provider."""
    from axon.agent.context import ContextManager
    from axon.agent.loop import Agent
    from axon.permissions.engine import PermissionEngine
    from axon.session.ledger import Ledger
    from axon.session.store import SessionStore
    from axon.tools import create_default_registry

    tools = create_default_registry()
    bare = {d for d in disallowed if "(" not in d}
    if bare:
        tools = tools.subset(names=[t.name for t in tools.all_tools() if t.name not in bare])
    return Agent(provider=provider, tools=tools, permissions=PermissionEngine(settings),
                 context=ContextManager(settings), session=SessionStore(workspace=settings.workspace),
                 ledger=Ledger(), settings=settings, on_event=on_event, on_approval=on_approval)


def _resume(agent: Any, options: AxonOptions) -> None:
    target: str | None = None
    if options.continue_session and not options.resume:
        target = agent.session.latest()
        if not target:
            raise RequestError("no previous session to continue in this workspace")
    elif options.resume:
        try:
            from axon.cli import find_session
            target, candidates = find_session(agent, options.resume)
        except ImportError:
            target, candidates = (options.resume if agent.session.exists(options.resume) else None), []
        if target is None:
            raise RequestError(f"ambiguous session {options.resume!r}: {', '.join(candidates[:8])}" if candidates
                               else f"no session found: {options.resume}")
    if not target:
        return
    holder = agent.session.held_by(target)      # asked first, so a refused session is not touched at all
    if holder is None:
        _load_session(agent, target)
        holder = agent.session.conflict         # somebody opened it in between
    if holder is not None:
        if not options.fork_if_busy:
            raise SessionInUseError(target, holder)
        agent.session.open(target)
        fork_session(agent)


def fork_session(agent: Any) -> str:
    """Move the agent from its active session to a copy of it; the original is not written. Returns the new id."""
    from axon.cli import fork_session as cli_fork
    old = agent.session.active_session_id
    problems: list[str] = []
    new_id = cli_fork(agent, problems.append)   # also reports success, so only a missing copy counts as a failure
    if not agent.session.exists(new_id):
        raise SDKError(f"could not copy session {old}: {problems[0] if problems else 'no transcript'}")
    _load_session(agent, new_id)
    return str(new_id)


def refresh_session(agent: Any) -> None:
    """Read the active session again if something was added to it since it was loaded."""
    if agent.session.changed():
        _load_session(agent, agent.session.active_session_id)


def _load_session(agent: Any, target: str) -> None:
    try:
        agent.session.open(target)
        agent.conversation = agent.session.load(target)
        agent.conversation.repair()
        agent.ledger = agent.session.load_ledger(target, agent.settings.model)
    except Exception as e:
        agent.session.release()
        raise SDKError(f"could not resume session {target}: {e}") from e
    try:
        from axon.agent.trace import load_traces
        agent.traces = load_traces(agent.settings.workspace, target, legacy_session_dir=agent.session.session_dir)
    except Exception:
        pass


def build_agent(options: AxonOptions | None = None, *, on_event: Callable[[Any], None] | None = None) -> Any:
    """Assemble an Agent exactly like ``axon`` does (no printing, no REPL, no stdin prompts)."""
    options = options or AxonOptions()
    settings = build_settings(options)
    on_approval = _approver(options)
    disallowed = _split_rules(options.disallowed_tools)
    provider = options.provider_instance
    try:
        from axon.cli import build_agent as cli_build_agent
        params = inspect.signature(cli_build_agent).parameters
    except (ImportError, AttributeError, TypeError, ValueError):
        cli_build_agent, params = None, {}
    try:
        if cli_build_agent is not None and (provider is None or "provider" in params):
            kwargs: dict[str, Any] = {"on_event": on_event, "on_approval": on_approval,
                                      "connect_mcp": bool(options.connect_mcp), "disallowed_tools": disallowed}
            if provider is not None:
                kwargs["provider"] = provider
            agent = cli_build_agent(settings, **kwargs)
        else:
            if provider is None:
                from axon.providers.registry import provider_for
                provider = provider_for(settings.model, settings)
            agent = _assemble_fallback(settings, provider, on_event, on_approval, disallowed)
    except SDKError:
        raise
    except Exception as e:
        raise SDKError(f"failed to start agent: {e}") from e

    # Headless: never open the live subagent monitor (it reads keys from the terminal).
    agent._interactive_monitor = lambda: False
    if options.system_prompt:
        extra = settings.append_system_prompt
        blocks = [{"type": "text", "text": options.system_prompt}]
        if extra:
            blocks.append({"type": "text", "text": extra})
        agent.system_blocks = lambda: [dict(b) for b in blocks]
    agent.session.lease_owner = "SDK"
    _resume(agent, options)
    return agent


# ─── running ───────────────────────────────────────────────────────────────

@dataclass
class Result:
    text: str
    is_error: bool
    stop_reason: str
    session_id: str
    cost_usd: float
    session_cost_usd: float
    usage: dict[str, int]
    duration_s: float
    iterations: int
    tool_calls: int
    error: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_event(cls, ev: dict[str, Any], events: list[dict[str, Any]] | None = None) -> Result:
        return cls(text=ev.get("result", ""), is_error=bool(ev.get("is_error")), stop_reason=ev.get("stop_reason", ""),
                   session_id=ev.get("session_id", ""), cost_usd=float(ev.get("cost_usd", 0.0)),
                   session_cost_usd=float(ev.get("session_cost_usd", 0.0)), usage=dict(ev.get("usage") or {}),
                   duration_s=float(ev.get("duration_s", 0.0)), iterations=int(ev.get("iterations", 0)),
                   tool_calls=int(ev.get("tool_calls", 0)), error=ev.get("error"), events=list(events or []))

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d.pop("events", None)
        return d


_DONE = object()
CLOSE_WAIT_S = 10.0           # how long close() waits for a cancelled turn
_CANCEL_AGAIN_S = 3.0         # a turn still running this long after a cancel is interrupted once more


def _interrupted_result() -> Any:
    from axon.agent.loop import TurnResult
    from axon.providers.base import Usage
    return TurnResult(final_text=INTERRUPTED_TEXT, stop_reason="interrupted", iterations=0, tool_calls_count=0,
                      usage=Usage())


class AxonSession:
    """A multi-turn conversation: each :meth:`query` continues the same session."""

    def __init__(self, options: AxonOptions | None = None, agent: Any = None) -> None:
        self.options = options or AxonOptions()
        self._queue: queue.Queue[Any] | None = None
        self._worker: threading.Thread | None = None
        self._cancel = threading.Event()
        self._interrupted = False        # this turn already got its interrupt: a second one would hit its clean-up
        self._closed = False
        self._lock = threading.Lock()
        self._turn_cost = 0.0
        self._started = False
        self.crash: BaseException | None = None      # what ended the last turn, when it was not the agent's own answer
        self.agent = agent if agent is not None else build_agent(self.options, on_event=self._on_event)
        if agent is not None:
            self.agent.on_event = self._on_event

    # Called from the worker thread and from tool threads.
    def _on_event(self, ev: Any) -> None:
        if self._cancel.is_set() and not self._interrupted and threading.current_thread() is self._worker:
            self._interrupted = True
            raise KeyboardInterrupt  # handled by the agent loop as a user interrupt
        q = self._queue
        if q is None:
            return
        try:
            d = event_to_dict(ev)
        except Exception:
            d = None
        if d is None:
            return
        if d["type"] in ("llm_call_end", "compaction"):
            try:
                self._turn_cost += float(d.get("cost") or 0.0)
            except (TypeError, ValueError):
                pass
        q.put(d)

    @property
    def session_id(self) -> str:
        return str(getattr(self.agent.session, "active_session_id", "") or "")

    def init_event(self) -> dict[str, Any]:
        s = self.agent.settings
        try:
            import axon
            version = getattr(axon, "__version__", "")
        except Exception:
            version = ""
        try:
            tools = list(self.agent.registry.names())
        except Exception:
            tools = []
        return {"type": "system", "subtype": "init", "session_id": self.session_id, "model": s.model,
                "provider": getattr(self.agent.provider, "name", ""), "workspace": str(s.workspace),
                "mode": s.mode, "trace_level": getattr(s, "trace_level", ""), "tools": tools,
                "max_turns": s.max_iterations, "axon_version": version}

    def cancel(self) -> None:
        """Interrupt the running turn, also while it is silent: a running command is killed and a model call aborted."""
        self._cancel.set()
        worker = self._worker
        stop = getattr(self.agent, "cancel_current_turn", None)
        if callable(stop) and worker is not None and worker.is_alive() and worker is not threading.current_thread():
            before, self._interrupted = self._interrupted, True
            if not stop():
                self._interrupted = before       # not delivered: the next event stops the turn

    def _work(self, prompt: str, q: queue.Queue[Any], typed_text: str | None = None, origin: str = "unknown") -> None:
        t0 = time.time()
        result: Any = None
        try:
            try:
                said = {"typed_text": typed_text, "origin": origin} if typed_text else {}
                result = self.agent.run_turn(prompt, **said)
            except KeyboardInterrupt:
                result = _interrupted_result()
            except BaseException as e:  # surfaced as a result event, never lost in the thread
                from axon.agent.loop import TurnResult
                from axon.providers.base import Usage
                self.crash = e
                result = TurnResult(final_text=f"Axon error: {type(e).__name__}: {e}", stop_reason="error",
                                    iterations=0, tool_calls_count=0, usage=Usage(), error=str(e))
            q.put((_DONE, result, time.time() - t0))
        except KeyboardInterrupt:       # a cancel that landed just after the turn: its result still counts
            q.put((_DONE, result or _interrupted_result(), time.time() - t0))
        if self._closed:                # close() gave up waiting for this turn: the session is free only now
            self._release()

    def _next(self, q: queue.Queue[Any], started: float) -> Any:
        """The next event. A cancel can end the worker before it reports: that counts as interrupted, not as a wait."""
        while True:
            alive = self._worker is not None and self._worker.is_alive()
            try:
                return q.get(timeout=0.5 if alive else 0)
            except queue.Empty:
                if not alive:
                    return (_DONE, _interrupted_result(), time.time() - started)

    def query(self, prompt: str, *, typed_text: str | None = None, origin: str = "unknown") -> Iterator[dict[str, Any]]:
        """Run one turn, yielding events as they happen; the last one has ``type == "result"``.

        Automatic memory learns only from ``typed_text`` with ``origin="user"``: pass the words a person typed, without
        what your program added to the prompt. Left out, the turn runs the same and nothing is remembered from it."""
        if not isinstance(prompt, str) or not prompt.strip():
            raise SDKError("prompt must be a non-empty string")
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                raise SDKError("a turn is already running in this session")
            q: queue.Queue[Any] = queue.Queue()
            self._queue = q
            self._cancel.clear()
            self._interrupted = self._closed = False
            self._turn_cost = 0.0
            self.crash = None
            if not self._started:
                self._started = True
                try:
                    self.agent.start_session("resume" if (self.options.resume or self.options.continue_session) else "startup")
                except Exception:
                    pass
            self._worker = threading.Thread(target=self._work, args=(prompt, q, typed_text, origin), name="axon-sdk-turn", daemon=True)
        yield self.init_event()
        started = time.time()
        if self._cancel.is_set():       # stopped before it began
            yield result_to_dict(self.agent, _interrupted_result(), 0.0, cost_usd=0.0)
            return
        # What Agent.run_turn_threaded does for its own thread: cancel_current_turn stops the turn that runs here.
        self.agent._turn_thread, self.agent._last_cancel_at = self._worker, 0.0
        self._worker.start()
        finished = False
        try:
            while True:
                item = self._next(q, started)
                if isinstance(item, tuple) and item and item[0] is _DONE:
                    _, result, elapsed = item
                    finished = True
                    yield result_to_dict(self.agent, result, elapsed, cost_usd=self._turn_cost)
                    return
                yield item
        finally:
            if not finished:
                self.cancel()  # consumer stopped iterating: stop the turn
            self._queue = None if finished else self._queue

    def run(self, prompt: str, *, typed_text: str | None = None, origin: str = "unknown") -> Result:
        events = list(self.query(prompt, typed_text=typed_text, origin=origin))
        return Result.from_event(events[-1], events)

    def close(self, reason: str = "exit") -> None:
        """Stop a running turn, wait for it (at most CLOSE_WAIT_S), end the session and let other processes open it."""
        self.cancel()
        worker, deadline = self._worker, time.monotonic() + CLOSE_WAIT_S
        while worker is not None and worker.is_alive() and time.monotonic() < deadline:
            worker.join(timeout=min(_CANCEL_AGAIN_S, max(0.0, deadline - time.monotonic())))
            if worker.is_alive():
                self.cancel()
        if self._started:
            try:
                self.agent.end_session(reason)
            except Exception:
                pass
            self._started = False
        self._closed = True
        if worker is None or not worker.is_alive():
            self._release()

    def _release(self) -> None:
        release = getattr(getattr(self.agent, "session", None), "release", None)
        if callable(release):
            release()

    def __enter__(self) -> AxonSession:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def query(prompt: str, options: AxonOptions | None = None, *, typed_text: str | None = None,
          origin: str = "unknown") -> Iterator[dict[str, Any]]:
    """One-shot: build an agent, run ``prompt``, yield JSON-serializable events. See :meth:`AxonSession.query`."""
    session = AxonSession(options)
    try:
        yield from session.query(prompt, typed_text=typed_text, origin=origin)
    finally:
        session.close()


def run(prompt: str, options: AxonOptions | None = None, *, typed_text: str | None = None, origin: str = "unknown") -> Result:
    """One-shot blocking call returning the final :class:`Result` (with all events)."""
    events = list(query(prompt, options, typed_text=typed_text, origin=origin))
    return Result.from_event(events[-1], events)


__all__ = ["AxonOptions", "AxonSession", "OptionLimits", "RequestError", "Result", "SDKError", "SessionInUseError", "build_agent", "build_settings",
           "event_to_dict", "result_to_dict", "usage_to_dict", "query", "run"]
