"""SEC-14: what Axon stores is readable by its owner only, and a saved session still resumes with its original text."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from axon import storage
from axon.session.store import SessionStore, atomic_write_text

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX modes")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "u" / "axh"
    monkeypatch.setenv("AXON_HOME", str(h))
    monkeypatch.setattr(storage, "_PRIVATE_HOMES", set())
    monkeypatch.setattr(storage, "_SECURED_HOMES", set())
    old = os.umask(0o022)
    yield h
    os.umask(old)


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def exposed(h: Path) -> list[str]:
    return [str(p) for p in (h, *h.rglob("*")) if not p.is_symlink() and mode(p) & 0o077]


def test_new_files_and_folders_are_private(home, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SessionStore(ws)
    sid = store.open()
    store.append_user("my key is sk_live_madeupmadeup12")
    storage.record_history(ws, "typed")
    storage.record_usage(workspace=ws, session_id=sid, model="m", source="s", usage={}, cost=0)
    storage.save_full_output(ws, sid, "bash", "out")
    storage.write_state("x", {"a": 1})
    storage.append_jsonl(storage.trace_path(ws, sid), {"a": 1})
    storage.store_paste("long")
    from axon.session import activity, layout
    activity.record("prompt", "hi", workspace=ws, session_id=sid)
    layout.startup(ws)
    assert (home / "history.jsonl").is_file() and storage.activity_path(ws).is_file()
    assert exposed(home) == []


def test_a_session_keeps_its_text_and_reopens(home, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = SessionStore(ws)
    sid = store.open()
    store.append_user("my key is sk_live_madeupmadeup12")
    path = store.active_file
    storage.secure_home()
    again = SessionStore(ws)
    assert "sk_live_madeupmadeup12" in str(again.load(sid).messages) and again.active_file == path


def test_a_home_made_by_another_program_is_closed_at_the_next_use(home):
    home.mkdir(parents=True, mode=0o755)
    storage.axon_home()
    assert mode(home) == 0o700 and mode(home.parent) == 0o755


def test_existing_files_are_tightened_once_and_nothing_outside(home, tmp_path):
    outside, linked = tmp_path / "outside", tmp_path / "linked.txt"
    outside.mkdir()
    for p in (outside / "a.txt", linked, home / "projects/p/sessions/s/session.jsonl", home / "bin/tool", home / "projects/p/worktrees/w/a.py"):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
        p.chmod(0o644)
    (home / "bin/tool").chmod(0o755)
    (home / "dir").symlink_to(outside)
    (home / "file").symlink_to(outside / "a.txt")
    (home / ".env").symlink_to(outside / "a.txt")
    os.link(linked, home / "hard.txt")
    storage.secure_home()
    assert (mode(outside), mode(outside / "a.txt"), mode(linked)) == (0o755, 0o644, 0o644)
    assert mode(home / "projects/p/sessions/s/session.jsonl") == 0o600 and mode(home / "projects/p/sessions") == 0o700
    assert mode(home / "bin/tool") == 0o700
    assert mode(home / "projects/p/worktrees/w/a.py") == 0o644 and mode(home / "projects/p/worktrees") in (0o700, 0o755)
    later = home / "later.txt"
    later.write_text("x", encoding="utf-8")
    later.chmod(0o644)
    assert storage.secure_home() == [] and mode(later) == 0o644


def test_axon_home_set_to_the_home_folder_leaves_it_alone(tmp_path, monkeypatch):
    me = tmp_path / "me"
    (me / "Documents").mkdir(parents=True)
    me.chmod(0o755)
    (me / ".env").write_text("x", encoding="utf-8")
    (me / ".env").chmod(0o644)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: me))
    monkeypatch.setenv("AXON_HOME", str(me))
    storage.secure_home()
    assert (mode(me), mode(me / "Documents"), mode(me / ".env")) == (0o755, 0o755, 0o600)


def test_files_outside_the_home_keep_the_usual_modes(tmp_path):
    atomic_write_text(tmp_path / "proj" / "sub" / "a.json", "{}")
    storage.append_jsonl(tmp_path / "proj" / "b.jsonl", {"a": 1})
    assert mode(tmp_path / "proj" / "sub") == 0o755 and mode(tmp_path / "proj" / "b.jsonl") == 0o644
