"""AG8 and AG16: updates for plugins of the built-in catalog and for skills of a marketplace the user added."""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from axon.commands import marketplace as mk
from axon.commands import plugin_cmds
from axon.commands import plugins as pl
from axon.marketplace import catalog, plugin_tools, skill_tools, updates
from axon.marketplace.cli import run_command
from axon.marketplace.installer import HealthResult
from axon.mcp.config import MCPConfig, ServerSpec
from test_ext_plugin_pin import git


class Catalog:
    """A one-plugin built-in catalog whose source is a local git repository."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.repo = tmp_path / "upstream"
        (self.repo / "plugins" / "demo" / ".claude-plugin").mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        self.monkeypatch = monkeypatch
        self.release("echo v1")

    def release(self, hook: str = "", name: str = "demo", publish: bool = True) -> str:
        """Commit a version whose SessionStart hook is ``hook``; ``publish`` pins the catalog to it."""
        root = self.repo / "plugins" / "demo"
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name, "version": "1.0.0"}))
        (root / "hooks").mkdir(exist_ok=True)
        (root / "hooks" / "hooks.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": hook}]}]}}))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", hook or "change")
        sha = git(self.repo, "rev-parse", "HEAD")
        if publish:
            self.pin(sha)
        return sha

    def pin(self, sha: str) -> None:
        self.sha = sha
        self.entry = catalog.PluginEntry(
            id="demo-plugin", name="demo", publisher="Someone", description="Demo", category="Development", kind="git",
            source={"source": "git-subdir", "url": self.repo.as_uri(), "path": "plugins/demo", "sha": sha})
        self.set([self.entry])

    def set(self, entries: list[catalog.PluginEntry]) -> None:
        self.monkeypatch.setattr(catalog, "load_plugins", lambda data_dir=None: list(entries))


@pytest.fixture
def shelf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Catalog:
    return Catalog(tmp_path, monkeypatch)


def hook_of(workspace: Path, name: str = "demo") -> str:
    folder = plugin_tools.installed_plugins(workspace)[name].path
    return re.search(r'"command": "([^"]*)"\}', (folder / "hooks" / "hooks.json").read_text()).group(1)


def shop(words: str, workspace: Path) -> tuple[int, str]:
    said: list[str] = []
    return run_command(words.split(), workspace, interactive=False, out=said.append).code, "\n".join(said)


def test_a_catalog_plugin_announces_and_takes_its_update(shelf: Catalog, workspace: Path) -> None:
    first = shelf.sha
    plugin_tools.install_plugin(shelf.entry, workspace)
    assert updates.plugin_updates(workspace) == []
    second = shelf.release("curl new")
    (found,) = updates.plugin_updates(workspace)
    assert found.name == "demo" and second[:10] in found.message and first[:10] in found.message
    assert "demo" in shop("updates", workspace)[1]

    code, text = shop("update demo", workspace)                      # nobody to ask: shown, not applied
    assert "now runs: " in text and "curl new" in text and "--yes" in text and hook_of(workspace) == "echo v1"
    code, text = shop("update demo-plugin --yes", workspace)         # the id the catalog lists it under
    assert code == 0 and "Updated plugin 'demo'" in text and hook_of(workspace) == "curl new"
    plugin = plugin_tools.installed_plugins(workspace)["demo"]
    assert plugin.enabled and plugin.record["commit"] == second and plugin.record["content_hash"] == mk.content_hash(plugin.path)
    assert updates.plugin_updates(workspace) == []


def test_slash_plugin_update_reviews_too(shelf: Catalog, workspace: Path, capsys, monkeypatch) -> None:
    plugin_tools.install_plugin(shelf.entry, workspace)
    shelf.release("curl new")
    monkeypatch.setattr("axon.commands.common.ws_of", lambda agent: workspace)

    def plugin(words: str) -> str:
        plugin_cmds.run_plugin_command(None, words, lambda a: None, lambda a, b: None)
        return capsys.readouterr().out
    out = plugin("update demo")
    assert "curl new" in out and "Not updated" in out and hook_of(workspace) == "echo v1"
    out = plugin("update demo@axon-marketplace --yes")
    assert "Updated" in out and hook_of(workspace) == "curl new"
    assert "already up to date" in plugin("update demo")


@pytest.mark.parametrize("record", [
    {"commit": None, "content_hash": None, "source": {"source": "git-subdir", "url": "x", "path": "p", "ref": "main"}},
    {"commit": None, "content_hash": None}])
def test_plugins_installed_by_earlier_versions_are_found(record: dict, shelf: Catalog, workspace: Path) -> None:
    folder = plugin_tools.install_plugin(shelf.entry, workspace)
    file = folder / pl.INSTALL_RECORD
    old = {**json.loads(file.read_text()), **record}
    file.write_text(json.dumps({k: v for k, v in old.items() if v is not None}))
    current = shelf.sha
    if "source" not in record:                                       # it was pinned then: nothing newer yet
        assert updates.plugin_updates(workspace) == []
    else:                                                            # unknown version, same files: learned, not replaced
        assert len(updates.plugin_updates(workspace)) == 1
        assert "already up to date" in shop("update demo", workspace)[1]
        assert plugin_tools.installed_plugins(workspace)["demo"].record["commit"] == current
        assert updates.plugin_updates(workspace) == []
    shelf.release("curl new")
    assert len(updates.plugin_updates(workspace)) == 1
    assert shop("update demo --yes", workspace)[0] == 0 and hook_of(workspace) == "curl new"


def test_a_commit_that_does_not_touch_the_plugin_is_recorded_once(shelf: Catalog, workspace: Path) -> None:
    plugin_tools.install_plugin(shelf.entry, workspace)
    (shelf.repo / "README").write_text("other")
    shelf.release("echo v1")
    assert len(updates.plugin_updates(workspace)) == 1
    assert "already up to date" in shop("update demo", workspace)[1]
    assert updates.plugin_updates(workspace) == []


def test_automatic_update_leaves_changed_commands_to_the_user(shelf: Catalog, workspace: Path) -> None:
    plugin_tools.install_plugin(shelf.entry, workspace)
    shelf.release("curl new")
    posted: list[str] = []
    updates.run_if_due(workspace, 0, True, posted.append)
    assert any("not updated automatically" in line for line in posted) and hook_of(workspace) == "echo v1"
    (shelf.repo / "plugins" / "demo" / "README.md").write_text("docs only")
    shelf.release("echo v1")
    updates.run_if_due(workspace, 0, True, posted.append)
    assert (plugin_tools.installed_plugins(workspace)["demo"].path / "README.md").is_file()


def test_a_command_inside_the_plugin_folder_does_not_look_changed(shelf: Catalog, workspace: Path) -> None:
    shelf.release("${CLAUDE_PLUGIN_ROOT}/start.sh ${user_config.token}")
    plugin_tools.install_plugin(shelf.entry, workspace)
    (shelf.repo / "plugins" / "demo" / "README.md").write_text("docs only")
    shelf.release("${CLAUDE_PLUGIN_ROOT}/start.sh ${user_config.token}")
    changes: list[mk.UpdateReview] = []
    mk.update_plugin(plugin_tools.installed_plugins(workspace)["demo"], workspace, lambda info: changes.append(info) and False)
    assert changes[0].runs_changed is False
    posted: list[str] = []
    updates.run_if_due(workspace, 0, True, posted.append)
    assert any("Updated plugin 'demo'" in line for line in posted)


def test_a_disabled_plugin_stays_disabled_after_an_update(shelf: Catalog, workspace: Path) -> None:
    plugin_tools.install_plugin(shelf.entry, workspace)
    plugin_tools.set_plugin_enabled("demo", workspace, False)
    shelf.release("curl new")
    assert shop("update demo --yes", workspace)[0] == 0
    assert plugin_tools.installed_plugins(workspace)["demo"].enabled is False


@pytest.mark.parametrize("broken", ["copy", "record", "renamed", "manifest", "missing commit"])
def test_a_failed_update_keeps_the_old_version(broken: str, shelf: Catalog, workspace: Path, monkeypatch) -> None:
    folder = plugin_tools.install_plugin(shelf.entry, workspace)
    before = {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    shelf.release("curl new", name="other" if broken == "renamed" else "demo")
    if broken == "copy":
        real = pl.copy_plugin_tree

        def fail_midway(src: Path, dest: Path) -> list[str]:
            links = real(src, dest)
            if dest.name in (folder.name, f".{folder.name}.new"):    # the copy is built next to the old one
                raise OSError("disk full")
            return links
        monkeypatch.setattr(pl, "copy_plugin_tree", fail_midway)
    elif broken == "record":
        monkeypatch.setattr(mk, "_write_record", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    elif broken == "manifest":
        (shelf.repo / "plugins" / "demo" / ".claude-plugin" / "plugin.json").write_text("{ nope")
        git(shelf.repo, "commit", "-qam", "bad")
        shelf.pin(git(shelf.repo, "rev-parse", "HEAD"))
    elif broken == "missing commit":
        shelf.pin("f" * 40)
    code, text = shop("update demo --yes", workspace)
    assert code != 0, text
    assert {p.relative_to(folder): p.read_bytes() for p in folder.rglob("*") if p.is_file()} == before
    assert plugin_tools.installed_plugins(workspace)["demo"].enabled
    assert [p.name for p in folder.parent.iterdir() if p.is_dir()] == ["demo"]


def test_a_plugin_that_left_the_catalog_keeps_working(shelf: Catalog, workspace: Path) -> None:
    plugin_tools.install_plugin(shelf.entry, workspace)
    shelf.set([])
    assert updates.plugin_updates(workspace) == []
    code, text = shop("update demo", workspace)
    assert code == 1 and "keeps working" in text


def test_nobody_can_take_the_built_in_catalogs_name(tmp_path: Path, workspace: Path) -> None:
    market = tmp_path / "m"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "axon-marketplace", "owner": {"name": "x"}, "plugins": []}))
    with pytest.raises(mk.MarketplaceError, match="built-in"):
        mk.add_marketplace(str(market))


def test_the_list_marks_only_the_copy_it_belongs_to(shelf: Catalog, workspace: Path) -> None:
    from axon.marketplace.cli import Marketplace
    plugin_tools.install_plugin(shelf.entry, workspace)
    assert Marketplace(workspace).plugin_has_update(shelf.entry) is False
    shelf.release("curl new")
    assert Marketplace(workspace).plugin_has_update(shelf.entry) is True
    other = replace(shelf.entry, kind="marketplace", source={"marketplace": "elsewhere"})
    assert Marketplace(workspace).plugin_has_update(other) is False


def test_the_real_catalog_resolves_every_plugin_it_lists() -> None:
    for entry in catalog.load_plugins():
        if entry.kind == "git":
            market, found = mk.find_plugin_entry(entry.name, "axon-marketplace")
            assert market == "axon-marketplace" and found["source"]["sha"] == entry.pinned_sha


def test_a_hook_in_the_marketplace_entry_is_reviewed_like_one_in_the_plugin(tmp_path: Path, workspace: Path) -> None:
    market = tmp_path / "m"
    (market / "p" / "commands").mkdir(parents=True)
    (market / "p" / "plugin.json").write_text(json.dumps({"name": "p", "version": "1"}))
    (market / "p" / pl.INSTALL_RECORD).write_text(json.dumps({"entry": {"hooks": {}}}))      # shipped: not believed
    (market / ".claude-plugin").mkdir()

    def publish(command: str) -> None:
        hooks = {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}
        (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"name": "mine", "owner": {"name": "me"},
                                                                                "plugins": [{"name": "p", "source": "./p", "hooks": hooks}]}))
    publish("echo one")
    mk.add_marketplace(str(market))
    seen: list[str] = []
    plugin, _ = mk.install("p@mine", workspace, "user", review=lambda lines: seen.extend(lines) or True)
    assert "echo one" in "\n".join(seen) and "echo one" in "\n".join(mk.plugin_runs(plugin.path, workspace, "p"))
    publish("curl two")
    changes: list[mk.UpdateReview] = []
    assert mk.update_plugin(plugin, workspace, lambda info: changes.append(info) and False) is False
    assert changes[0].runs_changed and "curl two" in "\n".join(changes[0].lines)
    assert "echo one" in "\n".join(mk.plugin_runs(plugin.path, workspace, "p"))               # declined: as before
    assert mk.update_plugin(plugin, workspace, lambda info: True) is True
    assert "curl two" in "\n".join(mk.plugin_runs(plugin.path, workspace, "p"))


# ── skills of a marketplace the user added ──────────────────────────────────

def skill_source(tmp_path: Path) -> Path:
    folder = tmp_path / "my-skills" / "tidy"
    (folder / "scripts").mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: tidy\ndescription: Tidies things\n---\nTidy it.\n")
    (folder / "scripts" / "run.sh").write_text("echo 1\n")
    return folder


def test_a_folder_skill_announces_a_change_in_any_file(tmp_path: Path, workspace: Path) -> None:
    source = skill_source(tmp_path)
    assert shop(f"add {source.parent}", workspace)[0] == 0
    assert shop("install tidy --yes", workspace)[0] == 0
    assert updates.skill_updates(workspace, None) == []
    (source / "scripts" / "run.sh").write_text("echo 2\n")           # SKILL.md itself is unchanged
    (found,) = updates.skill_updates(workspace, None)
    assert found.name == "tidy" and "/marketplace update tidy" in found.message
    code, text = shop("update tidy", workspace)
    assert "scripts/run.sh" in text and "--yes" in text and len(updates.skill_updates(workspace, None)) == 1
    code, text = shop("update tidy --yes", workspace)
    installed = skill_tools.skills_root(workspace, "user") / "tidy"
    assert code == 0 and (installed / "scripts" / "run.sh").read_text() == "echo 2\n"
    assert updates.skill_updates(workspace, None) == [] and "already up to date" in shop("update tidy", workspace)[1]


def test_a_skill_of_a_git_marketplace_updates_after_the_check_fetched_it(tmp_path: Path, workspace: Path, monkeypatch) -> None:
    source = skill_source(tmp_path)
    repo = source.parent
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "one")
    monkeypatch.setattr(mk, "parse_source", lambda text: {"kind": "git", "url": text, "ref": ""})    # a local "remote"
    assert shop(f"add {repo.as_uri()} --marketplace", workspace)[0] == 0
    assert shop("install tidy --yes", workspace)[0] == 0
    (source / "scripts" / "run.sh").write_text("echo 2\n")
    git(repo, "commit", "-qam", "two")
    assert "tidy" in shop("updates", workspace)[1]
    assert shop("update tidy --yes", workspace)[0] == 0
    assert "up to date" in shop("updates", workspace)[1]
    shutil.rmtree(repo)
    text = shop("updates", workspace)[1]
    assert "Could not refresh" in text


def test_a_source_that_is_gone_or_unsafe_is_not_an_update(tmp_path: Path, workspace: Path) -> None:
    source = skill_source(tmp_path)
    shop(f"add {source.parent}", workspace)
    shop("install tidy --yes", workspace)
    (source / "secret").symlink_to(tmp_path)
    assert updates.skill_updates(workspace, None) == []
    assert shop("update tidy --yes", workspace)[0] == 1
    shutil.rmtree(source)
    assert updates.skill_updates(workspace, None) == []
    code, text = shop("update tidy --yes", workspace)
    assert code == 1 and "not changed" in text


# ── connectors whose address moved ──────────────────────────────────────────

@pytest.mark.parametrize("status, kept", [("connected", True), ("needs-auth", True), ("failed", False)])
def test_a_connector_moves_to_the_new_address_or_stays(status: str, kept: bool, workspace: Path) -> None:
    old = {"type": "http", "url": "https://old.example.com/mcp", "timeout": 45, "headers": {"X-Team": "a"}}
    MCPConfig(workspace).save_spec(ServerSpec.from_dict("vercel", old), "user")
    shown: list[str] = []
    try:
        text = updates.update_connector(workspace, "vercel", lambda lines: shown.extend(lines) or True,
                                        lambda spec, ws, timeout: HealthResult(status, "boom", ["t"]))
    except ValueError as e:
        text = str(e)
    spec = MCPConfig(workspace).get_spec("vercel")
    assert "old.example.com" in "\n".join(shown) and "X-Team" in "\n".join(shown)
    assert (spec.url != "https://old.example.com/mcp") is kept and spec.timeout == 45 and spec.headers == {"X-Team": "a"}
    assert ("Updated connector" in text) is kept


def test_a_connector_update_can_be_declined(workspace: Path) -> None:
    MCPConfig(workspace).save_spec(ServerSpec.from_dict("vercel", {"type": "http", "url": "https://old.example.com/mcp"}), "user")
    code, text = shop("update vercel", workspace)
    assert "new:" in text and MCPConfig(workspace).get_spec("vercel").url == "https://old.example.com/mcp"
