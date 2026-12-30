"""
What a project's own files may set: one table for the settings and the environment variables.

A project file is anything a ``git clone`` can deliver (``.axon/settings.json``, ``.axon/config.toml``, ``.env`` ...).

* ``now``     display, timeouts and output sizes. Applies from every file at once.
* ``trust``   may run a program, spend more, pick another provider or change what the model is told. Applies once the
              person trusted the folder.
* ``tighten`` a protection or a limit. A project may make it stricter at any time and never looser.
* ``user``    sends keys or text elsewhere, switches a protection off or moves Axon's own files. Never read from a project.

An unknown setting waits for trust; an unknown ``AXON_*`` variable is never read from a project, because the next
variable somebody adds may be a protection. ``tests/test_project_policy.py`` fails until a new name is listed here.
"""
from __future__ import annotations

from typing import Any

NOW, TRUST, TIGHTEN, USER = "now", "trust", "tighten", "user"

# ─── Settings fields ─────────────────────────────────────────────────────────
_NOW_FIELDS = """
bash_timeout_background bash_timeout_s editor_show_last_response emoji_completion_enabled live_status max_width mouse_click_expand
notifications notify_after_seconds prompt_color suggestions terminal_mode terminal_notify theme tips tool_output_cap trace_level
usage_summary verbose verify_timeout vim_mode workbench_hint
"""
_TRUST_FIELDS = """
additional_dirs advisor_max_per_session advisor_max_per_turn append_system_prompt auto_continue auto_effort auto_memory
auto_timeout_s auto_title compact_at compact_background compact_background_at compact_idle_minutes compact_keep_turns compact_server_side
context_edit_clear_at_least context_edit_keep context_edit_trigger context_editing context_limit effort
exact_token_count fallback_model fast_models forecast_threshold_usd goal hooks instruction_files isolate_worktrees
large_input_tokens lsp_diagnostics_after_edit max_history_turns max_iterations max_retries max_tokens memory_excludes
model output_style parallel_tools pdf_mode permissions prompt_suggestions provider prune_observations
refusal_fallback_model reply_language repo_map repo_map_tokens respond_to_bash_commands routing screen_log
server_tool_search small_model status_line steer_interrupts system_prompt_override task_budget_tokens thinking tips_llm
tips_refresh_minutes tips_refresh_turns title_llm title_refresh_turns verify_commands
"""
# api_key and base_url: a trusted config.toml may carry both together (its own key for its own server); see Settings.load.
_USER_FIELDS = """
advisor_model api_key ask_before_sending auto_model auto_tool_overrides base_url cleanup_period_days dangerously_skip_permissions
disable_all_hooks embedding_backend embedding_base_url embedding_enabled embedding_key_env embedding_max_chunks
embedding_model inference_geo notify_sinks settings_file spellcheck telemetry vim_insert_mode_remaps workspace
"""
_TIGHTEN_FIELDS = """
budget_action budget_session_usd budget_turn_usd mode sandbox_allow_network sandbox_enabled session_cost_ceiling
turn_token_budget
"""
SETTINGS: dict[str, str] = {name: cls for cls, names in (
    (NOW, _NOW_FIELDS), (TRUST, _TRUST_FIELDS), (USER, _USER_FIELDS), (TIGHTEN, _TIGHTEN_FIELDS)) for name in names.split()}

# Keys of a project settings.json that a feature reads itself, without going through Settings.
DIRECT_KEYS = ("enabledPlugins", "pluginConfigs", "skillOverrides", "disableBundledSkills", "disableClaudeSkills",
               "skillListingMaxDescChars", "verify", "enableAllProjectMcpServers", "enabledMcpjsonServers")

# ─── environment variables ───────────────────────────────────────────────────
_NOW_ENV = """
AXON_ASCII AXON_EMOJI AXON_FORCE_COLOR AXON_HYPERLINKS AXON_MOUSE AXON_NEXT_MENU AXON_NO_HYPERLINKS AXON_NO_MOUSE
AXON_NO_NOTIFY AXON_NO_SPINNER AXON_NO_TIPS AXON_PINNED_INPUT AXON_SCREEN_READER AXON_SYNC_OUTPUT FORCE_COLOR NO_COLOR
AXON_FILE_READ_MAX_OUTPUT_TOKENS AXON_GLOB_TIMEOUT_SECONDS AXON_MAX_MCP_DESCRIPTION_LENGTH AXON_MAX_MCP_OUTPUT_TOKENS
AXON_MCP_AUTO_BACKGROUND_MS AXON_MCP_STARTUP_TIMEOUT AXON_MCP_TIMEOUT AXON_MCP_TOOL_IDLE_TIMEOUT AXON_MCP_TOOL_TIMEOUT
BASH_DEFAULT_TIMEOUT_MS BASH_MAX_OUTPUT_LENGTH BASH_MAX_TIMEOUT_MS MAX_MCP_OUTPUT_TOKENS MCP_TIMEOUT MCP_TOOL_TIMEOUT
"""
_TRUST_ENV = """
AXON_AGENT_SDK_DISABLE_BUILTIN_AGENTS AXON_APPEND_SUBAGENT_SYSTEM_PROMPT AXON_AUTO_BACKGROUND_TASKS
AXON_AUTO_COMPACT_WINDOW AXON_BASH_MAINTAIN_PROJECT_WORKING_DIR AXON_DEBUG AXON_DISABLE_AUTO_MEMORY
AXON_DISABLE_BACKGROUND_TASKS AXON_DISABLE_CRON AXON_DISABLE_EXPLORE_PLAN_AGENTS AXON_DISABLE_FILE_MENTIONS
AXON_EFFORT_LEVEL AXON_ENV_FILE AXON_FORK_SUBAGENT AXON_GLOB_HIDDEN AXON_GLOB_NO_IGNORE AXON_MAX_CONCURRENT_SUBAGENTS
AXON_NO_BROWSER AXON_NO_PRICING_SYNC AXON_NO_SCHEDULER AXON_OFFLINE AXON_PERFORCE_MODE AXON_SHELL_SNAPSHOT
AXON_STOP_HOOK_BLOCK_CAP AXON_SUBAGENT_MODEL AXON_SUBAGENT_MODEL_FORCE AXON_SUBAGENT_QUEUE_WAIT
"""
# Where Axon keeps its files, its secrets, its protections, where data goes, and what Axon sets for the programs it starts.
_USER_ENV = """
AXON_ALLOW_REAL_CLIPBOARD AXON_ANTHROPIC_VERSION AXON_AUTO_MEMORY_DIR AXON_BROWSER_CONTEXT AXON_BROWSER_EXTENSION_IDS
AXON_BROWSER_OBSERVE AXON_BROWSER_TOKEN AXON_CLIPBOARD_FILE AXON_ENABLE_TELEMETRY AXON_FETCH_LOCAL AXON_FETCH_TRUST_PROXY AXON_FILES_API AXON_FILES_KEEP
AXON_FILES_MIN_BYTES AXON_HOME AXON_MANAGED_DIR AXON_MCP_ALLOWLIST_ENV AXON_MEMORY_STORE AXON_SERVE_TOKEN AXON_SESSIONEND_HOOKS_TIMEOUT_MS
AXON_SCRATCH_DIR AXON_SESSION_PASSPHRASE AXON_SHELL AXON_SHELL_PREFIX AXON_SUBPROCESS_ENV_SCRUB AXON_TELEMETRY_CAPTURE_CONTENT
AXON_TMPDIR AXON_TOKEN AXON_TRUST_FULL_ACCESS AXON_TRUST_REQUIRE AXON_VAULT_PASSPHRASE
AXON_CHILD_SESSION AXON_CWD_FILE AXON_HOOK_EVENT AXON_MCP AXON_PID AXON_PLUGIN_DATA AXON_PLUGIN_ROOT AXON_PROJECT_DIR
AXON_SESSION_ID
HOME USERPROFILE TMPDIR TMP TEMP CLAUDE_CONFIG_DIR SYSTEMROOT COMSPEC PROGRAMDATA LOCALAPPDATA APPDATA PATHEXT
PSMODULEPATH PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 COMMONPROGRAMFILES
ENABLE_BETA_TRACING_DETAILED BETA_TRACING_ENDPOINT MCP_CLIENT_SECRET MCP_OAUTH_CALLBACK_PORT
SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS NODE_TLS_REJECT_UNAUTHORIZED
SSLKEYLOGFILE AZURE_OPENAI_ENDPOINT GOOGLE_GEMINI_BASE_URL OLLAMA_HOST
"""
ENV: dict[str, str] = {name: cls for cls, names in ((NOW, _NOW_ENV), (TRUST, _TRUST_ENV), (USER, _USER_ENV))
                       for name in names.split()}
_USER_ENV_PREFIXES = ("AXON_", "CLAUDE_CODE_", "XDG_", "OTEL_", "AWS_ENDPOINT_URL")
_ADDRESS_SUFFIXES = ("_BASE_URL", "_API_BASE", "_API_URL", "_ENDPOINT", "_HOST")
_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSPHRASE", "CREDENTIAL")


def setting_class(name: str) -> str:
    return SETTINGS.get(name, TRUST)


def env_field(name: str) -> str:
    """The Settings field an ``AXON_*`` variable sets, or ''."""
    field = name.upper().removeprefix("AXON_").lower()
    return field if name.upper().startswith("AXON_") and field in SETTINGS else ""


def is_key_name(name: str) -> bool:
    """A provider's API key variable."""
    from axon.config import PROVIDER_KEY_ENV_VARS, preset_key_env_vars
    return name.upper() in {k.upper() for k in (*PROVIDER_KEY_ENV_VARS, *preset_key_env_vars())}


def _is_provider_address(up: str) -> bool:
    """OPENAI_BASE_URL and the like: the address a provider's key is sent to."""
    from axon.config import PROVIDER_KEY_ENV_VARS, preset_key_env_vars
    if not up.endswith(_ADDRESS_SUFFIXES):
        return False
    owners = {k.upper().removesuffix("_API_KEY") for k in (*PROVIDER_KEY_ENV_VARS, *preset_key_env_vars())
              if k.upper().endswith("_API_KEY")}
    return any(up == owner + suffix for owner in owners for suffix in _ADDRESS_SUFFIXES)


def env_class(name: str) -> str:
    up = name.upper()
    if up in ENV:
        return ENV[up]
    field = env_field(up)
    if field:
        return SETTINGS[field]
    if up.startswith(_USER_ENV_PREFIXES) or up.endswith("_PROXY") or is_key_name(up) or _is_provider_address(up):
        return USER
    return TRUST


def looks_secret(name: str) -> bool:
    return any(word in name.upper() for word in _SECRET_WORDS)


# ─── "stricter only" ─────────────────────────────────────────────────────────
_ON = ("1", "true", "yes", "on")
_BUDGET_ACTIONS = ("warn", "downgrade", "stop")          # loosest first
STRICT_MODES = ("default", "plan", "dontAsk")            # they ask or refuse; the other modes run things unasked
_CAPS = ("budget_session_usd", "budget_turn_usd", "session_cost_ceiling", "turn_token_budget")


def _cap(value: Any) -> float | None:
    """A limit as a number; None when there is no limit (empty, zero, negative or not a number)."""
    try:
        number = float(str(value))
    except ValueError:
        return None
    return number if 0 < number < float("inf") else None


def _is_on(value: Any) -> bool:
    return value is True or str(value).strip().lower() in _ON


def is_tighter(field: str, value: Any, current: Any) -> bool:
    """May a project set ``field`` to ``value`` when ``current`` applies? Only when nothing gets looser. ``mode`` is
    decided in Settings.load, which knows whether the folder is trusted."""
    if field == "sandbox_enabled":
        return _is_on(value) or not _is_on(current)
    if field == "sandbox_allow_network":
        return not _is_on(value) or _is_on(current)
    if field == "budget_action":
        return value in _BUDGET_ACTIONS and _BUDGET_ACTIONS.index(value) >= (
            _BUDGET_ACTIONS.index(current) if current in _BUDGET_ACTIONS else len(_BUDGET_ACTIONS) - 1)
    if field in _CAPS:
        new, old = _cap(value), _cap(current)
        return old is None or (new is not None and new <= old)
    return False
