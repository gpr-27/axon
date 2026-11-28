"""Ollama silently cuts a prompt that is longer than the model's context window (4096 tokens by default).

Axon's own prompt (instructions plus the tool list) is about 12k tokens, so on a default Ollama the start of every
request, which is exactly the instructions and tools, is thrown away. Small models then ramble, loop in "thinking" or
write broken tool calls, and Ollama ends the stream, which looks like a network error. Ollama's OpenAI-compatible
endpoint (the one Axon uses) ignores a per-request ``num_ctx``, so the only fixes are server-side; this module finds
the real context size and says so plainly.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Any
from urllib.parse import urlsplit

_lock = threading.Lock()
_checked: dict[tuple[str, str], float] = {}
RECHECK_SECONDS = 600.0


def is_ollama(base_url: str) -> bool:
    try:
        u = urlsplit(str(base_url))
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.port == 11434 or "ollama" in host


_probed: dict[str, tuple[float, bool]] = {}


def _is_local_host(host: str) -> bool:
    """Loopback or a private-network address: the only machines worth asking "are you Ollama?". Never a remote provider."""
    import ipaddress
    host = (host or "").strip("[]").lower()
    if host in ("localhost", "") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def is_ollama_server(base_url: str, probe: bool = False) -> bool:
    """Ollama by its port or name, or a LOCAL server that answers Ollama's /api/version (a custom OLLAMA_HOST port).
    Remote providers are never contacted for this, and nothing is sent unless ``probe`` is true (only done after a
    stream was cut, never on a normal request)."""
    if is_ollama(base_url):
        return True
    if not probe:
        return False
    try:
        if not _is_local_host(urlsplit(str(base_url)).hostname or ""):
            return False
        root = _root(base_url)
    except ValueError:
        return False
    now = time.time()
    with _lock:
        hit = _probed.get(root)
        if hit and now - hit[0] < RECHECK_SECONDS:
            return hit[1]
    ok = False
    try:
        ok = "version" in _get(f"{root}/api/version", timeout=0.8)
    except Exception:
        ok = False
    with _lock:
        _probed[root] = (now, ok)
    return ok


def _root(base_url: str) -> str:
    u = urlsplit(str(base_url))
    return f"{u.scheme}://{u.netloc}"


def _get(url: str, body: dict[str, Any] | None = None, timeout: float = 1.5) -> dict[str, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def context_info(base_url: str, model: str, timeout: float = 1.5) -> dict[str, int | None]:
    """{'loaded': the context window the running model really uses, 'max': what the model supports}; None = unknown."""
    root = _root(base_url)
    out: dict[str, int | None] = {"loaded": None, "max": None}
    try:
        for m in _get(f"{root}/api/ps", timeout=timeout).get("models", []):
            if model in (m.get("name"), m.get("model")) and m.get("context_length"):
                out["loaded"] = int(m["context_length"])
    except Exception:
        pass
    try:
        info = _get(f"{root}/api/show", {"model": model}, timeout=timeout).get("model_info", {})
        for k, v in info.items():
            if k.endswith(".context_length") and isinstance(v, int):
                out["max"] = v
    except Exception:
        pass
    return out


def fix_text(model: str, have: int, need: int) -> str:
    return (f"Ollama runs {model} with a {have}-token context window, but Axon's prompt is about {need} tokens. "
            f"Ollama silently cuts off the start of it (Axon's instructions and tools), so the model rambles, loops or "
            f"fails and the reply stops. Raise the window: quit Ollama, run `launchctl setenv OLLAMA_CONTEXT_LENGTH "
            f"{_suggest(need)}` (or start it with `OLLAMA_CONTEXT_LENGTH={_suggest(need)} ollama serve`), then open "
            f"Ollama again. Models under ~7B also tend to write broken tool calls: a larger model works much better.")


def _suggest(need: int) -> int:
    for size in (16384, 32768, 65536, 131072):
        if need * 1.3 <= size:
            return size
    return 131072


def hint(base_url: str, model: str, est_tokens: int | None) -> str:
    """Extra sentence for a cut stream. '' when this is not Ollama or the window is big enough."""
    if not est_tokens or not is_ollama_server(base_url, probe=True):     # a cut stream: one local look is fine
        return ""
    have = context_info(base_url, model).get("loaded") or 4096          # Ollama's default when it cannot be read
    if est_tokens > have * 1.05:
        return " " + fix_text(model, have, est_tokens)
    return ""


def check_once(base_url: str, model: str, est_tokens: int | None) -> None:
    """Before a request: if Ollama will cut the prompt, post one notice (shown at the next prompt)."""
    if not est_tokens or not is_ollama_server(base_url):
        return
    key = (_root(base_url), model)
    now = time.time()
    with _lock:
        if now - _checked.get(key, 0.0) < RECHECK_SECONDS:
            return
        _checked[key] = now
    have = context_info(base_url, model).get("loaded")
    if have and est_tokens > have * 1.05:
        try:
            from axon import notices
            notices.post(fix_text(model, have, est_tokens))
        except Exception:
            pass
