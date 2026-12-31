"""
Provider router: picks the provider implementation, endpoint and API key for a model, and exposes
model capability tables (context windows, max output). Pricing lives in axon.providers.pricing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from axon.providers import pricing as _pricing
from axon.providers.anthropic import AnthropicProvider
from axon.providers.base import Provider
from axon.providers.catalog import (
    PROVIDER_PRESETS,
    ProviderPreset,
    effective_base_url,
    find_api_key,
    find_custom_model_preset,
    find_preset_by_url,
    find_preset_for_model,
    get_preset_by_id,
    is_model_alias,
    is_openrouter_name,
    live_models,
    maker_of,
    resolve_model_alias,
    split_context_suffix,
    split_provider_prefix,
)
from axon.providers.openai_compat import OpenAICompatProvider
from axon.providers.pricing import PRICING, sync_agentrouter_pricing  # noqa: F401  (re-exported)
from axon.providers.transport import is_azure, is_local_inference_url, is_local_url, is_official_anthropic

__all__ = [
    "PRICING",
    "MODEL_CONTEXT_LIMITS",
    "MODEL_MAX_OUTPUT",
    "ANTHROPIC_MODELS",
    "Route",
    "resolve_route",
    "resolve_api_key",
    "provider_for",
    "fallback_chain",
    "known_models",
    "get_context_window",
    "get_max_output",
    "apply_user_pricing",
    "sync_agentrouter_pricing",
]

# ─── Capability tables (exact ids or family prefixes) ──────────────────────
MODEL_CONTEXT_LIMITS: dict[str, int] = {
    # AgentRouter catalogue
    "claude-opus-5": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "deepseek-v4-flash": 1_000_000,
    "gpt-5.6-sol": 1_000_000,
    "gpt-6-astra": 1_000_000,
    "gpt-6.1-sol": 1_000_000,
    # Anthropic
    "claude-fable-5": 1_000_000,
    "claude-mythos-5": 1_000_000,
    "claude-opus-5-5": 1_000_000,
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    "claude-opus-4": 200_000,
    "claude-sonnet-4": 200_000,
    "claude-haiku-4-5": 200_000,
    "claude-3": 200_000,
    # OpenAI
    "gpt-5": 400_000,
    "gpt-4.1": 1_047_576,
    "gpt-4o": 128_000,
    "o1": 200_000,
    "o3": 200_000,
    "o4-mini": 200_000,
    # Google
    "gemini": 1_048_576,
    "gemini-2.5": 1_048_576,
    "gemini-2.0": 1_048_576,
    "gemini-1.5-pro": 2_097_152,
    "gemini-1.5-flash": 1_048_576,
    # Others
    "deepseek-chat": 128_000,
    "deepseek-reasoner": 128_000,
    "deepseek-r1": 128_000,
    "deepseek-v3": 128_000,
    "grok-4-fast": 2_000_000,
    "grok-4": 256_000,
    "grok-code-fast": 256_000,
    "grok-3": 131_072,
    "llama-3.3-70b": 128_000,
    "llama-3.1-8b": 128_000,
    "llama3.1-8b": 128_000,
    "gpt-oss": 131_072,
    "kimi-k2": 131_072,
    "qwen-3-coder": 131_072,
    "qwen3-coder": 262_144,
    "mistral-large": 128_000,
    "mistral-medium": 128_000,
    "mistral-small": 128_000,
    "codestral": 256_000,
    "devstral": 128_000,
}

MODEL_MAX_OUTPUT: dict[str, int] = {
    "claude-opus-5": 128_000,
    "claude-opus-4-8": 128_000,
    "deepseek-v4-flash": 128_000,
    "gpt-5.6-sol": 128_000,
    "gpt-6-astra": 128_000,
    "gpt-6.1-sol": 128_000,
    "claude-fable-5": 128_000,
    "claude-mythos-5": 128_000,
    "claude-opus-5-5": 128_000,
    "claude-opus-4-7": 128_000,
    "claude-opus-4-6": 128_000,
    "claude-sonnet-5": 128_000,
    "claude-sonnet-4-6": 128_000,
    "claude-haiku-5-5": 128_000,
    "claude-opus-4-5": 64_000,
    "claude-opus-4-1": 32_000,
    "claude-opus-4": 32_000,
    "claude-sonnet-4": 64_000,
    "claude-haiku-4-5": 64_000,
    "claude-3-7-sonnet": 64_000,
    "claude-3-5": 8_192,
    "claude-3": 4_096,
    "gpt-5": 128_000,
    "gpt-4.1": 32_768,
    "gpt-4o": 16_384,
    "o1": 100_000,
    "o3": 100_000,
    "o4-mini": 100_000,
    "gemini": 65_536,
    "gemini-2.5": 65_536,
    "gemini-2.0": 8_192,
    "gemini-1.5": 8_192,
    "deepseek-chat": 8_192,
    "deepseek-reasoner": 65_536,
    "llama-3.3-70b-versatile": 32_768,
    "llama-3.1-8b-instant": 131_072,
    "mistral-large": 32_768,
    "codestral": 32_768,
}

# Kept for importers (agent/context.py). Family detection for Claude ids is is_anthropic_model().
ANTHROPIC_MODELS: set[str] = {
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-1",
    "claude-sonnet-4-6",
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
    "claude-3-7-sonnet-20250219",
    "claude-3-5-sonnet-20241022",
    "claude-3-opus-20240229",
    "claude-3-5-haiku-20241022",
}

_BOUNDARY = set("-.:_@/")


def _family_lookup(table: dict[str, int], model: str) -> int | None:
    m = (model or "").strip()
    if "/" in m:
        m = m.rsplit("/", 1)[-1]
    m = m.lower()
    if m.startswith("claude"):
        m = re.sub(r"(?<=\d)\.(?=\d)", "-", m)
    if m in table:
        return table[m]
    best = None
    for k in table:
        if m.startswith(k) and len(m) > len(k) and m[len(k)] in _BOUNDARY and (best is None or len(k) > len(best)):
            best = k
    return table[best] if best else None


def _canonical(model: str) -> tuple[str, bool]:
    base, one_m = split_context_suffix(model or "")
    if is_model_alias(base):
        base = resolve_model_alias(base)
    return base, one_m


def get_context_window(model: str, default: int | None = None) -> int:
    """Context window for `model` (family-aware; aliases and "[1m]" variants resolved).
    Unknown models -> `default` or 128k."""
    model, one_m = _canonical(model)
    if one_m:
        return 1_000_000
    val = _family_lookup(MODEL_CONTEXT_LIMITS, model)
    if val is not None:
        return val
    return default if default is not None else 128_000


CONTEXT_LIMIT_CHOICES = (128_000, 256_000, 1_000_000)

_user_priced = _pricing.user_priced
_user_context_before: dict[str, int | None] = {}


def _forget_user_pricing() -> None:
    """Undo the previous apply_user_pricing so re-loading the config never leaves stale entries."""
    for provider_id, model in _user_priced:
        _pricing.PROVIDER_PRICING.get(provider_id, {}).pop(model, None)
    _user_priced.clear()
    for model, before in _user_context_before.items():
        if before is None:
            MODEL_CONTEXT_LIMITS.pop(model, None)
        else:
            MODEL_CONTEXT_LIMITS[model] = before
    _user_context_before.clear()


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def apply_user_pricing(table: dict[str, Any] | None) -> int:
    """Install prices and context sizes from the user's config.toml. Returns how many models were set.

    Format (prices are USD per 1M tokens)::

        [pricing.my-gateway."some-model"]
        input = 0.15
        output = 0.59
        context = 131072        # optional
        cache_read = 0.03       # optional
    """
    _forget_user_pricing()
    count = 0
    for provider_id, models in (table or {}).items():
        if not isinstance(models, dict):
            continue
        for model, spec in models.items():
            if isinstance(spec, dict) and _add_user_model(str(provider_id).lower(), str(model), spec):
                count += 1
    return count


def _add_user_model(provider_id: str, model: str, spec: dict[str, Any]) -> bool:
    price_in = _positive_number(spec.get("input"))
    price_out = _positive_number(spec.get("output"))
    if price_in is None or price_out is None:
        return False
    rates = {"input": price_in, "output": price_out, "cache_write": 0.0}
    cache_read = _positive_number(spec.get("cache_read"))
    if cache_read is not None:
        rates["cache_read"] = cache_read
    _pricing.PROVIDER_PRICING.setdefault(provider_id, {})[model] = rates
    _user_priced.append((provider_id, model))
    context = spec.get("context")
    if isinstance(context, int) and not isinstance(context, bool) and context > 0:
        key = model.rsplit("/", 1)[-1].lower()
        _user_context_before.setdefault(key, MODEL_CONTEXT_LIMITS.get(key))
        MODEL_CONTEXT_LIMITS[key] = context
    return True


def effective_context_window(model: str, settings: Any = None, default: int | None = None) -> int:
    """The window Axon actually uses: the model's window, capped by the user's ``context_limit``
    setting. The default, 0 ("auto"), uses the model's full window, so switching to a model with a bigger or
    smaller window changes it by itself. Auto-compact, the gauge, /context and the status line all measure
    against this."""
    window = get_context_window(model, default=default)
    try:
        limit = int(getattr(settings, "context_limit", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    return min(window, limit) if limit > 0 else window


def parse_token_count(text: str) -> int:
    """'128k' / '256K' / '1m' / '1M' / '200000' / 'max' -> tokens (0 for max/full)."""
    t = str(text).strip().lower().replace(",", "").replace("_", "").removesuffix("tokens").strip()
    if t in ("auto", "max", "full", "model", "0", "unlimited"):
        return 0
    mult = 1
    if t.endswith("k"):
        mult, t = 1_000, t[:-1]
    elif t.endswith("m"):
        mult, t = 1_000_000, t[:-1]
    value = int(float(t) * mult)
    if value < 8_000:
        raise ValueError("context limit must be at least 8k tokens")
    return value


def get_max_output(model: str, default: int = 64_000) -> int:
    """Max completion tokens for `model` (family-aware)."""
    val = _family_lookup(MODEL_MAX_OUTPUT, _canonical(model)[0])
    return val if val is not None else default


def known_max_output(model: str) -> int | None:
    return _family_lookup(MODEL_MAX_OUTPUT, _canonical(model)[0])


def is_anthropic_model(model: str) -> bool:
    m = (model or "").lower().rsplit("/", 1)[-1]
    return m in ANTHROPIC_MODELS or m.startswith("claude")


# ─── Routing ────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Route:
    preset: ProviderPreset | None
    base_url: str
    api_key: str
    api_format: str          # "anthropic" | "openai"
    model_prefix: str = ""   # "<provider>/" stripped from the model id before it is sent
    aliases: tuple[tuple[str, str], ...] = ()  # (alias, resolved id) applied before sending

    @property
    def provider_id(self) -> str | None:
        return self.preset.id if self.preset else None


def _settings_key(settings: Any) -> str:
    key = getattr(settings, "api_key", None)
    if key is None:
        return ""
    val = key.get_secret_value() if hasattr(key, "get_secret_value") else str(key)
    return (val or "").strip()


def resolve_api_key(preset_or_base_url: ProviderPreset | str | None, settings: Any = None) -> str:
    """API key for a provider: its own env vars (process env, then ~/.axon/.env), else settings.api_key.

    settings.api_key is only reused when settings.base_url belongs to the same provider, so a key
    configured for one vendor, or for an address of your own, is never sent to another vendor.
    Local providers return "" when no key is configured.
    """
    if isinstance(preset_or_base_url, ProviderPreset):
        preset = preset_or_base_url
    elif isinstance(preset_or_base_url, str) and preset_or_base_url:
        preset = get_preset_by_id(preset_or_base_url) or find_preset_by_url(preset_or_base_url)
    else:
        preset = None

    if preset is not None and preset.env_vars:
        found = find_api_key(list(preset.env_vars))
        if found:
            return found

    fallback = _settings_key(settings) if settings is not None else ""
    if fallback.lower() in ("local", "none", "null"):
        fallback = ""
    if preset is None:
        return fallback
    settings_url = str(getattr(settings, "base_url", "") or "") if settings is not None else ""
    owner = find_preset_by_url(settings_url) if settings_url else None
    return fallback if owner is not None and owner.id == preset.id else ""


def _strips_own_prefix(preset: ProviderPreset) -> bool:
    """True when "<preset.id>/model" is a routing hint to remove before sending. Custom endpoints are
    namespaced (their ids may contain "/") but still drop their own name."""
    if preset.id in ("ollama", "lmstudio") or preset.category == "Custom":
        return True
    return not preset.namespaced_models


def active_preset(settings: Any) -> ProviderPreset | None:
    """The provider the session is on: settings.provider, else the preset owning settings.base_url."""
    explicit = getattr(settings, "provider", None)
    if isinstance(explicit, str) and explicit.strip():
        preset = get_preset_by_id(explicit)
        if preset is not None:
            return preset
    return find_preset_by_url(str(getattr(settings, "base_url", "") or ""))


def preset_for_model_switch(model: str, settings: Any) -> ProviderPreset | None:
    """Which provider should serve *model* when the user switches to it.

    A model the active provider lists, or any model while a custom endpoint is active (a gateway may
    serve claude-* or gpt-* ids), stays where it is. An explicit "<provider>/model" or a saved custom
    model moves to that provider; otherwise the model family decides.
    """
    active = active_preset(settings)
    model = resolve_model_alias(model, preset=active)        # "haiku" goes to whoever serves that Claude model
    if active is not None and (model in active.models or model in live_models(active) or (active.id == "openrouter" and is_openrouter_name(model))):
        return active                       # its own names come first: OpenRouter and Groq have models named openai/…
    prefixed, _rest = split_provider_prefix(model)
    if prefixed is not None and (active is None or prefixed.id != active.id):
        return find_preset_for_model(model)
    saved = find_custom_model_preset(model)
    if saved is not None:
        return saved
    if active is None and getattr(settings, "base_url", ""):
        return None                         # an address without a saved name is a gateway too: the model stays there
    if active is not None and (active.category == "Custom" or (maker_of(model) is active and not live_models(active))):
        return active
    return find_preset_for_model(model)


def asked_as(preset: ProviderPreset, model: str) -> str:
    """What *preset* calls the model: "groq/llama-3" is its "llama-3", while "groq/compound" is a name on its own list."""
    if preset.id == "openrouter" or not model.lower().startswith(f"{preset.id}/") or model in preset.models or model in live_models(preset):
        return model
    return model[len(preset.id) + 1:]


def settings_for_model(model: str, settings: Any) -> Any:
    """Settings that route *model* to the provider serving it.

    settings.provider outranks everything in resolve_route, so a side model (hook, compaction,
    title, subagent, fallback) built from the main settings would go to the main provider's
    endpoint even when it belongs to another provider. The main model is never re-routed.
    """
    from pydantic import SecretStr

    if model == getattr(settings, "model", None):
        return settings
    target = preset_for_model_switch(model, settings)
    current = active_preset(settings)
    if target is None or current is None or target.id == current.id:
        return settings
    changes = {"provider": target.id, "base_url": effective_base_url(target), "api_key": SecretStr("")}
    return settings.model_copy(update=changes)


_VENDORS = frozenset({"anthropic", "openai", "gemini", "xai", "mistral", "deepseek"})      # each serves only its own models


def settings_for_run(settings: Any) -> Any:
    """``--model`` without ``--provider``: the provider and its key follow the model, as with /model. Only where the name
    alone decides: "openai/gpt-5", or one vendor's model while another vendor is saved. A router may serve any name, and
    its list is not read yet at the start, so the model stays there."""
    here = active_preset(settings)
    if here is None or here.namespaced_models or find_preset_by_url(settings.base_url) is None:
        return settings
    target = preset_for_model_switch(settings.model, settings)
    if target is None or not (split_provider_prefix(settings.model)[0] or {here.id, target.id} <= _VENDORS):
        return settings
    moved = settings_for_model(settings.model, settings.model_copy(update={"model": ""}))
    return moved.model_copy(update={"model": asked_as(target, settings.model)})


def resolve_route(model: str, settings: Any) -> Route:
    """Decide preset / endpoint / key for `model`.

    Order: explicit `settings.provider` -> explicit "<provider>/" model prefix (unless the current
    endpoint itself uses namespaced ids, e.g. OpenRouter) -> settings.base_url -> model family.
    """
    base_url = str(getattr(settings, "base_url", "") or "https://agentrouter.org")
    url_preset = find_preset_by_url(base_url)
    explicit = getattr(settings, "provider", None)
    explicit_preset = get_preset_by_id(str(explicit)) if isinstance(explicit, str) and explicit.strip() else None

    aliases: tuple[tuple[str, str], ...] = ()
    unowned = False
    if is_model_alias(model):
        host = explicit_preset or url_preset
        unowned = host is None       # an address nobody saved a name for: it gets its own key, not Anthropic's
        resolved = resolve_model_alias(model, preset=host, mode=getattr(settings, "mode", None))
        bare_resolved, _ = split_context_suffix(resolved)
        _pricing.note_alias(model, bare_resolved)
        aliases = ((model, bare_resolved),)
        if explicit_preset is None and (host is None or (host.id != "anthropic" and bare_resolved not in host.models)):
            # The current endpoint doesn't serve this Claude family: send the alias to Anthropic directly.
            explicit_preset = get_preset_by_id("anthropic")
        model = bare_resolved

    prefix = ""
    target: ProviderPreset | None = None
    prefixed, _rest = split_provider_prefix(model)

    if explicit_preset is not None:
        target = explicit_preset
        if prefixed is not None and prefixed.id == explicit_preset.id and _strips_own_prefix(explicit_preset):
            prefix = f"{model.split('/', 1)[0]}/"
    elif prefixed is not None and not (url_preset is not None and url_preset.namespaced_models) and prefixed.id != (url_preset.id if url_preset else None):
        target = prefixed
        if _strips_own_prefix(prefixed):
            prefix = f"{model.split('/', 1)[0]}/"
    elif prefixed is not None and url_preset is not None and prefixed.id == url_preset.id and not url_preset.namespaced_models:
        target = url_preset
        prefix = f"{model.split('/', 1)[0]}/"

    if target is not None and (url_preset is None or url_preset.id != target.id):
        # Explicitly routed to a different provider than base_url: use that provider's endpoint,
        # unless base_url is a custom (unknown) endpoint the user chose for this provider.
        if explicit_preset is not None and url_preset is None:
            route_base = base_url
        else:
            route_base = effective_base_url(target)
        preset = target
    else:
        preset = target or url_preset
        route_base = base_url

    if preset is not None and preset.id == "azure":
        route_base = base_url if is_azure(base_url) else effective_base_url(preset)

    if preset is not None:
        api_format = preset.api_format
    elif is_official_anthropic(route_base):
        api_format = "anthropic"
    elif is_anthropic_model(model) and not is_local_url(route_base) and model in ANTHROPIC_MODELS:
        # Unknown custom endpoint serving a Claude id: assume an Anthropic-compatible proxy.
        api_format = "anthropic"
    else:
        api_format = "openai"

    key = resolve_api_key(None if unowned else preset, settings)
    if not key and route_base == base_url:
        key = resolve_api_key(None, settings)       # the configured key belongs to the configured address
    return Route(preset=preset, base_url=route_base, api_key=key, api_format=api_format, model_prefix=prefix, aliases=aliases)


def fallback_chain(settings: Any, role: str = "main", primary: str = "") -> list[str]:
    """Ordered failover models: settings.fallback_model / fallback_models, then settings.routing[role].

    Entries may be "model", "provider/model" or "provider:model" (converted to "provider/model").
    """
    raw: list[Any] = []
    for attr in ("fallback_model", "fallback_models", "fallbackModel"):
        val = getattr(settings, attr, None)
        if isinstance(val, str):
            raw.extend(v.strip() for v in val.split(","))
        elif isinstance(val, (list, tuple)):
            raw.extend(val)
    routing = getattr(settings, "routing", None)
    if isinstance(routing, dict):
        chain = routing.get(role) or (routing.get("main") if role != "main" else None)
        if isinstance(chain, str):
            raw.extend(v.strip() for v in chain.split(","))
        elif isinstance(chain, (list, tuple)):
            raw.extend(chain)
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        m = item.strip()
        head, sep, rest = m.partition(":")
        if sep and rest and rest != "*" and get_preset_by_id(head) is not None and "/" not in head:
            m = f"{head}/{rest}"
        if m != primary and m not in out:
            out.append(m)
    return out


def provider_for(model: str, settings: Any, *, role: str = "main", failover: bool = True) -> Provider:
    """Resolve and instantiate the provider for `model` (see resolve_route for the precedence).

    When a fallback chain is configured (settings.fallback_model / routing), the provider is wrapped
    so 429 / 5xx / overload / timeouts that survive retries fail over to the next model.
    """
    primary = _build_provider(model, settings)
    if failover:
        chain = fallback_chain(settings, role=role, primary=model)
        if chain:
            from axon.providers.failover import FailoverProvider
            return FailoverProvider(primary, model=model, settings=settings, chain=chain)  # type: ignore[return-value]
    return primary


def _build_provider(model: str, settings: Any) -> Provider:
    route = resolve_route(model, settings)
    from pydantic import SecretStr

    updates: dict[str, Any] = {}
    if route.base_url != getattr(settings, "base_url", None):
        updates["base_url"] = route.base_url
    current_key = _settings_key(settings)
    if route.api_key and route.api_key != current_key:
        updates["api_key"] = SecretStr(route.api_key)
    elif not route.api_key and current_key and "base_url" in updates:
        updates["api_key"] = SecretStr("")          # it was given for another address
    eff_settings = settings.model_copy(update=updates) if updates and hasattr(settings, "model_copy") else settings

    pid = route.provider_id
    if pid is None and is_local_url(route.base_url):
        # Free only for real local inference servers, or when the model has no known price;
        # a localhost proxy in front of gpt-4o keeps gpt-4o's price.
        if is_local_inference_url(route.base_url) or not _pricing.price_for(model).priced:
            pid = "local"
    _pricing.note_route(model, pid)
    if pid and "/" in model and model.split("/", 1)[0].lower() == pid:
        # "anthropic/claude-opus-4-8" goes on the wire (and into the ledger) as the bare id
        _pricing.note_route(model.split("/", 1)[1], pid)
    if pid in _pricing._CATALOG_NAMES:
        _pricing.sync_catalog()
    if pid == "agentrouter":
        _pricing.sync_agentrouter_pricing_async(route.base_url)

    aliases = dict(route.aliases)
    if route.api_format == "anthropic":
        return AnthropicProvider(eff_settings, model_prefix=route.model_prefix, aliases=aliases)
    return OpenAICompatProvider(eff_settings, model_prefix=route.model_prefix, preset=route.preset, aliases=aliases)


def known_models() -> list[str]:
    models: list[str] = []
    for p in PROVIDER_PRESETS:
        for m in p.models:
            if m not in models:
                models.append(m)
    return models


def env_api_key_for_url(base_url: str) -> str:
    """Convenience: key for whatever provider owns base_url ('' if none configured)."""
    p = find_preset_by_url(base_url)
    if p is None or not p.env_vars:
        return ""
    return find_api_key(list(p.env_vars)) or ""
