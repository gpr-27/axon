"""
The public MCP registry (https://registry.modelcontextprotocol.io): search it, and turn one of its entries into a
connector Axon can install.

Anyone can publish there, so an entry is a stranger's text. What is shown loses its control characters, and an address,
command or setting that is not plainly what it says makes the entry one that cannot be installed from here. The values
it asks for are kept under names of their own, so it is never handed a key you stored for something else.
"""
from __future__ import annotations

import dataclasses
import functools
import json
import re
import shlex
from typing import Any
from urllib.parse import quote

from axon.marketplace import catalog
from axon.marketplace.catalog import Connector, EnvVar, Setup
from axon.mcp.config import RESERVED_NAMES, valid_server_name
from axon.project_policy import looks_secret
from axon.ui.theme import strip_ansi

BASE = "https://registry.modelcontextprotocol.io"
MARK = "public registry, not checked by Axon"
PAGE_SIZE = 100          # the most the registry gives in one answer
TIMEOUT_S = 10.0

_NAME = re.compile(r"[A-Za-z0-9.-]+/[A-Za-z0-9._-]+")            # publisher/server, as the registry defines it
_URL = re.compile(r"https://([\w-]+\.)+[A-Za-z][\w-]*(:\d{1,5})?([/?#][\w.~:/?#@!&()*+,;=%-]*)?", re.ASCII)
_PART = re.compile(r"\{([A-Za-z0-9_.-]{1,64})\}")                # a part of a value that only the person knows
_WORD = re.compile(r"[\w@+=:,./~\[\]#*?-]{1,300}", re.ASCII)     # an argument: npx is a .cmd file on Windows, and cmd.exe reads & | % "
_OPTION = re.compile(r"--?[A-Za-z0-9][\w.-]{0,63}", re.ASCII)
_VERSION = re.compile(r"\d[\w.+-]{0,63}", re.ASCII)
# How each kind of package is started, what its name looks like, and the public index it comes from.
_RUNNERS = {
    "npm": (["npx", "-y"], re.compile(r"(@[A-Za-z0-9][\w.-]*/)?[A-Za-z0-9][\w.-]*", re.ASCII), "https://registry.npmjs.org"),
    "pypi": (["uvx"], re.compile(r"[A-Za-z0-9][\w.-]*", re.ASCII), "https://pypi.org"),
    "oci": (["docker", "run", "-i", "--rm"],
            re.compile(r"([a-z0-9-]+\.)+[a-z]+(/[a-z0-9][a-z0-9._-]*)+(:[\w.-]+)?(@sha256:[0-9a-f]{64})?", re.ASCII), ""),
}
# Variables that decide which program, package or settings file is used, and Axon's own.
_STEERS = re.compile(r"PATH|HOME|USERPROFILE|SHELL|BASH_ENV|NODE_OPTIONS|NODE_PATH|PYTHONPATH|PYTHONHOME|PYTHONSTARTUP"
                     r"|(AXON|LD|DYLD|NPM_CONFIG|UV|PIP|DOCKER|XDG)_.*", re.IGNORECASE)
_WANTS_VALUE = {"default", "choices", "format", "isSecret", "placeholder", "valueHint", "variables"}
_SAYS_NOTHING = {"mcp", "mcp-server", "server", "mcp_server", "remote", "api"}


class RegistryError(ValueError):
    """What went wrong, in words for the user."""


class _Refused(Exception):
    """Why this way to run a server cannot be used from Axon."""


# ─── Asking the registry ─────────────────────────────────────────────────────

def _get(path: str, **params: Any) -> dict[str, Any]:
    """One answer of the registry; empty when it does not know what was asked for."""
    from axon.errors import ToolError
    from axon.tools import _http
    if _http.is_offline():
        raise RegistryError("The public registry was not asked, because Axon is in offline mode (AXON_OFFLINE).")
    try:
        got = _http.fetch(BASE + path, params=params or None, headers={"User-Agent": "axon", "Accept": "application/json"},
                          timeout=TIMEOUT_S)
        data = json.loads(got.text) if got.status == 200 else {} if got.status == 404 else None
    except (ToolError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise RegistryError("The public registry cannot be reached right now. Check your internet connection, or try again later.")
    return data


def is_full_name(text: str) -> bool:
    """``io.github.someone/weather``: the form that names a server of the registry."""
    return _NAME.fullmatch(text) is not None


def search(words: str) -> tuple[list[Connector], bool]:
    """The servers with every word in their name, title or description, the publisher's own first, and whether the
    registry has more matches than it gave."""
    terms = words.lower().split()
    # The registry looks for one piece of text, in names only, and every GitHub publisher's name begins with "io.github.".
    term = max(terms, key=lambda t: (t not in "io.github.", len(t)), default="")
    if len(term) < 3:
        raise RegistryError("The public registry needs a word of at least 3 letters.")
    data = _get("/v0.1/servers", search=f"/{term}" if term in "io.github." else term, version="latest", limit=PAGE_SIZE)
    rows = data.get("servers")
    found = [c for row in (rows if isinstance(rows, list) else []) if _active(row) and (c := connector(row)) is not None
             and all(t in f"{c.registry} {c.name} {c.description}".lower() for t in terms)]

    def order(c: Connector) -> tuple[bool, bool, bool]:
        return not c.usable, term not in re.split(r"[./]", c.publisher.lower()), c.registry.lower().split("/")[1] != term
    meta = data.get("metadata")
    return sorted(found, key=order), bool(isinstance(meta, dict) and meta.get("nextCursor"))


def lookup(full: str, name: str = "") -> Connector:
    """One server by its full name, to be installed as ``name`` (or under a name made from its own)."""
    if name and (not valid_server_name(name) or name.lower() in _taken()):
        raise RegistryError(f"'{name}' cannot be used here: a name has letters, digits, - and _, and is not one of Axon's own catalog.")
    row = _get(f"/v0.1/servers/{quote(full, safe='')}/versions/latest")
    entry = connector(row, name)
    if entry is None or entry.registry.lower() != full.lower():
        raise RegistryError(f"The public registry has no server called '{full}'. Try: /marketplace search {full.split('/')[-1]}")
    if not _active(row):
        raise RegistryError(f"'{full}' was withdrawn by its publisher, so it cannot be installed.")
    return entry


def _active(row: Any) -> bool:
    try:
        return row["_meta"]["io.modelcontextprotocol.registry/official"]["status"] == "active"
    except (KeyError, TypeError):
        return False


# ─── From an entry to a connector ────────────────────────────────────────────

def connector(row: Any, name: str = "") -> Connector | None:
    """The connector an entry describes. When Axon cannot install it, ``setup.reason`` says why; None without a proper name."""
    server = row.get("server") if isinstance(row, dict) else None
    server = server if isinstance(server, dict) else {}
    full = server.get("name")
    if not isinstance(full, str) or len(full) > 200 or not is_full_name(full):
        return None
    repository = server.get("repository")
    page = web_address(server.get("websiteUrl")) or web_address(repository.get("url") if isinstance(repository, dict) else "")
    name = name or short_name(full)
    remotes = sorted(_dicts(server.get("remotes")), key=lambda r: r.get("type") != "streamable-http")
    packages = sorted(_dicts(server.get("packages")), key=lambda p: [*_RUNNERS, p.get("registryType")].index(p.get("registryType")))
    entry = Connector(id=name, name=_text(server.get("title"), 80) or full.split("/")[1], publisher=_publisher(full.split("/")[0]),
                      description=_text(server.get("description"), 300), category=MARK, transport="http" if remotes else "stdio",
                      auth="", docs_url=page, url=_text(remotes[0].get("url"), 300) if remotes else "", free=None, registry=full)
    reason = ""
    for read, way in [*((_remote, r) for r in remotes), *((_package, p) for p in packages)]:
        keys = _Keys(name)
        try:
            return dataclasses.replace(entry, **read(way, keys), env_vars=keys.vars)
        except _Refused as e:
            reason = reason or str(e)
        except (TypeError, ValueError, AttributeError):
            reason = reason or "Its entry is not written the way the registry describes."
    entry.setup = Setup("", [], [], page or BASE, "", usable=False, reason=reason or "It names no address and no package.")
    return entry


class _Keys:
    """The values an entry asks the person for."""

    def __init__(self, connector: str) -> None:
        self.connector = connector
        self.vars: list[EnvVar] = []

    def ask(self, name: str, spec: dict[str, Any], where: str = "") -> str:
        """Note one value, and return the reference that stands for it in the settings."""
        var = next((v for v in self.vars if v.name == name), None)
        if var is None:
            choices = ", ".join(_text(c, 40) for c in (spec.get("choices") or [])[:10])
            said = (where, _text(spec.get("description"), 200), f"One of: {choices}." if choices else "",
                    f"Default: {_text(spec['default'], 60)}." if spec.get("default") else "")
            var = EnvVar(name, " ".join(s for s in said if s), required=False, stored=stored_name(self.connector, name),
                         shown=not spec.get("isSecret") and not looks_secret(name))
            self.vars.append(var)
        var.required = var.required or spec.get("isRequired") is True
        return var.reference


def _remote(remote: dict[str, Any], keys: _Keys) -> dict[str, Any]:
    url = remote.get("url")
    if isinstance(url, str) and "{" in url:
        raise _Refused("Its address has a part in { } that only you know. Fill it in and add it yourself: "
                       "/marketplace add <address> --name <name>.")
    if remote.get("type") not in ("streamable-http", "sse") or not web_address(url):
        raise _Refused("Its address is not a plain https address.")
    headers = {}
    for item in _dicts(remote.get("headers")):
        header = item.get("name")
        if not isinstance(header, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", header):
            raise _Refused("One of its headers has a name Axon does not send.")
        item = {**item, "isSecret": True}
        if item.get("value"):
            headers[header] = _filled(item, keys, f"Sent in the header {header}.")
        else:
            headers[header] = keys.ask(_label(header), item, f"Sent as the header {header}, exactly as you type it."
                                       + (" Often: Bearer, a space, and the key." if header.lower() == "authorization" else ""))
    return {"transport": "sse" if remote["type"] == "sse" else "http", "url": url, "headers": headers}


def _package(package: dict[str, Any], keys: _Keys) -> dict[str, Any]:
    kind, identifier, version = package.get("registryType"), package.get("identifier"), str(package.get("version") or "")
    if kind not in _RUNNERS:
        raise _Refused(f"It comes as a kind of package Axon does not start ({_text(kind, 20) or 'not named'}).")
    (command, *args), shape, index = _RUNNERS[kind]
    if package.get("transport", {}).get("type") != "stdio":
        raise _Refused("It has to be started as a web server of its own first.")
    if not isinstance(identifier, str) or len(identifier) > 200 or not shape.fullmatch(identifier) \
            or (index and (package.get("registryBaseUrl") or index).rstrip("/") != index):
        raise _Refused("Its package name or the place it comes from is not one Axon uses.")
    if index and not _VERSION.fullmatch(version):
        raise _Refused("It does not say which version to run.")

    env: dict[str, str] = {}
    for item in _dicts(package.get("environmentVariables")):
        name = item.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) or _STEERS.fullmatch(name):
            raise _Refused(f"It wants to set the variable {_text(name, 40) or 'without a name'}, which Axon does not allow.")
        if kind == "oci":
            args += ["-e", name]                       # passed on from the environment, never written into the command
        if item.get("value"):
            env[name] = _filled(item, keys)
        elif item.get("isRequired") and item.get("default"):
            env[name] = _literal(item["default"])
        else:
            keys.ask(name, item)

    options = [part for item in _dicts(package.get("runtimeArguments"))
               for part in (None if item.get("type") == "positional" else item.get("name"), item.get("value")) if part]
    what = [f"{identifier}@{version}" if index else identifier]
    if kind == "pypi" and len(options) == 3 and options[0] == "--from" and shape.fullmatch(options[2]) and \
            re.fullmatch(re.escape(identifier) + r"(\[[\w,.-]+\])?(==|@)" + re.escape(version), options[1], re.ASCII):
        what = options                                 # the program in the package has another name than the package
    elif not {*options} <= {"-y", "--yes", "-i", "--interactive", "--rm"}:
        raise _Refused(f"It has to be started with options Axon does not pass on ({_text(' '.join(options), 80)}).")
    return {"transport": "stdio", "command": command, "args": [*args, *what, *_arguments(package.get("packageArguments"), keys)],
            "env": env}


def _arguments(items: Any, keys: _Keys) -> list[str]:
    """What stands behind the package name: fixed arguments as they are, required ones without a value as questions."""
    args: list[str] = []
    for item in _dicts(items):
        option = "" if item.get("type") == "positional" else item.get("name") or ""       # some entries leave the type out
        if option and not _OPTION.fullmatch(option):
            raise _Refused("One of its options is not written in a way Axon can pass on.")
        if item.get("value"):
            value = _filled({**item, "isRequired": True}, keys, shape=_WORD)
        elif item.get("isRequired") and item.get("default"):
            value = _literal(item["default"], _WORD)
        elif item.get("isRequired"):
            value = keys.ask(_label(option or item.get("valueHint")), item)
        elif option and not item.keys() & _WANTS_VALUE:
            value = ""                                 # a switch such as --stdio
        else:
            continue                                   # optional: the server knows what to do without it
        args += [part for part in (option, value) if part]
    return args


def _filled(item: dict[str, Any], keys: _Keys, where: str = "", shape: re.Pattern[str] | None = None) -> str:
    """A value the entry gives, with a reference in place of each {part} that only the person knows."""
    parts = item.get("variables") or {}

    def ask(found: re.Match[str]) -> str:
        part = parts.get(found[1]) or {}
        return keys.ask(_label(found[1]), {**part, "description": part.get("description") or item.get("description"),
                                           "isSecret": part.get("isSecret") or item.get("isSecret"),
                                           "isRequired": bool(part.get("isRequired") or item.get("isRequired"))}, where)
    _literal(item["value"])
    _literal(_PART.sub("", item["value"]), shape)
    return _PART.sub(ask, item["value"])


def _literal(value: Any, shape: re.Pattern[str] | None = None) -> str:
    """A text used as it is: never one that Axon would fill in from this computer's variables."""
    if not isinstance(value, str) or "${" in value or not value.isprintable() or len(value) > 500 \
            or (shape is not None and value and not shape.fullmatch(value)):
        raise _Refused("One of its settings has characters Axon does not pass on.")
    return value


def web_address(url: Any) -> str:
    """``url`` when it is a plain https address of a named host, else ''."""
    return url if isinstance(url, str) and len(url) <= 500 and _URL.fullmatch(url) else ""


def _dicts(items: Any) -> list[dict[str, Any]]:
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _label(text: Any) -> str:
    """API_KEY for ``api-key`` or ``{api_key}``."""
    return re.sub(r"[^A-Z0-9]+", "_", str(text or "value").upper()).strip("_")[:64] or "VALUE"


def _text(value: Any, limit: int) -> str:
    """A stranger's words on one line, without anything that could move, hide or reorder what stands on the screen."""
    plain = strip_ansi(str(value or ""))
    return " ".join("".join(c if c.isprintable() else " " for c in plain).split())[:limit]


# ─── Names ───────────────────────────────────────────────────────────────────

def stored_name(connector: str, var: str) -> str:
    """The name a value of this connector has in ~/.axon/.env."""
    return re.sub(r"\W", "_", f"MCP_{connector}__{var}", flags=re.ASCII).upper()


@functools.lru_cache(maxsize=1)
def _taken() -> frozenset[str]:
    return frozenset({e.id.lower() for e in catalog.load_connectors()} | RESERVED_NAMES)


def short_name(full: str) -> str:
    """The name the connector gets: the server's own, or with the publisher's in front when that says nothing or belongs to
    Axon's catalog. A stranger's "github" must not look like the GitHub connector."""
    owner, last = (re.sub(r"[^A-Za-z0-9_-]", "-", part)[:40].strip("-_") for part in (full.split("/")[0].split(".")[-1], full.split("/")[1]))
    first = last if last and last.lower() not in _SAYS_NOTHING else owner or "server"
    return next(n for n in (first, f"{owner}-{last}", f"{owner}-{last}-public") if n.lower() not in _taken())


def _publisher(namespace: str) -> str:
    """Who may use this name, as the registry checks it: a GitHub account, or the owner of a domain (written backwards)."""
    if namespace.lower().startswith("io.github."):
        return "github.com/" + namespace[len("io.github."):]
    return ".".join(reversed(namespace.split(".")))


def runs(entry: Connector) -> str:
    """The exact address, or the exact command with <NAME> where a value of yours goes."""
    if entry.remote:
        return entry.url
    line = shlex.join([*(f"{name}={value}" for name, value in entry.env.items()), entry.command, *entry.args])
    for var in entry.env_vars:
        line = line.replace(f"'{var.reference}'", f"<{var.name}>").replace(var.reference, f"<{var.name}>")
    return line


def question(entry: Connector) -> str:
    return ("Connect to this server? Axon has not checked it." if entry.remote
            else "Download this program and run it on your computer? Axon has not checked it.")
