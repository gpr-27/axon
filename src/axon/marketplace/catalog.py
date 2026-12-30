"""
The marketplace catalog: three curated lists (connectors, skills, plugins) stored as JSON files.

Each list is loaded into small dataclasses and checked against a simple schema, so a typo in the
data files is caught by the tests instead of by a user. Nothing here touches the network.
"""
from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DATA_DIR = Path(__file__).parent / "data"
TABS = ("connectors", "skills", "plugins")
TRANSPORTS = ("http", "sse", "stdio")
AUTH_KINDS = ("none", "oauth", "api_key")


class CatalogError(ValueError):
    """Raised when a catalog file is missing or malformed."""


@dataclass
class EnvVar:
    """One value a connector needs. ``target`` says where it goes: an environment variable (an API key), or the ID
    or secret of the OAuth client you registered with the provider (never written to ``.env``)."""
    name: str
    help: str = ""
    required: bool = True
    target: str = "env"       # env | client_id | client_secret
    stored: str = ""          # its name in ``.env`` when that is not its own (a server of the public registry)
    shown: bool = False       # not a secret, such as a region

    @property
    def secret(self) -> bool:
        """Typed without being shown."""
        return self.target != "client_id" and not self.shown

    @property
    def reference(self) -> str:
        """What stands for the value in the MCP config."""
        return "${" + (self.stored or self.name) + "}"


@dataclass
class Setup:
    """What has to be done outside Axon before a connector works, from the provider's own documentation."""
    summary: str
    needs: list[str]
    steps: list[str]
    docs_url: str
    checked: str              # the day the page was read
    values: list[EnvVar] = field(default_factory=list)      # what to enter at install (also in Connector.env_vars)
    oauth: dict[str, Any] = field(default_factory=dict)     # settings for the sign-in: scopes, callbackPort
    usable: bool = True
    reason: str = ""          # why it cannot be used from Axon yet
    try_tool: str = ""        # a read-only tool without inputs, called once after a sign-in to see that it works

    def page(self) -> str:
        """Where the setup starts: the first address in its steps."""
        return next((found[0].rstrip(".,)") for step in self.steps if (found := re.search(r"https://\S+", step))), "")

    def outside(self) -> list[str]:
        """The steps at the provider: those before the one that installs the connector."""
        return list(itertools.takewhile(lambda step: not step.startswith("Install "), self.steps))

    def note(self) -> str:
        """In one line, for lists that show a note (web page, side panel)."""
        return self.summary if self.usable else f"Cannot be used from Axon yet: {self.reason}"


@dataclass
class Connector:
    """An MCP server a user can install."""
    id: str
    name: str
    publisher: str
    description: str
    category: str
    transport: str
    auth: str
    docs_url: str
    url: str = ""
    command: str = ""
    args: list[str] = field(default_factory=list)
    env_vars: list[EnvVar] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)       # fixed variables of a local server
    verified: bool = False
    free: bool | None = True  # None: not known
    free_note: str = ""
    setup: Setup | None = None
    note: str = ""            # setup in one line; the dashboard and the side panel show it with the description
    includes: list[str] = field(default_factory=list)       # a set: the connectors it installs with one setup and one sign-in
    registry: str = ""        # its full name in the public registry; empty for Axon's own catalog

    @property
    def usable(self) -> bool:
        return self.setup is None or self.setup.usable

    def asks_for(self, var: EnvVar) -> bool:
        """Is the person asked for this value at install? A package of the public registry can list twenty optional ones,
        which are only shown."""
        return var.required or self.remote or not self.registry

    @property
    def remote(self) -> bool:
        return self.transport != "stdio"

    @property
    def type_label(self) -> str:
        """'Web' for remote servers, 'Local' for servers started on this machine."""
        return "Web" if self.remote else "Local"


@dataclass
class SkillEntry:
    """A skill a user can install (or the built-in skill creator)."""
    id: str
    name: str
    publisher: str
    description: str
    category: str
    kind: str                 # "github" or "builtin"
    source: str = ""
    docs_url: str = ""
    license: str = ""
    verified: bool = False
    note: str = ""
    sha: str = ""             # commit the entry is pinned to (checked when it was added)


@dataclass
class PluginEntry:
    """A plugin a user can install (or the built-in plugin creator)."""
    id: str
    name: str
    publisher: str
    description: str
    category: str
    kind: str                 # "git" or "builtin"
    source: dict[str, Any] = field(default_factory=dict)
    docs_url: str = ""
    verified: bool = False

    @property
    def pinned_sha(self) -> str:
        """Commit the entry is pinned to (``source.sha``), '' when it follows a branch."""
        return str(self.source.get("sha") or "") if isinstance(self.source, dict) else ""


# ─── Validation ──────────────────────────────────────────────────────────────

def _missing_text_fields(raw: dict[str, Any], names: tuple[str, ...]) -> list[str]:
    problems = []
    for name in names:
        value = raw.get(name)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"missing or empty '{name}'")
    return problems


def _url_problem(url: str, label: str, must_be_https: bool) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return f"{label} is not a valid URL: {url!r}"
    if must_be_https and parsed.scheme != "https":
        return f"{label} must use https: {url!r}"
    return ""


def _env_var_problems(raw: dict[str, Any]) -> list[str]:
    problems = []
    for item in raw.get("env_vars", []):
        if not isinstance(item, dict) or not item.get("name"):
            problems.append("every env_vars item needs a 'name'")
    return problems


def setup_problems(raw: Any) -> list[str]:
    """Check the ``setup`` block of a connector."""
    if not isinstance(raw, dict):
        return ["'setup' must be an object"]
    problems = [f"setup: {p}" for p in _missing_text_fields(raw, ("summary", "docs_url", "checked"))]
    for key in ("needs", "steps"):
        items = raw.get(key)
        if not isinstance(items, list) or not all(isinstance(x, str) and x.strip() for x in items):
            problems.append(f"setup.{key} must be a list of texts")
    if raw.get("docs_url"):
        problems.append(_url_problem(str(raw["docs_url"]), "setup.docs_url", must_be_https=True))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw.get("checked", ""))):
        problems.append("setup.checked must be the date the page was read (YYYY-MM-DD)")
    if not isinstance(raw.get("usable"), bool):
        problems.append("setup.usable must be true or false")
    elif raw["usable"] and not raw.get("steps"):
        problems.append("setup.steps is empty")
    elif not raw["usable"] and not str(raw.get("reason") or "").strip():
        problems.append("setup.reason must say why it cannot be used")
    targets = []
    for item in raw.get("values", []):
        if not isinstance(item, dict) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", str(item.get("name", ""))) or not item.get("help"):
            problems.append("every setup.values item needs a 'name' (CAPITALS_AND_DIGITS) and a 'help'")
        elif item.get("target") not in ("client_id", "client_secret"):
            problems.append(f"setup value {item['name']}: target must be client_id or client_secret (use env_vars for keys)")
        else:
            targets.append(item["target"])
    if len(targets) != len(set(targets)) or ("client_secret" in targets and "client_id" not in targets):
        problems.append("setup.values needs one client_id, and at most one client_secret with it")
    if not re.fullmatch(r"[A-Za-z0-9_-]{0,64}", str(raw.get("try_tool", ""))):
        problems.append("setup.try_tool must be the name of a tool")
    unknown = set(raw.get("oauth") or {}) - {"scopes", "callbackPort"}
    if unknown:
        problems.append(f"setup.oauth: unknown setting {', '.join(sorted(unknown))}")
    return [p for p in problems if p]


def connector_problems(raw: dict[str, Any]) -> list[str]:
    """List what is wrong with one connector entry (empty list means it is valid)."""
    problems = _missing_text_fields(
        raw, ("id", "name", "publisher", "description", "category", "transport", "auth", "docs_url"))
    transport = raw.get("transport")
    if transport not in TRANSPORTS:
        problems.append(f"transport must be one of {TRANSPORTS}")
    if raw.get("auth") not in AUTH_KINDS:
        problems.append(f"auth must be one of {AUTH_KINDS}")
    if raw.get("docs_url"):
        problems.append(_url_problem(raw["docs_url"], "docs_url", must_be_https=True))
    if "includes" in raw:
        members = raw["includes"]
        if not isinstance(members, list) or not members or not all(isinstance(m, str) and m for m in members) or raw.get("url"):
            problems.append("'includes' must list connector ids, and such a set has no url of its own")
    elif transport in ("http", "sse"):
        problems.append(_url_problem(str(raw.get("url", "")), "url", must_be_https=True))
    if transport == "stdio" and not raw.get("command"):
        problems.append("stdio connector needs a 'command'")
    if raw.get("auth") == "api_key" and not raw.get("env_vars"):
        problems.append("api_key auth needs at least one env_vars entry")
    if not isinstance(raw.get("free"), bool):
        problems.append("'free' must be true or false")
    if not isinstance(raw.get("verified"), bool):
        problems.append("'verified' must be true or false")
    problems.extend(_env_var_problems(raw))
    if "setup" in raw:
        problems.extend(setup_problems(raw["setup"]))
        if raw.get("auth") != "oauth" or transport == "stdio":
            problems.append("'setup' is for servers with an OAuth sign-in")
    return [p for p in problems if p]


def skill_problems(raw: dict[str, Any]) -> list[str]:
    problems = _missing_text_fields(raw, ("id", "name", "publisher", "description", "category", "kind"))
    if raw.get("kind") not in ("github", "builtin"):
        problems.append("kind must be 'github' or 'builtin'")
    if raw.get("kind") == "github" and not raw.get("source"):
        problems.append("github skill needs a 'source'")
    sha = raw.get("sha")
    if sha is not None and not (isinstance(sha, str) and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)):
        problems.append("sha must be a full 40-character lowercase commit id")
    if raw.get("docs_url"):
        problems.append(_url_problem(raw["docs_url"], "docs_url", must_be_https=True))
    return [p for p in problems if p]


def plugin_problems(raw: dict[str, Any]) -> list[str]:
    problems = _missing_text_fields(raw, ("id", "name", "publisher", "description", "category", "kind"))
    if raw.get("kind") not in ("git", "builtin"):
        problems.append("kind must be 'git' or 'builtin'")
    if raw.get("kind") == "git":
        source = raw.get("source")
        if not isinstance(source, dict) or not source.get("url"):
            problems.append("git plugin needs source.url")
        else:
            problems.append(_url_problem(source["url"], "source.url", must_be_https=True))
            if source.get("source") == "git-subdir" and not source.get("path"):
                problems.append("git-subdir plugin needs source.path")
            sha = source.get("sha")
            if sha is not None and not (isinstance(sha, str) and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha)):
                problems.append("source.sha must be a full 40-character lowercase commit id")
    if raw.get("docs_url"):
        problems.append(_url_problem(raw["docs_url"], "docs_url", must_be_https=True))
    return [p for p in problems if p]


# ─── Loading ─────────────────────────────────────────────────────────────────

def _read_list(file_name: str, key: str, data_dir: Path) -> list[dict[str, Any]]:
    path = data_dir / file_name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise CatalogError(f"cannot read {path}: {e}") from e
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise CatalogError(f"{path} must contain a '{key}' list")
    return items


def _check_all(items: list[dict[str, Any]], checker: Any, label: str) -> None:
    """Raise one CatalogError listing every problem, including duplicate ids."""
    problems: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(items):
        item_id = str(raw.get("id") or f"#{index}")
        for problem in checker(raw):
            problems.append(f"{label} {item_id}: {problem}")
        if item_id in seen:
            problems.append(f"{label} {item_id}: duplicate id")
        seen.add(item_id)
    if problems:
        raise CatalogError("; ".join(problems))


def _connector_from_dict(raw: dict[str, Any]) -> Connector:
    env_vars = [EnvVar(v["name"], v.get("help", ""), v.get("required", True)) for v in raw.get("env_vars", [])]
    setup = None
    if raw.get("setup"):
        block = raw["setup"]
        values = [EnvVar(v["name"], v["help"], v.get("required", True), v["target"]) for v in block.get("values", [])]
        setup = Setup(block["summary"], list(block["needs"]), list(block["steps"]), block["docs_url"], block["checked"], values,
                      dict(block.get("oauth") or {}), block["usable"], block.get("reason", ""), block.get("try_tool", ""))
        env_vars += values
    return Connector(
        id=raw["id"], name=raw["name"], publisher=raw["publisher"], description=raw["description"],
        category=raw["category"], transport=raw["transport"], auth=raw["auth"], docs_url=raw["docs_url"],
        url=raw.get("url", ""), command=raw.get("command", ""), args=list(raw.get("args", [])),
        env_vars=env_vars, headers=dict(raw.get("headers", {})), verified=raw["verified"],
        free=raw["free"], free_note=raw.get("free_note", ""), setup=setup, note=setup.note() if setup else "",
        includes=list(raw.get("includes", [])))


def load_connectors(data_dir: Path = DATA_DIR) -> list[Connector]:
    items = _read_list("connectors.json", "connectors", data_dir)
    _check_all(items, connector_problems, "connector")
    return [_connector_from_dict(raw) for raw in items]


def load_skills(data_dir: Path = DATA_DIR) -> list[SkillEntry]:
    items = _read_list("skills.json", "skills", data_dir)
    _check_all(items, skill_problems, "skill")
    return [SkillEntry(**{k: v for k, v in raw.items() if k in SkillEntry.__dataclass_fields__}) for raw in items]


def load_plugins(data_dir: Path = DATA_DIR) -> list[PluginEntry]:
    items = _read_list("plugins.json", "plugins", data_dir)
    _check_all(items, plugin_problems, "plugin")
    return [PluginEntry(**{k: v for k, v in raw.items() if k in PluginEntry.__dataclass_fields__}) for raw in items]


def load_tab(tab: str, data_dir: Path = DATA_DIR) -> list[Any]:
    """Load one tab's entries by name: 'connectors', 'skills' or 'plugins'."""
    if tab == "connectors":
        return load_connectors(data_dir)
    if tab == "skills":
        return load_skills(data_dir)
    if tab == "plugins":
        return load_plugins(data_dir)
    raise CatalogError(f"unknown tab {tab!r}; use one of {TABS}")


# ─── Search and filter ───────────────────────────────────────────────────────

def _search_text(entry: Any) -> str:
    parts = [entry.id, entry.name, entry.publisher, entry.description, entry.category]
    return " ".join(parts).lower()


def matches_query(entry: Any, query: str) -> bool:
    """True when every word of the query appears somewhere in the entry's text."""
    text = _search_text(entry)
    for word in query.lower().split():
        if word not in text:
            return False
    return True


def filter_entries(entries: list[Any], query: str = "", category: str = "",
                   free_only: bool = False, installed_ids: set[str] | None = None,
                   installed: bool | None = None) -> list[Any]:
    """Apply the search box and the filters. ``installed`` True keeps only installed entries,
    False keeps only the ones not yet installed, None ignores installation state."""
    result = []
    for entry in entries:
        if query and not matches_query(entry, query):
            continue
        if category and entry.category.lower() != category.lower():
            continue
        if free_only and not getattr(entry, "free", True):
            continue
        if installed is not None and installed_ids is not None:
            is_installed = entry.id in installed_ids
            if is_installed != installed:
                continue
        result.append(entry)
    return result


def categories(entries: list[Any]) -> list[str]:
    return sorted({entry.category for entry in entries})


def find_entry(entries: list[Any], entry_id: str) -> Any | None:
    for entry in entries:
        if entry.id.lower() == entry_id.lower():
            return entry
    return None
