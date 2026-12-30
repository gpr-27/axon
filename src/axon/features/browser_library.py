"""Connectors, skills and plugins for the Axon side panel.

The panel shows the same catalog the terminal's /marketplace shows and installs through the same code, so an
MCP server added here is one every Axon session (terminal, web, phone, browser) can use. Nothing here talks to the
network except what an installed connector itself does.
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

TABS = ("connectors", "skills", "plugins")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MAX_ROWS = 400


class LibraryError(ValueError):
    pass


def _tab(value: Any) -> str:
    tab = str(value or "connectors")
    if tab not in TABS:
        raise LibraryError("tab must be connectors, skills or plugins")
    return tab


def _ident(value: Any) -> str:
    text = str(value or "")
    if not _ID.match(text):
        raise LibraryError("that is not a valid name")
    return text


def _row(entry: Any, installed: set[str], names: dict[str, str]) -> dict[str, Any]:
    d = dataclasses.asdict(entry)
    row = {k: d.get(k) for k in ("id", "name", "publisher", "description", "category", "verified", "free",
                                 "docs_url", "transport", "kind", "license", "note") if k in d}
    row["installed"] = entry.id in installed
    # what a connector needs from you before it can work; the panel asks for exactly these and nothing else
    row["needs"] = [{"name": v["name"], "help": v.get("help", ""), "required": bool(v.get("required", True))}
                    for v in d.get("env_vars", []) or []]
    row["sign_in"] = str(d.get("auth") or "") in ("oauth", "OAuth")
    setup = getattr(entry, "setup", None)
    row["usable"], row["steps"] = getattr(entry, "usable", True), setup.outside() if setup else []
    row["includes"] = [{"id": i, "name": names.get(i, i)} for i in getattr(entry, "includes", [])]
    return row


def listing(workspace: Path, tab: str, query: str = "") -> dict[str, Any]:
    """The catalog for one tab, plus what is already installed and switched on."""
    from axon.marketplace import catalog
    from axon.marketplace.cli import Marketplace
    tab = _tab(tab)
    mk = Marketplace(Path(workspace))
    installed = mk.installed_ids(tab)
    everything = mk.entries(tab)
    names, entries = {e.id: e.name for e in everything}, catalog.filter_entries(everything, str(query or "")[:100])
    out: dict[str, Any] = {"tab": tab, "total": len(entries),
                           "entries": [_row(e, installed, names) for e in entries[:MAX_ROWS]]}
    out["mine"] = mine(Path(workspace), tab)
    return out


def mine(workspace: Path, tab: str) -> list[dict[str, Any]]:
    """What you have installed, with the on/off switch state."""
    rows: list[dict[str, Any]] = []
    if tab == "connectors":
        from axon.marketplace import installer, shared_sign_in
        from axon.mcp.oauth import sign_in_missing
        for name, spec in sorted(installer.installed_names(workspace).items()):
            if spec.scope == "plugin":
                continue
            real = spec.resolved(workspace)
            rows.append({"name": name, "enabled": not spec.disabled, "scope": spec.scope,
                         "kind": "web" if spec.type != "stdio" else "local", "managed": bool(spec.managed),
                         "signed_out": not spec.disabled and sign_in_missing(real), "group": shared_sign_in.group(real),
                         "problem": shared_sign_in.problem(real)})
    elif tab == "skills":
        from axon.skills.manager import SkillManager
        sm = SkillManager(workspace)
        for skill in sorted(sm.skills.values(), key=lambda s: s.name):
            rows.append({"name": skill.name, "enabled": True, "scope": skill.scope, "description": skill.description[:160],
                         "managed": skill.scope in ("plugin", "bundled")})
        for skill in sorted(sm.disabled.values(), key=lambda s: s.name):
            rows.append({"name": skill.name, "enabled": False, "scope": skill.scope, "description": skill.description[:160],
                         "managed": skill.scope in ("plugin", "bundled")})
    else:
        from axon.marketplace import plugin_tools
        for name, plugin in sorted(plugin_tools.installed_plugins(workspace).items()):
            rows.append({"name": name, "enabled": plugin.enabled, "scope": plugin.scope, "managed": False})
    return rows


def _clean_env(raw: Any) -> list[str]:
    """``--env NAME=VALUE`` tokens from the panel's form. Names are checked; values may be anything but a newline."""
    if raw is None:
        return []
    if not isinstance(raw, dict) or len(raw) > 20:
        raise LibraryError("env must be an object")
    tokens: list[str] = []
    for key, value in raw.items():
        if not _ENV.match(str(key)) or not isinstance(value, str) or "\n" in value or "\r" in value or len(value) > 4000:
            raise LibraryError(f"bad value for {str(key)[:40]}")
        if value:
            tokens.append(f"--env={key}={value}")
    return tokens


def install(workspace: Path, body: dict[str, Any]) -> dict[str, Any]:
    from axon.marketplace.cli import Marketplace
    tab, name = _tab(body.get("tab")), _ident(body.get("id"))
    only = [_ident(i) for i in body["only"][:50]] if isinstance(body.get("only"), list) else []      # of a set
    lines: list[str] = []
    mk = Marketplace(Path(workspace), out=lines.append)       # no ask_line / ask_secret: the panel supplies every value
    outcome = mk.run(["install", name, *only, "--tab", tab, "--yes", *_clean_env(body.get("env"))])
    return {"ok": outcome.code == 0, "message": _plain(lines), "installed": outcome.installed}


def remove(workspace: Path, body: dict[str, Any]) -> dict[str, Any]:
    from axon.marketplace.cli import Marketplace
    tab, name = _tab(body.get("tab")), _ident(body.get("id"))
    lines: list[str] = []
    outcome = Marketplace(Path(workspace), out=lines.append).run(["remove", name, "--tab", tab, "--yes"])
    return {"ok": outcome.code == 0, "message": _plain(lines)}


def signin(workspace: Path, body: dict[str, Any]) -> dict[str, Any]:
    """The address of the provider's sign-in page, for a new tab. The list says when it is done, or what went wrong."""
    from axon.marketplace import shared_sign_in
    from axon.mcp.bridge import get_bridge
    r = shared_sign_in.from_page(_ident(body.get("id")), Path(workspace), lambda spec: get_bridge(Path(workspace)).connect_server(spec),
                                 together=body.get("together") is True)
    return {"ok": bool(r["url"]), "url": r["url"], "message": r["error"]}


def toggle(workspace: Path, body: dict[str, Any]) -> dict[str, Any]:
    tab, name = _tab(body.get("tab")), _ident(body.get("id"))
    enabled = body.get("enabled") is True
    if tab == "connectors":
        from axon.marketplace import installer
        r = installer.set_connector_enabled(name, Path(workspace), enabled)
        return {"ok": r.ok, "message": r.message}
    if tab == "skills":
        from axon.marketplace import control
        d = control.set_skill_enabled(Path(workspace), name, enabled)
        return {"ok": d.ok, "message": d.message}
    from axon.marketplace import plugin_tools
    ok = plugin_tools.set_plugin_enabled(name, Path(workspace), enabled)
    return {"ok": ok, "message": "" if ok else "That plugin is not installed."}


def _plain(lines: list[str]) -> str:
    """The marketplace's own words for the panel: no progress lines, no 'Error:' prefixes, and no sentence that tells
    you to type a command or flag (the panel has buttons for that)."""
    kept: list[str] = []
    lines = re.sub(r"\.\n\s*OK: Installed ", ", ", "\n".join(lines)).split("\n")        # a set says it once for each connector
    for raw in lines:
        line = re.sub(r"^\s*(Error|OK):\s*", "", raw.strip())
        if not line or re.match(r"^(Installing|Removing)\b.*\.\.\.$", line):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            sentence = re.sub(r"^(Sign-in needed\b[^:]*): run (?:axon |/)mcp login \S+$", r"\1.", sentence)        # its button is in the list
            if re.search(r"(?:^|\s)--[a-z]|(?:^|\s)/(?:mcp|marketplace|plugin)\b|\bexport them\b", sentence):
                continue
            kept.append(sentence)
    return " ".join(kept)[:600] or "That did not work. Try again."
