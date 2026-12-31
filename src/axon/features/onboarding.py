"""
Guided first-run setup: ``axon setup`` and ``/setup``.

Steps: welcome -> environment check (doctor) -> provider (env keys and local Ollama / LM Studio
servers are detected and marked) -> API key (hidden input, live verification with latency) ->
model -> default permission mode -> trace level -> write ``~/.axon/config.toml`` (load-modify-dump,
other keys preserved) and the key via ``save_api_key`` -> "try these" card.

Scripted use (CI, Docker, no TTY)::

    axon setup --provider ollama --model qwen2.5-coder:7b --mode default --trace normal

uses keys already present in the environment / ``~/.axon/.env``. Without a TTY and without
``--provider`` the command prints manual instructions and exits 1. ``--base-url URL`` points the
provider at a proxy / gateway (or, with ``--provider custom-name``, creates a custom
OpenAI-compatible endpoint whose key is read from ``--key-env VAR``); ``--project-env`` saves a new
key to this project's ``.env`` instead of ``~/.axon/.env``.

Interactively the key step offers: use the existing key, test it, or replace it; a new key can be
saved to ``~/.axon/.env`` (all projects) or this project's ``.env`` (git-ignored automatically); the
provider list ends with "Custom endpoint" for any OpenAI- or Anthropic-compatible URL.

``needs_setup(settings_or_none)`` tells the CLI whether to suggest ``axon setup``.
"""
from __future__ import annotations

import argparse
import getpass
import os
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from axon.config import TRACE_LEVEL_SAYS
from axon.features import FeatureCommand
from axon.ui.theme import BOLD, DIM, GOLD, MINT, ROSE, RST, SLATE, TEAL, WHITE, glyph, safe_text

PERMISSION_MODES: tuple[tuple[str, str], ...] = (
    ("default", "Ask before edits and shell commands (safest)"),
    ("acceptEdits", "Auto-approve file edits, ask before shell commands"),
    ("plan", "Read-only planning: no edits or commands until you approve a plan"),
    ("bypass", "Never ask (fastest; only for trusted repos / sandboxes)"),
)
TRACE_LEVELS: tuple[tuple[str, str], ...] = tuple(
    (level, f"{says[0].upper()}{says[1:]}{' (recommended)' if level == 'normal' else ''}") for level, says in TRACE_LEVEL_SAYS.items())
LOCAL_PORTS: dict[str, int] = {"ollama": 11434, "lmstudio": 1234}
CUSTOM_ENDPOINT = "__custom_endpoint__"
_PLACEHOLDER_KEYS = {"", "local", "none", "null", "skip", "sk-placeholder", "your_api_key_here",
                     "your-api-key-here", "replace_me"}


# ─── Output helpers ────────────────────────────────────────────────────────

def _say(text: str = "") -> None:
    try:
        print(safe_text(text), flush=True)
    except Exception:
        pass


def _ok(text: str) -> None:
    _say(f"  {MINT}{glyph('ok')}{RST} {text}")


def _warn(text: str) -> None:
    _say(f"  {GOLD}{glyph('warn')}{RST} {text}")


def _err(text: str) -> None:
    _say(f"  {ROSE}{glyph('fail')}{RST} {text}")


def _heading(step: int, total: int, title: str) -> None:
    _say(f"\n  {TEAL}{BOLD}[{step}/{total}]{RST} {BOLD}{WHITE}{title}{RST}")


# ─── Detection ─────────────────────────────────────────────────────────────

def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detect_local_providers(timeout: float = 0.3) -> dict[str, list[str]]:
    """{preset_id: installed models} for local servers answering on their default port."""
    found: dict[str, list[str]] = {}
    try:
        from axon.providers.catalog import fetch_local_lmstudio_models, fetch_local_ollama_models
    except (ImportError, AttributeError):
        return found
    for pid, port in LOCAL_PORTS.items():
        if not _port_open(port, timeout=timeout):
            continue
        fetch = fetch_local_ollama_models if pid == "ollama" else fetch_local_lmstudio_models
        try:
            found[pid] = list(fetch(timeout=max(timeout, 0.6)))
        except Exception:
            found[pid] = []
    return found


def _usable(v: str | None) -> bool:
    return bool(v) and str(v).strip().strip("'\"").lower() not in _PLACEHOLDER_KEYS and not str(v).startswith("/")


def detect_env_keys() -> dict[str, tuple[str, str]]:
    """{preset_id: (env var, where)} for presets whose key is already set (where: "env" | ".env")."""
    out: dict[str, tuple[str, str]] = {}
    try:
        from axon.providers.catalog import PROVIDER_PRESETS, read_env_file
        file_vals = read_env_file()
    except (ImportError, AttributeError):
        return out
    except Exception:
        file_vals = {}
    for p in PROVIDER_PRESETS:
        if not p.requires_key:
            continue
        for var in p.env_vars:
            if _usable(os.environ.get(var)):
                out[p.id] = (var, "env")
                break
            if _usable(file_vals.get(var)):
                out[p.id] = (var, ".env")
                break
    return out


def needs_setup(settings: Any = None) -> bool:
    """True when no usable API key exists for the configured provider (local endpoints never need one).

    Accepts a Settings object or None (then the user's config is loaded without prompting)."""
    if settings is None:
        try:
            from axon.config import Settings
            settings = Settings.load(require_api_key=False)
        except Exception:
            return True
    base_url = str(getattr(settings, "base_url", "") or "")
    if any(h in base_url.lower() for h in ("localhost", "127.0.0.1", "0.0.0.0", "[::1]")):
        return False
    key = getattr(settings, "api_key", None)
    secret = key.get_secret_value() if hasattr(key, "get_secret_value") else str(key or "")
    if _usable(secret):
        return False
    try:
        from axon.providers.catalog import find_api_key, find_preset_by_url, get_preset_by_id
        pid = getattr(settings, "provider", None)
        preset = (get_preset_by_id(str(pid)) if pid else None) or find_preset_by_url(base_url)
        if preset is not None:
            if not preset.requires_key:
                return False
            return find_api_key(list(preset.env_vars)) is None
    except Exception:
        pass
    return True


# ─── Config persistence ────────────────────────────────────────────────────

def user_config_path() -> Path:
    from axon.storage import user_file
    return user_file("config.toml")


def write_user_config(updates: dict[str, Any], path: Path | None = None) -> Path:
    """Merge `updates` into ~/.axon/config.toml atomically. Other keys are preserved.

    Raises ValueError (and leaves the file untouched) when the existing file is malformed."""
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib  # type: ignore[no-redef]

    from axon.config import decode_config_bytes, write_config
    from axon.storage import one_writer
    cfg = Path(path) if path is not None else user_config_path()
    with one_writer():
        try:
            data = tomllib.loads(decode_config_bytes(cfg.read_bytes())) if cfg.is_file() else {}
        except ValueError as e:
            raise ValueError(f"{cfg} is not valid TOML ({e}); fix or remove it, then run `axon setup` again") from e
        write_config(cfg, {**data, **{k: v for k, v in updates.items() if v is not None}})
    return cfg


# ─── Interaction layer (Selector on a TTY, numbered prompts otherwise) ────

@dataclass
class Choice:
    label: str
    value: Any
    hint: str = ""
    badge: str = ""
    group: str = ""


class SetupIO:
    """All user interaction of the wizard; replaceable in tests."""

    def __init__(self, input_fn: Callable[[str], str] | None = None,
                 secret_fn: Callable[[str], str] | None = None, use_selector: bool | None = None) -> None:
        self.input_fn = input_fn or input
        self.secret_fn = secret_fn or getpass.getpass
        if use_selector is None:
            try:
                from axon import platform as plat
                use_selector = input_fn is None and plat.is_interactive()
            except Exception:
                use_selector = False
        self.use_selector = bool(use_selector)

    def ask(self, prompt: str, default: str = "") -> str:
        suffix = f" {DIM}[{default}]{RST}" if default else ""
        try:
            val = self.input_fn(safe_text(f"  {prompt}{suffix}: ")).strip()
        except (EOFError, KeyboardInterrupt):
            raise SetupCancelled() from None
        return val or default

    def secret(self, prompt: str) -> str:
        from axon.providers.keystore import clean_key
        try:
            return clean_key(self.secret_fn(safe_text(f"  {prompt}: ")))
        except (EOFError, KeyboardInterrupt):
            raise SetupCancelled() from None

    def confirm(self, question: str, default: bool = True) -> bool:
        hint = "Y/n" if default else "y/N"
        ans = self.ask(f"{question} ({hint})").lower()
        if not ans:
            return default
        return ans in ("y", "yes")

    def choose(self, title: str, choices: Sequence[Choice], default: int = 0) -> Any:
        if not choices:
            raise SetupCancelled()
        default = max(0, min(default, len(choices) - 1))
        if self.use_selector:
            try:
                from axon.ui.picker import SelectItem, Selector
                items = [SelectItem(label=c.label, value=c.value, hint=c.hint, badge=c.badge, group=c.group,
                                    search=str(c.value)) for c in choices]
                picked = Selector(items, title=title, index=default, filterable=len(items) > 9).run()
                if picked is None:
                    raise SetupCancelled()
                return picked.value
            except SetupCancelled:
                raise
            except Exception:
                pass  # fall through to the numbered menu
        _say(f"  {GOLD}{BOLD}{title}{RST}")
        for i, c in enumerate(choices, 1):
            mark = f"{MINT}{glyph('prompt')}{RST}" if i - 1 == default else " "
            badge = f" {c.badge}" if c.badge else ""
            hint = f"  {DIM}{c.hint}{RST}" if c.hint else ""
            _say(f"  {mark} {DIM}{i:>2}.{RST} {c.label}{badge}{hint}")
        while True:
            ans = self.ask(f"Select 1-{len(choices)}", str(default + 1))
            if ans.isdigit() and 1 <= int(ans) <= len(choices):
                return choices[int(ans) - 1].value
            for c in choices:  # also accept the value / label typed out
                if ans.lower() in (str(c.value).lower(), c.label.lower()):
                    return c.value
            _warn(f"Please enter a number between 1 and {len(choices)}.")


class SetupCancelled(Exception):
    pass


# ─── Wizard ────────────────────────────────────────────────────────────────

@dataclass
class SetupResult:
    provider: str
    model: str
    mode: str
    trace_level: str
    base_url: str
    config_path: Path | None = None
    key_saved_to: Path | None = None
    verified: bool = False
    latency_s: float = 0.0
    api_key: str = ""


def _welcome() -> None:
    bar = glyph("h") * 54
    _say(f"\n  {TEAL}{bar}{RST}")
    _say(f"  {BOLD}{WHITE}Welcome to Axon{RST}  {SLATE}terminal coding assistant{RST}")
    _say(f"  {SLATE}This takes about a minute: pick a provider, add a key (or use a local{RST}")
    _say(f"  {SLATE}model), choose defaults. Re-run any time with {WHITE}axon setup{SLATE} or {WHITE}/setup{RST}.")
    _say(f"  {TEAL}{bar}{RST}")


def environment_summary(settings: Any = None, workspace: Path | None = None) -> tuple[int, list[str]]:
    """(number of warnings, the warning/missing lines) from the doctor report."""
    try:
        from axon.tools.doctor import MISS, WARN, run_diagnostics
    except (ImportError, AttributeError):
        return 0, []
    ws = Path(workspace or Path.cwd())
    try:
        report = run_diagnostics(settings, ws)
    except Exception as e:
        return 1, [f"diagnostics failed: {e}"]
    lines = [ln.strip() for ln in report.splitlines() if WARN in ln or (MISS in ln and "not found" in ln)]
    lines = [ln for ln in lines if not ln.startswith(("API key", "Status"))]       # setup asks for the key next; the other only counts
    return sum(1 for ln in lines if WARN in ln), lines


def _provider_choices(env_keys: dict[str, tuple[str, str]], local: dict[str, list[str]]) -> tuple[list[Choice], int]:
    from axon.providers.catalog import PROVIDER_PRESETS, grouped_presets
    choices: list[Choice] = []
    default = -1
    for p in grouped_presets():
        badge, hint = "", p.description
        if p.id in env_keys:
            var, where = env_keys[p.id]
            badge = f"{MINT}{glyph('ok')} key found{RST}"
            hint = f"{var} in {'environment' if where == 'env' else '~/.axon/.env'} · {p.description}"
            if default < 0:
                default = len(choices)
        elif p.id in local:
            n = len(local[p.id])
            badge = f"{MINT}{glyph('ok')} running{RST}"
            hint = f"{n} model{'s' if n != 1 else ''} installed · {p.description}"
            if default < 0:
                default = len(choices)
        elif not p.requires_key:
            hint = f"not running · {p.description}"
        choices.append(Choice(label=p.name, value=p.id, hint=hint, badge=badge, group=p.category))
    choices.append(Choice(label="Custom endpoint", value=CUSTOM_ENDPOINT, group="Custom",
                          hint="any OpenAI- or Anthropic-compatible URL (proxy, gateway, self-hosted server)"))
    return choices, default if default >= 0 else [c.value for c in choices].index(PROVIDER_PRESETS[0].id)


def _verify(verify_fn: Callable[..., tuple[bool, str]], preset: Any, key: str, base_url: str, model: str) -> tuple[bool, str, float]:
    _say(f"  {SLATE}Verifying with a 5-token request to {base_url} ...{RST}")
    t0 = time.perf_counter()
    try:
        ok, msg = verify_fn(preset, key, base_url=base_url, model=model)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {e}"
    return ok, msg, time.perf_counter() - t0


def _try_card(result: SetupResult) -> None:
    rows = [
        ("axon", "start an interactive session in the current folder"),
        ('axon "explain this repo"', "one-shot question, then exit"),
        ("/help", "every command, grouped by purpose"),
        ("/init", "create AXON.md project memory for this repo"),
        ("/new python-cli demo", "scaffold a runnable starter project"),
        ("/model  /mode  /trace", "switch model, permission mode, trace level"),
        ("/next", "suggested next steps after any answer"),
        ("/doctor", "re-check your environment"),
    ]
    _say(f"\n  {MINT}{BOLD}{glyph('ok')} Axon is ready{RST}  {SLATE}{result.provider} · {result.model} · mode {result.mode} · trace {result.trace_level}{RST}")
    if result.config_path:
        _say(f"  {SLATE}config  {result.config_path}{RST}")
    if result.key_saved_to:
        _say(f"  {SLATE}api key {result.key_saved_to}{RST}")
    _say(f"\n  {GOLD}{BOLD}Try these{RST}")
    for cmd, desc in rows:
        _say(f"    {WHITE}{cmd:<26}{RST} {SLATE}{desc}{RST}")
    _say("")


def manual_instructions() -> str:
    cfg = user_config_path()
    env = cfg.with_name(".env")
    win = os.name == "nt"
    set_cmd = '$env:ANTHROPIC_API_KEY = "sk-..."' if win else 'export ANTHROPIC_API_KEY="sk-..."'
    try:
        from axon.providers.catalog import get_preset_by_id
        anth = get_preset_by_id("anthropic")
        ollama = get_preset_by_id("ollama")
        anth_model = getattr(anth, "default_model", "") or "<model>"
        local_model = getattr(ollama, "default_model", "") or "<model>"
    except Exception:
        anth_model = local_model = "<model>"
    return "\n".join([
        "axon setup needs an interactive terminal. To configure Axon manually:",
        "",
        f"  1. Put your provider key in your environment ({set_cmd})",
        f"     or in {env} as a line like  ANTHROPIC_API_KEY=\"sk-...\"",
        f"  2. Create {cfg} with for example:",
        '       provider = "anthropic"',
        '       base_url = "https://api.anthropic.com"',
        f'       model = "{anth_model}"',
        '       mode = "default"          # default | acceptEdits | plan | bypass',
        '       trace_level = "normal"    # compact | normal | detailed | debug',
        "     Local models need no key:  base_url = \"http://localhost:11434/v1\"  (Ollama)",
        "  3. Or run non-interactively:",
        f"       axon setup --provider ollama --model {local_model} --mode default",
        "",
        "Run `axon doctor` to check the result.",
    ])


def run_setup(
    argv: Sequence[str] | None = None,
    *,
    io: SetupIO | None = None,
    verify_fn: Callable[..., tuple[bool, str]] | None = None,
    interactive: bool | None = None,
    settings: Any = None,
    detect_local: Callable[[], dict[str, list[str]]] | None = None,
) -> tuple[int, SetupResult | None]:
    """Run the wizard. Returns (exit code, result). Everything interactive goes through `io`."""
    parser = argparse.ArgumentParser(prog="axon setup", description="Guided Axon configuration")
    parser.add_argument("--provider", help="provider preset id (anthropic, openai, ollama, ...)")
    parser.add_argument("--model", help="default model id")
    parser.add_argument("--mode", choices=[m for m, _ in PERMISSION_MODES], help="default permission mode")
    parser.add_argument("--trace", choices=[t for t, _ in TRACE_LEVELS], help="default trace level")
    parser.add_argument("--skip-verify", action="store_true", help="do not test the API key")
    parser.add_argument("--base-url", dest="base_url", help="send this provider's traffic to another URL "
                        "(proxy/gateway); with an unknown --provider name: create a custom endpoint")
    parser.add_argument("--key-env", dest="key_env", help="custom endpoint: environment variable holding its key")
    parser.add_argument("--project-env", action="store_true", help="save a new key to this project's .env")
    try:
        args = parser.parse_args(list(argv or []))
    except SystemExit as e:
        return int(e.code or 0), None

    if interactive is None:
        try:
            from axon import platform as plat
            interactive = io is not None or plat.is_interactive()
        except Exception:
            interactive = io is not None
    if not interactive and not args.provider:
        sys.stderr.write(manual_instructions() + "\n")
        return 1, None
    io = io or SetupIO()
    verify_fn = verify_fn or _default_verifier()
    try:
        return _wizard(args, io, verify_fn, bool(interactive), settings, detect_local or detect_local_providers)
    except SetupCancelled:
        _say(f"\n  {SLATE}Setup cancelled - nothing was changed.{RST}")
        return 130, None


def _default_verifier() -> Callable[..., tuple[bool, str]]:
    try:
        from axon.providers.verifier import verify_api_key
        return verify_api_key
    except (ImportError, AttributeError):
        return lambda *a, **k: (False, "verifier unavailable")


def _configured_value(name: str, cfg: Path) -> str:
    """``name`` from config.toml, else the Settings default (what a session will actually use)."""
    try:
        try:
            import tomllib  # type: ignore[import-not-found]
        except ModuleNotFoundError:  # Python 3.10
            import tomli as tomllib  # type: ignore[no-redef]
        val = tomllib.loads(cfg.read_text(encoding="utf-8")).get(name)
        if val:
            return str(val)
    except Exception:
        pass
    try:
        from axon.config import Settings
        return str(Settings.model_fields[name].default)
    except Exception:
        return ""


def _current(settings: Any, name: str, default: str) -> str:
    val = getattr(settings, name, None) if settings is not None else None
    return str(val) if val else default


def _wizard(args: argparse.Namespace, io: SetupIO, verify_fn: Callable[..., tuple[bool, str]],
            interactive: bool, settings: Any, detect_local: Callable[[], dict[str, list[str]]]) -> tuple[int, SetupResult | None]:
    from axon.providers.catalog import effective_base_url, find_api_key, get_preset_by_id, save_api_key

    total = 6
    if interactive:
        _welcome()
        # 1. environment
        _heading(1, total, "Environment check")
        n_warn, lines = environment_summary(settings, Path(getattr(settings, "workspace", None) or Path.cwd()))
        for ln in lines[:8]:
            _say(f"    {SLATE}{ln}{RST}")
        if n_warn:
            _warn(f"{n_warn} warning(s). Axon still works; run {WHITE}axon doctor{RST} for details.")
        else:
            _ok(f"Python {sys.version.split()[0]} on {sys.platform} - environment looks good")

    # 2. provider
    try:
        from axon.providers.endpoints import apply_endpoint_overrides
        apply_endpoint_overrides()
    except Exception:
        pass
    env_keys = detect_env_keys()
    local = detect_local() if (interactive or (args.provider or "") in LOCAL_PORTS) else {}
    if args.provider:
        preset = get_preset_by_id(args.provider)
        if preset is None and args.base_url:
            preset = _save_custom_endpoint(args.provider, args.base_url, args.key_env, args.model)
            if preset is None:
                return 2, None
        elif preset is None:
            _err(f"Unknown provider '{args.provider}'. (Add --base-url URL to create a custom endpoint.)")
            return 2, None
        elif args.base_url:
            preset = _redirect_preset(preset, args.base_url)
            if preset is None:
                return 2, None
    else:
        _heading(2, total, "Choose a provider")
        if local:
            _ok("Local model server detected: " + ", ".join(sorted(local)))
        if env_keys:
            _ok("API keys already configured for: " + ", ".join(sorted(env_keys)))
        choices, default = _provider_choices(env_keys, local)
        picked = io.choose("Provider", choices, default)
        preset = _ask_custom_endpoint(io) if picked == CUSTOM_ENDPOINT else get_preset_by_id(picked)
        if preset is None:
            raise SetupCancelled()
    _ok(f"Provider: {preset.name}")

    # 3. API key (+ Azure endpoint)
    base_url = effective_base_url(preset)
    key = ""
    key_saved_to: Path | None = None
    new_key = False
    verified, latency = False, 0.0
    model_for_check = args.model or preset.default_model
    try:
        from axon.providers.endpoints import is_custom, test_endpoint
        if is_custom(preset) and not model_for_check:
            def verify_fn(p: Any, k: str, base_url: str | None = None, model: str | None = None) -> tuple[bool, str]:
                res = test_endpoint(base_url or p.base_url, k, p.api_format)  # no model yet: list models instead
                return res.ok, res.message
    except ImportError:
        pass
    if preset.id == "azure" and base_url == preset.base_url:
        if not interactive:
            _err("Azure needs AZURE_OPENAI_ENDPOINT set (https://<resource>.openai.azure.com).")
            return 2, None
        endpoint = io.ask("Azure endpoint (https://<resource>.openai.azure.com)").rstrip("/")
        if not endpoint.startswith("https://"):
            _err("The endpoint must start with https://")
            return 2, None
        save_api_key("AZURE_OPENAI_ENDPOINT", endpoint)
        base_url = endpoint
    if preset.requires_key:
        if interactive:
            _heading(3, total, "API key")
        existing = find_api_key(list(preset.env_vars))
        if existing and interactive:
            existing = _existing_key_choice(io, verify_fn, preset, existing, env_keys, base_url, model_for_check)
        if existing:
            key = existing
        elif not interactive:
            _err(f"No API key found. Set {preset.env_var} in your environment or ~/.axon/.env.")
            return 2, None
        else:
            if preset.key_url or preset.docs_url:
                _say(f"  {SLATE}Get a key: {preset.key_url or preset.docs_url}{RST}")
            for _attempt in range(3):
                key = io.secret(f"Paste your {preset.name} API key (input hidden)")
                if not _usable(key):
                    _warn("The key is empty.")
                    continue
                new_key = True
                break
            if not new_key:
                raise SetupCancelled()
        while not args.skip_verify:
            verified, msg, latency = _verify(verify_fn, preset, key, base_url, model_for_check)
            if verified:
                from axon.providers.transport import is_local_url
                _ok("A server on your own network: the key is kept without a test" if is_local_url(base_url)
                    else f"Key works {glyph('dot')} {latency * 1000:.0f} ms round trip")
                break
            _err(f"Verification failed after {latency:.1f}s: {msg}")
            if not interactive:
                return 3, None
            action = io.choose("What now?", [
                Choice("Enter a different key", "retry"),
                Choice("Save it anyway (e.g. offline right now)", "save"),
                Choice("Cancel setup", "cancel"),
            ])
            if action == "cancel":
                raise SetupCancelled()
            if action == "save":
                break
            key = io.secret(f"Paste your {preset.name} API key (input hidden)")
            if not _usable(key):
                raise SetupCancelled()
            new_key = True
        if new_key:
            var = preset.env_var or "AXON_API_KEY"
            scope = "project" if args.project_env else ("user" if not interactive else _key_scope(io, settings))
            key_saved_to = _save_key(var, key, scope, settings)
            _ok(f"Saved {var} to {key_saved_to}")
            try:
                from axon.providers import keystore
                keystore.register_secret(key)
                if verified:
                    keystore.record_check(var, key, True, latency)
            except Exception:
                pass
    else:
        models = local.get(preset.id)
        if models is None and preset.id in LOCAL_PORTS and not _port_open(LOCAL_PORTS[preset.id]):
            hint = "Start it with: ollama serve" if preset.id == "ollama" else "Start its server in LM Studio (Developer tab)."
            _warn(f"{preset.name} is not answering on port {LOCAL_PORTS[preset.id]}. {hint}")
        else:
            verified = True
            _ok(f"{preset.name} needs no API key")

    # 4. model: the provider's own list for this key, the built-in one when it has none or does not answer
    installed = local.get(preset.id) or []
    live = None
    if not args.model and not installed and (key or not preset.requires_key) and (interactive or not args.skip_verify):
        from axon.providers.catalog import default_among, fetch_provider_models, offered_models
        if interactive:
            _say(f"  {SLATE}Loading the models{' this key can use' if key else ''} ...{RST}")
        live, _status = fetch_provider_models(preset, key, base_url)
    default_model = default_among(preset, live) if live else preset.default_model
    if args.model:
        model = args.model
    elif not interactive:
        model = (installed or [default_model])[0]
    else:
        _heading(4, total, "Default model")
        if live:
            _ok(f"{len(live)} model{'s' if len(live) != 1 else ''} available from {preset.name}")
        names = [m for m in dict.fromkeys(installed or [default_model, *(offered_models(preset, live) if live else preset.models)]) if m]
        from axon.providers.pricing import price_hint
        choices = [Choice(m, m, hint=" · ".join(x for x in ("installed" if m in installed else "default" if m == default_model else "",
                                                            price_hint(m, preset.id)) if x)) for m in names]
        choices.append(Choice("Other (type a model id)", "__custom__"))
        picked = io.choose("Model", choices, 0)
        model = io.ask("Model id") if picked == "__custom__" else str(picked)
        if not model:
            raise SetupCancelled()
    _ok(f"Model: {model}")

    # 5. permission mode / trace level
    if args.mode:
        mode = args.mode
    elif interactive:
        _heading(5, total, "Defaults")
        cur = _current(settings, "mode", "default")
        modes = [m for m, _ in PERMISSION_MODES]
        mode = io.choose("Permission mode", [Choice(m, m, d) for m, d in PERMISSION_MODES],
                         modes.index(cur) if cur in modes else 0)
    else:  # scripted: keep what is configured (None = leave config.toml's value alone)
        mode = _current(settings, "mode", "") or None
    if args.trace:
        trace = args.trace
    elif interactive:
        levels = [t for t, _ in TRACE_LEVELS]
        cur_t = _current(settings, "trace_level", "normal")
        trace = io.choose("Trace level (how much of each turn Axon shows)", [Choice(t, t, d) for t, d in TRACE_LEVELS],
                          levels.index(cur_t) if cur_t in levels else 1)
    else:
        trace = _current(settings, "trace_level", "") or None

    if interactive:
        _ok(f"Permission mode: {mode} {glyph('dot')} trace level: {trace}")

    # 6. write config
    if interactive:
        _heading(6, total, "Save")
    try:
        cfg = write_user_config({"provider": preset.id, "base_url": base_url, "model": model,
                                 "mode": mode, "trace_level": trace})
    except (ValueError, OSError) as e:
        _err(str(e))
        return 4, None
    _ok(f"Wrote {cfg}")
    mode = mode or _configured_value("mode", cfg)
    trace = trace or _configured_value("trace_level", cfg)
    result = SetupResult(provider=preset.id, model=model, mode=mode, trace_level=trace, base_url=base_url,
                         config_path=cfg, key_saved_to=key_saved_to, verified=verified, latency_s=latency,
                         api_key=key)
    _try_card(result)
    return 0, result


# ─── Key / endpoint helpers ────────────────────────────────────────────────

def _existing_key_choice(io: SetupIO, verify_fn: Callable[..., tuple[bool, str]], preset: Any, existing: str,
                         env_keys: dict[str, tuple[str, str]], base_url: str, model: str) -> str:
    """Use / test / replace an existing key. Returns the key to use, or '' to enter a new one."""
    from axon.providers.keystore import mask_key
    var, where = env_keys.get(preset.id, (preset.env_var, ".env"))
    label = f"{var} {mask_key(existing)} ({'environment' if where == 'env' else '~/.axon/.env'})"
    while True:
        action = io.choose(f"An API key is already set: {label}", [
            Choice("Use it", "use", "keep the current key"),
            Choice("Test it first", "test", "5-token live request"),
            Choice("Replace it with a new key", "replace", "paste a different key (hidden input)"),
        ], 0)
        if action == "use":
            return existing
        if action == "replace":
            return ""
        ok, msg, latency = _verify(verify_fn, preset, existing, base_url, model)
        if ok:
            _ok(f"The existing key works {glyph('dot')} {latency * 1000:.0f} ms round trip")
        else:
            _err(f"The existing key failed: {msg}")


def _key_scope(io: SetupIO, settings: Any) -> str:
    ws = Path(getattr(settings, "workspace", None) or Path.cwd())
    return io.choose("Save the key to", [
        Choice("~/.axon/.env", "user", "all projects (recommended)"),
        Choice("This project's .env", "project", f"{ws / '.env'} - only this project; git-ignored automatically"),
    ], 0)


def _save_key(var: str, key: str, scope: str, settings: Any) -> Path:
    from axon.providers.catalog import save_api_key
    if scope != "project":
        return save_api_key(var, key)
    from axon.providers import keystore
    ws = Path(getattr(settings, "workspace", None) or Path.cwd())
    path = keystore.set_env_value(keystore.project_env_path(ws), var, key)
    os.environ[var] = keystore.clean_key(key)
    state, msg = keystore.ensure_gitignored(ws)
    (_warn if state in ("tracked", "not-ignored") else _ok)(msg)
    return path


def _save_custom_endpoint(name: str, url: str, key_env: str | None, model: str | None) -> Any:
    try:
        from axon.providers import endpoints as ep
        from axon.providers.catalog import get_preset_by_id
        from axon.providers.transport import is_local_url
        eid = ep.slug(name)
        var = key_env if key_env is not None else ("" if is_local_url(url) else ep.suggest_env_var(eid))
        if var.lower() in ("-", "none", "no"):
            var = ""
        ep.save_endpoint(eid, url, env_var=var, model=model or "")
        preset = get_preset_by_id(eid)
    except (ValueError, OSError, ImportError) as e:
        _err(f"Could not save the endpoint: {e}")
        return None
    _ok(f"Custom endpoint {eid} -> {url}" + (f" (key from {var})" if var else " (no key)"))
    return preset


def _redirect_preset(preset: Any, url: str) -> Any:
    try:
        from axon.providers import endpoints as ep
        ep.save_endpoint(preset.id, url)
    except (ValueError, OSError, ImportError) as e:
        _err(f"Could not save the endpoint: {e}")
        return None
    _ok(f"{preset.name} will use {url}")
    return preset


def _ask_custom_endpoint(io: SetupIO) -> Any:
    from axon.providers import endpoints as ep
    from axon.providers.transport import is_local_url
    for _attempt in range(3):     # a typing slip must not throw away the whole setup
        url = io.ask("Base URL (e.g. https://llm.example.com/v1)")
        if ep.valid_url(url):
            break
        _err("Enter a full http(s) URL, such as https://llm.example.com/v1")
    else:
        raise SetupCancelled()
    if w := ep.url_warning(url):
        _warn(w)
    name = io.ask("Short name", ep.suggest_id(url))
    default_var = "" if is_local_url(url) else ep.suggest_env_var(ep.slug(name))
    var = io.ask("Environment variable for its API key ('-' for none)", default_var or "-")
    model = io.ask("Default model id (optional)")
    return _save_custom_endpoint(name, url, var, model or None)


# ─── Entry points ──────────────────────────────────────────────────────────

def setup_main(argv: list[str]) -> int:
    """`axon setup [--provider P --model M --mode X --trace L --skip-verify]`."""
    try:
        from axon import platform as plat
        plat.setup_console()
    except Exception:
        pass
    code, _ = run_setup(argv)
    return code


def _apply_to_agent(agent: Any, result: SetupResult) -> bool:
    """Switch a running agent to the new provider, model, permission mode and trace level."""
    settings = getattr(agent, "settings", None)
    if settings is None or not hasattr(settings, "model_copy"):
        return False
    update: dict[str, Any] = {"provider": result.provider, "base_url": result.base_url, "model": result.model,
                              "mode": result.mode, "trace_level": result.trace_level}
    try:
        from pydantic import SecretStr
        if result.api_key:
            update["api_key"] = SecretStr(result.api_key)
        from axon.providers.registry import provider_for
        provider = provider_for(result.model, settings.model_copy(update=update))
    except Exception as e:
        _warn(f"Saved, but could not switch this session ({e}). Restart axon to use the new settings.")
        return False
    try:
        from axon.commands.common import update_settings
        update_settings(agent, **update)
    except (ImportError, AttributeError):
        agent.settings = settings.model_copy(update=update)
    agent.provider = provider
    renderer = getattr(agent, "renderer", None)
    if renderer is not None and hasattr(renderer, "set_trace_level"):
        try:
            renderer.set_trace_level(result.trace_level)
        except Exception:
            pass
    return True


def _setup_command(agent: Any, arg: str) -> None:
    argv = arg.split() if arg and arg.strip() else []
    code, result = run_setup(argv, settings=getattr(agent, "settings", None))
    if code == 0 and result is not None and _apply_to_agent(agent, result):
        _ok(f"This session now uses {result.model} ({result.provider}).")


COMMANDS = [
    FeatureCommand(name="/setup", handler=_setup_command, category="Getting started", aliases=("/onboard",),
                   description="Guided setup: provider, API key (verified), model, permission mode, trace level",
                   usage="/setup [--provider P] [--model M] [--mode X] [--trace L]"),
]
CLI_SUBCOMMANDS = {"setup": setup_main}

__all__ = [
    "needs_setup", "run_setup", "setup_main", "detect_local_providers", "detect_env_keys", "write_user_config",
    "user_config_path", "environment_summary", "manual_instructions", "SetupIO", "SetupResult", "Choice",
    "SetupCancelled", "PERMISSION_MODES", "TRACE_LEVELS", "COMMANDS", "CLI_SUBCOMMANDS",
]
