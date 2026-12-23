"""MEM-05: every project has its own folder; folders from older versions stay with the project they belong to."""
from __future__ import annotations

import io
import json
import os
import re
import time
from pathlib import Path

import pytest

from axon import storage
from axon.agent.memory import MemoryLoader
from axon.session import layout, lease


@pytest.fixture(autouse=True)
def axon_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "axh"
    monkeypatch.setenv("AXON_HOME", str(home))
    monkeypatch.delenv("AXON_AUTO_MEMORY_DIR", raising=False)
    return home


def folder(p: Path, git: bool = False) -> Path:
    (p / ".git" if git else p).mkdir(parents=True)
    return p


def old_folder(home: Path, root: Path, named: Path | None, *sessions: Path) -> Path:
    """What an older version left for ``root``: one note, a project.json, a transcript per workspace."""
    d = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root))
    (d / "memory").mkdir(parents=True)
    (d / "memory" / "MEMORY.md").write_text("- old fact\n", encoding="utf-8")
    if named is not None:
        (d / "project.json").write_text(json.dumps({"workspace": str(named), "created": "2026-01-01", "name": "n"}), encoding="utf-8")
    for i, ws in enumerate(sessions):
        t = d / "sessions" / f"s{i}" / "session.jsonl"
        t.parent.mkdir(parents=True)
        t.write_text(json.dumps({"type": "session_meta", "data": {"workspace": str(ws)}}) + "\n", encoding="utf-8")
    return d


def snapshot(d: Path) -> dict[str, str]:
    return {str(p.relative_to(d)): p.read_text(encoding="utf-8") for p in d.rglob("*") if p.is_file()}


def loaded(ws: Path) -> tuple[str, list[str]]:
    loader = MemoryLoader(ws)
    return "\n".join(f.content for f in loader.load_startup(include_user=False, include_managed=False)), loader.warnings


@pytest.mark.parametrize("a, b", [("cust-a/api", "cust/a-api"), ("my-app", "my app"), ("проект", "работа")])
def test_similar_paths_do_not_share_memory(tmp_path, a, b):
    one, two = folder(tmp_path / a), folder(tmp_path / b)
    assert storage.project_dir(one) != storage.project_dir(two)
    (storage.memory_dir(one) / "MEMORY.md").write_text("- fact of one\n", encoding="utf-8")
    assert "fact of one" in loaded(one)[0] and "fact of one" not in loaded(two)[0]
    assert storage.project_dir(one) == storage.project_dir(one)
    assert storage.sessions_dir(one) != storage.sessions_dir(two)


def test_an_existing_project_keeps_its_folder(tmp_path, axon_home):
    one, two = folder(tmp_path / "my-app", git=True), folder(tmp_path / "my app")
    old = old_folder(axon_home, one, one, one, one / "src")
    assert storage.project_dir(two) != old                      # whoever comes first
    assert storage.project_dir(one / "src", create=False) == old == storage.project_dir(one)
    assert loaded(one) == ("- old fact\n", []) or "old fact" in loaded(one)[0]
    assert loaded(two) == ("", [])
    meta = json.loads((old / "project.json").read_text(encoding="utf-8"))
    assert meta["root"] == str(one) and meta["name"] == "n" and meta["created"] == "2026-01-01"
    layout.touch_project(two)
    layout.touch_project(one)
    assert storage.project_dir(one) == old and storage.project_dir(two) != old


def test_a_folder_named_by_a_subfolder_of_the_repo_is_adopted(tmp_path, axon_home):
    repo = folder(tmp_path / "repo", git=True)
    old = old_folder(axon_home, repo, repo / "src")
    assert storage.project_dir(repo) == old


@pytest.mark.parametrize("case", ["shared", "no project.json", "damaged", "usage", "deleted chat"])
def test_an_ambiguous_folder_goes_to_nobody_and_stays_readable(tmp_path, axon_home, case):
    one, two = folder(tmp_path / "my-app"), folder(tmp_path / "my app")
    old = old_folder(axon_home, one, None if case == "no project.json" else one, *([one, two] if case == "shared" else []))
    if case == "damaged":
        (old / "project.json").write_text("{nope", encoding="utf-8")
    elif case == "usage":
        storage.append_jsonl(axon_home / "usage.jsonl", {"project": old.name, "workspace": str(two)})
    elif case == "deleted chat":
        t = old / "trash" / "x_s1" / "session.jsonl"
        t.parent.mkdir(parents=True)
        t.write_text(json.dumps({"type": "session_meta", "data": {"workspace": str(two)}}) + "\n", encoding="utf-8")
    before = snapshot(old)
    for ws in (one, two):
        assert storage.project_dir(ws) != old
        if case != "usage" and case != "deleted chat" or ws == one:
            text, warnings = loaded(ws)
            assert "old fact" not in text
            assert any(str(old / "memory") in w and "not loaded" in w for w in warnings)
    assert storage.project_dir(one) != storage.project_dir(two)
    assert snapshot(old) == before


def test_no_note_once_the_old_folder_has_an_owner(tmp_path, axon_home):
    one, two = folder(tmp_path / "my-app"), folder(tmp_path / "my app")
    old_folder(axon_home, one, one, one)
    storage.project_dir(one)
    assert loaded(two)[1] == [] and storage.unclaimed_project_dir(two) is None


def test_folders_below_a_dotfiles_repository_are_separate(tmp_path, axon_home, monkeypatch):
    home = folder(tmp_path / "me", git=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    a, b = folder(home / "a"), folder(home / "b", git=True)
    old = old_folder(axon_home, home, home, a, b)
    dirs = {storage.project_dir(x) for x in (a, b, home)}
    assert len(dirs) == 3 and old not in dirs


def test_long_paths_stay_within_a_file_name(tmp_path):
    base = Path("/" + "x" * 150) / ("y" * 150)
    keys = {storage.project_key(base / n) for n in ("a-b", "a b")}
    assert len(keys) == 2 and all(len(k) <= 220 for k in keys)


def test_chats_in_a_shared_folder_go_to_the_project_each_one_names(tmp_path, axon_home):
    """The real case: a home folder that once was a git repository, so every project below it wrote into its folder."""
    one, two = folder(tmp_path / "my-app"), folder(tmp_path / "my app")
    old = old_folder(axon_home, one, one, one, two, one, one)
    sessions = old / "sessions"
    (sessions / "s0" / "todos.json").write_text("[]", encoding="utf-8")
    (sessions / "s2" / "session.jsonl").write_text("not json\n", encoding="utf-8")          # does not say whose it is
    for i in range(3):
        os.utime(sessions / f"s{i}" / "session.jsonl", (time.time() - 9999,) * 2)            # s3 was used just now
    before = snapshot(sessions)
    assert layout.startup(one)["claimed"] == ["s0"]
    assert layout.startup(two)["claimed"] == ["s1"]
    assert layout.startup(one)["claimed"] == []
    mine, theirs = snapshot(storage.sessions_dir(one)), snapshot(storage.sessions_dir(two))
    assert set(mine) == {"s0/session.jsonl", "s0/todos.json"} and set(theirs) == {"s1/session.jsonl"}
    assert {**snapshot(sessions), **mine, **theirs} == before                                 # nothing lost or changed
    assert (old / "memory" / "MEMORY.md").is_file()
    log = [json.loads(line) for line in (old / "claimed.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["session"] for r in log] == ["s0", "s1"] and all(Path(r["to"]).is_dir() for r in log)
    os.utime(sessions / "s3" / "session.jsonl", (time.time() - 9999,) * 2)
    held = lease.acquire(sessions / "s3")
    assert layout.startup(one)["claimed"] == []                                               # open in an Axon right now
    held.release()
    assert layout.startup(one)["claimed"] == ["s3"]


def test_the_screen_log_holds_no_key(tmp_path, axon_home):
    from axon.ui.screen_log import ScreenLog
    key = "xapp-" + "1A2b3C4d5E" * 2
    log = ScreenLog(io.StringIO(), tmp_path / "screen.log")
    log.write(f"token is {key} here\n")
    log.close()
    said = (tmp_path / "screen.log").read_text(encoding="utf-8")
    assert key not in said and "token is" in said
