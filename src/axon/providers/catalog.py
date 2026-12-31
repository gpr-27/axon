"""
Multi-provider catalog: official presets (base URL, auth style, key env vars, default model, models)
plus API-key discovery/persistence helpers shared by the pickers and the router.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

AuthStyle = Literal["bearer", "x-api-key", "api-key", "none"]


@dataclass
class ProviderPreset:
    id: str
    name: str
    description: str
    category: Literal["Local (Offline & Free)", "Popular Cloud", "Custom"]
    base_url: str
    default_model: str
    models: list[str] = field(default_factory=list)
    env_var: str | None = None
    requires_key: bool = True
    api_format: Literal["openai", "anthropic"] = "openai"
    env_vars: tuple[str, ...] = ()
    auth_style: AuthStyle = "bearer"
    # Model ids on this provider are namespaced ("org/model"), so a "<provider>/" prefix is NOT a route hint.
    namespaced_models: bool = False
    # Provider rejects non-standard message fields (reasoning_content, cache_control) in requests.
    strict_messages: bool = False
    docs_url: str = ""
    key_url: str = ""       # the page where a key is made; docs_url explains the API and is shown when this is empty
    api_version: str | None = None
    # False: the endpoint silently drops the `tools` request field, so tools go into the prompt instead
    # (see providers/prompt_tools.py). Set per endpoint with `native_tools = false` in config.toml.
    native_tools: bool = True

    def __post_init__(self) -> None:
        if not self.env_vars and self.env_var:
            self.env_vars = (self.env_var,)
        if self.env_vars and not self.env_var:
            self.env_var = self.env_vars[0]
        if not self.requires_key:
            self.auth_style = "none" if self.auth_style == "bearer" else self.auth_style


def _local_models(url: str, path: str, key: str, name_key: str, timeout: float) -> list[str]:
    try:
        clean = url.rstrip("/").removesuffix("/v1")
        req = urllib.request.Request(f"{clean}{path}", headers={"User-Agent": "axon"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = data.get(key, []) if isinstance(data, dict) else []
        return [str(m.get(name_key)) for m in items if isinstance(m, dict) and m.get(name_key)]
    except Exception:
        return []


def fetch_local_ollama_models(base_url: str = "http://localhost:11434", timeout: float = 0.6) -> list[str]:
    """Query the local Ollama daemon (/api/tags) for installed models."""
    return _local_models(base_url, "/api/tags", "models", "name", timeout)


def fetch_local_lmstudio_models(base_url: str = "http://localhost:1234/v1", timeout: float = 0.6) -> list[str]:
    """Query a running LM Studio server (/v1/models) for loaded models."""
    return _local_models(base_url, "/v1/models", "data", "id", timeout)


# Model ids a provider lists that are not chat models (speech, TTS, safety classifiers, embeddings, images).
_NON_CHAT_MARKERS = ("whisper", "tts", "orpheus", "prompt-guard", "safeguard", "embed", "moderation", "transcribe",
                     "dall-e", "image", "audio", "rerank", "distil-whisper", "veo", "imagen", "sora", "video",
                     # Google and OpenAI list these too, but they do not answer on the chat endpoint
                     "aqa", "-live", "lyria", "nano-banana", "genie", "deep-research", "antigravity", "gemini-decision",
                     "robotics", "gemini-omni", "computer-use", "realtime", "babbage", "davinci")


def is_chat_model_id(model_id: str) -> bool:
    m = model_id.lower()
    return not any(k in m for k in _NON_CHAT_MARKERS)


def fetch_provider_models(preset: "ProviderPreset", api_key: str, base_url: str | None = None,
                          timeout: float = 6.0) -> tuple[list[str] | None, int | None]:
    """The chat models *api_key* can use on *preset*, from the provider's own /models list.

    Returns (models, http_status). models is None when the list could not be read (no endpoint, network error,
    401/403 for a bad key); callers then fall back to the preset's built-in list. Hard-coded lists go stale
    (Groq retired llama-3.3-70b-versatile), so the live list is preferred whenever the provider has one."""
    try:
        import httpx
        from axon.providers.transport import _api_root, default_headers, is_azure, is_official_anthropic
        url = base_url or effective_base_url(preset)
        if not url or is_azure(url):
            return None, None
        headers = default_headers(url)
        if preset.api_format == "anthropic":
            endpoint = f"{url.rstrip('/').removesuffix('/v1')}/v1/models?limit=1000"
            from axon.providers.anthropic_wire import api_version
            headers.update({"x-api-key": api_key, "anthropic-version": api_version(url)})
            if not is_official_anthropic(url):
                headers["authorization"] = f"Bearer {api_key}"
        else:
            endpoint = f"{_api_root(url)}/models"
            if api_key:
                headers["authorization"] = f"Bearer {api_key}"
        from axon.providers import net
        resp = httpx.get(endpoint, headers=headers, timeout=timeout, trust_env=not net.is_loopback(endpoint))
        if resp.status_code != 200:
            return None, resp.status_code
        data = resp.json()
        items = data.get("data", data.get("models")) if isinstance(data, dict) else data
        if not isinstance(items, list):
            return None, resp.status_code
        try:
            from axon.providers import model_caps
            model_caps.record(items)    # capabilities / lifecycle / supported_parameters the list publishes
            from axon.providers import pricing
            pricing.record_listed(preset.id, items)
            pricing.sync_catalog(wait=min(timeout, 4.0))
        except Exception:
            pass
        ids = [str(it.get("id") or it.get("name") or "") if isinstance(it, dict) else str(it) for it in items]
        ids = [i.removeprefix("models/") for i in ids]      # Gemini's list spells every id "models/…"
        ids = sorted({i for i in ids if i and is_chat_model_id(i)})
        # Keep the preset's own order (curated, best first) for the models still offered, then the rest.
        ordered = [m for m in preset.models if m in ids] + [m for m in ids if m not in preset.models]
        return (ordered or None), resp.status_code
    except Exception:
        return None, None


PROVIDER_PRESETS: list[ProviderPreset] = [
    # AgentRouter (primary default)
    ProviderPreset(
        id="agentrouter",
        name="AgentRouter",
        description="High performance proxy · DeepSeek V4, Claude Opus 5.5, GPT-6",
        category="Popular Cloud",
        base_url="https://agentrouter.org",
        default_model="deepseek-v4-flash",
        # The models AgentRouter serves today (its /api/pricing feed, 2026-10-16).
        models=["deepseek-v4-flash", "claude-opus-5-5", "gpt-6.1-sol", "gpt-6-astra"],
        env_var="AXON_API_KEY",
        env_vars=("AXON_API_KEY", "AGENTROUTER_API_KEY"),
        docs_url="https://agentrouter.org/console",
        key_url="https://agentrouter.org/console/token",
    ),
    ProviderPreset(
        id="ollama",
        name="Ollama (Local)",
        description="Local inference engine · 100% free & private (localhost:11434)",
        category="Local (Offline & Free)",
        base_url="http://localhost:11434/v1",
        default_model="qwen2.5-coder:7b",
        models=["qwen2.5-coder:7b", "deepseek-r1:8b", "llama3.1:8b", "qwen2.5-coder:1.5b"],
        requires_key=False,
        namespaced_models=True,
        docs_url="https://ollama.com",
    ),
    ProviderPreset(
        id="lmstudio",
        name="LM Studio (Local)",
        description="Local OpenAI-compatible server · free & private (localhost:1234)",
        category="Local (Offline & Free)",
        base_url="http://localhost:1234/v1",
        default_model="qwen/qwen3-coder-30b",
        models=["qwen/qwen3-coder-30b", "openai/gpt-oss-20b", "mistralai/devstral-small-2507"],
        requires_key=False,
        namespaced_models=True,
        docs_url="https://lmstudio.ai/docs/app/api",
    ),
    ProviderPreset(
        id="freellmapi",
        name="FreeLLMAPI (free-tier router)",
        description="Your own local router over many providers' free tiers (localhost:3001) · see /freellm",
        category="Local (Offline & Free)",
        base_url="http://localhost:3001/v1",
        default_model="auto",
        models=["auto", "auto:fast", "auto:smart"],
        env_var="FREELLMAPI_API_KEY",
        env_vars=("FREELLMAPI_API_KEY", "FREELLMAPI_KEY"),
        namespaced_models=True,
        docs_url="https://github.com/tashfeenahmed/freellmapi",
    ),
    ProviderPreset(
        id="gemini",
        name="Google Gemini",
        description="Google AI Studio Gemini Pro / Flash (OpenAI-compatible endpoint)",
        category="Popular Cloud",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        # Google's own names for its newest models: numbered ones stay listed after Google closes them to new keys.
        default_model="gemini-flash-latest",
        models=["gemini-flash-latest", "gemini-pro-latest", "gemini-flash-lite-latest"],
        env_vars=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        strict_messages=True,
        docs_url="https://ai.google.dev/gemini-api/docs/openai",
        key_url="https://aistudio.google.com/apikey",
    ),
    ProviderPreset(
        id="openrouter",
        name="OpenRouter",
        description="Unified gateway to 300+ models",
        category="Popular Cloud",
        base_url="https://openrouter.ai/api/v1",
        default_model="anthropic/claude-sonnet-5.5",
        models=[
            "anthropic/claude-sonnet-5.5",
            "anthropic/claude-opus-5.5",
            "anthropic/claude-haiku-5.5",
            "deepseek/deepseek-v4-pro",
            "openai/gpt-4o",
            "google/gemini-3.5-flash",
            "x-ai/grok-4.5",
            "meta-llama/llama-3.3-70b-instruct",
        ],
        env_vars=("OPENROUTER_API_KEY",),
        namespaced_models=True,
        docs_url="https://openrouter.ai/docs",
        key_url="https://openrouter.ai/settings/keys",
    ),
    ProviderPreset(
        id="openai",
        name="OpenAI",
        description="Direct GPT-5, GPT-4.1, GPT-4o, o3 and o4-mini",
        category="Popular Cloud",
        base_url="https://api.openai.com/v1",
        default_model="gpt-5",
        models=["gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini", "o3", "o4-mini", "o3-mini"],
        env_vars=("OPENAI_API_KEY",),
        strict_messages=True,
        docs_url="https://platform.openai.com/docs/api-reference/chat",
        key_url="https://platform.openai.com/api-keys",
    ),
    ProviderPreset(
        id="anthropic",
        name="Anthropic",
        description="Direct Claude Opus, Sonnet and Haiku (native Messages API)",
        category="Popular Cloud",
        base_url="https://api.anthropic.com",
        default_model="claude-opus-5-5",
        models=[
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-fable-5-1",
            "claude-opus-4-8",
            "claude-sonnet-4-6",
            "claude-sonnet-4-5",
            "claude-haiku-4-5",
        ],
        env_vars=("ANTHROPIC_API_KEY",),
        api_format="anthropic",
        auth_style="x-api-key",
        docs_url="https://docs.anthropic.com/en/api/messages",
        key_url="https://platform.claude.com/settings/keys",
    ),
    ProviderPreset(
        id="xai",
        name="xAI Grok",
        description="Grok 4 and Grok Code Fast",
        category="Popular Cloud",
        base_url="https://api.x.ai/v1",
        default_model="grok-4",
        models=["grok-4", "grok-4-fast-reasoning", "grok-code-fast-1", "grok-3-mini"],
        env_vars=("XAI_API_KEY",),
        strict_messages=True,
        docs_url="https://docs.x.ai/docs/api-reference",
        key_url="https://console.x.ai",
    ),
    ProviderPreset(
        id="groq",
        name="Groq",
        description="Ultra-fast LPU inference · GPT-OSS, Qwen",
        category="Popular Cloud",
        base_url="https://api.groq.com/openai/v1",
        default_model="openai/gpt-oss-120b",
        # Groq's chat models as of 2026-10-18 (it retired the Llama 3.x and Kimi models); the picker also reads
        # the live /models list with your key, so new models show up without an update.
        models=["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
        env_vars=("GROQ_API_KEY",),
        namespaced_models=True,
        strict_messages=True,
        docs_url="https://console.groq.com/docs/openai",
        key_url="https://console.groq.com/keys",
    ),
    ProviderPreset(
        id="mistral",
        name="Mistral AI",
        description="Mistral Large / Medium, Codestral and Devstral",
        category="Popular Cloud",
        base_url="https://api.mistral.ai/v1",
        default_model="mistral-large-latest",
        models=["mistral-large-latest", "mistral-medium-latest", "mistral-small-latest", "codestral-latest", "devstral-medium-latest"],
        env_vars=("MISTRAL_API_KEY",),
        strict_messages=True,
        docs_url="https://docs.mistral.ai/api/",
        key_url="https://console.mistral.ai/api-keys",
    ),
    ProviderPreset(
        id="deepseek",
        name="DeepSeek",
        description="DeepSeek official API · deepseek-chat and deepseek-reasoner",
        category="Popular Cloud",
        base_url="https://api.deepseek.com",
        default_model="deepseek-chat",
        models=["deepseek-chat", "deepseek-reasoner"],
        env_vars=("DEEPSEEK_API_KEY",),
        docs_url="https://api-docs.deepseek.com",
        key_url="https://platform.deepseek.com/api_keys",
    ),
    ProviderPreset(
        id="together",
        name="Together AI",
        description="Open models at scale · Llama, Qwen Coder, DeepSeek",
        category="Popular Cloud",
        base_url="https://api.together.xyz/v1",
        default_model="Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8",
        models=[
            "Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8",
            "meta-llama/Llama-3.3-70B-Instruct-Turbo",
            "deepseek-ai/DeepSeek-V3",
            "Qwen/Qwen2.5-Coder-32B-Instruct",
        ],
        env_vars=("TOGETHER_API_KEY",),
        namespaced_models=True,
        docs_url="https://docs.together.ai/docs/openai-api-compatibility",
        key_url="https://api.together.ai/settings/api-keys",
    ),
    ProviderPreset(
        id="fireworks",
        name="Fireworks AI",
        description="Fast open-model serving · Qwen3 Coder, DeepSeek, Llama",
        category="Popular Cloud",
        base_url="https://api.fireworks.ai/inference/v1",
        default_model="accounts/fireworks/models/qwen3-coder-480b-a35b-instruct",
        models=[
            "accounts/fireworks/models/qwen3-coder-480b-a35b-instruct",
            "accounts/fireworks/models/deepseek-v3",
            "accounts/fireworks/models/llama-v3p3-70b-instruct",
        ],
        env_vars=("FIREWORKS_API_KEY",),
        namespaced_models=True,
        docs_url="https://docs.fireworks.ai/tools-sdks/openai-compatibility",
        key_url="https://app.fireworks.ai/settings/users/api-keys",
    ),
    ProviderPreset(
        id="cerebras",
        name="Cerebras",
        description="Wafer-scale inference · Llama 3.3, Qwen 3 Coder, GPT-OSS",
        category="Popular Cloud",
        base_url="https://api.cerebras.ai/v1",
        default_model="qwen-3-coder-480b",
        models=["qwen-3-coder-480b", "llama-3.3-70b", "llama3.1-8b", "gpt-oss-120b"],
        env_vars=("CEREBRAS_API_KEY",),
        strict_messages=True,
        docs_url="https://inference-docs.cerebras.ai",
        key_url="https://cloud.cerebras.ai",
    ),
    ProviderPreset(
        id="bizneuro",
        name="BizNeuro",
        description="BizNeuro (RouteNeuro) gateway · Claude, GPT, Gemini, Grok, Kimi, GLM, DeepSeek (set BZN_API_KEY)",
        category="Custom",
        base_url="https://stg-bizneuro-ai-1084382769362.asia-south1.run.app/v1",
        default_model="gpt-oss-120b",
        models=[
            "gpt-oss-120b", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5", "gpt-6-astra", "gpt-6.1-sol",
            "gpt-6-luna", "gpt-5.6-terra", "gpt-5-mini", "gemini-3.1-pro-preview", "gemini-3.8-flash",
            "gemini-3.5-flash-lite", "grok-4.6-2", "grok-4.7", "Kimi-K2.6", "Kimi-K2.7-Code", "Kimi-K2.5",
            "kimi-k2-thinking", "zai-org/glm-5.2-maas", "zai-org/glm-5-maas", "deepseek-v4-pro",
            "DeepSeek-V4.1-Flash", "openai/gpt-oss-120b", "gpt-oss-20b", "gemma-4-26b",
        ],
        env_vars=("BZN_API_KEY",),
        namespaced_models=True,
        native_tools=False,      # the gateway drops the `tools` field: tools go into the prompt (providers/prompt_tools.py)
    ),
    ProviderPreset(
        id="azure",
        name="Azure OpenAI",
        description="Your Azure OpenAI deployment (set AZURE_OPENAI_ENDPOINT; model = deployment name)",
        category="Custom",
        base_url="https://YOUR-RESOURCE.openai.azure.com",
        default_model="gpt-4o",
        models=["gpt-4o", "gpt-4.1", "gpt-5", "o4-mini"],
        env_vars=("AZURE_OPENAI_API_KEY",),
        auth_style="api-key",
        strict_messages=True,
        docs_url="https://learn.microsoft.com/azure/ai-services/openai/reference",
        api_version="2024-10-21",
    ),
]


def grouped_presets() -> list[ProviderPreset]:
    """The presets for a list with headings: every heading once, first the local ones, your own last."""
    return sorted(PROVIDER_PRESETS, key=lambda p: (p.category == "Custom", p.category))


# ─── API key discovery / persistence ───────────────────────────────────────
_INVALID_KEYS = {"", "none", "null", "local", "skip", "sk-placeholder", "your_api_key_here", "your-api-key-here", "replace_me"}
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _user_file(name: str) -> Path:
    from axon.storage import user_file
    return user_file(name)


def axon_env_file() -> Path:
    """User-level key file (storage.user_file(".env"), i.e. ~/.axon/.env unless AXON_HOME is set)."""
    return _user_file(".env")


def axon_config_file() -> Path:
    return _user_file("config.toml")


def _clean_value(raw: str) -> str:
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1]
    return v.strip()


def _valid_key(v: str | None) -> bool:
    return bool(v) and not v.startswith("/") and v.lower() not in _INVALID_KEYS  # type: ignore[union-attr]


def read_env_file(path: Path | None = None) -> dict[str, str]:
    """Parse a dotenv file (KEY=value, optional `export`, quotes, comments). Missing file -> {}."""
    p = path or axon_env_file()
    out: dict[str, str] = {}
    try:
        from axon.config import decode_config_bytes, dotenv_value
        text = decode_config_bytes(p.read_bytes())  # strips a UTF-8 BOM (Windows Notepad), handles UTF-16
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[7:].lstrip()
        k, v = s.split("=", 1)
        k = k.strip()
        if _ENV_NAME.match(k):
            out[k] = dotenv_value(v).strip()  # drops a trailing "# comment" the way python-dotenv does
    return out


def custom_key_var(base_url: str) -> str:
    """The key name for a custom endpoint, tied to its host (and port): ``CUSTOM_API_EXAMPLE_COM_API_KEY``.
    AXON_API_KEY belongs to AgentRouter; a custom endpoint's key is never stored there or sent anywhere else."""
    from urllib.parse import urlparse
    try:
        u = urlparse((base_url or "").strip())
        host = (u.hostname or "").lower()
        port = f"_{u.port}" if u.port else ""
    except ValueError:
        host, port = "", ""
    token = re.sub(r"[^A-Z0-9]+", "_", (host + port).upper()).strip("_")
    return f"CUSTOM_{token or 'ENDPOINT'}_API_KEY"


def find_api_key(env_vars: list[str] | tuple[str, ...]) -> str | None:
    """First usable key among `env_vars`: process environment first, then ~/.axon/.env (exact names)."""
    names = [v for v in env_vars if v]
    try:
        from axon.features import vault          # migrated keys: the vault first, then env, then the legacy file
        for var in names:
            val = vault.api_key_for(var) or ""
            if _valid_key(val):
                return val
    except Exception:
        pass
    for var in names:
        val = os.environ.get(var, "").strip()
        if _valid_key(val):
            return val
    file_vals = read_env_file()
    for var in names:
        val = file_vals.get(var, "")
        if _valid_key(val):
            return val
    return None


def save_api_key(env_var: str, value: str) -> Path:
    """Persist `env_var=value` into ~/.axon/.env atomically (chmod 600 where supported).

    Replaces only the line whose key is exactly `env_var`; also exports it to os.environ.
    """
    if not _ENV_NAME.match(env_var or ""):
        raise ValueError(f"Invalid environment variable name: {env_var!r}")
    clean = _clean_value(value or "")
    if not clean or "\n" in clean or "\r" in clean:
        raise ValueError("API key must be a non-empty single line")
    path = axon_env_file()
    try:
        from axon.features import vault
        if vault.store_api_key(env_var, clean):
            return path
    except Exception:
        pass
    from axon.providers.keystore import set_env_value
    set_env_value(path, env_var, clean)
    os.environ[env_var] = clean
    return path


def effective_base_url(preset: ProviderPreset) -> str:
    """Preset base URL, with Azure's endpoint taken from AZURE_OPENAI_ENDPOINT when set."""
    if preset.id == "azure":
        ep = os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip() or read_env_file().get("AZURE_OPENAI_ENDPOINT", "")
        if ep:
            return ep.rstrip("/")
    return preset.base_url


# ─── Linkage / model listing ───────────────────────────────────────────────
def is_provider_linked(preset: ProviderPreset, agent: Any = None) -> bool:
    """True if a provider is configured: active with a key, has its own key, or a local daemon answers."""
    if agent is not None and getattr(agent, "settings", None):
        settings = agent.settings
        active = find_preset_by_url(getattr(settings, "base_url", "") or "")
        if active is not None and active.id == preset.id:
            key = getattr(settings, "api_key", None)
            secret = key.get_secret_value() if hasattr(key, "get_secret_value") else str(key or "")
            if not preset.requires_key or _valid_key(secret):
                return True

    if preset.requires_key:
        if find_api_key(list(preset.env_vars)) is None:
            return False
        if preset.id == "azure":
            return effective_base_url(preset) != preset.base_url
        return True

    if preset.id == "ollama":
        if fetch_local_ollama_models(preset.base_url):
            return True
        return _config_points_at(":11434")
    if preset.id == "lmstudio":
        if fetch_local_lmstudio_models(preset.base_url):
            return True
        return _config_points_at(":1234")
    return True


def _config_points_at(fragment: str) -> bool:
    cfg_file = axon_config_file()
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # Python 3.10
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ModuleNotFoundError:
            return False
    try:
        with open(cfg_file, "rb") as f_cfg:
            return fragment in str(tomllib.load(f_cfg).get("base_url", ""))
    except Exception:
        return False


def _load_custom_models() -> list[Any]:
    cfg_file = axon_config_file()
    if not cfg_file.exists():
        return []
    try:
        try:
            import tomllib  # type: ignore[import-not-found]
        except ModuleNotFoundError:
            import tomli as tomllib  # type: ignore[no-redef]
        with open(cfg_file, "rb") as f_cfg:
            cm = tomllib.load(f_cfg).get("custom_models", [])
        return cm if isinstance(cm, list) else []
    except Exception:
        return []


def find_custom_model_preset(model: str) -> ProviderPreset | None:
    """The provider a model was saved under in ``custom_models`` (config.toml), if any."""
    wanted = (model or "").strip()
    if not wanted:
        return None
    for entry in _load_custom_models():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("model", "")).strip() == wanted and entry.get("provider"):
            return get_preset_by_id(str(entry["provider"]))
    return None


def get_linked_providers(agent: Any = None) -> list[ProviderPreset]:
    """ProviderPresets that are actively linked/configured (AgentRouter always offered as fallback)."""
    linked = [p for p in PROVIDER_PRESETS if is_provider_linked(p, agent)]
    if not linked:
        ar = get_preset_by_id("agentrouter")
        if ar:
            linked.append(ar)
    return linked


_LIVE_TTL = 600.0
_LIVE_RETRY = 60.0      # after a failed read, so an offline computer does not wait at every list
# (provider, url) -> (fresh until, models, the key they were read with)
_live_cache: dict[tuple[str, str], tuple[float, list[str], str]] = {}


def live_models(preset: "ProviderPreset") -> list[str]:
    """The provider's own list as last read by ``discover_models``; [] when it was not read. No network."""
    hit = _live_cache.get((preset.id, effective_base_url(preset)))
    return list(hit[1]) if hit else []


def offered_models(preset: "ProviderPreset", live: list[str] | None) -> list[str]:
    """What to offer: the provider's own list, or the built-in one when it could not be read. The models you set for
    your own endpoint always stay."""
    from axon.providers.endpoints import is_custom
    if live and not is_custom(preset):
        return list(live)
    return list(dict.fromkeys([*preset.models, *(live or [])]))


def default_among(preset: "ProviderPreset", live: list[str] | None) -> str:
    """The provider's default model, or the first one it lists when it no longer has that default."""
    from axon.providers.endpoints import is_custom
    if not live or preset.default_model in live or (preset.default_model and is_custom(preset)):
        return preset.default_model
    return live[0]


def _preset_key(preset: "ProviderPreset", agent: Any = None) -> str:
    names = list(dict.fromkeys([*(preset.env_vars or ()), preset.env_var or ""]))
    key = find_api_key([n for n in names if n]) or ""
    if not key and agent is not None:
        try:
            if find_preset_by_url(agent.settings.base_url) is preset:
                cur = agent.settings.api_key
                key = cur.get_secret_value() if hasattr(cur, "get_secret_value") else str(cur or "")
        except Exception:
            pass
    return "" if key == "local" else key


def discover_models(preset: "ProviderPreset", agent: Any = None, *, force: bool = False, timeout: float = 4.0) -> list[str]:
    """The models the provider itself lists for the user's key (cached ~10 min); [] when it can't be read.

    This is what makes a model released tomorrow show up in the picker without editing anything."""
    import time
    if preset.id in ("ollama", "lmstudio"):
        return []   # local servers are queried live on every listing already
    url = effective_base_url(preset)
    ck = (preset.id, url)
    key = _preset_key(preset, agent)
    if preset.requires_key and not key:
        return []
    hit = _live_cache.get(ck)
    if hit and hit[2] != key:
        hit = None          # another key may use other models
    if hit and not force and time.monotonic() < hit[0]:
        return list(hit[1])
    live, _status = fetch_provider_models(preset, key, url, timeout=timeout)
    found = list(live or (hit[1] if hit else []))
    _live_cache[ck] = (time.monotonic() + (_LIVE_TTL if live else _LIVE_RETRY), found, key)
    return list(found)


def prefetch_models(presets: list["ProviderPreset"], agent: Any = None, wait: float = 3.0) -> None:
    """Fill the live-model cache for *presets* in parallel, waiting at most *wait* seconds."""
    import concurrent.futures as cf
    todo = [p for p in presets if p.id not in ("ollama", "lmstudio")]
    if not todo:
        return
    pool = cf.ThreadPoolExecutor(max_workers=min(8, len(todo)))
    try:
        cf.wait([pool.submit(discover_models, p, agent, timeout=wait) for p in todo], timeout=wait)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def get_models_for_provider(preset: ProviderPreset, agent: Any = None) -> list[str]:
    """Models for one provider: installed local models, the ones the user saved, then the provider's own list (read by
    ``discover_models``), or the built-in list when there is none. Models the user deleted are left out."""
    models: list[str] = []
    seen: set[str] = set()

    def add(m: str) -> None:
        if m and m not in seen:
            seen.add(m)
            models.append(m)

    if preset.id == "ollama":
        for m in fetch_local_ollama_models(preset.base_url):
            add(m)
    elif preset.id == "lmstudio":
        for m in fetch_local_lmstudio_models(preset.base_url):
            add(m)
    installed = bool(models)

    for cm in _load_custom_models():
        if isinstance(cm, dict) and cm.get("provider") == preset.id:
            add(str(cm.get("model", "")).strip())
        elif isinstance(cm, str) and preset.id == "agentrouter":
            add(cm.strip())

    for m in ([] if installed else offered_models(preset, live_models(preset))):
        add(m)
    try:
        from axon.providers.endpoints import hidden_models
        hidden = hidden_models(preset.id)
    except Exception:
        hidden = set()
    return [m for m in models if m not in hidden]


def get_curated_model_choices(active_base_url: str = "", agent: Any = None) -> list[tuple[str, str, str]]:
    """(model_id, provider_label, display) across linked providers, active provider first."""
    active_preset = find_preset_by_url(active_base_url) if active_base_url else None
    custom_prov_ids = {
        str(cm.get("provider")).lower() for cm in _load_custom_models() if isinstance(cm, dict) and cm.get("provider")
    }

    linked_presets = [p for p in PROVIDER_PRESETS if is_provider_linked(p) or p.id.lower() in custom_prov_ids]
    if active_preset and active_preset not in linked_presets:
        linked_presets.append(active_preset)
    if not linked_presets:
        ar = get_preset_by_id("agentrouter")
        linked_presets = [ar] if ar else PROVIDER_PRESETS[:1]
    if active_preset and active_preset in linked_presets:
        linked_presets.remove(active_preset)
        linked_presets.insert(0, active_preset)

    prefetch_models(linked_presets, agent)
    choices: list[tuple[str, str, str]] = []
    seen_models: set[str] = set()
    for p in linked_presets:
        p_label = p.name.split(" (")[0] if "(" in p.name else p.name.split(" ")[0]
        for m in get_models_for_provider(p):
            if m not in seen_models:
                seen_models.add(m)
                choices.append((m, p_label, f"[{p_label:<13}]  {m}"))
    return choices


# ─── Model aliases ─────────────────────────────────────────────────────────
# Family aliases resolve to the newest model of that family; "opusplan" = Opus in plan mode, else Sonnet.
MODEL_ALIASES: dict[str, str] = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-1",
    "best": "claude-fable-5-1",
    "default": "claude-opus-5-5",
}
_ALIAS_FAMILY = {"opus": "opus", "sonnet": "sonnet", "haiku": "haiku", "fable": "fable", "best": "fable", "default": "opus"}
ONE_M_SUFFIX = "[1m]"


def split_context_suffix(model: str) -> tuple[str, bool]:
    """'claude-sonnet-4-5[1m]' -> ('claude-sonnet-4-5', True)."""
    m = (model or "").strip()
    if m.lower().endswith(ONE_M_SUFFIX):
        return m[: -len(ONE_M_SUFFIX)], True
    return m, False


def is_model_alias(model: str) -> bool:
    base, _ = split_context_suffix(model)
    return base.lower() in MODEL_ALIASES or base.lower() == "opusplan"


def resolve_model_alias(model: str, *, preset: ProviderPreset | None = None, mode: str | None = None) -> str:
    """Resolve family aliases (opus / sonnet / haiku / fable / opusplan, optional "[1m]") to a model id.

    When `preset` hosts a model of that family (e.g. AgentRouter's claude-opus-5) that id wins, so the
    alias stays on the current provider. Non-alias ids are returned unchanged (minus nothing).
    """
    base, one_m = split_context_suffix(model)
    key = base.lower()
    if key == "opusplan":
        key = "opus" if (mode or "") == "plan" else "sonnet"
    if key not in MODEL_ALIASES:
        return model
    family = _ALIAS_FAMILY[key]
    resolved = MODEL_ALIASES[key]
    if preset is not None and preset.id != "anthropic":
        live = live_models(preset)
        hosted = [m for m in [*(m for m in preset.models if not live or m in live), *live]
                  if family in m.lower().rsplit("/", 1)[-1] and "claude" in m.lower()]
        if hosted:
            resolved = hosted[0]
    return resolved + (ONE_M_SUFFIX if one_m else "")


# ─── Lookup ─────────────────────────────────────────────────────────────────
def get_preset_by_id(preset_id: str) -> ProviderPreset | None:
    pid = (preset_id or "").strip().lower()
    for p in PROVIDER_PRESETS:
        if p.id == pid:
            return p
    aliases = {"google": "gemini", "grok": "xai", "x-ai": "xai", "lm-studio": "lmstudio", "lm_studio": "lmstudio",
               "azure-openai": "azure", "azure_openai": "azure", "claude": "anthropic"}
    if pid in aliases:
        return get_preset_by_id(aliases[pid])
    return None


def split_provider_prefix(model_name: str) -> tuple[ProviderPreset | None, str]:
    """'anthropic/claude-sonnet-4-5' -> (anthropic preset, 'claude-sonnet-4-5'); otherwise (None, model)."""
    m = (model_name or "").strip()
    if "/" not in m:
        return None, m
    head, rest = m.split("/", 1)
    preset = get_preset_by_id(head)
    if preset is None or not rest:
        return None, m
    return preset, rest


_ROUTER_AUTHORS = frozenset({"openai", "anthropic", "google", "deepseek", "x-ai"})


def is_openrouter_name(model: str) -> bool:
    """"openai/gpt-5" can be OpenRouter's name for a model as well; "groq/llama-3" cannot."""
    return "/" in model and model.split("/", 1)[0].lower() in _ROUTER_AUTHORS


def maker_of(model: str) -> ProviderPreset | None:
    """The provider a model id points at: the one in front ("groq/llama-3"), or the one whose family it is."""
    low = model.lower()
    prefixed, rest = split_provider_prefix(model)
    if prefixed is not None:
        # "gpt-4o:free", "gpt-oss-20b" and "claude-haiku-4.5" (Anthropic writes 4-5) are not the maker's own names
        others = is_openrouter_name(model) and (":" in rest or "gpt-oss" in low or (prefixed.id == "anthropic" and "." in rest))
        return None if others else prefixed
    if "/" in model:
        return None
    if ":" in model and not model.startswith("http"):
        return get_preset_by_id("ollama")
    if low.startswith("claude-"):
        return get_preset_by_id("anthropic")
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")) and not low.startswith("gpt-oss"):
        return get_preset_by_id("openai")
    if low.startswith(("deepseek-chat", "deepseek-reasoner")):
        return get_preset_by_id("deepseek")
    if low.startswith(("gemini-", "gemma-")):
        return get_preset_by_id("gemini")
    if low.startswith("grok-"):
        return get_preset_by_id("xai")
    if low.startswith(("mistral-", "codestral", "devstral", "magistral", "open-mistral", "open-mixtral", "pixtral")):
        return get_preset_by_id("mistral")
    return None


def find_preset_for_model(model_name: str) -> ProviderPreset | None:
    """The provider for this model id, the first of these that you have a key for: those with exactly this name on their
    list (its maker first), the maker, those that listed it for your key, OpenRouter for "org/model"."""
    m = (model_name or "").strip()
    saved = find_custom_model_preset(m)
    if saved is not None:
        return saved
    maker = maker_of(m)
    if maker is not None and maker.category == "Custom":
        return maker
    found = sorted((p for p in PROVIDER_PRESETS if m and (m in p.models or m == p.default_model)), key=lambda p: p is not maker)
    found += [maker] if maker is not None else []
    found += [p for p in PROVIDER_PRESETS if m in live_models(p)]
    if "/" in m and (maker is None or is_openrouter_name(m)):
        found += [p for p in PROVIDER_PRESETS if p.id == "openrouter"]
    return next((p for p in found if not p.requires_key or is_provider_linked(p)), maker or (found[0] if found else None))


def find_preset_by_url(base_url: str) -> ProviderPreset | None:
    """Find the provider preset matching a base URL (by host and port)."""
    from axon.providers.transport import host_of, is_agentrouter, is_azure, port_of, same_server

    if not base_url:
        return None
    if is_agentrouter(base_url):
        return get_preset_by_id("agentrouter")
    if is_azure(base_url):
        return get_preset_by_id("azure")
    host = host_of(base_url)
    port = port_of(base_url)
    for p in PROVIDER_PRESETS:
        if p.id == "azure":
            continue
        if same_server(p.base_url, base_url):
            return p
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        if port == 11434:
            return get_preset_by_id("ollama")
        if port == 1234:
            return get_preset_by_id("lmstudio")
    return None


def endpoint_notice(preset: "ProviderPreset | None", base_url: str = "") -> str | None:
    """One plain line when the endpoint is a staging host, else None. Pure data: callers render it."""
    from axon.providers.transport import host_of

    url = base_url or (preset.base_url if preset is not None else "")
    host = (host_of(url) or "").lower()
    if not host or not (host.startswith(("stg-", "staging-", "staging.")) or ".staging." in host):
        return None
    name = preset.name if preset is not None else host
    return f"{name} is a staging endpoint ({host}); your prompts and keys are sent there."
