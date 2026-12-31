"""Model & mode commands: /model /provider /effort /mode /plan /thinking /trace (/keys lives in keys_cmds)."""
from __future__ import annotations

import os
import random
from typing import Any

from pydantic import SecretStr

from axon.commands.common import (
    err, header, hint, info, is_cancel_word, is_tty, kv, lookup_key, ok, save_env_key,
    typed_only, update_global_config, update_settings, usage, warn,
)
from axon.commands.registry import CommandResult, command
from axon.config import TRACE_LEVEL_SAYS
from axon.ui.theme import BOLD, GOLD, MINT, PURPLE, ROSE, RST, SLATE, TEAL, WHITE

CAT = "Model & Modes"
_SMALL_HINTS = ("0.5b", "1.5b", "1b", "2b", "3b", "3.8b", "7b", "8b", "mini", "flash", "haiku", "lite", "nano")


def _pick(options: list[str], title: str, current: str | None = None, hints: dict[str, str] | None = None) -> str | None:
    from axon.ui.picker import pick
    return pick(options, title=title, current=current, hints=hints)


def save_or_update_env_key(env_var: str, key_val: str, agent: Any = None) -> bool:
    """Persist an API key and, if it belongs to the active provider, apply it now."""
    if not save_env_key(env_var, key_val):
        return False
    if agent is not None:
        try:
            from axon.providers.catalog import find_preset_by_url
            from axon.providers.registry import provider_for
            preset = find_preset_by_url(agent.settings.base_url)
            if preset is not None and (preset.env_var or "AXON_API_KEY") == env_var:
                update_settings(agent, api_key=SecretStr(os.environ[env_var]))
                agent.provider = provider_for(agent.settings.model, agent.settings)
        except Exception:
            pass
    return True


def _key_for_preset(preset: Any) -> str:
    var = getattr(preset, "env_var", None) or "AXON_API_KEY"
    key = lookup_key(var)
    if not key and getattr(preset, "id", "") == "agentrouter":
        key = lookup_key("AXON_API_KEY")
    return key


def _verify_and_save(preset: Any, env_var: str, key: str, agent: Any = None) -> bool:
    try:
        from axon.providers.verifier import verify_api_key
        print(f"  {SLATE}Verifying key with {preset.name}…{RST}", end="", flush=True)
        good, msg = verify_api_key(preset, key)
    except Exception as e:
        good, msg = False, str(e)
    if not good:
        print(f"\r\033[K  {ROSE}✗ Key rejected by {preset.name}:{RST} {WHITE}{msg}{RST}\n  {SLATE}Not saved.{RST}")
        return False
    print(f"\r\033[K  {MINT}✓ Key verified{RST}")
    save_or_update_env_key(env_var, key, agent=agent)
    print(f"  {MINT}✓ Saved {env_var} to ~/.axon/.env{RST}")
    return True


def _target_preset(agent: Any, chosen: str) -> Any:
    """The provider that should serve *chosen*, or None to keep the current one."""
    try:
        from axon.providers.catalog import find_preset_by_url
        from axon.providers.registry import preset_for_model_switch
        s = agent.settings
        if find_preset_by_url(s.base_url) is None:       # your own address may serve any model, whatever provider it was set up for
            s = s.model_copy(update={"provider": None})
        return preset_for_model_switch(chosen, s)
    except Exception:
        return None


def switch_model(agent: Any, chosen: str, preset: Any = None, persist: bool = True) -> bool:
    """Switch model (and endpoint/key when the model belongs to another provider).

    ``persist=False`` keeps the change to this session (used by /fast)."""
    from axon.providers.registry import provider_for
    if preset is None:
        preset = _target_preset(agent, chosen)
    prev_model = str(getattr(agent.settings, "model", "") or "")
    gate = getattr(agent, "model_switch_hook", None)
    if callable(gate) and chosen != prev_model:
        allowed, why = gate("pre", prev_model, chosen, requested=chosen)
        if not allowed:
            err(f"Model switch blocked by a PreModelSwitch hook: {why}")
            return False
    base_url = agent.settings.base_url
    provider_id = getattr(agent.settings, "provider", None)
    key: SecretStr = agent.settings.api_key
    if preset is not None:
        provider_id = preset.id
        if preset.id != "openrouter" and chosen.lower().startswith(f"{preset.id}/"):
            chosen = chosen[len(preset.id) + 1:]
        base_url = preset.base_url
        if getattr(preset, "requires_key", True):
            var = preset.env_var or "AXON_API_KEY"
            k = _key_for_preset(preset)
            if not k and is_tty():
                from axon.commands.keys_cmds import ask_secret
                entered = ask_secret(f"API key for {preset.name} ({var}, input hidden, Enter skips):")
                if not is_cancel_word(entered) and _verify_and_save(preset, var, entered):
                    k = entered
            if not k:
                warn(f"No API key for {preset.name}; set {var}{typed_only(f' or run /keys {preset.id}')}")
            key = SecretStr(k or "local")
        else:
            key = SecretStr("local")
    update_settings(agent, model=chosen, base_url=base_url, provider=provider_id, api_key=key)
    try:
        agent.provider = provider_for(chosen, agent.settings)
    except Exception as e:
        err(f"Could not create provider for {chosen}: {e}")
        return False
    try:
        agent.session.model = chosen
    except Exception:
        pass
    if persist:
        update_global_config({"model": chosen, "base_url": base_url, **({"provider": provider_id} if provider_id else {})})
    if callable(gate) and chosen != prev_model:
        gate("post", prev_model, chosen, requested=chosen)
    via = f" {SLATE}via {preset.name} ({base_url}){RST}" if preset is not None else f" {SLATE}({base_url}){RST}"
    print(f"\n  {TEAL}✓ Model:{RST} {BOLD}{WHITE}{chosen}{RST}{via}")
    scope = "saved as your default" if persist else "this session only"
    print(f"    {SLATE}{f'was {prev_model} · ' if prev_model and prev_model != chosen else ''}used from the next message · {scope}{RST}")
    try:
        from axon.providers.model_caps import deprecation_warning
        dep = deprecation_warning(chosen)
        if dep:
            warn(dep)
    except Exception:
        pass
    if preset is not None:
        from axon.ui.provider_picker import print_endpoint_notice
        print_endpoint_notice(preset)
    print()
    return True


def _curated(agent: Any) -> list[tuple[str, str, str]]:
    try:
        from axon.providers.catalog import get_curated_model_choices
        return list(get_curated_model_choices(agent.settings.base_url, agent))
    except Exception:
        return []


def unknown_model_names(agent: Any, name: str) -> list[str] | None:
    """None when *name* can be switched to; otherwise the listed models closest to it (possibly none).

    A name is refused only when the active provider publishes its model list and neither that list, a saved
    custom model, a model family (claude-, gpt-, org/model, name:tag ...) nor an alias accounts for it. Local
    servers, custom endpoints and URLs Axon has no list for choose their own names, so anything goes there."""
    try:
        from axon.providers.catalog import discover_models, find_preset_by_url, is_model_alias
        from axon.providers.registry import active_preset, known_models, preset_for_model_switch
        active = active_preset(agent.settings)
        if active is None or active.category != "Popular Cloud" or not active.requires_key or find_preset_by_url(agent.settings.base_url) is None:
            return None
        discover_models(active, agent)      # a model only the provider itself lists stays on this provider
        if is_model_alias(name) or preset_for_model_switch(name, agent.settings) is not None:
            return None
        import difflib
        listed = list(dict.fromkeys([m for m, _, _ in _curated(agent)] + known_models()))
        by_low = {m.lower(): m for m in listed}
        if name.lower() in by_low:
            return None
        return [by_low[m] for m in difflib.get_close_matches(name.lower(), list(by_low), n=3, cutoff=0.6)]
    except Exception:
        return None


@command("model", category=CAT, description="Switch model (picker, name, 'random' or 'random:small')",
         usage="/model                 interactive picker\n/model <name>          switch (endpoint follows the model's provider)\n/model random[:small]  surprise me")
def handle_model(agent: Any, arg: str) -> CommandResult:
    a = arg.strip()
    if not a:
        try:
            from axon.ui.model_picker import run_model_picker
            run_model_picker(agent)
        except Exception as e:
            kv("Current model", agent.settings.model)
            hint(f"    (picker unavailable: {e}) use /model <name>")
            print()
        return CommandResult(handled=True)
    low = a.lower()
    if low in ("random", "rand", "shuffle", "surprise", "random:small", "random-small", "small"):
        pool = [m for m, _, _ in _curated(agent)]
        if low in ("random:small", "random-small", "small"):
            pool = [m for m in pool if any(k in m.lower() for k in _SMALL_HINTS)] or pool
        if not pool:
            err("No models available from linked providers. Use /provider to connect one.")
            return CommandResult(handled=True)
        a = random.choice(pool)
        print(f"\n  {GOLD}🎲 Picked {BOLD}{a}{RST}")
    words = a.split()
    force = "--force" in words
    if force:
        a = " ".join(w for w in words if w != "--force")
        if not a:
            usage("/model <name> --force")
            return CommandResult(handled=True, success=False)
    if a == agent.settings.model:
        info(f"Already using {a}.")
        return CommandResult(handled=True)
    close = None if force else unknown_model_names(agent, a)
    if close is not None:
        print(f"\n  {ROSE}✗{RST} Unknown model '{a}': no connected provider lists it. Nothing changed, still using {agent.settings.model}.")
        if close:
            print(f"    {SLATE}Did you mean {RST}{WHITE}{', '.join(close)}{RST}{SLATE}?{RST}")
        print(f"    {SLATE}/model lists the models you can use · /model {a} --force switches anyway{RST}\n")
        return CommandResult(handled=True, success=False)
    switch_model(agent, a)
    return CommandResult(handled=True)


@command("provider", category=CAT, description="Connect or switch provider (API key + endpoint)", aliases=("providers",),
         usage="/provider           choose a provider, its key and a model\n/provider <id>      switch to it now with its default model, e.g. /provider openai")
def handle_provider(agent: Any, arg: str = "") -> CommandResult:
    from axon.ui import provider_picker as pp
    name = arg.strip().lower()
    if not name:
        pp.run_provider_picker(agent)
        return CommandResult(handled=True)
    from axon.providers.catalog import PROVIDER_PRESETS
    preset = next((p for p in PROVIDER_PRESETS if name in (p.id, p.name.lower())), None)
    if preset is None:
        import difflib
        ids = [p.id for p in PROVIDER_PRESETS]
        near = difflib.get_close_matches(name, ids, n=1)
        err(f"No provider '{name}'." + (f" Did you mean /provider {near[0]}?" if near else f" Choose from: {', '.join(ids)}."))
        return CommandResult(handled=True, success=False)
    key = pp.find_key(preset)
    if key or not preset.requires_key:
        from axon.providers.catalog import default_among, discover_models
        model = default_among(preset, discover_models(preset, agent))
        return CommandResult(handled=True, success=pp.apply_provider(agent, preset, model, key))
    return CommandResult(handled=True, success=pp._configure_and_apply_preset(agent, preset))


_EFFORTS = ["reflex", "balanced", "synapse", "quantum"]
_EFFORT_ALIASES = {
    "reflex": "reflex", "low": "reflex", "fast": "reflex",
    "balanced": "balanced", "medium": "balanced", "normal": "balanced",
    "synapse": "synapse", "high": "synapse", "deep": "synapse",
    "quantum": "quantum", "xhigh": "quantum", "max": "quantum", "hyper": "quantum",
}
_EFFORT_DESC = {"reflex": "fast, minimal reasoning", "balanced": "standard depth", "synapse": "deep analysis", "quantum": "maximum reasoning"}


def step_effort(agent: Any, step: int) -> str:
    """One effort step up or down, of those the model takes. Returns the line to show under the prompt."""
    from axon.providers.model_caps import offered_efforts
    offered = offered_efforts(str(agent.settings.model), tuple(_EFFORTS))
    now = _EFFORT_ALIASES.get(str(agent.settings.effort).lower(), "quantum")
    at = offered.index(now) if now in offered else len(offered) - 1
    chosen = offered[max(0, min(at + step, len(offered) - 1))]
    if chosen == now:
        return f"effort is {now}, the {'highest' if step > 0 else 'lowest'} this model takes"
    update_settings(agent, effort=chosen)
    return f"effort: {chosen} · {_EFFORT_DESC[chosen]}"


@command("effort", category=CAT, description="Reasoning effort: reflex | balanced | synapse | quantum",
         usage="/effort [reflex|balanced|synapse|quantum]   (aliases: low, medium, high, max)\n/effort auto      back to the default effort\n/effort status    show the current effort")
def handle_effort(agent: Any, arg: str) -> CommandResult:
    a = arg.strip().lower()
    if a in ("status", "show", "current"):
        cur = str(agent.settings.effort)
        info(f"Effort: {BOLD}{cur}{RST} {SLATE}({_EFFORT_DESC.get(cur, '')}){RST}")
        from axon.providers.model_caps import offered_efforts
        from axon.agent.speed import take_note
        info(f"{SLATE}{agent.settings.model} takes: {', '.join(offered_efforts(str(agent.settings.model), tuple(_EFFORTS)))}"
             f" · auto effort {'on' if getattr(agent.settings, 'auto_effort', False) else 'off'} (/config auto_effort){RST}")
        note = take_note(agent)
        if note:
            info(f"{SLATE}{note}{RST}")
        return CommandResult(handled=True)
    if a in ("auto", "default", "reset"):
        a = str(type(agent.settings).model_fields["effort"].default)
    chosen = _EFFORT_ALIASES.get(a) if a else None
    if a and not chosen:
        usage("/effort [reflex|balanced|synapse|quantum]")
        return CommandResult(handled=True)
    if not chosen:
        from axon.providers.model_caps import offered_efforts
        offered = offered_efforts(str(agent.settings.model), tuple(_EFFORTS))   # only what the model takes
        opts = list(offered)
        cur = _EFFORT_ALIASES.get(str(agent.settings.effort).lower(), "quantum")
        chosen = _pick(opts, "Reasoning effort", current=cur if cur in opts else opts[-1], hints=_EFFORT_DESC)
    if not chosen or chosen == agent.settings.effort:
        info(f"Effort unchanged: {agent.settings.effort}")
        return CommandResult(handled=True)
    update_settings(agent, effort=chosen)
    ok(f"Effort set to {BOLD}{chosen}{RST} {SLATE}({_EFFORT_DESC[chosen]}){RST}")
    return CommandResult(handled=True)


_MODES = ["default", "acceptEdits", "plan", "auto", "bypass"]
_MODE_ALIASES = {
    "default": "default", "manual": "default", "ask": "default", "normal": "default",
    "acceptedits": "acceptEdits", "accept": "acceptEdits", "edits": "acceptEdits", "auto": "auto", "classifier": "auto",
    "plan": "plan", "readonly": "plan",
    "bypass": "bypass", "bypasspermissions": "bypass", "yolo": "bypass",
}
_MODE_DESC = {
    "default": "ask before edits and commands",
    "acceptEdits": "auto-approve file edits in the workspace",
    "plan": "read-only exploration, no changes",
    "auto": "a classifier model approves or refuses each call no rule decided",
    "bypass": "approve everything (deny rules still apply)",
}


def set_mode(agent: Any, mode: str) -> None:
    if mode == "bypass" and getattr(getattr(agent, "permissions", None), "bypass_disabled", False) is True:
        err("Bypass mode is turned off by permissions.disableBypassPermissionsMode in a settings file, "
            f"so it would run as default. Staying in {agent.settings.mode}.")
        return
    update_settings(agent, mode=mode)
    color = {"default": SLATE, "acceptEdits": MINT, "plan": GOLD, "auto": TEAL, "bypass": ROSE}.get(mode, WHITE)
    print(f"\n  {TEAL}✓ Permission mode:{RST} {color}{BOLD}{mode}{RST} {SLATE}— {_MODE_DESC[mode]}{RST}\n")


@command("mode", category=CAT, description="Permission mode: default | acceptEdits | plan | auto | bypass",
         usage="/mode [default|acceptEdits|plan|auto|bypass]   (Shift+Tab cycles)")
def handle_mode(agent: Any, arg: str) -> CommandResult:
    a = arg.strip()
    chosen = _MODE_ALIASES.get(a.lower()) if a else None
    if a and not chosen:
        err(f"Unknown mode '{a}'. Valid: {', '.join(_MODES)}")
        return CommandResult(handled=True)
    if not chosen:
        cur = agent.settings.mode if agent.settings.mode in _MODES else "default"
        chosen = _pick(_MODES, "Permission mode", current=cur, hints=_MODE_DESC)
    if chosen:
        set_mode(agent, chosen)
    return CommandResult(handled=True)


@command("plan", category=CAT, description="Enter plan mode (read-only); '/plan off' leaves it",
         usage="/plan              enter plan mode\n/plan <task>       enter plan mode and start planning the task\n/plan off          back to default mode")
def handle_plan(agent: Any, arg: str) -> CommandResult:
    a = arg.strip()
    if a.lower() in ("off", "exit", "stop", "default"):
        set_mode(agent, "default")
        return CommandResult(handled=True)
    if agent.settings.mode != "plan":
        set_mode(agent, "plan")
    elif not a:
        info("Plan mode is already on." + typed_only(" '/plan off' to leave it."))
    if a and a.lower() not in ("on", "mode", "enable"):
        agent.run_turn(a, typed_text=a, origin="user")
    return CommandResult(handled=True)


@command("thinking", category=CAT, description="Toggle streaming of model reasoning", aliases=("thought",),
         usage="/thinking [on|off]")
def handle_thinking(agent: Any, arg: str) -> CommandResult:
    a = arg.strip().lower()
    if a in ("on", "true", "1", "yes"):
        val = True
    elif a in ("off", "false", "0", "no"):
        val = False
    else:
        val = not bool(agent.settings.thinking)
    update_settings(agent, thinking=val)
    print(f"\n  {PURPLE}✻ Thinking display {'ON' if val else 'OFF'}{RST} {SLATE}{'(streaming thoughts)' if val else '(summary only)'}{RST}\n")
    return CommandResult(handled=True)


TRACE_LEVELS = tuple(TRACE_LEVEL_SAYS)


def current_trace_level(agent: Any) -> str:
    r = getattr(agent, "renderer", None)
    for obj, attr in ((r, "trace_level"), (agent.settings, "trace_level")):
        v = getattr(obj, attr, None) if obj is not None else None
        if isinstance(v, str) and v:
            return v
    return "normal"


@command("trace", category=CAT, description="Trace detail: compact | normal | detailed | debug",
         usage="/trace [compact|normal|detailed|debug]\n/trace last       same as /inspect")
def handle_trace(agent: Any, arg: str) -> CommandResult:
    a = arg.strip().lower()
    if a in ("last", "inspect"):
        from axon.commands.agent_cmds import handle_inspect
        return handle_inspect(agent, "")
    levels = tuple(TRACE_LEVEL_SAYS.items())
    if not a and is_tty():
        from axon.ui.menus import choose_value
        picked = choose_value("Trace level", [(lv, lv, d) for lv, d in levels], current=current_trace_level(agent))
        if not picked:
            info(f"Trace level unchanged: {current_trace_level(agent)}")
            return CommandResult(handled=True)
        a = picked
    if not a:
        cur = current_trace_level(agent)
        header("Trace level", cur)
        for lv, d in levels:
            mark = f"{MINT}●{RST}" if lv == cur else " "
            print(f"    {mark} {WHITE}{lv:<9}{RST} {SLATE}{d}{RST}")
        print()
        return CommandResult(handled=True)
    if a not in TRACE_LEVELS:
        usage("/trace [compact|normal|detailed|debug]")
        return CommandResult(handled=True)
    r = getattr(agent, "renderer", None)
    setter = getattr(r, "set_trace_level", None)
    if callable(setter):
        setter(a)
    elif r is not None:
        try:
            r.trace_level = a
        except Exception:
            pass
    if "trace_level" in type(agent.settings).model_fields:
        update_settings(agent, trace_level=a)
    ok(f"Trace level: {BOLD}{a}{RST}")
    return CommandResult(handled=True)
