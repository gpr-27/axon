"""
Plugins for the marketplace: scaffold a new plugin, install one from a git repository, list, remove.

Installing reuses the plugin folder layout and the ``.axon-install.json`` record that
``axon.commands.marketplace`` writes, so ``/plugin`` sees these plugins like any other.
"""
from __future__ import annotations

import json
from axon.platform import rmtree as _rmtree
import tempfile
import time
from pathlib import Path

from axon.commands import marketplace as plugin_market
from axon.commands import plugins as plugin_core
from axon.marketplace.catalog import PluginEntry

MARKETPLACE_NAME = plugin_market.BUILTIN_MARKETPLACE


class PluginInstallError(RuntimeError):
    """Raised when a plugin cannot be installed."""


def create_new_plugin(name: str, workspace: Path, scope: str = "user") -> Path:
    """Scaffold a plugin folder (manifest, example command, skills folder) and validate it."""
    root = plugin_market.install_root(workspace, "user" if scope == "user" else "project")
    root.mkdir(parents=True, exist_ok=True)
    folder = plugin_core.create_plugin(name, root)
    errors, _warnings = plugin_core.validate_plugin_dir(folder)
    if errors:
        raise ValueError("The plugin was written but failed validation: " + "; ".join(errors))
    return folder


def install_plugin(entry: PluginEntry, workspace: Path, scope: str = "user", review=None) -> Path:
    """Fetch the plugin from its git source, copy it into the plugins folder and enable it.
    ``review(lines) -> bool`` sees what the plugin would run (hooks, MCP commands) before it is copied in."""
    root = plugin_market.install_root(workspace, "user" if scope == "user" else "project")
    if not plugin_core.valid_plugin_name(entry.name):
        raise PluginInstallError(f"not a plugin name: {entry.name!r}")
    destination = root / entry.name
    if destination.exists():
        raise PluginInstallError(f"Plugin '{entry.name}' is already installed at {destination}")
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="axon-mkt-plugin-"))
    try:
        source_dir = _fetch(entry, work)
        links = _check_safe(source_dir) or plugin_market.read_links(work)
        commit = plugin_market.read_commit(work)
        lines = plugin_market.install_review_lines(entry.id, plugin_market.plugin_runs(source_dir, workspace, entry.name, {}),
                                                   commit, links)
        if review is not None and not review(lines):
            raise PluginInstallError("installation cancelled; nothing was installed")
        with plugin_market.undo_on_failure(workspace, scope, destination):
            plugin_market._copy_plugin(source_dir, destination,
                                       lambda stage: _write_install_record(entry, stage, scope, commit))
            plugin = plugin_market.installed_at(destination, entry.name, workspace)
            if plugin is None:
                raise PluginInstallError(f"'{entry.name}' could not be loaded after it was copied; nothing was installed")
            plugin_core.set_enabled_in_settings(workspace, f"{plugin.name}@{MARKETPLACE_NAME}", True, scope)
            plugin_core.forget_disabled(plugin.name)
    except (plugin_market.MarketplaceError, ValueError, OSError) as e:      # e.g. settings.json cannot be updated
        raise PluginInstallError(str(e)) from e
    finally:
        _rmtree(work, ignore_errors=True)
    return destination


def _fetch(entry: PluginEntry, work: Path) -> Path:
    plugin_entry = {"name": entry.name, "source": entry.source}
    try:
        return plugin_market.materialize(MARKETPLACE_NAME, plugin_entry, work)
    except plugin_market.MarketplaceError as e:
        raise PluginInstallError(str(e)) from e


def _check_safe(source_dir: Path) -> list[str]:
    """The plugin's links; raises when its manifest is unreadable or something in it leaves its folder."""
    try:
        return plugin_core.check_plugin_folder(source_dir)
    except ValueError as e:
        raise PluginInstallError(f"Plugin rejected: {e}") from e


def _write_install_record(entry: PluginEntry, destination: Path, scope: str, commit: str = "") -> None:
    manifest_file = plugin_core._manifest_path(destination)
    manifest = (plugin_core._read_json_dict(manifest_file) if manifest_file else {}) or {}
    record = {"name": entry.name, "marketplace": MARKETPLACE_NAME, "scope": scope, "version": str(manifest.get("version") or ""),
              "source": entry.source, "installed_at": int(time.time()), "commit": commit,
              "content_hash": plugin_market.content_hash(destination)}
    text = json.dumps(record, indent=2) + "\n"
    (destination / plugin_core.INSTALL_RECORD).write_text(text, encoding="utf-8")


def installed_plugins(workspace: Path) -> dict[str, plugin_core.Plugin]:
    """All installed plugins by name."""
    return {plugin.name: plugin for plugin in plugin_core.load_plugins(workspace)}


def find_installed(ref: str, workspace: Path) -> plugin_core.Plugin | None:
    """An installed plugin by name, by ``name@marketplace``, or by its catalog id (``slack-plugin`` for the plugin
    ``slack``, whose id would clash with the connector)."""
    plugins = installed_plugins(workspace)
    if ref in plugins:
        return plugins[ref]
    ids = {p.id: p for p in plugins.values()}
    ids.update({f"{p.name}-plugin": p for p in plugins.values() if p.marketplace == MARKETPLACE_NAME})
    return ids.get(ref)


def remove_plugin(name: str, workspace: Path) -> bool:
    plugin = find_installed(name, workspace)
    if plugin is None:
        return False
    plugin_market.uninstall(plugin, workspace)
    return True


def set_plugin_enabled(name: str, workspace: Path, enabled: bool) -> bool:
    plugin = find_installed(name, workspace)
    if plugin is None:
        return False
    plugin_core.switch_plugin(plugin, enabled, workspace)
    return True
