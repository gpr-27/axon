"""What Axon keeps survives daily use: broken files, two writers, long chats, moved folders, clean-up."""
from __future__ import annotations

import sys
import os
import time
from pathlib import Path

from axon.providers.base import AssistantTurn, TextBlock, ToolResultBlock, ToolUseBlock
from axon.session.store import SessionStore


def _chat(ws: Path, prompt: str, age_s: float = 0.0) -> str:
    store = SessionStore(ws)
    sid = store.open()
    store.append_user(prompt)
    store.append_turn(AssistantTurn(blocks=[TextBlock("answer")]))
    store.release()
    if age_s:
        when = time.time() - age_s
        for p in store.active_file.parent.rglob("*"):
            os.utime(p, (when, when))
    return sid


def test_a_star_or_a_new_name_does_not_make_an_old_chat_the_latest(tmp_path: Path) -> None:
    old = _chat(tmp_path, "old", age_s=5000)
    new = _chat(tmp_path, "new", age_s=50)
    store = SessionStore(tmp_path)
    store.star_session(old)
    store.rename_session("Renamed", old)
    assert store.latest() == new                       # what `axon --continue` opens
    assert [(m.session_id, m.first_prompt) for m in store.list_recent()] == [(new, "new"), (old, "Renamed")]


def test_an_append_does_not_read_the_whole_chat_again(tmp_path: Path, monkeypatch) -> None:
    from axon.session import crypto
    store = SessionStore(tmp_path)
    store.open()
    for i in range(3):
        store.append_user(f"prompt {i}")
    monkeypatch.setattr(crypto, "_lines", lambda path: (_ for _ in ()).throw(AssertionError("read again")))
    store.append_user("one more")                      # 50 MB chats took 0.1 s per record
    monkeypatch.undo()
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "x")
    store.append_user("now encrypted")
    monkeypatch.delenv("AXON_SESSION_PASSPHRASE")
    try:
        store.append_user("plain after encrypted")
    except crypto.PassphraseError:
        pass
    else:
        raise AssertionError("a plain record was added to an encrypted chat")


def test_an_archived_chat_is_hidden_only_when_asked(tmp_path: Path) -> None:
    kept, away = _chat(tmp_path, "kept", age_s=50), _chat(tmp_path, "away", age_s=10)
    store = SessionStore(tmp_path)
    assert store.archive_session(away) and store.is_archived(away) and not store.is_archived(kept)
    assert [(m.session_id, m.archived) for m in store.list_recent()] == [(away, True), (kept, False)]
    assert [m.session_id for m in store.list_recent(limit=1, hide_archived=True)] == [kept]
    assert [d.id for d in store.dashboard_sessions("", limit=1, hide_archived=True)] == [kept]
    assert len(store.load(away).messages) == 2         # an archived chat still opens
    assert store.archive_session(away, archived=False) and not store.is_archived(away)
    assert not store.archive_session("no_such_chat")


def test_a_chat_with_a_damaged_line_still_goes_on(tmp_path: Path) -> None:
    from axon import notices
    store = SessionStore(tmp_path)
    sid = store.open()
    store.append_user("read it")
    store.append_turn(AssistantTurn(blocks=[ToolUseBlock("t1", "Read", {})], stop_reason="tool_use"))
    store.append_results([ToolResultBlock("t1", "content")])
    store.append_turn(AssistantTurn(blocks=[TextBlock("done")]))
    lines = store.active_file.read_text().splitlines()
    lines[2] = lines[2][:60]                           # the turn with the tool call is cut
    store.active_file.write_text("\n".join(lines) + "\n")
    notices.drain()
    messages = SessionStore(tmp_path).read_conversation(sid).messages
    assert [m["role"] for m in messages] == ["user", "assistant"]      # a result without its call made every request fail
    assert "1 damaged line in this chat" in " ".join(notices.drain())


def test_a_full_disk_leaves_no_half_record_and_says_so(tmp_path: Path, monkeypatch) -> None:
    import io

    from axon.session.store import ChatNotSavedError
    store = SessionStore(tmp_path)
    sid = store.open()
    store.append_user("before")
    size = store.active_file.stat().st_size
    real = io.FileIO.write

    class Full(io.FileIO):
        def write(self, data) -> int:                  # ten bytes fit, then nothing
            if self.tell() >= size + 10:
                raise OSError(28, "No space left on device")
            return real(self, bytes(data[:10]))

    import builtins
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda f, mode="r", *a, **k: Full(f, "a+") if mode == "a+b" else real_open(f, mode, *a, **k))
    try:
        store.append_user("lost")
    except ChatNotSavedError as e:
        assert "the disk is full" in str(e)
    else:
        raise AssertionError("not reported")
    monkeypatch.undo()
    assert store.active_file.stat().st_size == size
    store.append_user("after")
    assert [m["content"] for m in store.read_conversation(sid).messages] == ["before", "after"]


CONFIG = """# My Axon
model = "a"  # the "good" one
theme = "dark"

# spending
session_cost_ceiling = 5.0
text = \'\'\'
[not a header]
\'\'\'

[endpoints.mine]   # at home
base_url = "http://localhost:1"
# note about pricing
[pricing.x."m"]
input = 1.5

[[custom_models]]
model = "z"
provider = "mine"
"""


def test_a_setting_is_saved_without_losing_comments_or_order(tmp_path: Path) -> None:
    import tomli_w

    from axon.config import tomllib, write_config
    cfg = tmp_path / "config.toml"

    def after(**changes: object) -> str:
        cfg.write_text(CONFIG)
        data = tomllib.loads(CONFIG)
        data.update(changes)
        write_config(cfg, data)
        assert tomllib.loads(cfg.read_text()) == tomllib.loads(tomli_w.dumps({k: v for k, v in data.items() if v is not None}))
        return cfg.read_text()

    assert after() == CONFIG
    assert after(model="b") == CONFIG.replace('model = "a"', 'model = "b"')
    assert after(theme=None) == CONFIG.replace('theme = "dark"\n', "")
    assert after(provider="p") == CONFIG.replace("\'\'\'\n\n", "\'\'\'\nprovider = \"p\"\n\n", 1)
    for changes in ({"text": "x"}, {"endpoints": {"mine": {"base_url": "http://localhost:2"}, "b": {"base_url": "u"}}},
                    {"custom_models": [{"model": "z"}, {"model": "y"}]}, {"custom_models": []}, {"fast_models": {"a": "b"}},
                    {"pricing": 3}, {"theme": {"a": 1}}):
        text = after(**changes)
        assert "# My Axon" in text and '# the "good" one' in text and "# spending" in text and "# note about pricing" in text


def test_a_wrong_setting_is_named_with_its_file_and_line(tmp_path: Path, monkeypatch, capsys) -> None:
    import pytest

    from axon import storage
    from axon.config import Settings
    from axon.errors import ConfigError
    monkeypatch.chdir(tmp_path)
    cfg = storage.axon_home() / "config.toml"
    storage.make_dirs(cfg.parent)

    def problem(text: str) -> str:
        cfg.write_text(text)
        with pytest.raises(ConfigError) as e:
            Settings.load(require_api_key=False)
        return str(e.value)

    said = problem('# mine\nmax_iterations = "many"\n')
    assert "max_iterations is 'many', but it must be a whole number" in said and f"{cfg}, line 2" in said and "pydantic" not in said
    assert "Line 2: theme = dark" in problem('model = "a"\ntheme = dark\n')
    cfg.write_text('modle = "x"\n')
    (tmp_path / ".axon").mkdir()
    (tmp_path / ".axon" / "settings.json").write_text('{"theme": 4}')
    assert Settings.load(require_api_key=False).theme == "auto"        # a project's slip does not stop Axon there
    err = capsys.readouterr().err
    assert "Did you mean mode or model?" in err and "Ignoring 'theme' from project settings" in err


def test_a_rewind_that_cannot_keep_a_copy_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    from axon.session.checkpoint import CheckpointManager
    f = tmp_path / "a.txt"
    f.write_text("before")
    cp = CheckpointManager(tmp_path, "s1")
    cp.capture_before_edit(f)
    f.write_text("written by Axon")
    cp.commit_turn_snapshot()
    f.write_text("written by me")
    with monkeypatch.context() as m:
        m.setattr(CheckpointManager, "_write_snapshot", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        said = cp.rewind(1)
    assert "no file was changed" in said[0] and f.read_text() == "written by me"
    assert cp.rewind(1) == ["Restored a.txt"] and f.read_text() == "before"
    assert [p.read_text() for p in cp._dir.glob("rewound/*-current/0.bin")][-1] == "written by me"


def test_a_branch_keeps_the_rewind_points(tmp_path: Path) -> None:
    from axon.session.checkpoint import CheckpointManager
    f = tmp_path / "a.txt"
    f.write_text("before")
    cp = CheckpointManager(tmp_path, "s1")
    cp.capture_before_edit(f)
    f.write_text("after")
    cp.commit_turn_snapshot()
    cp.branch_to("s1_branch_x")
    assert cp.rewind(1) == ["Restored a.txt"] and f.read_text() == "before"
    assert not CheckpointManager(tmp_path, "s1_branch_x").list_snapshots()
    assert len(CheckpointManager(tmp_path, "s1").list_snapshots()) == 1


def _project_with_chat(folder: Path) -> str:
    from axon.session.checkpoint import CheckpointManager
    from axon.session.layout import touch_project
    folder.mkdir(parents=True)
    touch_project(folder)
    store = SessionStore(folder)
    store.append_user("hello")
    (folder / "a.txt").write_text("before")
    cp = CheckpointManager(folder, store.active_session_id)
    cp.capture_before_edit(folder / "a.txt")
    (folder / "a.txt").write_text("after")
    cp.commit_turn_snapshot()
    store.release()
    return store.active_session_id


def test_projects_whose_folder_is_gone_go_to_the_trash_and_come_back(tmp_path: Path, capsys) -> None:
    import shutil

    from axon import storage
    from axon.features.journal import projects_main
    from axon.session import projects as pr
    _project_with_chat(tmp_path / "gone")
    _project_with_chat(tmp_path / "here")
    data = storage.project_dir(tmp_path / "gone", create=False)
    shutil.rmtree(tmp_path / "gone")
    assert projects_main(["clean"]) == 1 and data.is_dir()                      # nobody to ask: nothing changes
    assert projects_main(["clean", "--yes"]) == 0 and not data.exists()
    assert [r["name"] for r in pr.trashed()] == ["gone"] and not pr.gone_projects()
    assert storage.project_dir(tmp_path / "here", create=False).is_dir()
    assert projects_main(["restore", "gone"]) == 0 and data.is_dir()
    if sys.platform == "darwin":          # /Volumes is where a Mac mounts disks
        assert pr.is_gone("/Volumes/Disk that is not connected/project") is False


def test_a_moved_project_gets_its_chats_and_rewind_points_back(tmp_path: Path) -> None:
    from axon import notices
    from axon.features.journal import projects_main
    from axon.session.checkpoint import CheckpointManager
    from axon.session.layout import touch_project
    old, new = tmp_path / "x" / "shop", tmp_path / "y" / "shop"
    sid = _project_with_chat(old)
    gone = _chat(old, "deleted")
    SessionStore(old).delete_session(gone)
    new.parent.mkdir()
    old.rename(new)
    notices.drain()
    touch_project(new)                                                         # the first start in the new place
    assert "1 chat of shop belongs to" in notices.drain()[0]
    from axon import storage
    index = storage.project_dir(new) / "memory" / "MEMORY.md"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text("written by hand", encoding="utf-8")
    assert projects_main(["move", str(old), str(new), "--yes"]) == 0
    assert [m.session_id for m in SessionStore(new).list_recent()] == [sid]
    store = SessionStore(new)
    assert [store.restore_session(gone), store.session_dir.joinpath(gone).is_dir()] == [gone, True]     # deleted before the move
    assert CheckpointManager(new, sid).rewind(1) == ["Restored a.txt"]
    assert (new / "a.txt").read_text() == "before" and not old.exists()
    assert [f.read_text() for f in storage.project_dir(new).glob("legacy/**/MEMORY.md")] == ["written by hand"]


def test_cleaning_up_by_age_uses_the_trash_and_spares_starred_chats(tmp_path: Path) -> None:
    import json

    from axon import storage
    day = 86400
    plain, starred, new = _chat(tmp_path, "old one"), _chat(tmp_path, "keep me"), _chat(tmp_path, "today")
    store = SessionStore(tmp_path)
    store.star_session(starred)
    store.rename_session("A title Axon wrote", plain, auto=True)
    for sid in (plain, starred):
        d = storage.session_dir(tmp_path, sid, create=False)
        for f in (*d.rglob("*"), d):
            os.utime(f, (time.time() - 40 * day,) * 2)
    assert storage.prune_old(30) == 1
    left = {m.session_id for m in SessionStore(tmp_path).list_recent()}
    assert plain not in left and {starred, new} <= left
    m = next((storage.trash_dir(tmp_path)).glob("*/manifest.json"))
    meta = json.loads(m.read_text())
    m.write_text(json.dumps({**meta, "deleted_at": time.time() - 31 * day}))
    assert store.restore_session(plain) == plain                                 # still there on day 31, until the next clean-up
    assert storage.prune_old(30) == 0                                            # and not put away again at once
    f = storage.session_dir(tmp_path, plain, create=False)
    for x in (*f.rglob("*"), f):
        os.utime(x, (time.time() - 40 * day,) * 2)
    assert storage.prune_old(30) == 1
    m = next((storage.trash_dir(tmp_path)).glob("*/manifest.json"))
    m.write_text(json.dumps({**meta, "deleted_at": time.time() - 31 * day}))
    assert storage.prune_old(30) == 1 and not m.exists()


def test_a_purged_project_leaves_no_words_in_the_memory_index(tmp_path: Path) -> None:
    from axon import storage
    from axon.commands.workspace_cmds import purge
    from axon.features import memory_files as mf
    mf.write_memory(tmp_path, "project", name="door", body="The marmalade door code changes monthly.", description="door", type_="project")
    db = storage.axon_home() / "memory.db"

    def kept() -> bool:
        return any(b"marmalade" in f.read_bytes() for f in db.parent.glob("memory.db*"))
    assert kept()
    assert purge("project", tmp_path, assume_yes=True)
    assert not kept()


def test_a_list_of_all_projects_has_what_a_preview_needs_and_can_rename(tmp_path: Path) -> None:
    _chat(tmp_path / "a", "in a")
    _chat(tmp_path / "b", "in b")
    here = SessionStore(tmp_path / "a")
    other = next(m for m in here.list_everywhere() if m.workspace.endswith("/b"))
    assert other.prompts == ["in b"] and other.last_message
    here.rename_session("Shop", path=other.path)
    assert [m.first_prompt for m in SessionStore(tmp_path / "b").list_recent()] == ["Shop"]


def test_an_export_has_the_messages_a_compaction_replaced_and_no_keys(tmp_path: Path) -> None:
    import json
    from types import SimpleNamespace

    from axon.commands.session_cmds import export_payload
    store = SessionStore(tmp_path)
    said = [f"question {i}" for i in range(4)] + ["my key is sk-ant-api03-" + "Ab1" * 20]
    for t in said:
        store.append_user(t)
    msgs = store.read_conversation(store.active_session_id).messages
    short = [{"role": "user", "content": "Summary of before"}, *msgs[-1:]]
    store.append("compaction", {"messages": short})
    assert store.read_conversation(store.active_session_id).messages == short
    agent = SimpleNamespace(session=store, conversation=SimpleNamespace(messages=short), ledger=SimpleNamespace(total=lambda: 0.0),
                            settings=SimpleNamespace(model="m", workspace=tmp_path))
    texts = [m["content"] for m in json.loads(export_payload(agent, "json"))["messages"]]
    assert texts[:5] == [*said[:4], "Summary of before"] and len(texts) == 6
    for fmt in ("md", "txt", "json", "html"):
        out = export_payload(agent, fmt)
        assert "question 0" in out and "sk-ant-api03" not in out
    store.append_rewind(msgs[:2], "conversation", 2)
    assert [m["content"] for m in store.read_conversation(store.active_session_id, whole=True).messages] == said[:2]
