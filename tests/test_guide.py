"""The readable views in ~/.axon: the background log, the guide of a chat and chat.json."""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon import storage
from axon.agent.subagent import SubagentManager
from axon.session import activity, guide, layout
from axon.session.store import SessionStore
from axon.tools.shell import BACKGROUND


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "axhome"
    h.mkdir()
    monkeypatch.setenv("AXON_HOME", str(h))
    monkeypatch.delenv("AXON_SESSION_PASSPHRASE", raising=False)
    monkeypatch.setattr(guide, "_CHATS", {})
    monkeypatch.setattr(BACKGROUND, "_shells", {})          # commands of earlier tests are not this chat's
    return h


class Agent:
    parent_agent = message_queue = None
    is_subagent = False


def chat(tmp_path, prompt: str = "why does the build fail?"):
    """A chat on disk and just enough of an agent for the views to read."""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    store = SessionStore(ws)
    sid = store.open()
    store.append_user(prompt)
    agent = Agent()
    agent.settings, agent.session, agent.subagents = SimpleNamespace(workspace=ws, model="m"), store, SubagentManager()
    return agent, sid


def log(home: Path) -> list[str]:
    path = home / "logs" / "background.log"
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


def journal(agent) -> list[dict]:
    return [e["data"] for e in activity.read(agent.settings.workspace, kinds=["background"])]


def test_a_start_and_an_end_are_one_line_each(home, tmp_path):
    agent, sid = chat(tmp_path)
    task = agent.subagents.register("Find the failing tests")
    for _ in range(3):
        guide.note(agent)
    agent.subagents.complete(task.id, "done", None)
    for _ in range(3):
        guide.note(agent)
    lines = log(home)
    assert len(lines) == 2
    assert re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  ws +started +agent #1  Find the failing tests$", lines[0]), lines[0]
    assert re.search(r" finished +agent #1  Find the failing tests · \d+s", lines[1]), lines[1]
    assert [d["action"] for d in journal(agent)] == ["start", "finish"]
    assert journal(agent)[1]["status"] == "finished" and journal(agent)[1]["kind"] == "agent"


def test_the_list_under_the_prompt_notes_what_started_and_ended(home, tmp_path):
    """While Axon waits for the next message only that list looks at the background work."""
    import threading

    from axon.ui.work_list import WorkList

    def drawn_twice() -> list[str]:
        for _ in range(2):
            work.rows(100)
        for t in threading.enumerate():
            if t.name == "axon-guide":
                t.join(5)
        return log(home)
    agent, _ = chat(tmp_path)
    work = WorkList(agent)
    task = agent.subagents.register("Find the failing tests")
    assert len(drawn_twice()) == 1
    agent.subagents.complete(task.id, "done", None)
    lines = drawn_twice()
    assert len(lines) == 2 and " finished " in lines[1]


def test_a_title_cannot_forge_a_line_or_leak_a_key(home, tmp_path):
    agent, _ = chat(tmp_path)
    agent.subagents.register("x", title="a\n2026-01-01 00:00:00  ws  finished\x1b[2J sk-abcdefghij0123456789")
    guide.note(agent)
    (line,) = log(home)
    assert "sk-abcdefghij" not in line and "\x1b" not in line


def test_a_command_that_failed_says_how_and_where(home, tmp_path):
    from axon import platform as plat
    from axon.tools.shell import BACKGROUND
    agent, sid = chat(tmp_path)
    shell = BACKGROUND.start("echo boom; exit 3", str(tmp_path), dict(__import__("os").environ), plat.shell_info(),
                             log_dir=storage.outputs_dir(agent.settings.workspace, sid), title="Run the checks")
    shell.session_id = sid
    shell.proc.wait()
    shell.reader.join(5)
    shell.note_end()
    try:
        guide.note(agent)
    finally:
        BACKGROUND._shells.pop(shell.id, None)
    start, end = log(home)
    assert "started" in start and "Run the checks" in start
    assert "failed" in end and "exit code 3" in end and "shell-" in end


def test_what_still_ran_is_stopped_at_close(home, tmp_path):
    agent, _ = chat(tmp_path)
    agent.subagents.register("long job")
    guide.note(agent)
    guide.close()
    assert "stopped" in log(home)[-1] and guide.CLOSED in log(home)[-1]
    guide.close()
    assert len(log(home)) == 2


def test_a_process_that_died_is_noted_when_the_chat_is_opened_again(home, tmp_path, monkeypatch):
    agent, _ = chat(tmp_path)
    agent.subagents.register("long job")
    guide.note(agent)
    monkeypatch.setattr(guide, "_CHATS", {})                 # a new process: nothing in memory
    monkeypatch.setattr(guide, "_still_running", lambda pid: False)
    agent.subagents = SubagentManager()
    guide.note(agent, [SimpleNamespace(kind="shell", id="bash_1", status="running", title="npm run dev", start_time=1e10,
                                       elapsed_s=0.0, ended_at=0.0, shell=SimpleNamespace(log_path=None, session_id="", command="npm run dev"))])
    assert [ln.split()[3] for ln in log(home)] == ["started", "stopped", "started"]
    assert guide.CLOSED in log(home)[1]


def test_old_runs_read_back_from_disk_are_not_news(home, tmp_path):
    agent, _ = chat(tmp_path)
    task = agent.subagents.register("yesterday")
    task.start_time, task.elapsed_s, task.status = 1_000_000.0, 5.0, "completed"
    guide.note(agent)
    assert log(home) == []


def test_the_log_starts_anew_above_its_limit(home, tmp_path, monkeypatch):
    monkeypatch.setattr(guide, "LOG_MAX", 10)
    agent, _ = chat(tmp_path)
    agent.subagents.register("one")
    guide.note(agent)
    agent.subagents.register("two")
    guide.note(agent)
    assert len(log(home)) == 1 and (home / "logs" / "background.1.log").is_file()


def test_an_encrypted_chat_keeps_its_words_out_of_the_log(home, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse battery staple")
    agent, _ = chat(tmp_path, "my secret plan")
    task = agent.subagents.register("Secret title")
    guide.note(agent)
    agent.subagents.fail(task.id, "Secret error text")
    guide.note(agent)
    text = "\n".join(log(home))
    assert "Secret" not in text and text.count(guide.ENCRYPTED) == 1 and "agent #1" in text and "failed" in text


def test_note_never_raises_and_writes_nothing_for_stand_ins(home):
    from unittest.mock import MagicMock
    guide.note(MagicMock())
    guide.note(None)
    guide.note(SimpleNamespace())
    assert not (home / "logs").exists()


# ── the guide of a chat ──

def say(agent, text: str) -> None:
    activity.record("turn_start", {"asked": text}, agent=agent)


def readme(agent, sid) -> str:
    return (agent.session.session_dir / sid / "README.md").read_text(encoding="utf-8")


def test_the_guide_says_what_the_chat_was_about_and_what_ran(home, tmp_path):
    agent, sid = chat(tmp_path)
    say(agent, "why does the build fail?")
    task = agent.subagents.register("Find the failing tests")
    guide.note(agent)
    say(agent, "now fix the tests")
    folder = agent.session.session_dir / sid
    (folder / "subagents").mkdir()
    (folder / "subagents" / "1.jsonl").write_text("{}\n")
    task.report_path = str(folder / "subagents" / "1.report.md")
    Path(task.report_path).write_text("report")
    agent.subagents.complete(task.id, "done", None)
    (folder / "todos.json").write_text(json.dumps({"next": 3, "todos": [
        {"id": "1", "content": "Read the log", "status": "completed"},
        {"id": "2", "content": "Fix the import", "status": "pending", "blockedBy": ["3"]}]}))
    out = storage.save_full_output(agent.settings.workspace, sid, "bash npm test", "x")
    activity.record("tool", {"name": "Bash", "target": "npm test", "full_output": str(out)}, agent=agent)
    guide.note(agent)
    text = readme(agent, sid)
    assert text.startswith("# why does the build fail?\n")
    assert f"- Open it again: `axon --resume {sid}`" in text
    assert re.search(r"1\. \d\d:\d\d · why does the build fail\?\n2\. \d\d:\d\d · now fix the tests", text)
    assert "Agent #1: Find the failing tests | finished |" in text
    assert "[report](subagents/1.report.md) · [every step](subagents/1.jsonl)" in text
    assert "- [x] Read the log\n- [ ] Fix the import (waits for 3)" in text
    assert "| `outputs/001-bash-npm-test.txt` | full output of: npm test |" in text
    assert "| `session.jsonl` | the whole chat" in text
    before = (folder / "README.md").stat().st_mtime_ns
    guide.note(agent)
    assert (folder / "README.md").stat().st_mtime_ns == before          # nothing changed, nothing written


def test_no_guide_without_a_message(home, tmp_path):
    agent, sid = chat(tmp_path)
    guide.note(agent)
    assert not (agent.session.session_dir / sid / "README.md").exists()


def test_words_cannot_break_the_guide(home, tmp_path):
    agent, sid = chat(tmp_path)
    say(agent, "x | y ``` <img src=x> [click](http://evil)\n## In the background sk-abcdefghij0123456789")
    agent.subagents.register("p", title="a|b` <script>")
    guide.note(agent)
    text = readme(agent, sid)
    assert "<img" not in text and "<script>" not in text and not re.search(r"(?<!\\)\]\(http", text) and "sk-abcdefghij" not in text
    assert text.count("\n## ") == 3 and not re.search(r"(?<!\\)\|b", text)
    assert guide.code("a`b|c") == "``a`b\\|c``"


def test_a_chat_opened_again_keeps_its_messages_and_says_what_was_cut_off(home, tmp_path, monkeypatch):
    agent, sid = chat(tmp_path)
    activity.record("prompt", {"text": "first question", "source": "typed"}, agent=agent)     # as an older version did
    say(agent, "second question")
    agent.subagents.register("long job")
    agent.subagents.register("other job")
    guide.note(agent)
    assert "| running |" in readme(agent, sid)
    monkeypatch.setattr(guide, "_CHATS", {})                 # kill -9, then the chat is opened again
    monkeypatch.setattr(guide, "_still_running", lambda pid: False)
    agent.subagents = SubagentManager()
    guide.note(agent, [])                                    # what the first prompt does
    text = readme(agent, sid)
    assert "first question" in text and "second question" in text and f"| {guide.CLOSED} |" in text
    assert text.count(f"| {guide.CLOSED} |") == 2 and "long job" in text and "other job" in text


def test_the_name_of_a_chat_is_its_words_not_what_was_attached(home, tmp_path):
    from axon.agent.loop import heuristic_title
    given = "[Image #1] [File #1: march.csv, 0.1 KB, saved at /x/001-march.csv] why are three rows late?"
    agent, sid = chat(tmp_path, given)
    say(agent, given)
    guide.note(agent)
    assert readme(agent, sid).startswith("# why are three rows late?\n") and data(agent, sid)["title"] == "why are three rows late?"
    assert agent.session.list_recent()[0].first_prompt == "why are three rows late?"
    assert heuristic_title(given) == "Why are three rows late" and heuristic_title("[Image #1]") == "Picture"


def test_only_the_newest_fifty_messages_are_shown(home, tmp_path):
    agent, sid = chat(tmp_path)
    for n in range(60):
        say(agent, f"question {n} " + "x" * 300)
    guide.note(agent)
    text = readme(agent, sid)
    assert "\n11. " in text and "\n10. " not in text and max(map(len, text.splitlines())) < 250


def test_an_encrypted_chat_has_a_guide_without_its_words(home, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse battery staple")
    agent, sid = chat(tmp_path, "my secret plan")
    agent.session_title = "Secret title"
    say(agent, "Secret question")
    agent.subagents.register("Secret job")
    (agent.session.session_dir / sid / "todos.json").write_text(json.dumps([{"id": "1", "content": "Secret task"}]))
    storage.save_full_output(agent.settings.workspace, sid, "bash Secretword", "x")
    guide.note(agent)
    text = readme(agent, sid)
    assert "secret" not in text.lower() and guide.ENCRYPTED in text and "- [ ] task 1" in text and "outputs/" in text


def test_memory_purge_finds_erased_words_in_the_guide_and_the_log(home, tmp_path):
    from axon.memory import purge
    agent, sid = chat(tmp_path)
    say(agent, "remember Zebrafinch Quartz please")
    agent.subagents.register("Zebrafinch Quartz job")
    guide.note(agent)
    found = {p.name for p in purge._others(home, [])}
    assert {"README.md", "background.log", "chat.json"} <= found
    assert "Zebrafinch" in readme(agent, sid)


def test_an_update_of_a_long_chat_is_fast(home, tmp_path):
    import time
    agent, sid = chat(tmp_path)
    for n in range(500):
        say(agent, f"question {n}")
        activity.record("tool", {"name": "Bash", "target": "ls", "input": {"command": "ls" * 50}}, agent=agent)
    guide.note(agent)
    took = []
    for n in range(5):
        say(agent, f"more {n}")
        t = time.perf_counter()
        guide.note(agent)
        took.append(time.perf_counter() - t)
    print(f"\nupdate of a 500-message chat: {sorted(took)[2] * 1000:.1f} ms")
    assert sorted(took)[0] < 0.2


# ── chat.json ──

def data(agent, sid) -> dict:
    return json.loads((agent.session.session_dir / sid / "chat.json").read_text(encoding="utf-8"))


def test_chat_json_holds_the_same_facts_in_a_set_order(home, tmp_path):
    from axon.agent import attachments
    from axon.features import memory_history
    from axon.session.checkpoint import CheckpointManager
    agent, sid = chat(tmp_path)
    ws = agent.settings.workspace
    folder = agent.session.session_dir / sid
    (ws / "a.py").write_text("old\n")
    (ws / "gone.py").write_text("x\n")
    (ws / "same.py").write_text("y\n")
    points = CheckpointManager(ws, sid)
    for name in ("a.py", "gone.py", "new.py", "same.py"):
        points.capture_before_edit(ws / name)
    points.commit_turn_snapshot()
    (ws / "a.py").write_text("new\n")
    (ws / "gone.py").unlink()
    (ws / "new.py").write_text("n\n")
    activity.record("turn_start", {"asked": "why does the build fail?", "model": "m-1"}, agent=agent)
    activity.record("turn_end", {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.25}, agent=agent)
    attachments.keep("mention", "", "a.py", came_from=str(ws / "a.py"), size=4, chip="@a.py")
    with memory_history.writing_as("auto-capture", sid):
        memory_history.record(ws, "auto/build.md", None, "---\nname: Build\ntype: project\n---\n\n- uses make\n", "write")
    activity.record("memory", {"scope": "project", "text": "tests need a key"}, agent=agent)
    agent.subagents.register("Find the failing tests")
    guide.note(agent)
    view = data(agent, sid)
    assert list(view) == ["title", "project", "folder", "started", "last_message", "open_again", "model", "messages",
                          "uploads", "background", "memories", "files_changed", "tokens", "cost_usd"]
    assert list(view["messages"][0]) == ["number", "at", "text"]
    assert list(view["uploads"][0])[:5] == ["number", "kind", "name", "file", "sent_with"]
    assert list(view["background"][0]) == ["id", "kind", "what", "started", "ended", "state", "took", "output"]
    assert {(f["path"], f["how"]) for f in view["files_changed"]} == {("a.py", "edited"), ("gone.py", "deleted"), ("new.py", "created")}
    assert [(m["action"], m["text"], m["file"]) for m in view["memories"]] == [
        ("saved", "uses make", "memory/build.md"), ("saved", "tests need a key", "project memory")]
    assert view["model"] == "m-1" and view["tokens"] == {"input": 10, "output": 5} and view["cost_usd"] == 0.25
    text = readme(agent, sid)
    assert "## What you uploaded" in text and "| @file: a.py | not sent |" in text
    assert "## Memories from this chat" in text and "saved in `memory/build.md`: uses make" in text
    assert re.search(r"## Files this chat changed\n\n- `a.py` edited, \d\d:\d\d\n- `gone.py` deleted, ", text) and "same.py" not in text
    with memory_history.writing_as("auto-capture", sid):
        memory_history.record(ws, "auto/build.md", "- uses make\n", "", "forget")
    guide.note(agent)
    assert data(agent, sid)["memories"][-1] == {**data(agent, sid)["memories"][-1], "action": "forgot", "text": ""}


def test_an_encrypted_chat_has_no_words_in_chat_json(home, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse battery staple")
    from axon.agent import attachments
    agent, sid = chat(tmp_path, "my secret plan")
    say(agent, "Secret question")
    attachments.keep("mention", "", "Secretfile.py", came_from="/x/Secretfile.py", size=4)
    activity.record("memory", {"scope": "project", "text": "Secret note"}, agent=agent)
    guide.note(agent)
    raw = (agent.session.session_dir / sid / "chat.json").read_text()
    assert "secret" not in raw.lower() and data(agent, sid)["note"] == guide.ENCRYPTED
    assert "secret" not in readme(agent, sid).lower()


# ── the project and home guides ──

def test_the_project_and_home_guides_list_chats_and_projects(home, tmp_path):
    agent, sid = chat(tmp_path, "why does the | build ``` fail?")
    ws = agent.settings.workspace
    layout.startup(ws)
    project = (storage.project_dir(ws) / "README.md").read_text(encoding="utf-8")
    assert f"[why does the \\| build \\`\\`\\` fail?](sessions/{sid}/) | 1 |" in project
    text = (home / "README.md").read_text(encoding="utf-8")
    assert text.startswith("# Your Axon folder") and f"(projects/{storage.project_key(ws)}/README.md)" in text
    assert [ln for ln in text.splitlines() if ln.startswith("## ")] == [          # only what is there: no key, no memory yet
        "## Your chats", "## What ran in the background", "## Your settings", "## Everything else", "## In a project's folder",
        "## In a chat's folder", "## Keeping, backing up, deleting"]
    assert "Not there yet: `settings.json` (user settings)" in text and "| `logs` |" in text and "`bug-reports`" not in text
    agent.session.rename_session("Build fix")
    assert "[Build fix](sessions/" in (storage.project_dir(ws) / "README.md").read_text(encoding="utf-8")
    assert re.search(r"\| \d+ \w{3} \d{4} \| 1 \|", (home / "README.md").read_text(encoding="utf-8"))
    say(agent, "why does it fail?")
    guide.note(agent)
    layout.refresh_guides(ws)
    assert f"(sessions/{sid}/README.md)" in (storage.project_dir(ws) / "README.md").read_text(encoding="utf-8")
    agent.session.delete_session(sid)
    assert sid not in (storage.project_dir(ws) / "README.md").read_text(encoding="utf-8")
    assert re.search(r"\| \d+ \w{3} \d{4} \| 0 \|", (home / "README.md").read_text(encoding="utf-8"))


def test_the_project_guide_has_no_titles_when_encrypted(home, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse battery staple")
    agent, sid = chat(tmp_path, "my secret plan")
    layout.refresh_project_readme(agent.settings.workspace)
    text = (storage.project_dir(agent.settings.workspace) / "README.md").read_text(encoding="utf-8")
    assert "Encrypted chat" in text and "secret plan" not in text
