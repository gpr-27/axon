"""
What the programs Axon starts find in their environment.

Axon's own secrets (its keys, tokens and passphrases, and the model provider keys it signs requests with) live in the
environment of the Axon process. None of them may reach a program the model can start, so every such place builds
its environment here:

* :func:`scrubbed`: Bash, Git, language servers and the helper programs of the tools. Everything that looks like a
  credential is gone, by name or by value.
* :func:`without_axon_secrets`: hooks, and MCP servers that opted out of the short list. Only Axon's own secrets are
  gone; a variable the hook or server lists in its own configuration is kept.
* :func:`short_list`: stdio MCP servers. Only what a program needs to run at all.
"""
from __future__ import annotations

import functools
import os
import re
from collections.abc import Iterable, Mapping

_SCRUB_ENV_SUBSTRINGS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "PASSPHRASE", "AUTH")
# Variables that match a scrub substring but hold no secret, and that tools need: the ssh-agent
# socket (git over ssh), the X11 cookie path, and git's commit identity (GIT_AUTHOR_*).
# Proxy settings and GIT_CONFIG_* stay whatever they hold.
_ENV_KEEP = frozenset({"SSH_AUTH_SOCK", "XAUTHORITY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY"})
_ENV_KEEP_PREFIX = ("GIT_CONFIG_",)
# Package-index URLs keep working with the username and password cut out of them.
_ENV_URL_ONLY = frozenset({"PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "NPM_CONFIG_REGISTRY", "UV_INDEX_URL"})
_URL_CREDS = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/@\s]*:[^/@\s]*@", re.I)
_SECRET_VALUE = re.compile(r"^(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY)")

# AXON_API_KEY, AXON_SESSION_PASSPHRASE, AXON_SERVE_TOKEN ... and any added later. TOKENS (plural) is a limit, not a secret.
_AXON_SECRET_NAME = re.compile(r"^AXON_(?:\w*_)?(?:KEY|TOKEN|SECRET|PASS|PASSPHRASE|PASSWORD|PASSWD|CREDENTIALS?|COOKIE|AUTH)(?:_\w*)?$")
# Settings whose value can carry a webhook address or a header with a credential in it.
_AXON_SECRET_SETTINGS = frozenset({"AXON_NOTIFY_SINKS", "AXON_TELEMETRY"})

# What a program needs to run at all: paths, locale, the user's identity, certificates and the proxy.
_SHORT_LIST = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LANGUAGE", "TMPDIR", "TEMP", "TMP", "TZ",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMFILES",
    "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH", "USERNAME",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
})
_SHORT_LIST_PREFIX = ("LC_", "XDG_")


@functools.lru_cache(maxsize=1)
def _provider_key_names() -> frozenset[str]:
    from axon.config import PROVIDER_KEY_ENV_VARS, preset_key_env_vars
    return frozenset(n.upper() for n in (*PROVIDER_KEY_ENV_VARS, *preset_key_env_vars()))


def is_axon_secret(name: str, value: str = "") -> bool:
    """A secret of Axon itself: an AXON_ key, token or passphrase, or the key of a model provider Axon knows."""
    up = name.upper()
    if up.startswith("AXON_"):
        return (up in _AXON_SECRET_SETTINGS or _AXON_SECRET_NAME.match(up) is not None
                or _SECRET_VALUE.match(value) is not None or _URL_CREDS.match(value) is not None)
    return up in _provider_key_names()


def is_secret_name(name: str) -> bool:
    """Any variable that is a credential by its name, whoever it belongs to."""
    up = name.upper()
    if up in _ENV_KEEP or up.startswith(_ENV_KEEP_PREFIX):
        return False
    up = up.replace("AUTHOR", "")  # GIT_AUTHOR_NAME / GIT_AUTHOR_EMAIL are identity, not credentials
    return any(sub in up for sub in _SCRUB_ENV_SUBSTRINGS)


def _clean_value(name: str, value: str) -> str | None:
    """What a variable that is not secret by name may carry into a subprocess: None removes it, because
    its value looks like a credential; a package-index URL keeps working without its username and password."""
    if name.upper() in _ENV_KEEP or name.upper().startswith(_ENV_KEEP_PREFIX):
        return value
    if _URL_CREDS.match(value):
        return _URL_CREDS.sub(r"\1", value) if name.upper() in _ENV_URL_ONLY else None
    return None if _SECRET_VALUE.match(value) else value


def scrubbed(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``env`` (this process's by default) without anything that looks like a credential."""
    out: dict[str, str] = {}
    for k, v in (os.environ if env is None else env).items():
        if is_secret_name(k) or is_axon_secret(k, v):
            continue
        kept = _clean_value(k, v)
        if kept is not None:
            out[k] = kept
    return out


def without_axon_secrets(env: Mapping[str, str] | None = None, allow: Iterable[str] = ()) -> dict[str, str]:
    """``env`` without Axon's own secrets, except the names in ``allow``."""
    names = set(allow)
    return {k: v for k, v in (os.environ if env is None else env).items() if k in names or not is_axon_secret(k, v)}


def short_list(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Only the variables a program needs to run at all. A proxy address with a password in it is left out."""
    return {k: v for k, v in (os.environ if env is None else env).items()
            if (k.upper() in _SHORT_LIST or k.upper().startswith(_SHORT_LIST_PREFIX)) and not _URL_CREDS.match(v)}
