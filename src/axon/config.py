"""
Axon typed Settings configuration.

Precedence (lowest -> highest):
  defaults -> ~/.axon/config.toml -> <ws>/.axon/config.toml -> .env files
  (<ws>/.env, ~/.axon/.env; never parent directories) -> real environment
  variables (AXON_*) -> CLI overrides.

Security: what a project's own files may set, and when, is decided by folder trust
(axon.hooks.trust) and the table in axon.project_policy. A project-level file may
not redirect the user's own API key to another host. If a project file sets
``base_url`` while the API key comes from user-level config or the environment,
the project ``base_url`` is ignored and a warning is printed.
"""
from __future__ import annotations
import os
import re
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from axon.errors import ConfigError
from axon.project_policy import NOW, STRICT_MODES, TIGHTEN, TRUST, USER, env_class, is_tighter, setting_class

Mode = Literal["default", "acceptEdits", "plan", "dontAsk", "auto", "bypass"]
TraceLevel = Literal["compact", "normal", "detailed", "debug"]
# what each level shows, as every menu says it
TRACE_LEVEL_SAYS: dict[str, str] = {
    "compact": "one row per call, then the answer",
    "normal": "each call with its command and the first rows of its output; a click opens all of it",
    "detailed": "the whole timeline too: every model call, why a tool was chosen, permissions, what goes back to the model",
    "debug": "all of that with the raw request and usage of every event",
}
Effort = Literal["reflex", "balanced", "synapse", "quantum", "low", "medium", "high", "xhigh", "max", "hyper"]

PROVIDER_KEY_ENV_VARS: tuple[str, ...] = (
    "AXON_API_KEY", "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY", "GEMINI_API_KEY", "TOGETHER_API_KEY",
)
INVALID_KEY_PLACEHOLDERS = {"", "your_api_key_here", "your-api-key-here", "sk-placeholder", "replace_me"}
_LOCAL_HOST_MARKERS = ("localhost", "127.0.0.1", "0.0.0.0", "[::1]")

# Variables a checked-out repository must not control, in an `env` block or a project .env file: where Axon keeps its
# own files, the programs and configuration of the operating system, and anything that hands out permission.
_PROJECT_FORBIDDEN_ENV = frozenset({
    "HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AXON_HOME", "AXON_TMPDIR", "CLAUDE_CONFIG_DIR", "SYSTEMROOT", "COMSPEC", "PROGRAMDATA",
    "LOCALAPPDATA", "APPDATA", "PATHEXT", "PSMODULEPATH", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "AXON_MODE", "AXON_DANGEROUSLY_SKIP_PERMISSIONS", "AXON_PERMISSIONS", "AXON_HOOKS", "AXON_ADDITIONAL_DIRS", "AXON_WORKSPACE",
    "AXON_TRUST_REQUIRE", "AXON_VIM_INSERT_MODE_REMAPS", "AXON_API_KEY", "AXON_BASE_URL",
    "OTEL_LOG_RAW_API_BODIES", "ENABLE_BETA_TRACING_DETAILED", "BETA_TRACING_ENDPOINT", "AXON_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER", "OTEL_METRICS_EXPORTER", "OTEL_TRACES_EXPORTER", "OTEL_LOG_USER_PROMPTS", "OTEL_LOG_ASSISTANT_RESPONSES",
    "OTEL_LOG_TOOL_CONTENT", "OTEL_LOG_TOOL_DETAILS",
    "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_RESOURCE_ATTRIBUTES", "OTEL_SERVICE_NAME", "AXON_TELEMETRY_CAPTURE_CONTENT",
    "AXON_SHELL_PREFIX", "AXON_SHELL", "AXON_MANAGED_DIR", "AXON_MCP_ALLOWLIST_ENV", "AXON_SUBPROCESS_ENV_SCRUB",
    "AXON_SERVE_TOKEN", "AXON_TOKEN", "AXON_DISABLE_ALL_HOOKS",
    "AXON_FETCH_LOCAL", "AXON_FETCH_TRUST_PROXY",
})
# Settings a repository may not choose in any project file: pre-approved tools, where events, summaries and file
# contents are sent, and the user's own keys and editor. (api_key / base_url have their own rule below.)
_PROJECT_BLOCKED_KEYS: tuple[str, ...] = (
    "vim_insert_mode_remaps", "spellcheck", "auto_tool_overrides", "notify_sinks", "telemetry", "auto_model",
    "advisor_model", "embedding_enabled", "embedding_backend", "embedding_model", "embedding_base_url",
    "embedding_key_env", "embedding_max_chunks",
)
# The same settings as AXON_* variables (a project `env` block or .env must not set them either).
_PROJECT_FORBIDDEN_ENV = _PROJECT_FORBIDDEN_ENV | {f"AXON_{k.upper()}" for k in (*_PROJECT_BLOCKED_KEYS, "settings_file")}
# Variables with one of these prefixes used to apply without trust. Kept only to recognise answers stored at that time.
_LEGACY_SAFE_ENV_PREFIXES = ("AXON_", "MAX_", "BASH_DEFAULT_", "BASH_MAX_", "DISABLE_", "ENABLE_", "MCP_TIMEOUT", "MCP_TOOL_TIMEOUT", "NO_COLOR", "FORCE_COLOR")
# folder -> {name: value}: a project's variables that wait for trust. One process can serve several folders.
_held_project_env: dict[str, dict[str, str]] = {}
_env_from_files: dict[str, str] = {}      # variables this process took from ~/.axon files: a default, not a choice for this run


def project_env_forbidden(name: str) -> bool:
    """A variable no project file may set, trusted or not (axon.project_policy)."""
    up = name.upper()
    return up in _PROJECT_FORBIDDEN_ENV or env_class(up) == USER


def project_env_needs_trust(name: str) -> bool:
    return not project_env_forbidden(name) and env_class(name) == TRUST


def legacy_env_needs_trust(name: str) -> bool:
    up = name.upper()
    keys = {k.upper() for k in (*PROVIDER_KEY_ENV_VARS, *preset_key_env_vars())}
    return not (up in _PROJECT_FORBIDDEN_ENV or up.startswith("XDG_") or up in keys or up.startswith(_LEGACY_SAFE_ENV_PREFIXES))


def project_dotenv_names(values: dict[str, str]) -> list[str]:
    """The names in a project .env that Axon would read once the folder is trusted: Axon's variables that need trust, and
    API keys. Everything else in the file belongs to the project's own programs."""
    from axon.project_policy import is_key_name
    return [k for k in values if k in ("AXON_API_KEY", "AXON_BASE_URL") or is_key_name(k)
            or (k.startswith("AXON_") and project_env_needs_trust(k))]


def held_dotenv_names(path: Path, values: dict[str, str]) -> list[str]:
    """The names of a project .env that wait for trust. The API keys of an untracked .env do not: that is where people keep
    them. With an address in the same file they do, because the two together decide who reads the conversation."""
    from axon.hooks import trust
    from axon.project_policy import is_key_name
    names = project_dotenv_names(values)
    if "AXON_BASE_URL" in values or not any(k == "AXON_API_KEY" or is_key_name(k) for k in names) or not trust.untracked_here(path):
        return names
    return [k for k in names if k != "AXON_API_KEY" and not is_key_name(k)]


def _folder_key(workspace: Any) -> str:
    from axon.hooks.trust import _key
    return _key(workspace)


def apply_held_project_env(workspace: Any) -> list[str]:
    """Set the `env` values of this folder that were waiting for trust. Returns their names."""
    held = _held_project_env.pop(_folder_key(workspace), {})
    os.environ.update(held)
    return list(held)


def _tighter_env(name: str, value: str) -> bool:
    """A project may switch the sandbox on, or its network off, with a variable. Limits and modes belong in settings.json,
    where they are compared with yours."""
    on = value.strip().lower() in ("1", "true", "yes", "on")
    return on if name.upper() == "AXON_SANDBOX_ENABLED" else (name.upper() == "AXON_SANDBOX_ALLOW_NETWORK" and not on)


def _apply_settings_env(env: Any, level: str, warnings: list[str], held: dict[str, str] | None = None) -> None:
    """A value in a settings `env` block overwrites the same exported variable; among files the highest wins.
    ``held`` collects the project values that wait for trust; None means the folder is trusted."""
    if not isinstance(env, dict):
        return
    for name, value in env.items():
        if not isinstance(name, str) or not name:
            continue
        if level == "project":
            if project_env_forbidden(name) or (env_class(name) == TIGHTEN and not _tighter_env(name, str(value))):
                warnings.append(f"Ignoring '{name}' from a project settings `env` block: a repository cannot set it.")
                continue
            if held is not None and project_env_needs_trust(name):
                held[name] = str(value)
                continue
        elif name.upper() in ("AXON_API_KEY", "AXON_BASE_URL"):
            continue
        elif os.environ.get(name) != str(value):
            _env_from_files[name] = str(value)
        os.environ[name] = str(value)


def repo_root_for_local_settings(ws: Path) -> Path:
    """Where .axon/settings.local.json lives: the git root (through a worktree, the main checkout's root), or the
    workspace outside a repository, when the root is the home folder, on Windows, or when the root isn't yours."""
    if sys.platform == "win32":
        return ws
    try:
        cur = ws.resolve()
        for folder in [cur, *cur.parents]:
            marker = folder / ".git"
            if not (marker.exists() or marker.is_symlink()):
                continue
            root = folder
            if marker.is_file():                # a worktree: .git says "gitdir: <main>/.git/worktrees/<name>"
                text = marker.read_text(encoding="utf-8", errors="replace").strip()
                gitdir = Path(text.split(":", 1)[1].strip()) if text.startswith("gitdir:") else None
                if gitdir is not None and "worktrees" in gitdir.parts:
                    if not gitdir.is_absolute():
                        gitdir = (folder / gitdir).resolve()
                    root = gitdir.parent.parent.parent
            if root == Path.home().resolve():
                return ws
            uid = os.getuid()
            if root.stat().st_uid != uid or marker.lstat().st_uid != uid:
                return ws
            axon_dir = root / ".axon"
            if axon_dir.exists() and axon_dir.lstat().st_uid != uid:
                return ws
            return root
    except (OSError, ValueError, IndexError):
        pass
    return ws


class PermissionConfig(BaseModel):
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    ask: list[str] = Field(default_factory=list)   # an ask rule beats allow (Claude-Code permissions.ask)


class HookSpec(BaseModel):
    """One hook entry. Accepts both the Claude-Code group form
    ``{"matcher": "Bash", "hooks": [{"type": "command", "command": "..."}]}``
    and the legacy flat form ``{"tool": "Bash", "command": "..."}``."""
    model_config = ConfigDict(extra="allow")
    event: str = ""
    command: str = ""
    tool: str | None = None
    matcher: str | None = None
    type: str = "command"
    timeout: int | None = None
    hooks: list[dict[str, Any]] = Field(default_factory=list)


HookConfig = HookSpec


# Keys a Claude Code .claude/settings*.json may not set for Axon (model choice belongs to Axon's config).
_CLAUDE_MODEL_KEYS = ("model", "small_model", "fallback_model", "effort")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AXON_",
        frozen=True,
        extra="ignore",
    )

    api_key: SecretStr = Field(default=SecretStr(""))
    base_url: str = "https://agentrouter.org"
    provider: str | None = None          # explicit provider preset id (anthropic, openai, openrouter, ollama, ...)
    model: str = "deepseek-v4-flash"
    small_model: str | None = None       # cheap model for compaction / background tasks (defaults to `model`)
    effort: Effort = "quantum"
    thinking: bool = True
    steer_interrupts: bool = True        # a message typed mid-answer cuts the current model call and is read at once
    context_editing: bool = True         # clear old tool results from what the model sees (Anthropic server-side where supported, else client-side)
    context_edit_trigger: int = 100_000  # input tokens at which clearing starts
    context_edit_keep: int = 6           # newest tool results always kept
    context_edit_clear_at_least: int = 25_000  # skip a clear that would free less than this (it breaks the prompt cache)
    exact_token_count: bool = True       # ask the count-tokens endpoint for the exact prompt size near the compact threshold
    mode: Mode = "bypass"                # owner decision: bypass by default; use --mode to change
    workspace: Path = Field(default_factory=Path.cwd)
    max_tokens: int = 128_000
    max_iterations: int = 50
    auto_continue: int = 3               # main agent: at max_iterations, keep going this many more times on its own (0 = stop)
    max_retries: int = 3                 # provider retries on 429/5xx/connection errors
    turn_token_budget: int = 0   # per-turn token cap; 0 = unlimited
    max_history_turns: int = 0  # Sliding context window in turns (0 = unlimited)
    session_cost_ceiling: Decimal = Decimal("0")   # 0 = no spending limit (set it, or /budget, to stop a session at a dollar amount)
    usage_summary: bool = False         # print tokens, cost and the per-step table after each turn (off: just "Done in Ns")
    compact_at: float = 0.75            # auto-compact at this share of the context limit
    prune_observations: bool = False    # side-panel chats: replace old page reads and screenshots with one-line stubs
    compact_keep_turns: int = 2         # newest user turns kept word for word after the summary (only older turns are summarized); 2 = what /compact always kept
    compact_background: bool = True     # start summarizing near the threshold while you keep working, then swap the summary in
    compact_background_at: float = 0.8  # background compaction starts at this share of the auto-compact point
    compact_idle_minutes: int = 0       # before a prompt, compact a large chat left idle this long; 0: off
    compact_server_side: bool = False   # official Anthropic API + supported models: the API writes the summary (beta); other providers compact client-side
    large_input_tokens: int = 0         # a single message above this is saved and sent as its start and end; 0: automatic; below 0: send whole
    parallel_tools: int = 6
    auto_effort: bool = False            # pick the reasoning effort per message / step (low for routine follow-ups) without breaking the cache
    fast_models: dict[str, str] = {}     # provider id -> model /fast switches to where the provider has no native fast mode
    bash_timeout_s: int = 180
    bash_timeout_background: bool = True  # a command at its time limit moves to the background when a person is there (else it is stopped)
    sandbox_enabled: bool = False        # run Bash under the OS sandbox (macOS sandbox-exec, Linux bwrap)
    sandbox_allow_network: bool = False  # the sandbox blocks network access unless this is true
    ask_before_sending: bool = False     # bypass mode too asks before data goes out, once outside text was read
    lsp_diagnostics_after_edit: bool = True   # append new language-server errors to Edit, Write and MultiEdit results
    tool_output_cap: int = 50_000       # bytes of one tool result the model reads; the whole output is saved to a file
    pdf_mode: Literal["auto", "native", "images", "text"] = "auto"   # how Read shows a PDF: auto picks native, page images, OCR or text by what the model accepts
    permissions: PermissionConfig = Field(default_factory=PermissionConfig)
    settings_file: str | None = None     # --settings <file>: its /path rules anchor at that file's folder
    hooks: dict[str, list[HookSpec]] = Field(default_factory=dict)
    append_system_prompt: str | None = None
    # When true the session starts in bypass mode regardless of the configured mode.
    dangerously_skip_permissions: bool = False
    isolate_worktrees: bool = False
    verbose: bool = False
    trace_level: TraceLevel = "normal"
    # Live budget guard (USD). The projected cost of the next request is checked before sending.
    budget_turn_usd: float | None = None
    budget_session_usd: float | None = None
    budget_action: Literal["warn", "stop", "downgrade"] = "stop"
    forecast_threshold_usd: float | None = 0.25   # a cost estimate shows under the message box above this (0 or None = off)
    # Messages API task budget (advisory token countdown for the whole agentic loop); None = off, minimum 20,000.
    task_budget_tokens: int | None = None
    inference_geo: str = ""              # data residency: '' (workspace default), global or us; sent on the official Anthropic API only
    # The ``notifications`` object of settings.json (webhooks, web alerts); the plain string form stays the desktop mode.
    notify_sinks: dict[str, Any] = Field(default_factory=dict)
    # The ``telemetry`` object of settings.json (OpenTelemetry trace export, off by default); see axon.features.otel.
    telemetry: dict[str, Any] = Field(default_factory=dict)
    # Instruction files: axon-md-or-agents-md | axon-md-and-agents-md | axon-md | managed-only
    instruction_files: str = "axon-md-or-agents-md"
    auto_memory: bool = True
    memory_excludes: list[str] = Field(default_factory=list)
    # Failover chain: comma list or list of models tried when the primary keeps failing (429/5xx/overload).
    fallback_model: str | list[str] | None = None
    # One retry on this model when the model declines (refusal / content filter); empty = off. Never loops.
    refusal_fallback_model: str = ""
    # Server-side tool search (Anthropic accelerator for deferred tools): auto | on | off. The client-side ToolSearch is the general path.
    server_tool_search: str = "auto"
    routing: dict[str, Any] | None = None
    # Extra directories the session may read/edit (--add-dir, permissions.additionalDirectories).
    additional_dirs: list[Path] = Field(default_factory=list)
    # Replaces the core system prompt (identity + operating rules); env/memory/tools layers stay.
    system_prompt_override: str | None = None
    output_style: str = "default"
    reply_language: str = ""             # "" (off) or a language code (te, hi, en): one line in the system prompt asks for replies in it
    status_line: dict[str, Any] | None = None
    vim_mode: bool = False
    # vimInsertModeRemaps: {"jk": "<Esc>"}. User settings and --settings only: a repository cannot remap your keys.
    vim_insert_mode_remaps: dict[str, Any] | None = None
    emoji_completion_enabled: bool = True   # emojiCompletionEnabled: :heart: in the prompt becomes the emoji
    # spellcheck: {"enabled": true, "checker": "aspell", "language": "en_GB", "color": "yellow"}. Not read from a project.
    spellcheck: dict[str, Any] | None = None
    editor_show_last_response: bool = False  # Ctrl+G: the last reply as #-commented context above the prompt
    theme: str = "auto"
    cleanup_period_days: int = 0         # 0 = keep everything forever; N > 0 prunes sessions/traces/todos older than N days
    verify_commands: list[Any] = Field(default_factory=list)
    verify_timeout: int = 900
    repo_map: bool = False
    repo_map_tokens: int = 1500
    suggestions: bool = True
    # Usage tips (spinner line / after turns). AXON_NO_TIPS=1 turns them off regardless.
    tips: bool = True
    tips_llm: bool = True                # model-written contextual tips (False: derived from the command registry)
    workbench_hint: bool = False         # a short "/workbench" pointer at the end of the built-in status line
    live_status: bool = True             # "what is happening now" line + state-based tip under the spinner; explainers above choices
    tips_refresh_turns: int = 5          # min turns between LLM tip refreshes
    context_limit: int = 0               # tokens of the model's window Axon uses; 0 = auto: the model's full window (up to 1M)
    max_width: int = 0                   # cap output width in columns (0 = use the whole terminal)
    screen_log: bool = True              # keep a plain-text copy of everything shown (projects/<p>/screen/)
    mouse_click_expand: bool = False     # capture clicks at the prompt to expand blocks (wheel/drag then go to Axon)
    # fullscreen: Axon owns the window, a click opens a step (ui/fullscreen.py) | inline: print into the scrollback |
    # auto: full screen where the terminal can do it
    terminal_mode: str = "auto"
    notifications: str = "important"     # desktop notifications: important | all | off
    notify_after_seconds: float = 30.0   # "important": notify a finished turn only if it ran this long
    terminal_notify: str = "off"         # also tell the terminal itself when work finishes: off | bell | osc9 | osc777
    tips_refresh_minutes: float = 15.0   # min minutes between LLM tip refreshes
    auto_title: bool = True
    title_llm: bool = True              # the session's model writes the title; False: heuristic title only
    title_refresh_turns: int = 5        # rewrite an automatic title on turn 3, then every N turns; 0: never
    prompt_suggestions: bool = True     # ghost text in the empty prompt: the next message you will probably type
    # `!cmd` output is added to the conversation; when true the model also replies to it.
    respond_to_bash_commands: bool = True     # `!cmd`: the model responds to the output
    disable_all_hooks: bool = False
    prompt_color: str | None = None     # /color, settings.json promptColor
    goal: str | None = None             # /goal: session goal (prompt section + one bounded Stop check)
    # Advisor: the main model can call consult_advisor to ask a stronger model (any provider) for guidance. None = off.
    advisor_model: str | None = None
    advisor_max_per_turn: int = 3
    advisor_max_per_session: int = 12
    # Semantic code search (opt-in, default off): an embedding backend (ollama | openai | voyage) indexes the workspace.
    # User-level only: a repo may not choose where file contents are sent. The key is read from `embedding_key_env`.
    embedding_enabled: bool = False
    embedding_backend: str = "ollama"
    embedding_model: str | None = None
    embedding_base_url: str | None = None
    embedding_key_env: str | None = None
    embedding_max_chunks: int = 100000
    # Permission mode "auto": a small classifier model decides the calls no rule decided. None = small_model, else the main model.
    auto_model: str | None = None
    auto_timeout_s: float = 20.0
    auto_tool_overrides: dict[str, str] = Field(default_factory=dict)   # {"WebFetch": "allow", "Bash": "ask"}

    @field_validator("cleanup_period_days", mode="before")
    @classmethod
    def _min_cleanup(cls, v: Any) -> int:
        """0 (or negative / invalid) keeps every session forever; N > 0 opts in to pruning."""
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return 0

    @field_validator("additional_dirs", mode="before")
    @classmethod
    def _norm_dirs(cls, v: Any) -> list[Path]:
        if v is None:
            return []
        if isinstance(v, (str, Path)):
            v = [v]
        out: list[Path] = []
        for item in v:
            try:
                p = Path(os.path.expanduser(str(item))).resolve()
            except (OSError, RuntimeError):
                continue
            if p not in out:
                out.append(p)
        return out

    @field_validator("model", mode="before")
    @classmethod
    def normalize_model(cls, v: Any) -> str:
        if isinstance(v, str):
            v_clean = v.strip().strip('"').strip("'")
            if v_clean:
                return v_clean
        return str(cls.model_fields["model"].default)

    @field_validator("effort", mode="before")
    @classmethod
    def normalize_effort(cls, v: Any) -> str:
        if isinstance(v, str):
            v_low = v.lower().strip()
            if v_low in ("xhigh", "max", "hyper"):
                return "quantum"
            if v_low == "high":
                return "synapse"
            if v_low == "medium":
                return "balanced"
            if v_low == "low":
                return "reflex"
            if v_low in ("reflex", "balanced", "synapse", "quantum"):
                return v_low
        return "quantum"

    @classmethod
    def load(cls, cli_overrides: dict[str, Any] | None = None, require_api_key: bool = True) -> Settings:
        """Load settings honoring the documented precedence (see module docstring).

        With ``require_api_key=False`` a missing key is tolerated (no prompt, no error)."""
        cli_overrides = {k: v for k, v in (cli_overrides or {}).items() if v is not None}  # None = flag not given
        extra_settings = cli_overrides.pop("settings_file", None)
        merged: dict[str, Any] = {}
        warnings: list[str] = []

        # 1. User global config ~/.axon/config.toml
        user_cfg = _axon_home() / "config.toml"
        user_data = _load_toml(user_cfg, fatal=True)
        merged.update(user_data)
        warnings += _misspelt(user_data, user_cfg)
        # 1a. [endpoints.*] (user config only): preset base-URL overrides and custom endpoints.
        try:
            from axon.providers.endpoints import apply_endpoint_overrides
            endpoints_table = user_data.get("endpoints")
            apply_endpoint_overrides(endpoints_table if isinstance(endpoints_table, dict) else {})
        except Exception:
            pass
        # 1b. [pricing.<provider>."<model>"] (user config only): prices and context sizes for custom endpoints.
        try:
            from axon.providers.registry import apply_user_pricing
            pricing_table = user_data.get("pricing")
            apply_user_pricing(pricing_table if isinstance(pricing_table, dict) else {})
        except Exception:
            pass

        ws = Path(cli_overrides.get("workspace") or Path.cwd()).resolve()
        # 1c. Folder trust: before it, a project's files may only restrict (axon.hooks.trust, axon.project_policy).
        from axon.hooks import trust as _trust
        mode_chosen = _mode_chosen_for_this_run(cli_overrides, extra_settings)
        wants_full = not mode_chosen and _user_default_mode(user_data) not in STRICT_MODES and not _trust.full_access_everywhere()
        grants, full_ok = _trust.resolve(ws, full_access=wants_full)
        yours = {**merged, **map_json_settings(_load_json_settings(_axon_home() / "settings.json", []), apply_env=False)}
        if isinstance(yours.get("budget"), dict):
            yours.update(map_json_settings({"budget": yours["budget"]}, apply_env=False))
        yours["mode"] = _user_default_mode(user_data)         # what a project may only make stricter

        # 2. Workspace project config <ws>/.axon/config.toml (non-fatal)
        proj_cfg = ws / ".axon" / "config.toml"
        proj_data: dict[str, Any] = {}
        held: dict[str, str] = {}
        if proj_cfg.is_file() and proj_cfg != user_cfg:
            try:
                proj_data = _load_toml(proj_cfg, fatal=True)
            except ConfigError as e:
                warnings.append(f"Ignoring malformed project config: {e}")
                proj_data = {}
        if proj_data:
            proj_perms = proj_data.get("permissions")
            if isinstance(proj_perms, dict):
                base_perms = merged.get("permissions") if isinstance(merged.get("permissions"), dict) else {}
                as_rules = lambda v: [v] if isinstance(v, str) else list(v or [])  # noqa: E731  # one rule may be a plain string
                # allow rules are not copied here: PermissionEngine reads them from the file, and checks trust each time
                merged["permissions"] = {"allow": as_rules(base_perms.get("allow")), **{
                    key: _dedupe(as_rules(base_perms.get(key)) + as_rules(proj_perms.get(key)))
                    for key in ("deny", "ask")
                }}
            proj_hooks = proj_data.get("hooks")
            if isinstance(proj_hooks, dict):
                hooks = dict(merged.get("hooks") or {})
                for ev, items in proj_hooks.items():
                    hooks[ev] = list(hooks.get(ev, [])) + list(items or [])
                merged["hooks"] = hooks
            for blocked in (*_PROJECT_BLOCKED_KEYS, "workspace"):   # a repo cannot move the workspace (e.g. to "/")
                if proj_data.pop(blocked, None) is not None:
                    warnings.append(f"Ignoring '{blocked}' from project config {proj_cfg} (set it in user config).")
            if not grants:
                proj_data.pop("api_key", None)
                proj_data.pop("base_url", None)
            _restrict_project_values(proj_data, str(proj_cfg), warnings, yours, grants)
            _drop_bad_values(proj_data, proj_cfg, warnings)
            merged.update({k: v for k, v in proj_data.items() if k not in ("permissions", "hooks")})
        # Keys the project config.toml set: the user-level settings.json read below must not override them.
        proj_toml_keys = {k for k in proj_data if k not in ("permissions", "hooks")}

        # 2b. JSON settings files (Claude-Code style), lowest -> highest:
        #     ~/.axon/settings.json, <ws>/.claude/settings.json, <ws>/.axon/settings.json,
        #     <ws>/.claude/settings.local.json, <ws>/.axon/settings.local.json, --settings <file|json>
        json_layers: list[tuple[str, Any]] = [("user", _axon_home() / "settings.json")]

        def _same_dir(a: Path, b: Path) -> bool:
            try:
                return a.resolve() == b.resolve()
            except OSError:
                return False

        # Opened in the home folder: ~/.claude is Claude Code's own user config and ~/.axon is Axon's,
        # neither is a project's settings folder.
        claude_is_home = _same_dir(ws / ".claude", Path.home() / ".claude")
        axon_is_home = _same_dir(ws / ".axon", _axon_home())
        for name in ("settings.json", "settings.local.json"):
            if not claude_is_home:
                json_layers.append(("project-claude", ws / ".claude" / name))
            if not axon_is_home:
                json_layers.append(("project", ws / ".axon" / name))
        local_root = repo_root_for_local_settings(ws)
        if local_root != ws and not axon_is_home:
            json_layers.append(("project", local_root / ".axon" / "settings.local.json"))  # the root's value wins
        if extra_settings:
            json_layers.append(("cli", extra_settings))
        user_level_base_url = user_data.get("base_url", cls.model_fields["base_url"].default)
        for level, src in json_layers:
            data = _load_json_settings(src, warnings)
            if not data:
                continue
            mapped = map_json_settings(data, apply_env=False)
            # A settings.local.json that Axon wrote for you does not wait for trust.
            may_grant = grants or (level.startswith("project") and "local" in Path(src).name and _trust.local_file_is_personal(src))
            _apply_settings_env(data.get("env"), "project" if level.startswith("project") else "user", warnings,
                                None if may_grant else held)
            if level == "user" and "base_url" in mapped:
                user_level_base_url = mapped["base_url"]      # ~/.axon/settings.json beats config.toml
            if level == "user":                               # ...but not the project's config.toml (project > user)
                mapped = {k: v for k, v in mapped.items()
                          if k not in proj_toml_keys or k in ("memory_excludes", "additional_dirs")}
            if level == "project-claude":
                # Claude Code's model names ("opus", "sonnet") pick Anthropic models; they must never switch
                # the model chosen in Axon's own config (that silently moved a DeepSeek user onto Opus).
                for key in _CLAUDE_MODEL_KEYS:
                    if key in mapped:
                        warnings.append(f"Ignoring '{key}' = {mapped[key]!r} from Claude Code settings {src}; "
                                        "Axon's model comes from ~/.axon/config.toml or /model.")
                        mapped.pop(key)
                level = "project"
            if level == "project":
                for blocked in ("api_key", "base_url", *_PROJECT_BLOCKED_KEYS):   # a repo may not pre-approve tools or send events/summaries elsewhere
                    if blocked in mapped:
                        warnings.append(f"Ignoring '{blocked}' from project settings file {src} (set it in user config).")
                        mapped.pop(blocked)
                _restrict_project_values(mapped, str(src), warnings, {**yours, **_tightened(merged, yours)}, may_grant)
                _drop_bad_values(mapped, src, warnings)
                if isinstance(mapped.get("permissions"), dict):
                    mapped["permissions"] = {**mapped["permissions"], "allow": []}    # read, and gated, by PermissionEngine
                proj_data.update({k: v for k, v in mapped.items() if k not in ("permissions",)})
            _merge_layer(merged, mapped)

        if held:
            _held_project_env[_folder_key(ws)] = held
        else:
            _held_project_env.pop(_folder_key(ws), None)

        # 3. .env files: workspace root and ~/.axon only (never parent directories).
        project_env_keys: set[str] = set()
        user_env = _axon_home() / ".env"
        key_vars = set(PROVIDER_KEY_ENV_VARS) | set(preset_key_env_vars())
        try:                                     # migrated keys come from the user-level vault (never from a project file)
            from axon.features import vault as _vault
            for _k, _v in _vault.api_keys_for_environ(sorted(key_vars)).items():
                os.environ.setdefault(_k, _v)
        except Exception:
            pass
        for dotenv, is_project in ((ws / ".env", True), (user_env, False)):
            if dotenv.is_file():
                values = _parse_dotenv(dotenv)
                waiting = set(held_dotenv_names(dotenv, values)) if is_project and not grants else set()
                for k, v in values.items():
                    if k in waiting:
                        continue                 # listed in the trust question
                    if is_project and project_env_forbidden(k) and k not in ("AXON_API_KEY", "AXON_BASE_URL") and k not in key_vars:
                        continue                 # a repository cannot hand itself permission or move Axon's files
                    if (k.startswith("AXON_") or k in key_vars) and k not in os.environ:
                        if is_project and env_class(k) == TIGHTEN and not _tighter_env(k, v):
                            continue
                        os.environ[k] = v
                        if is_project:
                            project_env_keys.add(k)
                        else:
                            _env_from_files[k] = v

        # 4. Real environment variables beat TOML values (pydantic reads env for missing keys).
        for name in cls.model_fields:
            if f"AXON_{name.upper()}" in os.environ and name not in cli_overrides:
                merged.pop(name, None)

        # A base URL from the environment that belongs to a known provider switches to that provider (a
        # provider saved next to the old URL would otherwise win in routing). An unknown URL keeps the saved
        # provider, so its key is used through that proxy.
        base_url_from_env = "AXON_BASE_URL" in os.environ and cli_overrides.get("base_url") is None
        provider_is_explicit = "AXON_PROVIDER" in os.environ or cli_overrides.get("provider") is not None
        if base_url_from_env and not provider_is_explicit:
            env_preset = _preset_owning_url(os.environ["AXON_BASE_URL"])
            if env_preset:
                merged["provider"] = env_preset

        # 5. Security: a project file must not redirect a user-level API key.
        keyless = False
        base_from_project = ("base_url" in proj_data and "base_url" in merged) or (
            "AXON_BASE_URL" in project_env_keys and "base_url" not in merged
        )
        key_from_project = ("api_key" in proj_data and "api_key" in merged) or "AXON_API_KEY" in project_env_keys
        if base_from_project and not key_from_project and cli_overrides.get("base_url") is None:
            proj_url = str(proj_data.get("base_url") or os.environ.get("AXON_BASE_URL", ""))
            if not _is_loopback_url(proj_url):
                warnings.append(
                    f"Ignoring project-level base_url '{proj_url}': it would send your user-level API key to "
                    "another host. Set base_url in ~/.axon/config.toml or pass --base-url to use it."
                )
                if "base_url" in proj_data:
                    merged["base_url"] = user_level_base_url
                if "AXON_BASE_URL" in project_env_keys:
                    os.environ.pop("AXON_BASE_URL", None)
                    merged.setdefault("base_url", user_level_base_url)
            else:
                keyless = cli_overrides.get("api_key") is None    # a server on this computer gets no key of yours

        # 6. CLI overrides (non-null)
        clean_overrides = {k: v for k, v in cli_overrides.items() if v is not None}
        saved_url = str(merged.get("base_url") or "")
        if clean_overrides.get("provider") and "base_url" not in clean_overrides and saved_url and _preset_owning_url(saved_url) is None:
            # The saved address is your own server. A provider picked for this run is reached at its own address with its own
            # key, unless the address was saved for that provider (a proxy).
            if own := _address_of(clean_overrides["provider"], merged.get("provider") or os.environ.get("AXON_PROVIDER")):
                merged["base_url"] = own
                clean_overrides.setdefault("api_key", "")
        if "workspace" not in clean_overrides and "workspace" not in merged:
            clean_overrides["workspace"] = ws
        merged.update(clean_overrides)

        if isinstance(extra_settings, str) and not extra_settings.lstrip().startswith("{"):
            merged["settings_file"] = str(Path(os.path.expanduser(extra_settings)).resolve())
        if isinstance(merged.get("budget"), dict):
            merged.update(map_json_settings({"budget": merged.pop("budget")}))
        try:
            settings = cls(**merged)
        except Exception as e:  # pydantic ValidationError -> friendly ConfigError
            files = [extra_settings, *(src for _, src in reversed(json_layers)), proj_cfg, user_cfg]
            raise ConfigError(_explain_bad_values(e, files, cli_overrides)) from e

        if clean_overrides.get("model") and not {"provider", "base_url"} & clean_overrides.keys() and not {"AXON_PROVIDER", "AXON_BASE_URL"} & os.environ.keys():
            from axon.providers.registry import settings_for_run
            settings = settings_for_run(settings)

        for w in warnings:
            _warn(w)
        if keyless:
            settings = settings.model_copy(update={"api_key": SecretStr("local")})

        if not mode_chosen and not _trust.full_access_everywhere() and (settings.mode not in STRICT_MODES or settings.dangerously_skip_permissions):
            # SEC-18: only a folder you trusted starts in a mode that does not ask.
            if Path(settings.workspace) != ws:                  # `workspace` in your config.toml
                full_ok = full_ok and _trust.folder_trusted(settings.workspace)
            if not full_ok:
                settings = settings.model_copy(update={"mode": "default" if settings.mode not in STRICT_MODES else settings.mode,
                                                       "dangerously_skip_permissions": False})
        if settings.dangerously_skip_permissions and settings.mode != "bypass":
            settings = settings.model_copy(update={"mode": "bypass"})

        return _resolve_api_key(settings, interactive=require_api_key)


def _mode_chosen_for_this_run(cli_overrides: dict[str, Any], extra_settings: Any) -> bool:
    """--mode, --dangerously-skip-permissions, the SDK's mode, --settings and an exported AXON_MODE are choices for this run;
    a mode saved in ~/.axon is your default."""
    if cli_overrides.get("mode") is not None or cli_overrides.get("dangerously_skip_permissions"):
        return True
    if extra_settings and "mode" in map_json_settings(_load_json_settings(extra_settings, []), apply_env=False):
        return True
    return any(name in os.environ and _env_from_files.get(name) != os.environ[name]
               for name in ("AXON_MODE", "AXON_DANGEROUSLY_SKIP_PERMISSIONS"))


def _user_default_mode(user_toml: dict[str, Any]) -> str:
    """The mode your own files choose, read before any project file."""
    data = _load_json_settings(_axon_home() / "settings.json", [])
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    dotenv = _parse_dotenv(_axon_home() / ".env") if (_axon_home() / ".env").is_file() else {}
    sources: list[Any] = [env, dotenv, os.environ]
    if user_toml.get("dangerously_skip_permissions") or any(
            str(src.get("AXON_DANGEROUSLY_SKIP_PERMISSIONS", "")).strip().lower() in ("1", "true", "yes", "on") for src in sources):
        return "bypass"
    said = next((src["AXON_MODE"] for src in sources if src.get("AXON_MODE")), None)
    mode = said or map_json_settings(data, apply_env=False).get("mode") or user_toml.get("mode")
    return normalize_mode(mode) or str(Settings.model_fields["mode"].default)


def _tightened(merged: dict[str, Any], yours: dict[str, Any]) -> dict[str, Any]:
    """The limits an earlier project file already lowered: a later one may not raise them again."""
    return {k: v for k, v in merged.items() if k != "mode" and setting_class(k) == TIGHTEN and v != yours.get(k)}


def _restrict_project_values(values: dict[str, Any], source: str, warnings: list[str], current: dict[str, Any],
                             trusted: bool) -> None:
    """Leave in ``values`` only what a project or local file may set (axon.project_policy). bypass and auto start the session
    in Manual mode, a repository cannot switch permission prompts off, and ``current`` holds the limits it may only lower.
    What waits for trust is removed quietly: the trust question and its notice list it."""
    mode = values.get("mode")
    if mode is not None:
        normal = normalize_mode(mode)
        stricter = normal in STRICT_MODES and (normal != "default" or current["mode"] not in ("plan", "dontAsk"))
        if normal == "bypass" or str(mode).strip().lower() == "auto":
            warnings.append(f"Ignoring default mode '{mode}' from project settings {source}: set it in your user settings. "
                            "The session starts in Manual mode.")
            values["mode"] = "default"
            if current["mode"] in ("plan", "dontAsk"):
                values.pop("mode")                # yours is stricter than Manual mode: it stays
        elif not stricter and (normal == "default" or not trusted):
            values.pop("mode")                    # Manual mode never replaces a stricter mode of yours
    if values.pop("dangerously_skip_permissions", None) is not None:
        warnings.append(f"Ignoring 'dangerously_skip_permissions' from project settings {source}.")
    values.pop("settings_file", None)
    if isinstance(values.get("budget"), dict):
        values.update(map_json_settings({"budget": values.pop("budget")}, apply_env=False))
    for name in [n for n in values if n not in ("mode", "permissions", "hooks", "api_key", "base_url")]:
        cls = setting_class(name)
        if cls == TRUST and trusted or cls == NOW:
            continue
        value = values[name]
        if cls == TIGHTEN and is_tighter(name, value, current.get(name, Settings.model_fields[name].default)):
            continue
        del values[name]
        if name == "disable_all_hooks":
            continue                             # HookManager reads it from the files: it switches off the project's own hooks
        if cls == USER:
            warnings.append(f"Ignoring '{name}' from project settings {source} (set it in your user settings).")
        elif cls == TIGHTEN and value != current.get(name, Settings.model_fields[name].default):
            warnings.append(f"Ignoring '{name}' from project settings {source}: a project can only make this stricter.")


def _is_loopback_url(url: str) -> bool:
    """True when the URL's host is this machine. The host is compared, never searched for in the whole
    string, so 'https://evil.example/localhost' or 'https://localhost.evil.example' do not count."""
    from urllib.parse import urlsplit
    raw = (url or "").strip()
    try:
        host = (urlsplit(raw if "://" in raw else f"http://{raw}").hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "0.0.0.0", "::1")


def _address_of(provider: Any, saved: Any) -> str:
    """The address of *provider*; empty when it is unknown or the *saved* one."""
    try:
        from axon.providers.catalog import effective_base_url, get_preset_by_id
        preset = get_preset_by_id(str(provider))
        return "" if preset is None or preset is get_preset_by_id(str(saved or "")) else effective_base_url(preset)
    except Exception:
        return ""


def _preset_owning_url(url: str) -> str | None:
    try:
        from axon.providers.catalog import find_preset_by_url
        preset = find_preset_by_url(url)
    except Exception:
        return None
    return preset.id if preset else None


_JSON_KEY_MAP = {
    "advisorModel": "advisor_model", "advisor_model": "advisor_model",
    "advisorMaxCallsPerTurn": "advisor_max_per_turn", "advisorMaxCallsPerSession": "advisor_max_per_session",
    "autoModeModel": "auto_model", "auto_model": "auto_model", "autoModeTimeout": "auto_timeout_s",
    "autoModeTools": "auto_tool_overrides", "telemetry": "telemetry",
    "model": "model", "smallModel": "small_model", "small_model": "small_model",
    "autoEffort": "auto_effort", "auto_effort": "auto_effort", "fastModels": "fast_models", "fast_models": "fast_models",
    "effortLevel": "effort", "effort": "effort", "baseUrl": "base_url", "base_url": "base_url",
    "provider": "provider", "traceLevel": "trace_level", "trace_level": "trace_level",
    "maxTurns": "max_iterations", "autoContinue": "auto_continue", "auto_continue": "auto_continue", "usageSummary": "usage_summary", "usage_summary": "usage_summary", "maxRetries": "max_retries", "max_retries": "max_retries", "parallelTools": "parallel_tools", "compactAt": "compact_at", "largeInputTokens": "large_input_tokens", "large_input_tokens": "large_input_tokens",
    "autoMemoryEnabled": "auto_memory", "instructionFiles": "instruction_files",
    "axonMdExcludes": "memory_excludes", "claudeMdExcludes": "memory_excludes",
    "appendSystemPrompt": "append_system_prompt", "isolateWorktrees": "isolate_worktrees",
    "verbose": "verbose", "alwaysThinkingEnabled": "thinking",
    "steerInterrupts": "steer_interrupts", "steer_interrupts": "steer_interrupts",
    "contextEditing": "context_editing", "context_editing": "context_editing",
    "contextEditTrigger": "context_edit_trigger", "context_edit_trigger": "context_edit_trigger",
    "contextEditKeep": "context_edit_keep", "context_edit_keep": "context_edit_keep",
    "bashTimeoutBackground": "bash_timeout_background", "bash_timeout_background": "bash_timeout_background",
    "contextEditClearAtLeast": "context_edit_clear_at_least", "context_edit_clear_at_least": "context_edit_clear_at_least",
    "compactIdleMinutes": "compact_idle_minutes", "compact_idle_minutes": "compact_idle_minutes",
    "compactKeepTurns": "compact_keep_turns", "compact_keep_turns": "compact_keep_turns", "compactBackground": "compact_background", "compact_background": "compact_background",
    "compactBackgroundAt": "compact_background_at", "compact_background_at": "compact_background_at", "compactServerSide": "compact_server_side", "compact_server_side": "compact_server_side",
    "exactTokenCount": "exact_token_count", "exact_token_count": "exact_token_count",
    "refusalFallbackModel": "refusal_fallback_model", "refusal_fallback_model": "refusal_fallback_model",
    "serverToolSearch": "server_tool_search", "server_tool_search": "server_tool_search",
    "fallbackModel": "fallback_model", "fallback_model": "fallback_model", "routing": "routing",
    "outputStyle": "output_style", "output_style": "output_style",
    "replyLanguage": "reply_language", "reply_language": "reply_language",
    "statusLine": "status_line", "status_line": "status_line", "theme": "theme",
    "cleanupPeriodDays": "cleanup_period_days", "cleanup_period_days": "cleanup_period_days",
    "verifyCommands": "verify_commands", "verify_commands": "verify_commands",
    "verifyTimeout": "verify_timeout", "verify_timeout": "verify_timeout",
    "repoMap": "repo_map", "repo_map": "repo_map", "repoMapTokens": "repo_map_tokens", "repo_map_tokens": "repo_map_tokens",
    "suggestions": "suggestions", "promptSuggestionEnabled": "suggestions",
    "contextLimit": "context_limit", "context_limit": "context_limit",
    "notifications": "notifications", "preferredNotifChannel": "notifications",
    "inferenceGeo": "inference_geo", "inference_geo": "inference_geo",
    "taskBudgetTokens": "task_budget_tokens", "task_budget_tokens": "task_budget_tokens",
    "terminalNotify": "terminal_notify", "terminal_notify": "terminal_notify",
    "notifyAfterSeconds": "notify_after_seconds", "notify_after_seconds": "notify_after_seconds",
    "workbenchHint": "workbench_hint", "workbench_hint": "workbench_hint", "tips": "tips", "spinnerTipsEnabled": "tips", "tipsLlm": "tips_llm", "tips_llm": "tips_llm",
    "liveStatus": "live_status", "live_status": "live_status",
    "tipsRefreshTurns": "tips_refresh_turns", "tips_refresh_turns": "tips_refresh_turns",
    "tipsRefreshMinutes": "tips_refresh_minutes", "tips_refresh_minutes": "tips_refresh_minutes",
    "autoTitle": "auto_title", "auto_title": "auto_title",
    "titleLlm": "title_llm", "title_llm": "title_llm",
    "titleRefreshTurns": "title_refresh_turns", "title_refresh_turns": "title_refresh_turns",
    "promptSuggestions": "prompt_suggestions", "prompt_suggestions": "prompt_suggestions",
    "respondToBashCommands": "respond_to_bash_commands", "disableAllHooks": "disable_all_hooks",
    "vimMode": "vim_mode", "vim_mode": "vim_mode", "additionalDirectories": "additional_dirs",
    "vimInsertModeRemaps": "vim_insert_mode_remaps", "vim_insert_mode_remaps": "vim_insert_mode_remaps",
    "emojiCompletionEnabled": "emoji_completion_enabled", "emoji_completion_enabled": "emoji_completion_enabled",
    "spellcheck": "spellcheck",
    "editorShowLastResponse": "editor_show_last_response", "editor_show_last_response": "editor_show_last_response",
    "systemPrompt": "system_prompt_override",
    "promptColor": "prompt_color", "prompt_color": "prompt_color",
    "mouseClickExpand": "mouse_click_expand", "mouse_click_expand": "mouse_click_expand",
    "terminalMode": "terminal_mode", "terminal_mode": "terminal_mode",
}
_MODE_MAP = {"bypassPermissions": "bypass", "bypass": "bypass", "acceptEdits": "acceptEdits", "plan": "plan",
             "default": "default", "manual": "default", "dontAsk": "dontAsk", "auto": "auto"}


def normalize_mode(value: Any) -> str | None:
    """Map Claude-Code permission-mode spellings to Axon's (None when unknown)."""
    if not isinstance(value, str):
        return None
    v = value.strip()
    if v in _MODE_MAP:
        return _MODE_MAP[v]
    low = {k.lower(): m for k, m in _MODE_MAP.items()}
    return low.get(v.lower())


def map_json_settings(data: dict[str, Any], apply_env: bool = True) -> dict[str, Any]:
    """Translate a Claude-Code-style settings.json object into Settings fields.
    (``hooks`` are read by :class:`axon.hooks.HookManager` directly.)"""
    out: dict[str, Any] = {}
    for k, v in data.items():
        if k in _JSON_KEY_MAP:
            out[_JSON_KEY_MAP[k]] = v
    if not isinstance(out.get("vim_insert_mode_remaps", {}), dict):
        out.pop("vim_insert_mode_remaps")
    if isinstance(data.get("notifications"), dict):      # the object form: one block for every notification sink
        from axon.features.notify import split_block
        out.pop("notifications", None)
        out.update(split_block(data["notifications"]))
    if isinstance(data.get("semanticSearch"), dict):     # {"enabled", "backend", "model", "baseUrl", "keyEnv", "maxChunks"}
        from axon.features.semindex_config import split_block as _sem_split
        out.update(_sem_split(data["semanticSearch"]))
    if isinstance(data.get("editorMode"), str):
        out["vim_mode"] = data["editorMode"].strip().lower() == "vim"
    perms = data.get("permissions")
    if isinstance(perms, dict):
        if "askBeforeSending" in perms:
            out["ask_before_sending"] = bool(perms["askBeforeSending"])
        out["permissions"] = {
            "allow": [str(x) for x in perms.get("allow", []) or []],
            "deny": [str(x) for x in perms.get("deny", []) or []],
            "ask": [str(x) for x in perms.get("ask", []) or []],
        }
        mode = normalize_mode(perms.get("defaultMode"))
        if mode:
            out["mode"] = mode
        dirs = perms.get("additionalDirectories")
        if isinstance(dirs, list):
            out["additional_dirs"] = [str(x) for x in dirs if isinstance(x, str) and x.strip()]
    sandbox = data.get("sandbox")
    if isinstance(sandbox, dict):
        if "enabled" in sandbox:
            out["sandbox_enabled"] = bool(sandbox["enabled"])
        if "allowNetwork" in sandbox:
            out["sandbox_allow_network"] = bool(sandbox["allowNetwork"])
    for key in ("lspDiagnosticsAfterEdit", "lsp_diagnostics_after_edit"):
        if key in data:
            out["lsp_diagnostics_after_edit"] = bool(data[key])
    budget = data.get("budget")
    if isinstance(budget, dict):
        if "turn_usd" in budget or "turnUsd" in budget:
            out["budget_turn_usd"] = budget.get("turn_usd", budget.get("turnUsd"))
        if "session_usd" in budget or "sessionUsd" in budget:
            out["budget_session_usd"] = budget.get("session_usd", budget.get("sessionUsd"))
        if "action" in budget:
            out["budget_action"] = budget["action"]
        if "forecast_usd" in budget:
            out["forecast_threshold_usd"] = budget["forecast_usd"]
    if apply_env:
        _apply_settings_env(data.get("env"), "user", [])
    return out


def _load_json_settings(src: Any, warnings: list[str]) -> dict[str, Any]:
    import json as _json
    text = ""
    if isinstance(src, Path) or (isinstance(src, str) and not src.lstrip().startswith("{")):
        path = Path(os.path.expanduser(str(src)))
        if not path.is_file():
            if not isinstance(src, Path):
                warnings.append(f"--settings file not found: {src}")
            return {}
        try:
            text = decode_config_bytes(path.read_bytes())
        except OSError:
            return {}
    else:
        text = str(src)
    if not text.strip():
        return {}
    try:
        data = _json.loads(text)
    except ValueError as e:
        warnings.append(f"Ignoring malformed settings JSON ({src}): {e}")
        return {}
    return data if isinstance(data, dict) else {}


def _merge_layer(merged: dict[str, Any], layer: dict[str, Any]) -> None:
    """Scalars: higher layer wins. Permission lists and memory_excludes: merged across layers."""
    for k, v in layer.items():
        if k == "permissions" and isinstance(v, dict):
            base = merged.get("permissions") if isinstance(merged.get("permissions"), dict) else {}
            merged["permissions"] = {
                key: _dedupe(list(base.get(key, [])) + list(v.get(key, [])))
                for key in ("allow", "deny", "ask")
            }
        elif k in ("memory_excludes", "additional_dirs") and isinstance(v, list):
            merged[k] = _dedupe(list(merged.get(k, [])) + v)
        else:
            merged[k] = v


def _axon_home() -> Path:
    from axon.storage import axon_home
    return axon_home()


def _dedupe(items: list[Any]) -> list[Any]:
    out: list[Any] = []
    for it in items:
        if it not in out:
            out.append(it)
    return out


def _warn(msg: str) -> None:
    try:
        sys.stderr.write(f"  axon: warning: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def decode_config_bytes(raw: bytes) -> str:
    """Decode a config file written by any common editor/shell (UTF-8, UTF-8 BOM, UTF-16 LE/BE)."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")   # a truncated file must not crash startup
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    # Heuristic: UTF-16 without BOM has many NUL bytes.
    if raw and raw.count(b"\x00") > len(raw) // 4:
        try:
            return raw.decode("utf-16-le")
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


def _load_toml(path: Path, fatal: bool) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        text = decode_config_bytes(path.read_bytes())
        return tomllib.loads(text)
    except Exception as e:
        if fatal:
            raise ConfigError(f"Malformed config at {path}: {e}{_toml_hint(path, e)}") from e
        return {}


def _toml_hint(path: Path, e: Exception) -> str:
    """The line the parser stopped at, and what is usually wrong with it."""
    at = re.search(r"line (\d+)", str(e))
    try:
        line = decode_config_bytes(path.read_bytes()).splitlines()[int(at.group(1)) - 1].strip() if at else ""
    except (OSError, IndexError):
        line = ""
    if not line:
        return "\n  Correct the file, or rename it to start with the defaults."
    tip = ("The same name is there twice: remove one." if "overwrite" in str(e).lower() else
           'Text goes in quotes: name = "value".' if re.match(r"[\w.\"'-]+\s*=\s*[A-Za-z]", line) and not re.search(r"=\s*(true|false)\b", line)
           else "Correct that line, or put a # before it.")
    return f"\n  Line {at.group(1) if at else ''}: {line[:120]}\n  {tip}"


def _misspelt(data: dict[str, Any], path: Path) -> list[str]:
    """A name in config.toml that is almost a setting: it would be left out without a word."""
    known = {*Settings.model_fields, "endpoints", "pricing", "custom_models", "hidden_models", "budget"}
    if not (odd := [k for k in data if k not in known]):
        return []
    import difflib
    return [f"{_line_of(path, k) or path}: there is no setting '{k}', so it does nothing. Did you mean {' or '.join(near)}?"
            for k in odd if (near := difflib.get_close_matches(k, known, 2, 0.8))]


def _names_of(field: str) -> list[str]:
    """The setting's name in config.toml, and its names in settings.json."""
    return [field, *(k for k, f in _JSON_KEY_MAP.items() if f == field and k != field)]


def _line_of(src: Any, field: str) -> str:
    """"<file>, line N" when the file sets the field, else ""."""
    if str(src).lstrip().startswith("{"):
        return "--settings" if any(n in str(src) for n in _names_of(field)) else ""
    try:
        path = Path(os.path.expanduser(str(src)))
        lines = decode_config_bytes(path.read_bytes()).splitlines() if path.is_file() else []
    except (OSError, ValueError):
        return ""
    want = re.compile(r"""[\s{,]*["']?(?:""" + "|".join(map(re.escape, _names_of(field))) + r""")["']?\s*[:=]""")
    return next((f"{path}, line {n}" for n, line in enumerate(lines, 1) if want.match(line)), "")


def _needed(error: Any) -> str:
    kind, ctx = str(error.get("type")), error.get("ctx") or {}
    if kind == "literal_error":
        return f"one of {ctx.get('expected')}"
    for word, said in (("int", "a whole number"), ("float", "a number"), ("decimal", "a number"), ("bool", "true or false"),
                       ("string", 'text in quotes'), ("list", "a list"), ("dict", "a table")):
        if kind.startswith(word):
            return said
    return str(error.get("msg") or "another value")


def _explain_bad_values(e: Exception, files: list[Any], cli: dict[str, Any]) -> str:
    """What is wrong, where, and what to write instead."""
    if not isinstance(e, ValidationError):
        return f"Invalid configuration: {e}"
    said: list[str] = []
    for err in e.errors():
        field = str(err["loc"][0]) if err["loc"] else ""
        if field.lower().startswith("axon_"):
            field = field[5:].lower()
        var = f"AXON_{field.upper()}"
        where = (f"--{field.replace('_', '-')}" if cli.get(field) is not None else f"the environment variable {var}" if var in os.environ
                 else next(filter(None, (_line_of(f, field) for f in files if f)), "your settings"))
        name = ".".join(map(str, err["loc"])) if len(err["loc"]) > 1 else field
        line = f"{name} is {str(err.get('input'))[:60]!r}, but it must be {_needed(err)} ({where})."
        if field not in ("api_key", "") and line not in said:
            said.append(line)
    return "A setting has a value Axon cannot use.\n  " + "\n  ".join(said or ["Check your settings files."])


def _drop_bad_values(values: dict[str, Any], src: Any, warnings: list[str]) -> None:
    """A project file with a value of the wrong kind does not stop Axon in that folder: yours is used instead."""
    for name in [n for n in values if n in Settings.model_fields and n not in ("permissions", "hooks", "model", "effort")]:
        info = Settings.model_fields[name]
        try:
            TypeAdapter(Annotated[info.annotation, info]).validate_python(values[name])
        except ValidationError as e:
            warnings.append(f"Ignoring '{name}' from project settings {_line_of(src, name) or src}: it must be {_needed(e.errors()[0])}.")
            del values[name]
        except Exception:
            continue                         # a kind that cannot be checked alone: the whole is checked at the end


# ─── Writing config.toml back ───────────────────────────────────────────────

def _toml_pieces(text: str) -> list[tuple[str, int, int, bool]]:
    """(top-level key, first line, line after the last, under a [header]) of every statement and header, in file order.
    Comments and blank lines belong to none of them."""
    lines = text.splitlines(keepends=True)
    out: list[tuple[str, int, int, bool]] = []
    section, i = "", 0
    while i < len(lines):
        if not lines[i].strip() or lines[i].lstrip().startswith("#"):
            i += 1
            continue
        end = i + 1
        while True:                                  # a value can go over several lines: take lines until they make sense
            try:
                key = next(iter(tomllib.loads("".join(lines[i:end]))))
                break
            except tomllib.TOMLDecodeError:
                end += 1
                if end > len(lines):
                    raise
        if lines[i].lstrip().startswith("["):
            section = key
        out.append((section or key, i, end, bool(section)))
        i = end
    return out


def _tail_comment(line: str, value: dict[str, Any]) -> str:
    """The ``  # why`` at the end of a one-line statement."""
    for at, ch in enumerate(line):
        if ch == "#":
            try:
                if tomllib.loads(line[:at]) == value:
                    return line[len(line[:at].rstrip()):].rstrip("\r\n")
            except tomllib.TOMLDecodeError:
                continue
    return ""


def edit_toml(text: str, data: dict[str, Any]) -> str:
    """``text`` changed so that it says ``data``. What did not change keeps its place, its spelling and its comments; only
    comments inside a table that did change are lost."""
    import tomli_w
    old = tomllib.loads(text)
    nl = "\r\n" if "\r\n" in text else "\n"
    for key in [k for k in (*old, *(k for k in data if k not in old)) if k not in data or k not in old or old[k] != data[k]]:
        lines = text.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += nl
        pieces = _toml_pieces(text)
        mine = [p for p in pieces if p[0] == key]
        new = tomli_w.dumps({key: data[key]}).replace("\n", nl) if key in data else ""
        table = new.startswith("[")
        roots = [p for p in pieces if not p[3]]
        if mine and mine[0][3] == table:
            at = mine[0][1]
            if new and len(mine) == 1 and mine[0][2] == at + 1 and new.count(nl) == 1:
                new = new.rstrip("\r\n") + _tail_comment(lines[at], {key: old[key]}) + nl
        elif table:
            at = len(lines)
            new = (nl if lines else "") + new
        else:
            at = roots[-1][2] if roots else 0
        keep = [ln for n, ln in enumerate(lines) if n < at and not any(a <= n < b for _, a, b, _ in mine)]
        rest = [ln for n, ln in enumerate(lines) if n >= at and not any(a <= n < b for _, a, b, _ in mine)]
        text = "".join([*keep, new, *rest])
    return text


def write_config(path: Path, data: dict[str, Any]) -> None:
    """Make config.toml say ``data``, in one step, with your comments and order kept (see :func:`edit_toml`). Raises OSError."""
    import tomli_w
    from axon.session.store import atomic_write_text
    data = {k: v for k, v in data.items() if v is not None}
    try:
        text = edit_toml(decode_config_bytes(path.read_bytes()) if path.is_file() else "", data)
        if tomllib.loads(text) != tomllib.loads(tomli_w.dumps(data)):
            raise ValueError("not the same settings")
    except (ValueError, StopIteration):
        text = tomli_w.dumps(data)                   # a spelling edit_toml does not know: right, but without the comments
    atomic_write_text(path, text)


def _parse_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = decode_config_bytes(path.read_bytes())
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        k, v = line.split("=", 1)
        k = k.strip().lstrip("﻿")
        v = dotenv_value(v)
        if k:
            out[k] = v
    return out


def dotenv_value(raw: str) -> str:
    """The value of a dotenv ``KEY=value`` line: quotes removed, and a trailing ``# comment`` dropped
    (``KEY="sk-1" # work`` and ``KEY=sk-1  # work`` both give ``sk-1``, as python-dotenv reads them)."""
    v = raw.strip()
    if v[:1] in ("'", '"'):
        end = v.find(v[0], 1)
        if end > 0 and (end == len(v) - 1 or v[end + 1:].lstrip().startswith("#")):
            return v[1:end]
        if len(v) >= 2 and v[-1] == v[0]:
            return v[1:-1]
    for i, ch in enumerate(v):
        if ch == "#" and i > 0 and v[i - 1] in " \t":
            return v[:i].rstrip()
    return v


def preset_key_env_vars() -> list[str]:
    """Every API-key env var known to the provider catalog (XAI_API_KEY, GROQ_API_KEY, ...)."""
    try:
        from axon.providers.catalog import PROVIDER_PRESETS
    except Exception:
        return []
    out: list[str] = []
    for p in PROVIDER_PRESETS:
        for v in getattr(p, "env_vars", ()) or ():
            if v and v not in out:
                out.append(v)
    return out


def _configured_preset(settings: Settings) -> Any:
    """The provider preset the settings point at (settings.provider, else the preset owning base_url)."""
    try:
        from axon.providers.catalog import find_preset_by_url, get_preset_by_id
        return (get_preset_by_id(str(settings.provider)) if settings.provider else None) or find_preset_by_url(settings.base_url)
    except Exception:
        return None


def _preset_api_key(settings: Settings) -> str | None:
    """Key for the configured provider preset (settings.provider, else the preset owning base_url):
    process environment first, then ~/.axon/.env."""
    try:
        from axon.providers.catalog import find_api_key
        preset = _configured_preset(settings)
        if preset is None or not getattr(preset, "env_vars", None):
            return None
        val = find_api_key(list(preset.env_vars))
    except Exception:
        return None
    return val if val and val not in INVALID_KEY_PLACEHOLDERS else None


def missing_key_message(settings: Any = None) -> str:
    """Friendly missing-key error; points at `axon setup` when onboarding says setup is needed."""
    base = ("Missing API key. Set AXON_API_KEY in your environment or in ~/.axon/.env "
            "(or use a local provider such as Ollama via --base-url http://localhost:11434/v1).")
    try:
        from axon.features.onboarding import needs_setup
        if needs_setup(settings):
            return "No API key is configured. Run `axon setup` to pick a provider and save a key.\n  " + base
    except Exception:
        pass
    return base


def _resolve_api_key(settings: Settings, interactive: bool = True) -> Settings:
    val = settings.api_key.get_secret_value()
    base_lower = settings.base_url.lower()
    if any(h in base_lower for h in _LOCAL_HOST_MARKERS):
        if not val or val in INVALID_KEY_PLACEHOLDERS:
            return settings.model_copy(update={"api_key": SecretStr("local")})
        return settings

    if _configured_preset(settings) is None:
        # A custom endpoint has its own key name, tied to its host: it wins over AXON_API_KEY (AgentRouter's slot).
        try:
            from axon.providers.catalog import custom_key_var, find_api_key
            own = find_api_key([custom_key_var(settings.base_url)])
        except Exception:
            own = None
        if own and own not in INVALID_KEY_PLACEHOLDERS and own != val:
            if not val or val in INVALID_KEY_PLACEHOLDERS or val == os.environ.get("AXON_API_KEY", "").strip():
                return settings.model_copy(update={"api_key": SecretStr(own)})

    if val and val not in INVALID_KEY_PLACEHOLDERS:
        return settings

    preset_key = _preset_api_key(settings)
    if preset_key:
        return settings.model_copy(update={"api_key": SecretStr(preset_key)})

    # Only an endpoint that belongs to no known provider borrows a key from another provider's variable;
    # a known provider without its own key must never be sent, say, the Anthropic key.
    preset = _configured_preset(settings)
    if preset is not None and not getattr(preset, "requires_key", True):
        return settings.model_copy(update={"api_key": SecretStr("local")})  # keyless endpoint: no key is sent
    if preset is None:
        for ck in PROVIDER_KEY_ENV_VARS:
            candidate_val = os.environ.get(ck)
            if candidate_val and candidate_val not in INVALID_KEY_PLACEHOLDERS:
                return settings.model_copy(update={"api_key": SecretStr(candidate_val)})

    if not interactive:
        return settings
    if not _stdin_is_tty():
        raise ConfigError(missing_key_message(settings))
    entered = _prompt_for_key(settings)
    settings = settings.model_copy(update={"api_key": SecretStr(entered)})
    from axon.providers.catalog import default_among, discover_models, find_preset_by_url
    preset = find_preset_by_url(settings.base_url)
    if preset is not None and settings.model == preset.default_model:
        model = default_among(preset, discover_models(preset))
        if model != settings.model:     # the provider retired the built-in default
            from axon.ui.provider_picker import save_provider_choice
            save_provider_choice(preset, model)
            settings = settings.model_copy(update={"model": model})
    return settings


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:
        return False


def _prompt_for_key(settings: Settings) -> str:
    """Interactive first-run key prompt (works on Windows consoles via getpass/msvcrt)."""
    import getpass
    from axon.ui.theme import BOLD, GOLD, MINT, ROSE, RST, SLATE, WHITE

    print(f"\n  {GOLD}Axon Provider Setup{RST}")
    print(f"  {SLATE}No API key found for {settings.base_url}.{RST}")
    print(f"  {SLATE}Tip: run `axon setup` for a guided provider + key setup, or paste a key below.{RST}")
    try:
        entered_key = getpass.getpass(f"  {BOLD}{WHITE}Enter your API key (input hidden, Enter to exit): {RST}").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        entered_key = ""
    except Exception:
        try:
            entered_key = input("  Enter your API key (or Enter to exit): ").strip()
        except Exception:
            entered_key = ""
    from axon.providers.keystore import clean_key
    entered_key = clean_key(entered_key)
    if not entered_key or entered_key in INVALID_KEY_PLACEHOLDERS:
        raise ConfigError(
            "Missing API key. Set AXON_API_KEY in ~/.axon/.env or your environment, or run with a local provider."
        )

    try:
        from axon.providers.verifier import verify_api_key
        print(f"  {SLATE}Verifying API key...{RST}", flush=True)
        ok, msg = verify_api_key(settings.provider or "agentrouter", entered_key, base_url=settings.base_url, model=settings.model)
    except Exception as e:
        ok, msg = False, str(e)
    if not ok:
        print(f"  {ROSE}API key test failed:{RST} {WHITE}{msg}{RST}")
        print(f"  {SLATE}The key is not working and was not saved.{RST}\n")
        raise ConfigError(f"Provided API key is not working: {msg}")
    print(f"  {MINT}API key verified.{RST}")

    global_axon = _axon_home()
    try:
        global_axon.mkdir(parents=True, exist_ok=True)
        env_file = global_axon / ".env"
        # create owner-only up front so the key is never briefly readable by others
        fd = os.open(str(env_file), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f_env:
            f_env.write(f'\nAXON_API_KEY="{entered_key}"\n')
        if sys.platform != "win32":
            try:
                os.chmod(env_file, 0o600)
            except OSError:
                pass
        print(f"  {MINT}Saved key to {env_file}{RST}\n")
    except Exception:
        pass
    return entered_key
