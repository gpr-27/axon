"""Forgetting by text reaches global notes, and moving or restoring a memory leaves a complete history."""
from __future__ import annotations

from pathlib import Path

import pytest

from axon.features import memory_files as mf
from axon.features import memory_history as mh
from axon.features import memory_hub as hub


@pytest.fixture(autouse=True)
def _home(isolate_user_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXON_HOME", str(isolate_user_home / ".axon"))


def test_forget_by_text_finds_a_global_note(workspace: Path) -> None:
    mf.write_memory(workspace, "global", name="Editor", body="- The user edits in Emacs\n- Dark theme", file="editor.md")
    mf.write_memory(workspace, "global", name="Shell", body="- Emacs keys in the shell", file="shell.md")
    mf.write_memory(workspace, "project", name="Editor", body="- Emacs config lives in conf/", file="editor.md")
    hits = hub.forget_matches(workspace, "emacs")
    assert len(hits) == 3 and all(h["key"] in hub.LABELS for h in hits)        # /memory forget prints the label
    assert hub.forget(workspace, hits) == 3
    assert [(m.scope, m.file) for m in mf.list_memories(workspace)] == [("global", "editor.md")]
    assert "Dark theme" in mf.list_memories(workspace)[0].body
    assert hub.forget_matches(workspace, "emacs") == []


def test_forget_command_names_the_global_note(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from types import SimpleNamespace

    from axon.commands.builtin import dispatch_command
    from axon.ui.theme import strip_ansi
    mf.write_memory(workspace, "global", name="Editor", body="- The user edits in Emacs", file="editor.md")
    agent = SimpleNamespace(settings=SimpleNamespace(workspace=workspace, auto_memory=True), reload_memory=lambda: None)
    dispatch_command("/memory forget emacs --yes", agent)
    out = strip_ansi(capsys.readouterr().out)
    assert "Global notes" in out and "Forgot 1 line" in out
    assert mf.list_memories(workspace) == []


def test_forget_removes_from_the_right_file_when_a_name_equals_another_id(workspace: Path) -> None:
    mf.write_memory(workspace, "project", name="beta", body="- unrelated", file="alpha.md")
    mf.write_memory(workspace, "project", name="Other", body="- uses Emacs", file="beta.md")
    assert hub.forget(workspace, hub.forget_matches(workspace, "emacs")) == 1
    assert [m.file for m in mf.list_memories(workspace)] == ["alpha.md"]


def test_move_is_in_the_history_of_both_places(workspace: Path) -> None:
    mf.write_memory(workspace, "project", name="Deploy", body="- make ship", file="deploy.md")
    with mh.writing_as("user (/memory move)", "s1"):
        mf.move_memory(workspace, mf.find_memory(workspace, "project:deploy"), "global")
    gone = mh.versions(workspace, mh.note_key("project", "deploy.md"))[-1]
    assert gone.action == "deleted" and "moved to global" in gone.note and gone.actor == "user (/memory move)" and gone.session == "s1"
    came = mh.versions(workspace, mh.note_key("global", "deploy.md"))[-1]
    assert came.action == "created" and "moved from project" in came.note and "make ship" in came.text


def test_restore_is_in_the_history_with_what_it_replaced(workspace: Path) -> None:
    path = mf.write_memory(workspace, "project", name="Deploy", body="- make ship", file="deploy.md").path
    first = path.read_text()
    path.write_text(first.replace("make ship", "make old, edited outside"), encoding="utf-8")
    mf.write_memory(workspace, "project", name="Deploy", body="- make release", file="deploy.md")
    path.write_text(path.read_text().replace("release", "release2"), encoding="utf-8")            # also outside Axon
    entry = next(i for i, e in enumerate(mf.list_trash(workspace), 1) if "edited outside" in e.path.read_text())
    mf.restore(workspace, str(entry))
    vs = mh.versions(workspace, mh.note_key("project", "deploy.md"))
    assert vs[-1].action == "restored" and "edited outside" in vs[-1].text and vs[-1].sha == mh.file_sha(path) and "trash" in vs[-1].note
    assert vs[-2].action == "baseline" and "release2" in vs[-2].text


def test_restore_after_a_delete_continues_the_history(workspace: Path) -> None:
    mf.write_memory(workspace, "global", name="Editor", body="- Emacs", file="editor.md")
    mf.delete_memory(workspace, mf.find_memory(workspace, "global:editor"))
    mf.restore(workspace, "editor")
    acts = [e.action for e in mh.versions(workspace, mh.note_key("global", "editor.md"))]
    assert acts == ["created", "deleted", "restored"]
