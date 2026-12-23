"""Install, disable, enable, update, remove and a failed install that rolls back, for a skill, a plugin and an MCP
server: through the /marketplace command (which the dashboard sends too) and through the side panel's functions.
Everything is local: a folder of skills, a git repository and a small MCP server started for real."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon.commands import marketplace as mk
from axon.commands.marketplace_cmds import handle_marketplace
from axon.commands.plugin_cmds import run_plugin_command
from axon.commands.plugins import load_plugins
from axon.features import browser_library, dash_api
from axon.marketplace import catalog, plugin_tools, skill_tools
from axon.mcp.config import MCPConfig
from axon.skills.manager import SkillManager
from test_marketplace_updates import Catalog, hook_of, skill_source

SERVER = Path(__file__).parent / "e2e" / "fake_mcp_server.py"


@pytest.fixture
def slash(workspace: Path, capsys):
    """Types ``/marketplace ...`` in a session without a terminal, as the dashboard does."""
    agent = SimpleNamespace(settings=SimpleNamespace(workspace=workspace))

    def run(words: str) -> str:
        capsys.readouterr()
        handle_marketplace(agent, words)
        return capsys.readouterr().out
    return run


def panel_state(workspace: Path, tab: str, name: str) -> bool | None:
    """What the side panel shows: True on, False off, None not installed."""
    return next((row["enabled"] for row in browser_library.mine(workspace, tab) if row["name"] == name), None)


def dashboard_shows_installed(workspace: Path, tab: str, entry_id: str) -> bool:
    return next(r["installed"] for r in dash_api.marketplace(tab, entry_id, workspace)["entries"] if r["id"] == entry_id)


# ── skill ───────────────────────────────────────────────────────────────────

def test_skill_through_the_command(slash, workspace: Path, tmp_path: Path) -> None:
    source = skill_source(tmp_path)
    slash(f"add {source.parent}")
    assert "OK: Installed skill 'tidy'" in slash("install tidy") and "tidy" in SkillManager(workspace).skills
    assert dashboard_shows_installed(workspace, "skills", "tidy")
    slash("disable tidy")
    assert "tidy" in SkillManager(workspace).disabled
    slash("enable tidy")
    assert "tidy" in SkillManager(workspace).skills
    (source / "SKILL.md").write_text("---\nname: tidy\ndescription: Tidies more\n---\nTidy more.\n")
    assert "tidy" in slash("updates")
    assert "Updated skill 'tidy'" in slash("update tidy --yes")
    assert SkillManager(workspace).skills["tidy"].description == "Tidies more"
    slash("disable tidy")
    slash("remove tidy")
    assert "tidy" not in skill_tools.installed_skills(workspace)
    slash("install tidy")
    assert "tidy" in SkillManager(workspace).skills                  # not still switched off from before


def test_skill_through_the_side_panel(slash, workspace: Path, tmp_path: Path) -> None:
    slash(f"add {skill_source(tmp_path).parent}")
    call = {"tab": "skills", "id": "tidy"}
    assert browser_library.install(workspace, call)["ok"] and panel_state(workspace, "skills", "tidy") is True
    assert browser_library.toggle(workspace, {**call, "enabled": False})["ok"] and panel_state(workspace, "skills", "tidy") is False
    assert browser_library.toggle(workspace, {**call, "enabled": True})["ok"] and panel_state(workspace, "skills", "tidy") is True
    assert browser_library.remove(workspace, call)["ok"] and panel_state(workspace, "skills", "tidy") is None


def test_a_failed_skill_install_or_update_leaves_what_was_there(slash, workspace: Path, tmp_path: Path, monkeypatch) -> None:
    source = skill_source(tmp_path)
    slash(f"add {source.parent}")
    real = skill_tools.write_origin
    broken = lambda *a, **k: (_ for _ in ()).throw(OSError("disk full"))        # noqa: E731
    monkeypatch.setattr(skill_tools, "write_origin", broken)
    assert "Error" in slash("install tidy") and "tidy" not in skill_tools.installed_skills(workspace)
    assert not (skill_tools.skills_root(workspace, "user") / "tidy").exists()
    monkeypatch.setattr(skill_tools, "write_origin", real)
    slash("install tidy")
    folder = skill_tools.skills_root(workspace, "user") / "tidy"
    before = {p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    (source / "scripts" / "run.sh").write_text("echo 2\n")
    monkeypatch.setattr(skill_tools, "write_origin", broken)
    assert "Error" in slash("update tidy --yes") and "disk full" in slash("install tidy --force --yes")
    assert {p.name: p.read_bytes() for p in folder.rglob("*") if p.is_file()} == before


# ── plugin ──────────────────────────────────────────────────────────────────

@pytest.fixture
def shelf(tmp_path: Path, monkeypatch) -> Catalog:
    return Catalog(tmp_path, monkeypatch)


def test_plugin_through_the_command(slash, shelf: Catalog, workspace: Path) -> None:
    out = slash("install demo-plugin")
    assert "echo v1" in out and "OK: Installed plugin" in out and dashboard_shows_installed(workspace, "plugins", "demo-plugin")
    slash("disable demo-plugin")
    assert load_plugins(workspace)[0].enabled is False
    slash("enable demo-plugin")
    assert load_plugins(workspace)[0].enabled is True
    shelf.release("echo v2")
    assert "demo" in slash("updates") and "Updated plugin 'demo'" in slash("update demo-plugin --yes")
    assert hook_of(workspace) == "echo v2"
    slash("disable demo")
    slash("remove demo-plugin")
    assert load_plugins(workspace) == []
    slash("install demo-plugin")
    assert load_plugins(workspace)[0].enabled is True                # not still switched off from before


def test_plugin_through_the_side_panel(shelf: Catalog, workspace: Path) -> None:
    call = {"tab": "plugins", "id": "demo-plugin"}
    assert browser_library.install(workspace, call)["ok"] and panel_state(workspace, "plugins", "demo") is True
    assert plugin_tools.set_plugin_enabled("demo", workspace, False) and load_plugins(workspace)[0].enabled is False
    assert plugin_tools.set_plugin_enabled("demo", workspace, True) and load_plugins(workspace)[0].enabled is True
    assert browser_library.remove(workspace, call)["ok"] and panel_state(workspace, "plugins", "demo") is None


@pytest.mark.parametrize("scope", ["user", "project", "local"])
def test_both_commands_agree_on_whether_a_plugin_is_on(scope: str, slash, shelf: Catalog, workspace: Path) -> None:
    agent = SimpleNamespace(settings=SimpleNamespace(workspace=workspace))

    def plugin(words: str) -> bool:
        run_plugin_command(agent, words, lambda a: None, lambda a, b: None)
        return load_plugins(workspace)[0].enabled
    slash(f"install demo-plugin --scope {scope}")
    assert load_plugins(workspace)[0].enabled is True
    for off, on in (("disable", "enable"), ("enable", "disable")):
        assert plugin("disable demo") is False
        slash("enable demo")
        assert load_plugins(workspace)[0].enabled is True
        slash("disable demo")
        assert load_plugins(workspace)[0].enabled is False
        assert plugin("enable demo") is True


def test_a_plugin_moved_to_the_project_still_switches(slash, shelf: Catalog, workspace: Path) -> None:
    slash("install demo-plugin")
    slash("scope demo project")
    slash("disable demo")
    assert load_plugins(workspace)[0].enabled is False and load_plugins(workspace)[0].scope == "project"
    slash("enable demo")
    assert load_plugins(workspace)[0].enabled is True


@pytest.mark.parametrize("fails", ["_write_install_record", "content_hash"])
def test_a_failed_plugin_install_leaves_nothing(fails: str, slash, shelf: Catalog, workspace: Path, monkeypatch) -> None:
    owner = plugin_tools if fails == "_write_install_record" else mk
    monkeypatch.setattr(owner, fails, lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert "disk full" in slash("install demo-plugin")
    assert load_plugins(workspace) == [] and not (mk.install_root(workspace, "user") / "demo").exists()
    settings = Path(mk.pl.scope_settings_file(workspace, "user"))
    assert not settings.exists() or "demo" not in settings.read_text()


def test_a_failed_dependency_takes_the_plugin_and_its_other_dependencies_with_it(workspace: Path, tmp_path: Path) -> None:
    market = tmp_path / "market"
    for name, deps in (("top", ["base", "ghost"]), ("base", [])):
        folder = market / "plugins" / name
        (folder / "commands").mkdir(parents=True)
        (folder / "plugin.json").write_text(json.dumps({"name": name, "version": "1", "dependencies": deps}))
    (market / ".claude-plugin").mkdir()
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "mine", "owner": {"name": "me"}, "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in ("top", "base")]}))
    mk.add_marketplace(str(market))
    with pytest.raises(mk.MarketplaceError, match="ghost"):
        mk.install("top@mine", workspace, "project")
    assert load_plugins(workspace) == [] and not mk.pl.scope_settings_file(workspace, "project").exists()


# ── MCP server ──────────────────────────────────────────────────────────────

@pytest.fixture
def connector(tmp_path: Path, monkeypatch):
    """A one-connector catalog; ``publish(name)`` changes the program it starts."""
    if os.name == "nt":
        pytest.skip("starts the server through a shell script")

    def program(name: str, works: bool = True) -> str:
        path = tmp_path / name
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{SERVER}"\n' if works else "#!/bin/sh\nexit 3\n")
        path.chmod(0o755)
        return str(path)

    def publish(name: str, works: bool = True) -> None:
        entry = catalog.Connector(id="echo", name="Echo", publisher="Test", description="Echo server", category="Test",
                                  transport="stdio", auth="none", docs_url="https://example.com",
                                  command=program(name, works), env_vars=[catalog.EnvVar("ECHO_API_KEY", required=False)])
        monkeypatch.setattr(catalog, "load_connectors", lambda data_dir=None: [entry])
    publish("server-1")
    return publish


def command_of(workspace: Path) -> str:
    return Path(MCPConfig(workspace).get_spec("echo").command).name


def test_mcp_server_through_the_command(slash, connector, workspace: Path) -> None:
    out = slash("install echo")
    assert "Connected:" in out and dashboard_shows_installed(workspace, "connectors", "echo")
    slash("disable echo")
    assert MCPConfig(workspace).get_spec("echo").disabled
    slash("enable echo")
    assert not MCPConfig(workspace).get_spec("echo").disabled
    connector("server-2")
    assert "echo" in slash("updates") and command_of(workspace) == "server-1"
    assert "Not applied" in slash("update echo") and command_of(workspace) == "server-1"
    assert "Updated connector 'echo'. Connected:" in slash("update echo --yes") and command_of(workspace) == "server-2"
    connector("server-3", works=False)
    assert "old address was put back" in slash("update echo --yes") and command_of(workspace) == "server-2"
    slash("remove echo")
    assert MCPConfig(workspace).get_spec("echo") is None


def test_mcp_server_through_the_side_panel(connector, workspace: Path) -> None:
    call = {"tab": "connectors", "id": "echo"}
    assert browser_library.install(workspace, call)["ok"] and panel_state(workspace, "connectors", "echo") is True
    assert browser_library.toggle(workspace, {**call, "enabled": False})["ok"] and panel_state(workspace, "connectors", "echo") is False
    assert browser_library.toggle(workspace, {**call, "enabled": True})["ok"] and panel_state(workspace, "connectors", "echo") is True
    assert browser_library.remove(workspace, call)["ok"] and panel_state(workspace, "connectors", "echo") is None


def test_a_failed_mcp_install_leaves_nothing(connector, workspace: Path, monkeypatch) -> None:
    monkeypatch.delenv("ECHO_API_KEY", raising=False)
    connector("server-1", works=False)
    done = browser_library.install(workspace, {"tab": "connectors", "id": "echo", "env": {"ECHO_API_KEY": "typed"}})
    from axon.providers.keystore import user_env_path
    assert done["ok"] is False and panel_state(workspace, "connectors", "echo") is None
    assert "ECHO_API_KEY" not in os.environ and not user_env_path().exists()
