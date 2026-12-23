"""SEC-13: a plugin or skill with a link that leaves its own folder is refused; links that stay are listed."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from axon.commands import marketplace as mk
from axon.commands import plugin_cmds
from axon.commands import plugins as pl
from axon.marketplace import catalog, plugin_tools
from axon.marketplace.cli import run_command
from axon.marketplace.sources import bundle_from_folder
from axon.skills.bundle import BundleError
from test_ext_plugin_pin import git

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")


def make_plugin(folder: Path, name: str = "demo", hook: str = "") -> Path:
    (folder / ".claude-plugin").mkdir(parents=True)
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name, "version": "1.0.0"}))
    (folder / "commands").mkdir()
    (folder / "commands" / "hello.md").write_text("Hello\n")
    if hook:
        (folder / "hooks").mkdir()
        (folder / "hooks" / "hooks.json").write_text(json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": hook}]}]}}))
    return folder


def as_repo(folder: Path) -> str:
    git(folder, "init", "-q", "-b", "main")
    git(folder, "add", ".")
    git(folder, "commit", "-q", "-m", "one")
    return git(folder, "rev-parse", "HEAD")


@pytest.fixture
def secret(tmp_path: Path) -> Path:
    d = tmp_path / "private"
    d.mkdir()
    (d / "id_rsa").write_text("PRIVATE")
    return d


OUTSIDE = {
    "a file": lambda root, secret: (root / "commands" / "key.md").symlink_to(secret / "id_rsa"),
    "a folder": lambda root, secret: (root / "skills").symlink_to(secret),
    "a relative link": lambda root, secret: (root / "commands" / "up.md").symlink_to("../../private/id_rsa"),
    "a missing target": lambda root, secret: (root / "later.md").symlink_to("/nowhere/at/all"),
}


@pytest.mark.parametrize("add", OUTSIDE.values(), ids=OUTSIDE.keys())
def test_every_way_in_refuses_a_link_that_leaves(add, workspace: Path, tmp_path: Path, secret: Path, monkeypatch) -> None:
    src = make_plugin(tmp_path / "src")
    add(src, secret)
    with pytest.raises(ValueError, match="outside the plugin folder"):                       # /plugin install <folder>
        pl.install_plugin(str(src), tmp_path / "home-plugins")

    market = tmp_path / "market"
    make_plugin(market / "plugins" / "demo")
    add(market / "plugins" / "demo", secret)
    (market / "private").symlink_to(secret)
    (market / "plugins" / "private").symlink_to(secret)
    (market / ".claude-plugin").mkdir()
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "mine", "owner": {"name": "me"}, "plugins": [{"name": "demo", "source": "./plugins/demo"}]}))
    mk.add_marketplace(str(market))
    with pytest.raises(mk.MarketplaceError, match="outside the plugin folder"):              # an added marketplace
        mk.install("demo@mine", workspace, "user")

    entry = next(p for p in catalog.load_plugins() if p.kind == "git")
    monkeypatch.setattr(plugin_tools, "_fetch", lambda e, work: src)
    with pytest.raises(plugin_tools.PluginInstallError, match="outside the plugin folder"):  # the built-in catalog
        plugin_tools.install_plugin(entry, workspace)
    assert pl.load_plugins(workspace) == [] and not list(tmp_path.glob("home-plugins/*"))


def test_a_link_to_the_git_folder_or_to_itself_is_refused(tmp_path: Path) -> None:
    src = make_plugin(tmp_path / "src")
    as_repo(src)
    (src / "conf").symlink_to(".git/config")
    with pytest.raises(ValueError, match="outside the plugin folder"):
        pl.plugin_links(src)
    (src / "conf").unlink()
    (src / "loop").symlink_to(".")
    with pytest.raises(ValueError, match="loop"):
        pl.plugin_links(src)
    (src / "loop").unlink()
    (src / "self").symlink_to("self")
    with pytest.raises(ValueError):
        pl.plugin_links(src)


def test_links_that_stay_inside_are_listed_and_copied(workspace: Path, tmp_path: Path) -> None:
    src = make_plugin(tmp_path / "src")
    (src / "AGENTS.md").write_text("rules")
    (src / "CLAUDE.md").symlink_to("AGENTS.md")
    (src / "other").symlink_to("commands")
    seen: list[str] = []
    plugin = pl.install_plugin(str(src), tmp_path / "root", lambda lines: seen.extend(lines) or True, workspace)
    text = "\n".join(seen)
    assert "CLAUDE.md -> AGENTS.md" in text and "other -> commands" in text
    assert not (plugin.path / "CLAUDE.md").is_symlink() and (plugin.path / "CLAUDE.md").read_text() == "rules"
    assert (plugin.path / "other" / "hello.md").read_text() == "Hello\n"


def test_an_added_marketplace_lists_links_and_a_repeat_update_finds_nothing(workspace: Path, tmp_path: Path) -> None:
    repo = make_plugin(tmp_path / "repo")
    (repo / "CLAUDE.md").symlink_to("commands/hello.md")
    sha = as_repo(repo)
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "mine", "owner": {"name": "me"},
         "plugins": [{"name": "demo", "source": {"source": "url", "url": repo.as_uri()}}]}))
    mk.add_marketplace(str(market))
    seen: list[str] = []
    plugin, _ = mk.install("demo@mine", workspace, "user", review=lambda lines: seen.extend(lines) or True)
    assert "CLAUDE.md -> commands/hello.md" in "\n".join(seen) and plugin.record["commit"] == sha
    assert mk.update_plugin(plugin, workspace) is False


def test_plugin_install_from_git_shows_and_records_the_commit(workspace: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    repo = make_plugin(tmp_path / "demo", hook="echo hi")
    sha = as_repo(repo)
    real = mk.git_clone
    monkeypatch.setattr(mk, "git_clone", lambda url, dest, ref="", want="": real(repo.as_uri(), dest, ref, want))
    agent = type("A", (), {"settings": type("S", (), {"workspace": workspace})()})()
    monkeypatch.setattr("axon.commands.common.ws_of", lambda a: workspace)
    plugin_cmds.run_plugin_command(agent, "install https://someone:token@github.com/me/demo.git", lambda a: None, lambda a, b: None)
    out = capsys.readouterr().out
    assert "echo hi" in out and out.index("echo hi") < out.index("Installed") and sha in out
    plugin = next(p for p in pl.load_plugins(workspace) if p.name == "demo")
    assert plugin.record["commit"] == sha and plugin.record["source"] == "https://github.com/me/demo.git"
    assert plugin.record["content_hash"] == mk.content_hash(plugin.path) and not (plugin.path / ".git").exists()


def test_plugin_install_says_no_to_the_review(workspace: Path, tmp_path: Path) -> None:
    src = make_plugin(tmp_path / "src", hook="echo hi")
    with pytest.raises(pl.InstallCancelled):
        pl.install_plugin(str(src), tmp_path / "root", lambda lines: False, workspace)
    assert list((tmp_path / "root").iterdir()) == []


# ── skills ──────────────────────────────────────────────────────────────────

def make_skill(folder: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: tidy\ndescription: Tidies things\n---\nTidy it.\n")
    return folder


def test_a_skill_with_a_folder_link_that_leaves_is_refused(tmp_path: Path, secret: Path) -> None:
    skill = make_skill(tmp_path / "skills" / "tidy")
    (skill / "refs").symlink_to(secret)
    with pytest.raises(BundleError, match="outside the skill folder"):
        bundle_from_folder(skill)


def test_a_skill_lists_the_links_it_leaves_out(tmp_path: Path) -> None:
    skill = make_skill(tmp_path / "skills" / "tidy")
    (skill / "docs").mkdir()
    (skill / "docs" / "a.md").write_text("a")
    (skill / "refs").symlink_to("docs")
    (skill / "gone").symlink_to("not-there")
    bundle = bundle_from_folder(skill)
    assert sorted(bundle.skipped) == ["gone", "refs"] and set(bundle.files) == {"SKILL.md", "docs/a.md"}


def test_a_linked_skills_folder_of_a_marketplace_is_not_read(workspace: Path, tmp_path: Path) -> None:
    make_skill(tmp_path / "elsewhere" / "tidy")
    market = tmp_path / "market"
    market.mkdir()
    (market / "skills").symlink_to(tmp_path / "elsewhere")
    assert mk.find_skill_dirs(market) == []


def test_the_terminal_lists_the_links_of_a_skill(workspace: Path, tmp_path: Path) -> None:
    source = tmp_path / "my-skills"
    skill = make_skill(source / "tidy")
    (skill / "refs").symlink_to("SKILL.md")
    said: list[str] = []
    assert run_command(["add", str(source)], workspace, interactive=False, out=said.append).code == 0
    assert run_command(["install", "tidy"], workspace, interactive=False, out=said.append).code == 0
    assert "refs" in "\n".join(said)
