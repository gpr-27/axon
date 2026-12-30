"""
Checks the marketplace catalog (connectors, skills and plugins that ship with Axon).

Without options it reads the data files only: every entry has what it needs, ids are unique, downloads are pinned to
a commit, each connector makes a valid server definition and every ${NAME} it uses is one it asks for. With --online
it also asks each address for its status: documentation pages, MCP servers, npm and PyPI packages and the pinned
folders on GitHub. It never signs in, sends no key and starts no server, so "answers" does not mean "works".

Usage:
    python scripts/check_catalog.py [--online] [--timeout SECONDS] [--data FOLDER]

Exit code: 0 when nothing is wrong, 1 when something is.
"""
from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

_ROOT = Path(__file__).resolve().parent.parent
if (_ROOT / "src" / "axon").is_dir() and str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from axon.marketplace import catalog, installer  # noqa: E402 - needs the path above
from axon.mcp.config import ServerSpec, valid_server_name  # noqa: E402

DEFAULT_TIMEOUT = 20.0
WORKERS = 8
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-[^}]*)?\}")
CHECKS = {"connectors": catalog.connector_problems, "skills": catalog.skill_problems, "plugins": catalog.plugin_problems}


# ─── the files ───────────────────────────────────────────────────────────────

def structure_problems(data_dir: Path = catalog.DATA_DIR) -> list[str]:
    """Everything wrong with the data files, one line each (empty when they are fine)."""
    problems: list[str] = []
    connector_ids: set[str] = set()
    for tab, check in CHECKS.items():
        try:
            items = catalog._read_list(f"{tab}.json", tab, data_dir)
        except catalog.CatalogError as e:
            problems.append(str(e))
            continue
        broken = False
        seen: set[str] = set()
        for index, raw in enumerate(items):
            if not isinstance(raw, dict):
                problems.append(f"{tab} #{index}: not an object")
                broken = True
                continue
            label = f"{tab} {raw.get('id') or f'#{index}'}"
            found = check(raw)
            broken = broken or bool(found)
            problems += [f"{label}: {p}" for p in found]
            entry_id = str(raw.get("id"))
            if entry_id in seen:
                problems.append(f"{label}: duplicate id")
            if entry_id in connector_ids:         # /marketplace install <id> must mean the connector without --tab
                problems.append(f"{label}: a connector has the same id")
            seen.add(entry_id)
        if tab == "connectors":
            connector_ids = seen
        if broken:                                # the checks below need complete entries
            continue
        if tab == "connectors":
            loaded = [catalog._connector_from_dict(raw) for raw in items]
            problems += [f"connectors {c.id}: {p}" for c in loaded if not c.includes for p in connector_extra_problems(c)]
            problems += [f"connectors {c.id}: includes '{i}', which is not in the catalog" for c in loaded for i in c.includes if i not in seen]
        else:
            problems += download_problems(tab, items)
    return problems


def connector_extra_problems(entry: catalog.Connector) -> list[str]:
    """What the per-field checks cannot see: does the entry make a server Axon can start and fill in?"""
    problems = []
    if not valid_server_name(entry.id):
        problems.append("the id is not a valid server name")
    names = [v.name for v in entry.env_vars]
    values = {name: "value" for name in names}
    spec = ServerSpec.from_dict(entry.id, installer.build_server_dict(entry, names, values))
    why = spec.validate()
    if why:
        problems.append(why)
    texts = [entry.url, *entry.args, *entry.headers.values()]
    used = {name for text in texts for name, default in VARIABLE.findall(text) if not default}
    problems += [f"uses ${{{name}}} but does not ask for it" for name in sorted(used - set(names))]
    if entry.remote:
        problems += [f"asks for {v.name} but never uses it" for v in entry.env_vars if v.target == "env" and v.name not in used]
    if len(names) != len(set(names)):
        problems.append("asks for the same value twice")
    return problems


def download_problems(tab: str, items: list[dict[str, Any]]) -> list[str]:
    """Skills and plugins that are downloaded must be pinned to a commit, and plugin names must be unique."""
    problems = []
    names: set[str] = set()
    for raw in items:
        label = f"{tab} {raw['id']}"
        if raw["kind"] == "builtin":
            continue
        sha = raw.get("sha") if tab == "skills" else raw["source"].get("sha")
        if not sha:
            problems.append(f"{label}: not pinned to a commit (sha)")
        if tab == "plugins":
            if raw["name"] in names:
                problems.append(f"{label}: another plugin is also named '{raw['name']}'")
            names.add(raw["name"])
            if raw["id"] not in (raw["name"], f"{raw['name']}-plugin"):
                problems.append(f"{label}: the id must be the plugin's name, or its name with -plugin")
    return problems


# ─── the addresses ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Address:
    kind: str          # page | server | package | source
    url: str
    used_by: str


def package_url(command: str, args: list[str]) -> str:
    """The registry page of the package that npx or uvx would run ('' for any other command)."""
    package = next((a for a in args if not a.startswith("-")), "")
    if command == "npx" and package:
        name = package if "@" not in package[1:] else package[:package.index("@", 1)]
        return "https://registry.npmjs.org/" + name.replace("/", "%2F")
    if command == "uvx" and package:
        name = re.split(r"[@=<>\[]", package)[0]
        return f"https://pypi.org/pypi/{name}/json"
    return ""


def addresses(data_dir: Path = catalog.DATA_DIR) -> list[Address]:
    """Every address in the catalog, each once."""
    found: list[Address] = []

    def add(kind: str, url: str, used_by: str) -> None:
        if url and all(a.url != url for a in found):
            found.append(Address(kind, url, used_by))

    for c in catalog.load_connectors(data_dir):
        add("page", c.docs_url, c.id)
        if c.setup is not None:
            add("page", c.setup.docs_url, c.id)
        add("server", c.url if c.remote else "", c.id)
        add("package", "" if c.remote else package_url(c.command, c.args), c.id)
    for s in catalog.load_skills(data_dir):
        add("page", s.docs_url, s.id)
        if s.kind == "github":
            owner, repo, *path = s.source.split("/")
            add("source", f"https://github.com/{owner}/{repo}/tree/{s.sha}/{'/'.join(path)}".rstrip("/"), s.id)
    for p in catalog.load_plugins(data_dir):
        add("page", p.docs_url, p.id)
        if p.kind == "git":
            base = str(p.source["url"]).removesuffix(".git")
            path = str(p.source.get("path") or "").removeprefix("./").strip("/")
            add("source", f"{base}/tree/{p.pinned_sha}/{path}".rstrip("/"), p.id)
    return found


def fetch_status(url: str, timeout: float) -> int:
    """HTTP status of ``url`` after redirects: HEAD, or GET (without reading the body) where HEAD is refused."""
    status = 0
    for method in ("HEAD", "GET"):
        request = urllib.request.Request(url, method=method, headers={"User-Agent": "catalog-link-check", "Accept": "*/*"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310 - https, checked by the catalog
                return int(answer.status)
        except urllib.error.HTTPError as e:
            e.close()
            status = e.code
    return status


def verdict(kind: str, status: int) -> str:
    """ok | unsure | broken. A server that answers 401 or 405 is there: it wants a sign-in or another method."""
    if 200 <= status < 400:
        return "ok"
    if kind == "server" and status in (400, 401, 403, 405, 406, 415, 422):
        return "ok"
    if status in (401, 403, 405, 429, 999) or status >= 500:
        return "unsure"       # refuses automated requests, or has a bad moment: look at it by hand
    return "broken"


def check_addresses(items: list[Address], timeout: float, fetch: Callable[[str, float], int] = fetch_status) -> list[tuple[Address, str, str]]:
    """(address, verdict, what was seen) for each address, in the same order."""
    def one(item: Address) -> tuple[Address, str, str]:
        try:
            status = fetch(item.url, timeout)
        except (OSError, ValueError) as e:            # no such host, refused, timed out, bad certificate
            return item, "broken", str(getattr(e, "reason", e)) or type(e).__name__
        return item, verdict(item.kind, status), f"HTTP {status}"

    with ThreadPoolExecutor(WORKERS) as pool:
        return list(pool.map(one, items))


def main(argv: list[str] | None = None, fetch: Callable[[str, float], int] = fetch_status) -> int:
    parser = argparse.ArgumentParser(description="Check the marketplace catalog.")
    parser.add_argument("--online", action="store_true", help="also ask every address for its status")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds per address")
    parser.add_argument("--data", type=Path, default=catalog.DATA_DIR, help="folder with the three JSON files")
    options = parser.parse_args(argv)

    problems = structure_problems(options.data)
    for line in problems:
        print(f"  problem  {line}")
    if problems:
        print(f"{len(problems)} problem(s) in the catalog files.")
        return 1
    counts = ", ".join(f"{len(catalog.load_tab(tab, options.data))} {tab}" for tab in catalog.TABS)
    print(f"Catalog files are fine: {counts}.")
    if not options.online:
        return 0
    results = check_addresses(addresses(options.data), options.timeout, fetch)
    for item, result, seen in results:
        if result != "ok":
            print(f"  {result:<8} {item.kind:<8} {item.used_by:<28} {seen:<10} {item.url}")
    tally = {name: sum(1 for _i, r, _s in results if r == name) for name in ("ok", "unsure", "broken")}
    print(f"Addresses: {tally['ok']} answer, {tally['unsure']} to look at by hand, {tally['broken']} broken. "
          "Nothing was signed in to, and no server was started.")
    return 1 if tally["broken"] else 0


if __name__ == "__main__":
    sys.exit(main())
