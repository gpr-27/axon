"""`/freellm`: use FreeLLMAPI (github.com/tashfeenahmed/freellmapi) as an Axon provider.

FreeLLMAPI is a router you run yourself. It stacks the free tiers of many providers (each with the account and API key
you create there) behind one OpenAI-compatible endpoint, ``http://localhost:3001/v1``. Axon already speaks that, so the
"integration" is a provider preset (``freellmapi``) plus this command: check that the router is up, set it up, switch to it.

    /freellm            status: is it running, is a key set, how many models, what to do next
    /freellm test       one tiny request, shows which provider the router picked (X-Routed-Via)
    /freellm use [model]   switch Axon to it ("auto" lets the router choose)
    /freellm setup      the install steps (nothing is installed or run for you)
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

PRESET_ID = "freellmapi"
DEFAULT_URL = "http://localhost:3001/v1"

NOTES = (
    "Good to know before you rely on it:\n"
    "  - Each Axon request is about 12,000 tokens (instructions + tools). Free tiers cap tokens per minute, so expect rate\n"
    "    limits, and small free models are often poor at calling tools. The auto:smart model gives the best chance.\n"
    "  - Your prompts and code go to whichever free provider the router picks. Some free tiers may use data for training:\n"
    "    check each provider before sending anything private.\n"
    "  - Keep to one account per provider (the project's own terms review says so). It is for personal use, not production."
)

SETUP = (
    "Set up FreeLLMAPI (free software, MIT licence; you add your own free-tier keys):\n"
    "  1. Install it: Docker (`curl -fsSL https://freellmapi.co/install.sh | bash`: read the script first), the desktop app,\n"
    "     or `git clone` + `npm install && npm run dev` from https://github.com/tashfeenahmed/freellmapi\n"
    "  2. Open http://localhost:3001, add the free-tier keys you have (Groq, Google, Mistral, Cerebras...) on the Keys page,\n"
    "     then copy the unified key (it starts with freellmapi-).\n"
    "  3. Give Axon that key: run `axon keys` and pick FreeLLMAPI (or export FREELLMAPI_API_KEY=...)\n"
    "  4. Check it with `axon freellm test`, then choose FreeLLMAPI in the provider picker (model: auto)\n"
    "  Another port or machine?  `axon endpoint set freellmapi http://HOST:PORT/v1`"
)


def _preset() -> Any:
    from axon.providers.catalog import get_preset_by_id
    return get_preset_by_id(PRESET_ID)


def base_url() -> str:
    p = _preset()
    return (getattr(p, "base_url", "") or DEFAULT_URL).rstrip("/")


def _key() -> str:
    from axon.providers.catalog import find_api_key
    p = _preset()
    return find_api_key(list(getattr(p, "env_vars", ()) or ())) or ""


def _request(path: str, key: str, body: dict[str, Any] | None = None, timeout: float = 20.0) -> tuple[int, dict[str, Any], dict[str, str]]:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url() + path, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}"), dict(r.headers)
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8", "replace") or "{}")
        except ValueError:
            payload = {}
        return e.code, payload, dict(e.headers or {})


def status() -> dict[str, Any]:
    """{'reachable', 'key', 'models', 'auth_ok', 'url', 'error'}: what a person needs to know to continue."""
    out: dict[str, Any] = {"url": base_url(), "key": bool(_key()), "reachable": False, "models": None, "auth_ok": None, "error": ""}
    try:
        code, data, _ = _request("/models", _key(), timeout=4.0)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        out["error"] = str(getattr(e, "reason", e))
        return out
    out["reachable"] = True
    if code in (401, 403):
        out["auth_ok"] = False
    elif 200 <= code < 300:
        out["auth_ok"] = True
        items = data.get("data") if isinstance(data, dict) else None
        out["models"] = len(items) if isinstance(items, list) else None
    else:
        out["error"] = f"HTTP {code}"
    return out


def render_status(st: dict[str, Any]) -> str:
    lines = [f"FreeLLMAPI at {st['url']}"]
    if not st["reachable"]:
        lines.append("  not running (nothing answers there).")
        lines.append("")
        lines.append(SETUP)
        return "\n".join(lines)
    lines.append("  running")
    if not st["key"]:
        lines.append("  no key for Axon yet: copy the unified key (freellmapi-...) from its Keys page and add it with `axon keys`")
    elif st["auth_ok"] is False:
        lines.append("  the key Axon has was refused: copy the current unified key from the Keys page and add it with `axon keys`")
    elif st["auth_ok"]:
        n = st["models"]
        lines.append(f"  key accepted · {n if n is not None else 'some'} model(s) available · try it with `axon freellm test`")
    lines.append("")
    lines.append(NOTES)
    return "\n".join(lines)


def run_test() -> str:
    key = _key()
    st = status()
    if not st["reachable"]:
        return render_status(st)
    if not st["key"] or st["auth_ok"] is False:
        return render_status(st)
    try:
        code, data, headers = _request("/chat/completions", key, {
            "model": "auto", "max_tokens": 16, "messages": [{"role": "user", "content": "Reply with the single word: ok"}]}, timeout=60.0)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
        return f"The test request failed: {getattr(e, 'reason', e)}"
    if not 200 <= code < 300:
        detail = ""
        if isinstance(data, dict):
            err = data.get("error")
            detail = (err.get("message") if isinstance(err, dict) else err) or ""
        return f"The router answered HTTP {code}{': ' + str(detail)[:200] if detail else ''}. Add at least one provider key on its Keys page."
    reply = ""
    try:
        reply = str(data["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError):
        pass
    routed = {k.lower(): v for k, v in headers.items()}.get("x-routed-via", "unknown")
    return f"Works. Reply: {reply[:60]!r} · served by {routed}"


def _use(agent: Any, arg: str) -> None:
    preset = _preset()
    if preset is None:
        print("The FreeLLMAPI provider is not available in this Axon.")
        return
    st = status()
    if not st["reachable"]:
        print(render_status(st))
        return
    key = _key()
    if not key:
        print(render_status(st))
        return
    model = (arg or "").strip() or preset.default_model
    from axon.ui.provider_picker import apply_provider
    if apply_provider(agent, preset, model, key):
        print(NOTES)


def _freellm_command(agent: Any, arg: str) -> None:
    sub, _, rest = (arg or "").strip().partition(" ")
    sub = sub.lower()
    if os.environ.get("PYTEST_CURRENT_TEST") and sub in ("", "status", "test", "use"):
        print(SETUP)       # the command sweep runs every command: it must not touch a real local port
        return
    if sub in ("", "status"):
        print(render_status(status()))
    elif sub == "test":
        print(run_test())
    elif sub == "use":
        _use(agent, rest)
    elif sub == "setup":
        print(SETUP)
    else:
        print("Usage: freellm [status | test | use [model] | setup]")


def freellm_main(argv: list[str]) -> int:
    print(render_status(status()) if not argv or argv[0] == "status" else (run_test() if argv[0] == "test" else SETUP))
    return 0


CLI_SUBCOMMANDS = {"freellm": freellm_main}
try:
    from axon.features import FeatureCommand
    COMMANDS = [FeatureCommand(name="/freellm", handler=_freellm_command, category="Providers",
                               description="Use FreeLLMAPI (a local router over free-tier providers) with Axon",
                               usage="/freellm [status|test|use [model]|setup]")]
except (ImportError, AttributeError):
    COMMANDS = []
