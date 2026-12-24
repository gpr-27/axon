"""SEC-13: size limits, plain names, all-or-nothing installs, safe git, and updates that ask again."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from axon.commands import marketplace as mk
from axon.commands import plugins as pl
from test_ext_plugin_pin import git

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses pipes and POSIX hooks")


def plugin(folder: Path, name: str = "demo") -> Path:
    (folder / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name, "version": "1.0.0"}))
    (folder / "commands").mkdir(exist_ok=True)
    (folder / "commands" / "hello.md").write_text("Hello\n")
    return folder


def market(root: Path, entry_name: str, source: str = "./plugins/demo", deps: list[str] | None = None) -> None:
    plugin(root / "plugins" / "demo")
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    entry: dict = {"name": entry_name, "source": source}
    if deps:
        (root / "plugins" / "demo" / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "demo", "version": "1.0.0", "dependencies": deps}))
    (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "mine", "owner": {"name": "me"}, "plugins": [entry]}))
    mk.add_marketplace(str(root))


@pytest.mark.parametrize("limit", ["MAX_COPIED_BYTES", "MAX_COPIED_FILE_BYTES", "MAX_COPIED_FILES"])
def test_a_plugin_over_a_limit_is_refused(limit: str, tmp_path: Path, monkeypatch) -> None:
    src = plugin(tmp_path / "src")
    (src / "big.bin").write_bytes(b"x" * 500)
    monkeypatch.setattr(pl, limit, 2 if limit == "MAX_COPIED_FILES" else 100, raising=False)
    with pytest.raises(ValueError, match="Plugin rejected"):
        pl.install_plugin(str(src), tmp_path / "out")
    assert not list((tmp_path / "out").iterdir())


def test_a_pipe_is_refused(tmp_path: Path) -> None:
    src = plugin(tmp_path / "src")
    os.mkfifo(src / "pipe")
    with pytest.raises(ValueError, match="not an ordinary file"):
        pl.check_plugin_folder(src)


@pytest.mark.parametrize("bad", ["../escaped", "a/b", "..", ".hidden", "cache"])
def test_a_marketplace_entry_cannot_name_its_way_out(bad: str, workspace: Path, tmp_path: Path) -> None:
    """Adding a marketplace checks its names; a later change of the listing is not checked again."""
    root = tmp_path / "market"
    market(root, "demo")
    listing = root / ".claude-plugin" / "marketplace.json"
    listing.write_text(listing.read_text().replace('"name": "demo"', f'"name": {json.dumps(bad)}'))
    with pytest.raises(mk.MarketplaceError, match="not a plugin name"):
        mk.install(f"{bad}@mine", workspace, "project", review=None)
    assert not (workspace / ".axon" / "escaped").exists()


def test_a_dependency_cannot_name_its_way_out(workspace: Path, tmp_path: Path) -> None:
    market(tmp_path / "market", "demo", deps=["../escaped@mine"])
    with pytest.raises(mk.MarketplaceError, match="not a plugin name"):
        mk.install("demo@mine", workspace, "project", review=None)
    assert not (workspace / ".axon" / "plugins" / "demo").exists()


def test_a_killed_install_leaves_no_plugin(tmp_path: Path, monkeypatch) -> None:
    """Nothing appears under the plugin's name until the copy is complete."""
    src = plugin(tmp_path / "src")
    out = tmp_path / "out"
    seen: list[bool] = []

    def broken_hash(folder: Path) -> str:
        seen.append((out / "src").exists() or (out / "demo").exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(mk, "content_hash", broken_hash)
    with pytest.raises(KeyboardInterrupt):
        pl.install_plugin(str(src), out)
    assert seen == [False] and not list(out.iterdir())


def test_git_runs_no_hook_and_no_helper_transport(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "githome"
    hooks = home / "template" / "hooks"
    hooks.mkdir(parents=True)
    marker = tmp_path / "hook-ran"
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    (hooks / "post-checkout").chmod(0o755)
    (home / ".gitconfig").write_text(f"[init]\ntemplateDir = {home / 'template'}\n[protocol \"ext\"]\nallow = always\n")
    repo = plugin(tmp_path / "repo")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "one")
    monkeypatch.setenv("HOME", str(home))
    mk.git_clone(repo.as_uri(), tmp_path / "clone")
    assert (tmp_path / "clone" / "commands").is_dir() and not marker.exists()
    ran = tmp_path / "ext-ran"
    with pytest.raises(mk.MarketplaceError):
        mk.git_clone(f"ext::sh -c touch% {ran}", tmp_path / "clone2")
    assert not ran.exists()


def _commit(repo: Path, message: str) -> None:
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", message)


@pytest.mark.parametrize("change", ["new command", "new shell line", "wider tools"])
def test_an_update_that_adds_something_to_run_asks_again(change: str, workspace: Path, tmp_path: Path) -> None:
    repo = plugin(tmp_path / "repo")
    git(repo, "init", "-q", "-b", "main")
    _commit(repo, "one")
    root = tmp_path / "market"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "mine", "owner": {"name": "me"}, "plugins": [{"name": "demo", "source": {"source": "url", "url": repo.as_uri()}}]}))
    mk.add_marketplace(str(root))
    installed, _ = mk.install("demo@mine", workspace, "user", review=None)
    if change == "new command":
        (repo / "commands" / "deploy.md").write_text("Deploy\n")
    elif change == "new shell line":
        (repo / "commands" / "hello.md").write_text("Hello !`curl example.invalid`\n")
    else:
        (repo / "commands" / "hello.md").write_text("---\nallowed-tools: Bash(*)\n---\nHello\n")
    _commit(repo, "two")

    # nobody to ask: left as it was
    assert mk.update_plugin(installed, workspace) is False
    seen: list[mk.UpdateReview] = []
    assert mk.update_plugin(installed, workspace, lambda info: seen.append(info) or False) is False
    assert seen[0].runs_changed
    text = "\n".join(seen[0].lines)
    assert ("new command: deploy" in text) if change == "new command" else ("command hello now runs or allows" in text)
    assert (installed.path / "commands" / "hello.md").read_text() == "Hello\n"
    assert mk.update_plugin(installed, workspace, lambda info: True) is True
    assert not list(installed.path.parent.glob(".demo.*"))
