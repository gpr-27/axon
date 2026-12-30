"""The readable views in ~/.axon: the background log, the guide of a chat and chat.json."""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon import storage
from axon.agent.subagent import SubagentManager
from axon.session import activity, guide
from axon.session.store import SessionStore


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "axhome"
    h.mkdir()
    monkeypatch.setenv("AXON_HOME", str(h))
    monkeypatch.delenv("AXON_SESSION_PASSPHRASE", raising=False)
    monkeypatch.setattr(guide, "_CHATS", {})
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
                                       elapsed_s=0.0, ended_at=0.0, shell=SimpleNamespace(log_path=None, session_id=""))])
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
