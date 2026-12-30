"""
Tool registry: lookup (with legacy-name aliases), allow/deny filtering, subsets for
subagents, and provider schema generation (Anthropic / OpenAI function format).
"""
from __future__ import annotations

import copy
import json
import math
from fnmatch import fnmatchcase
from typing import Any, Iterable, Iterator

from axon.agent.state import TASK_TOOLS
from axon.errors import ToolError
from axon.tools.base import Tool, ToolContext, reading_form

# Legacy or commonly hallucinated tool names → (canonical tool, preset args).
# Resolved by get()/subset(); never advertised to the model.
DEFAULT_ALIASES: dict[str, tuple[str, dict[str, Any]]] = {
    "LS": ("Ls", {}),
    "Agent": ("Task", {}),   # Claude Code renamed Task to Agent
    "list_dir": ("Ls", {}),
    "FileTree": ("Ls", {"depth": 3}),
    "read_file": ("Read", {}),
    "view_file": ("Read", {}),
    "write_file": ("Write", {}),
    "edit_file": ("Edit", {}),
    "grep_search": ("Grep", {}),
    "run_command": ("Bash", {}),
    "notebook_edit": ("NotebookEdit", {}),
    "ApplyPatch": ("Patch", {}),
    "apply_patch": ("Patch", {}),
    "CodeSymbols": ("CodeSearch", {"action": "symbols"}),
    "GoToDefinition": ("CodeSearch", {"action": "definition"}),
    "SemanticSearch": ("CodeSearch", {"action": "search"}),
}

_ARG_RENAMES: dict[str, dict[str, str]] = {
    # alias name → {legacy arg: canonical arg}
    "FileTree": {"max_depth": "depth"},
    "GoToDefinition": {"symbol": "query"},
    "read_file": {"file_path": "path"},
    "view_file": {"file_path": "path", "AbsolutePath": "path"},
}


class AliasTool(Tool):
    """A legacy name bound to a canonical tool with preset/renamed arguments."""
    hidden = True

    def __init__(self, alias: str, target: Tool, preset: dict[str, Any] | None = None,
                 renames: dict[str, str] | None = None) -> None:
        self.alias = alias
        self.target = target
        self.preset = dict(preset or {})
        self.renames = dict(renames or {})

    # Instance attributes shadow the ClassVars so permissions/UI see the target's traits.
    @property
    def name(self) -> str:  # type: ignore[override]
        return self.target.name

    @property
    def description(self) -> str:  # type: ignore[override]
        return self.target.description

    @property
    def schema(self) -> dict[str, Any]:  # type: ignore[override]
        return self.target.schema

    @property
    def readonly(self) -> bool:  # type: ignore[override]
        return self.target.readonly

    @property
    def default_permission(self) -> str:  # type: ignore[override]
        return self.target.default_permission

    def canonical_args(self, args: dict[str, Any] | None) -> dict[str, Any]:
        """The arguments the target tool receives (preset values, legacy names renamed). The permission engine
        judges these, so ``view_file(AbsolutePath=...)`` is checked as the path Read opens."""
        merged = dict(self.preset)
        for k, v in (args or {}).items():
            merged[self.renames.get(k, k)] = v
        return merged

    def run(self, args: dict[str, Any], ctx: ToolContext) -> str:
        return self.target.run(self.canonical_args(args), ctx)

    def render_call(self, args: dict[str, Any]) -> str:
        return self.target.render_call(args)

    def summarize(self, args: dict[str, Any], output: str, is_error: bool = False) -> str:
        return self.target.summarize(args, output, is_error)


def _matches(name: str, patterns: Iterable[str]) -> bool:
    if name in TASK_TOOLS:
        patterns = list(patterns)
        if _matches("TodoWrite", patterns):
            return True
    return any(fnmatchcase(name, p) or name.lower() == p.lower() for p in patterns)


def _sanitize_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Return a JSON-Schema object valid for both Anthropic input_schema and
    OpenAI function parameters (type=object, properties dict, required ⊆ properties)."""
    params = copy.deepcopy(schema) if isinstance(schema, dict) else {}
    params["type"] = "object"
    props = params.get("properties")
    if not isinstance(props, dict):
        props = {}
    params["properties"] = props
    req = params.get("required")
    if not isinstance(req, list):
        req = []
    params["required"] = [r for r in req if isinstance(r, str) and r in props]
    return params


class ToolRegistry:
    def __init__(self, tools: list[Tool] | None = None, *, aliases: dict[str, tuple[str, dict[str, Any]]] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self._aliases: dict[str, tuple[str, dict[str, Any]]] = dict(DEFAULT_ALIASES if aliases is None else aliases)
        for t in tools or []:
            self.register(t)

    # ── mutation ──
    def register(self, tool: Tool, *, replace: bool = True) -> None:
        if not replace and tool.name in self._tools:
            raise ToolError(f"Tool '{tool.name}' is already registered.")
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> Tool | None:
        """Remove a tool by name (or alias). Returns the removed tool, or None."""
        canonical = self._resolve_name(name)
        return self._tools.pop(canonical, None) if canonical else None

    def add_alias(self, alias: str, target: str, preset: dict[str, Any] | None = None) -> None:
        self._aliases[alias] = (target, dict(preset or {}))

    # ── lookup ──
    def _resolve_name(self, name: str) -> str | None:
        if name in self._tools:
            return name
        if name in self._aliases and self._aliases[name][0] in self._tools:
            return self._aliases[name][0]
        low = name.lower()
        for n in self._tools:
            if n.lower() == low:
                return n
        return None

    def get(self, name: str) -> Tool:
        if name in self._tools:
            return self._tools[name]
        if name in self._aliases:
            target, preset = self._aliases[name]
            if target in self._tools:
                if not preset and name not in _ARG_RENAMES:
                    return self._tools[target]
                return AliasTool(name, self._tools[target], preset, _ARG_RENAMES.get(name))
        canonical = self._resolve_name(name)
        if canonical:
            return self._tools[canonical]
        deferred = getattr(self._tools.get("ToolSearch"), "deferred", None)
        if isinstance(deferred, dict) and any(str(k).lower() == name.lower() for k in deferred):
            raise ToolError(
                f"Tool '{name}' is deferred and its schema is not loaded yet. Call ToolSearch with "
                f"query 'select:{name}' first, then call it again."
            )
        raise ToolError(
            f"Unknown tool '{name}'. Available tools: {', '.join(sorted(self.visible_names()))}"
        )

    def has(self, name: str) -> bool:
        return self._resolve_name(name) is not None

    __contains__ = has

    def __len__(self) -> int:
        return len(self._tools)

    def __iter__(self) -> Iterator[Tool]:
        return iter(list(self._tools.values()))

    @property
    def tools(self) -> dict[str, Tool]:
        return self._tools

    def all_tools(self) -> list[Tool]:
        return list(self._tools.values())

    def visible_tools(self) -> list[Tool]:
        """Tools advertised to the model (hidden internal tools excluded)."""
        return [t for t in self._tools.values() if not getattr(t, "hidden", False)]

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def visible_names(self) -> list[str]:
        return [t.name for t in self.visible_tools()]

    # ── schemas ──
    def schemas(self, provider_style: str = "anthropic", *, include_hidden: bool = False) -> list[dict[str, Any]]:
        """Export tool schemas, sorted by name for prompt-cache stability.

        provider_style "anthropic" → {name, description, input_schema};
        anything else (openai, deepseek, ...) → {"type": "function", "function": {...}}.
        """
        out: list[dict[str, Any]] = []
        pool = self.all_tools() if include_hidden else self.visible_tools()
        for t in sorted(pool, key=lambda x: x.name):
            params = _sanitize_schema(t.schema)
            desc = str(t.description or "").strip()
            if provider_style == "anthropic":
                out.append({"name": t.name, "description": desc, "input_schema": params})
            else:
                out.append({
                    "type": "function",
                    "function": {"name": t.name, "description": desc, "parameters": params},
                })
        return out

    # ── derived registries ──
    def subset(
        self,
        names: Iterable[str] | None = None,
        readonly_only: bool = False,
        *,
        allow: Iterable[str] | None = None,
        deny: Iterable[str] | None = None,
    ) -> ToolRegistry:
        """New registry restricted to `names` (aliases resolved; unknown names ignored),
        optionally only read-only tools, then filtered by allow/deny glob patterns."""
        if names is None:
            selected = list(self._tools.values())
        else:
            wanted: list[str] = []
            for n in names:
                canonical = self._resolve_name(str(n))
                if canonical and canonical not in wanted:
                    wanted.append(canonical)
            selected = [self._tools[n] for n in wanted]
        if readonly_only:
            selected = [reading_form(t) for t in selected if t.readonly or t.name == "ExitPlanMode"]
        reg = ToolRegistry(selected, aliases=self._aliases)
        if allow is not None or deny is not None:
            return reg.filtered(allow=allow, deny=deny)
        return reg

    def filtered(self, allow: Iterable[str] | None = None, deny: Iterable[str] | None = None) -> ToolRegistry:
        """Apply allow (keep only matching; None = keep all) then deny (drop matching) glob patterns,
        e.g. allow=["Read", "Grep", "mcp__github__*"], deny=["Bash"]."""
        allow_l = list(allow) if allow is not None else None
        deny_l = list(deny or [])
        kept = []
        for t in self._tools.values():
            if allow_l is not None and not _matches(t.name, allow_l):
                continue
            if deny_l and _matches(t.name, deny_l):
                continue
            kept.append(t)
        return ToolRegistry(kept, aliases=self._aliases)


# ── argument check ──
# Names the tools read besides their schema: extra → the schema argument it stands in for (None: its own thing).
_EXTRA_ARGS: dict[str, dict[str, str | None]] = {
    "Read": {"file_path": "path"},
    "Write": {"file_path": "path"},
    "Edit": {"file_path": "path"},
    "MultiEdit": {"file_path": "path"},
    "LSP": {"file_path": "path"},
    "Patch": {"diff": "patch"},
    "NotebookEdit": {"cell_number": "cell_index", "path": "notebook_path", "source": "new_source", "action": "edit_mode"},
    "Grep": {"case_insensitive": "-i"},
    "BashOutput": {"bash_id": "shell_id"},
    "KillShell": {"bash_id": "shell_id"},
    "Ls": {"include_hidden": None, "max_depth": "depth"},
    "CodeSearch": {"symbol": "query", "file_hint": None},
    "Task": {"subtask": "prompt"},
    "SendMessage": {"summary": "message"},
    "Skill": {"name": "skill"},
    "AskUserQuestion": {"question": "questions", "options": None, "multiSelect": None, "header": None},
}
_NOT_REQUIRED = {("Bash", "description")}                        # listed as required, but a call without it has always run
_STRING_AS_IS = {("AskUserQuestion", "questions"), ("Ls", "ignore")}   # list arguments their tool also reads from a string
_NO_NUMBER_TEXT = {("Write", "content")}                         # a file's content is never guessed from a number
_NO_NUL = frozenset({"path", "file_path", "notebook_path", "command", "pattern", "glob", "url"})
_TRUE, _FALSE = ("1", "true", "yes", "y", "on"), ("0", "false", "no", "n", "off")
_TYPE_WORDS = {"string": "a string", "integer": "an integer", "number": "a number", "boolean": "true or false",
               "array": "a list", "object": "an object"}


def _coerce(value: Any, kind: str) -> Any:
    """*value* as the schema's *kind*; raises ValueError when that would be a guess."""
    if kind == "string":
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
    elif kind in ("integer", "number"):
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            if isinstance(value, int):
                return value
            number = float(value)
            if kind == "number":
                return number
            if number == int(number):   # inf and nan raise here
                return int(number)
    elif kind == "boolean":
        if isinstance(value, (bool, int)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in _TRUE + _FALSE:
            return value.strip().lower() in _TRUE
    elif kind == "array":
        if isinstance(value, list):
            return value
    elif kind == "object":
        if isinstance(value, dict):
            return value
    else:
        return value    # no single known type: the tool decides
    raise ValueError


def _json_list(text: str) -> Any:
    """The list in a JSON text, as some models send one; otherwise the text itself."""
    try:
        value = json.loads(text)
    except ValueError:
        return text
    return value if isinstance(value, list) else text


def check_args(tool: Tool, args: dict[str, Any] | None, called: str = "") -> dict[str, Any]:
    """The arguments *tool* should run with, checked against its schema. A missing, unknown or wrongly typed
    argument raises a ToolError that names it. Unambiguous forms ("5" for an integer) are converted. An MCP
    server gets its arguments as the model sent them; they are only checked. ``called``: the name the model used;
    under a legacy name, extra arguments are dropped as they always were."""
    merged = tool.canonical_args(args) if isinstance(tool, AliasTool) else dict(args or {})
    name = tool.name
    schema = tool.schema if isinstance(tool.schema, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = [r for r in (schema.get("required") or []) if isinstance(r, str)]
    extras = _EXTRA_ARGS.get(name, {})
    legacy = called in DEFAULT_ALIASES or isinstance(tool, AliasTool)
    if name == "Grep" and "context" in merged:
        merged.setdefault("-C", merged.pop("context"))
    if name == "Bash" and "timeout" in merged:    # other agents' Bash takes milliseconds
        ms = merged.pop("timeout")
        if ms not in (None, "") and "timeout_s" not in merged:
            try:
                merged["timeout_s"] = max(1, math.ceil(_coerce(ms, "number") / 1000))
            except (ValueError, OverflowError):
                raise ToolError("Bash: argument 'timeout' must be a number of milliseconds.") from None
    out: dict[str, Any] = {}
    for key, value in merged.items():
        canonical = key if key in props else extras.get(key)
        if key not in props and key not in extras and schema.get("additionalProperties") is False:
            if value is None or legacy:
                continue
            allowed = ", ".join(props) or "none"
            raise ToolError(f"{name}: unknown argument '{str(key)[:60]}'. Allowed: {allowed}.")
        spec = props.get(canonical) if canonical else None
        kind = spec.get("type") if isinstance(spec, dict) else None
        if isinstance(value, str):
            if any("\ud800" <= c <= "\udfff" for c in value):
                raise ToolError(f"{name}: argument '{key}' contains lone surrogate characters that are not text.")
            if key in _NO_NUL and "\x00" in value:
                raise ToolError(f"{name}: argument '{key}' must not contain NUL characters.")
        if not isinstance(kind, str):
            out[key] = value
            continue
        if value is None or (value == "" and kind in ("integer", "number", "boolean")):
            if key not in required:
                continue    # the same as leaving it out
            value = None
        if value is not None and not (isinstance(value, str) and (name, canonical) in _STRING_AS_IS):
            try:
                if kind == "string" and not isinstance(value, str) and (name, canonical) in _NO_NUMBER_TEXT:
                    raise ValueError
                if kind == "array" and isinstance(value, str) and tool.default_permission == "allow":
                    value = _json_list(value)      # never for a tool that asks: the person would approve what was not shown
                value = _coerce(value, kind)
            except (ValueError, OverflowError):
                got = {bool: "true or false", int: "a number", float: "a number", str: repr(value)[:40],
                       list: "a list", dict: "an object"}.get(type(value), type(value).__name__)
                how = " Send the JSON list itself, not a string that holds one." if kind == "array" and isinstance(value, str) else ""
                raise ToolError(f"{name}: argument '{key}' must be {_TYPE_WORDS.get(kind, kind)}, got {got}.{how}") from None
        if value is not None:
            out[key] = value
    for key in required:
        if key not in out and (name, key) not in _NOT_REQUIRED and not any(extras.get(k) == key for k in out):
            raise ToolError(f"{name}: missing required argument '{key}'.")
    return dict(args or {}) if name.startswith("mcp__") else out


def create_default_registry() -> ToolRegistry:
    from axon.tools import create_default_registry as _create
    return _create()
