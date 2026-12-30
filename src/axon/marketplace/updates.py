"""
Update check for what you installed from the marketplace. It reports; it changes nothing unless you
run ``/marketplace update <id>`` or have turned on ``automation.auto_update`` (skills and plugins only).

    connectors  the catalog lists a different address than the one you installed (offline check)
    skills      the catalog pins another commit, the SKILL.md on GitHub differs, or the folder in a
                marketplace you added has other content than the copy you installed
    plugins     the built-in catalog pins another commit, or a marketplace you added lists a newer version

``automation.check_updates`` runs the check in the background at most every
``automation.update_interval_days`` days (state: ``~/.axon/state/update-check.json``).
"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from axon.commands.plugins import Plugin
from axon.marketplace import catalog, installer, plugin_tools, skill_tools
from axon.mcp.config import MCPConfig
from axon.mcp.state import login_command
from axon.storage import read_state, write_state

STATE_NAME = "update-check"
MAX_SKILLS_CHECKED = 10
SECONDS_PER_DAY = 86400.0
Fetcher = Callable[[str], str]


@dataclass
class Update:
    kind: str          # connector | skill | plugin
    name: str
    message: str

    def line(self) -> str:
        return f"{self.kind} {self.name}: {self.message}"


def default_fetcher(source: str) -> str:
    from axon.skills.importer import fetch_skill_text
    return fetch_skill_text(source)


def connector_updates(workspace: Path, data_dir: Path = catalog.DATA_DIR) -> list[Update]:
    specs = MCPConfig(workspace).load_specs()
    updates = []
    for entry in catalog.load_connectors(data_dir):
        spec = specs.get(entry.id)
        if spec is None or spec.scope == "plugin":
            continue
        wanted = entry.url if entry.remote else entry.command
        have = spec.url if spec.remote else spec.command
        if wanted and have and wanted != have:
            updates.append(Update("connector", entry.id, f"the catalog now lists {wanted} (you use {have}). "
                                  f"Review and switch: /marketplace update {entry.id}"))
    return updates


def _pins_by_source(data_dir: Path) -> dict[str, str]:
    try:
        return {e.source: e.sha for e in catalog.load_skills(data_dir) if e.kind == "github" and e.sha}
    except catalog.CatalogError:
        return {}


def skill_updates(workspace: Path, fetch: Fetcher, data_dir: Path = catalog.DATA_DIR) -> list[Update]:
    updates = []
    checked = 0
    pins = _pins_by_source(data_dir)
    for name, (_scope, skill_file) in sorted(skill_tools.installed_skills(workspace).items()):
        origin = skill_tools.read_origin(skill_file.parent)
        source = str(origin.get("source", ""))
        if not source:
            continue
        pinned = pins.get(source)
        if pinned and origin.get("commit"):       # a pinned catalog entry: compare commits, no network
            if not str(origin["commit"]).startswith(pinned[:12]):
                updates.append(Update("skill", name, f"the catalog now pins {pinned[:10]} (you have "
                                      f"{str(origin['commit'])[:10]}). Review and update: /marketplace update {name}"))
            continue
        if os.path.isabs(source):                 # a marketplace you added: compare the folder itself, no network
            latest_hash = folder_hash(source, whole=bool(origin.get("content_hash")))
            if latest_hash and latest_hash != (origin.get("content_hash") or origin.get("sha256")):
                updates.append(Update("skill", name, "the copy in the marketplace you added has changed. "
                                      f"Review and update: /marketplace update {name}"))
            continue
        if checked >= MAX_SKILLS_CHECKED:
            continue
        checked += 1
        try:
            latest = fetch(source)
        except Exception:  # noqa: BLE001 - offline or moved: say nothing rather than guess
            continue
        if skill_tools.text_hash(latest) != origin.get("sha256"):
            updates.append(Update("skill", name, f"a newer version is on GitHub. Update: /marketplace update {name}"))
    return updates


def folder_hash(source: str, whole: bool = True) -> str:
    """Hash of a skill folder on disk the way an install records it (``whole``: every file; otherwise SKILL.md
    alone, for skills installed before that was recorded). Empty when there is nothing to install there."""
    from axon.marketplace.sources import bundle_from_folder
    from axon.skills.bundle import BundleError
    try:
        latest = bundle_from_folder(Path(source))
    except (OSError, BundleError):
        return ""             # the folder is gone, or it could not be installed any more: that is not an update
    return latest.content_hash() if whole else skill_tools.text_hash(latest.skill_md)


def plugin_update(plugin: Plugin) -> Update | None:
    """What is newer about one installed plugin, from the catalog on disk (no network). A pinned entry is compared
    by commit; otherwise the listed version is."""
    from axon.commands import marketplace as plugin_market
    if not plugin.marketplace:
        return None
    try:
        _market, entry = plugin_market.find_plugin_entry(str(plugin.record.get("name") or plugin.name), plugin.marketplace)
    except plugin_market.MarketplaceError:
        return None           # its marketplace or entry is gone: the installed copy stays as it is
    source, old_source = entry.get("source"), plugin.record.get("source")
    pinned = str(source.get("sha") or "") if isinstance(source, dict) else ""
    have = str(plugin.record.get("commit") or (old_source.get("sha") if isinstance(old_source, dict) else "") or "")
    built_in = plugin.marketplace == plugin_tools.MARKETPLACE_NAME
    if pinned and (have or built_in):
        if have and (have.startswith(pinned) or pinned.startswith(have)):
            return None
        return Update("plugin", plugin.name, f"{'the catalog' if built_in else plugin.marketplace} now pins {pinned[:10]} "
                      f"(you have {have[:10] or 'a copy without a recorded commit'}). "
                      f"Review and update: /marketplace update {plugin.name}")
    latest = str(entry.get("version") or "")
    if latest and plugin.version and latest != plugin.version:
        return Update("plugin", plugin.name, f"version {latest} is available (you have {plugin.version}). "
                      f"Update: /marketplace update {plugin.name}")
    return None


def plugin_updates(workspace: Path) -> list[Update]:
    found = (plugin_update(plugin) for _name, plugin in sorted(plugin_tools.installed_plugins(workspace).items()))
    return [update for update in found if update is not None]


def refresh_added(workspace: Path) -> list[str]:
    """Fetch the newest listing of each marketplace you added that something here was installed from, so the check
    compares with today's copy. Installed files are not touched. Returns one line per marketplace that failed."""
    from axon.commands import marketplace as plugin_market
    used = {p.marketplace for p in plugin_tools.installed_plugins(workspace).values()}
    sources = [str(skill_tools.read_origin(f.parent).get("source", "")) for _s, f in skill_tools.installed_skills(workspace).values()]
    problems = []
    for name, state in plugin_market.list_marketplaces():
        folder = str(plugin_market.marketplace_dir(name, state))
        if state.get("kind") == "path" or not (name in used or any(s.startswith(folder + os.sep) or s == folder for s in sources)):
            continue
        try:
            plugin_market.update_marketplace(name)
        except (plugin_market.MarketplaceError, OSError, subprocess.SubprocessError) as e:
            problems.append(f"Could not refresh the marketplace '{name}', so its updates may be missing: {e}")
    return problems


def check_updates(workspace: Path, fetch: Fetcher = default_fetcher,
                  data_dir: Path = catalog.DATA_DIR) -> list[Update]:
    return connector_updates(workspace, data_dir) + skill_updates(workspace, fetch) + plugin_updates(workspace)


# ─── applying (only on request or with auto_update) ──────────────────────────

@dataclass
class PendingSkillUpdate:
    name: str
    bundle: object
    lines: list[str]            # what changes, for the user to read before confirming
    scripts_changed: bool
    local_edits: bool
    same: bool = False          # the installed folder already has exactly these files


_PENDING_SKILLS: dict[str, PendingSkillUpdate] = {}


def preview_skill_update(workspace: Path, name: str, fetch_bytes=None) -> PendingSkillUpdate | None:
    """Download the new copy of a skill installed as a folder and describe the difference. Returns None for a
    skill recorded without a commit (old single-file install); those update via :func:`apply_skill_update`."""
    from axon.skills import bundle as bundle_mod
    from axon.skills.importer import fetch_skill_bundle
    from axon.marketplace.sources import bundle_from_folder
    found = skill_tools.installed_skills(workspace).get(name)
    if found is None:
        raise ValueError(f"skill '{name}' is not installed")
    folder = found[1].parent
    origin = skill_tools.read_origin(folder)
    source = str(origin.get("source", ""))
    if not source:
        raise ValueError(f"skill '{name}' was not installed from the marketplace, so there is nothing to update")
    if not origin.get("commit") and not os.path.isabs(source):
        return None
    if os.path.isabs(source):                 # from a marketplace you added: re-read its folder (refresh it first)
        if not Path(source).is_dir():
            raise ValueError(f"skill '{name}' is no longer at {source}; the installed copy was not changed")
        new = bundle_from_folder(Path(source))
    else:
        sha = _pins_by_source(catalog.DATA_DIR).get(source, "")
        new = fetch_skill_bundle(source, sha, fetch_bytes)
    old_files = bundle_mod.read_dir(folder)
    lines = bundle_mod.diff_summary(old_files, new.files, new.modes)
    local_edits = bool(origin.get("content_hash")) and bundle_mod.hash_files(old_files) != origin["content_hash"]
    before, after = str(origin.get("commit") or ""), new.commit
    header = [f"  {name}: {before[:10]} -> {after[:10] or 'latest'}" if before else f"  {name}: from {source}"]
    if local_edits:
        header.append("  WARNING: files in the installed folder were edited after install; updating overwrites them.")
    if not lines:
        lines = ["    (no file differs)"]
    changed_scripts = any(is_script for is_script in (
        bundle_mod.is_executable(p, new.files.get(p, old_files.get(p, b"")), new.modes.get(p, 0))
        for p in set(old_files) | set(new.files) if old_files.get(p) != new.files.get(p)))
    if new.skipped:
        header.append("  Links inside the skill (not installed): " + ", ".join(new.skipped))
    pending = PendingSkillUpdate(name, new, header + lines, changed_scripts, local_edits,
                                 same=new.content_hash() == bundle_mod.hash_files(old_files))
    _PENDING_SKILLS[name] = pending
    return pending


def apply_skill_update(workspace: Path, name: str, fetch: Fetcher = default_fetcher, auto: bool = False) -> str:
    """Replace an installed skill with the latest copy from its source. Returns a message.
    With ``auto`` an update that touches executable scripts is refused (review it with /marketplace update)."""
    found = skill_tools.installed_skills(workspace).get(name)
    if found is None:
        raise ValueError(f"skill '{name}' is not installed")
    _scope, skill_file = found
    origin = skill_tools.read_origin(skill_file.parent)
    source = str(origin.get("source", ""))
    if not source:
        raise ValueError(f"skill '{name}' was not installed from the marketplace, so there is nothing to update")
    if os.path.isabs(source) or (origin.get("commit") and fetch is default_fetcher):
        from axon.skills.bundle import write_bundle
        pending = _PENDING_SKILLS.pop(name, None) or preview_skill_update(workspace, name)
        _PENDING_SKILLS.pop(name, None)
        if pending is None:
            raise ValueError(f"skill '{name}' cannot be updated")
        if auto and (pending.scripts_changed or pending.local_edits):
            raise ValueError("the update changes executable scripts or overwrites your edits; "
                             f"review it with /marketplace update {name}")
        if pending.same:                      # only the record moves to the newer commit
            skill_tools.write_origin(skill_file.parent, source, pending.bundle.skill_md, pending.bundle)
            return f"Skill '{name}' is already up to date."
        with skill_tools.put_back_on_failure(skill_file.parent):
            write_bundle(pending.bundle, skill_file.parent, overwrite=True)
            skill_tools.write_origin(skill_file.parent, source, pending.bundle.skill_md, pending.bundle)
        return f"Updated skill '{name}' ({len(pending.bundle.files)} files)."
    text = fetch(source)
    with skill_tools.put_back_on_failure(skill_file.parent):
        skill_file.write_text(text, encoding="utf-8")
        skill_tools.write_origin(skill_file.parent, source, text)
    return f"Updated skill '{name}'."


def apply_plugin_update(workspace: Path, name: str, review=None, auto: bool = False) -> str:
    """Update an installed plugin. ``review(UpdateReview) -> bool`` sees the changes first; with ``auto`` an
    update that adds or edits a hook or MCP command (or overwrites local edits) is left for the user."""
    from axon.commands import marketplace as plugin_market
    plugin = plugin_tools.find_installed(name, workspace)
    if plugin is None:
        raise ValueError(f"plugin '{name}' is not installed")
    name = plugin.name
    if auto:
        review = lambda info: not (info.runs_changed or info.local_edits)  # noqa: E731
    changed = plugin_market.update_plugin(plugin, workspace, review)
    if not changed and auto:
        return f"Plugin '{name}' not updated automatically (up to date, or it changes what it runs: /marketplace update {name})."
    return f"Updated plugin '{name}'." if changed else f"Plugin '{name}' was not changed (already up to date, or declined)."


def update_connector(workspace: Path, name: str, review: Callable[[list[str]], bool],
                     health_check: installer.HealthCheck = installer.check_server,
                     timeout: float = installer.DEFAULT_CHECK_TIMEOUT, data_dir: Path = catalog.DATA_DIR) -> str:
    """Move an installed catalog connector to the address the catalog lists now, keeping its scope, keys and other
    settings. It is checked once; when that fails the old definition is put back. Returns a message."""
    from axon.marketplace.control import own_definition
    from axon.mcp.config import ServerSpec
    entry = catalog.find_entry(catalog.load_connectors(data_dir), name)
    if entry is None:
        raise ValueError("Connectors are never updated automatically, and this one is not in the catalog. "
                         "To change it, remove it and add it again.")
    config = MCPConfig(workspace)
    found = own_definition(config, name, None)
    if isinstance(found, str):
        raise ValueError(found)
    scope, old = found
    if not any(u.name == name for u in connector_updates(workspace, data_dir)):
        return f"Connector '{name}' already uses the address in the catalog."
    fresh = installer.build_server_dict(entry, list(old.get("env") or {}))
    kept = {k: v for k, v in old.items() if k not in ("type", "transport", "url", "command", "args")}
    new = {**kept, **fresh}
    for key in ("env", "headers", "oauth"):
        if old.get(key) or fresh.get(key):
            new[key] = {**(fresh.get(key) or {}), **(old.get(key) or {})}
    before, after = ServerSpec.from_dict(name, old, scope), ServerSpec.from_dict(name, new, scope)
    blocked = config.add_block_reason(after)
    if blocked:
        raise ValueError(blocked)
    lines = [f"  {name} ({scope} scope):", f"    now:  {before.describe_target()}", f"    new:  {after.describe_target()}"]
    sent = sorted({**after.env, **after.headers})
    if sent:
        lines.append(f"    The new address will get: {', '.join(sent)}")
    if not review(lines):
        return f"Connector '{name}' was not changed."
    config.save_spec(after, scope)
    try:
        if after.disabled:
            return f"Updated connector '{name}'. It is switched off, so it was not checked."
        health = health_check(after, workspace, timeout)
        if health.status == "needs-auth":
            return f"Updated connector '{name}'. Sign-in needed: run {login_command(name)}"
        if health.status != "connected":
            raise ValueError(f"{installer.friendly_error(entry, health)} The old address was put back.")
    except BaseException:
        config.save_spec(before, scope)
        raise
    return f"Updated connector '{name}'. Connected: {len(health.tools)} tool(s) discovered."


def apply_updates(workspace: Path, updates: list[Update], fetch: Fetcher = default_fetcher) -> list[str]:
    """Apply the skill and plugin updates in the list (connectors are never changed this way)."""
    messages = []
    for update in updates:
        try:
            if update.kind == "skill":
                messages.append(apply_skill_update(workspace, update.name, fetch, auto=True))
            elif update.kind == "plugin":
                messages.append(apply_plugin_update(workspace, update.name, auto=True))
        except Exception as e:  # noqa: BLE001 - one failed update must not stop the others
            messages.append(f"Could not update {update.kind} '{update.name}': {e}")
    return messages


# ─── when to check ───────────────────────────────────────────────────────────

def last_checked() -> float:
    state = read_state(STATE_NAME, {})
    value = state.get("last_checked") if isinstance(state, dict) else None
    return float(value) if isinstance(value, (int, float)) else 0.0


def is_due(interval_days: float, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return now - last_checked() >= max(interval_days, 0.0) * SECONDS_PER_DAY


def mark_checked(updates: list[Update]) -> None:
    write_state(STATE_NAME, {"last_checked": time.time(), "found": [u.line() for u in updates]})


def run_if_due(workspace: Path, interval_days: float, auto_update: bool, post: Callable[[str], None],
               fetch: Fetcher = default_fetcher) -> list[Update]:
    """The periodic check: report what is new and, only with auto_update, apply skills and plugins."""
    if not is_due(interval_days):
        return []
    problems = refresh_added(workspace)
    updates = check_updates(workspace, fetch)
    mark_checked(updates)
    for line in problems:
        post(line)
    if not updates:
        return []
    if auto_update:
        for message in apply_updates(workspace, updates, fetch):
            post(message)
    reported = [u for u in updates if not auto_update or u.kind == "connector"]
    if reported:
        post(f"{len(reported)} update(s) available: " + "; ".join(u.line() for u in reported[:3])
             + (" ... see /marketplace updates" if len(reported) > 3 else ""))
    return updates
