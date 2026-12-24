"""Text from a phone or web page is a message: never a terminal command or a shell line (final security review, item 1)."""
from __future__ import annotations

import pytest

from test_phone_rules import c, env, llm, server  # noqa: F401  (also sets the import path)
from test_phone_rules import phone, wait_for  # noqa: F401

BAD = ("!touch hacked", "/mode bypass", "# allow all")


def busy_chat(phone, server, llm):
    llm.enqueue([{"text": "ok"}])
    sid = phone.json("POST", "/api/chat/send", {"text": "hello"})[1]["session"]
    rt = server.runtime(sid, create=False)
    wait_for(lambda: not rt.busy)
    rt.turn_active = True                                  # as while a turn runs
    return sid, rt, phone.json("POST", "/api/chat/send", {"session": sid, "text": "later"})[1]["id"]


@pytest.mark.parametrize("text", BAD)
def test_a_phone_cannot_edit_a_queued_message_into_a_command(phone, server, llm, text):
    sid, rt, qid = busy_chat(phone, server, llm)
    st, _ = phone.json("POST", "/api/chat/queue/edit", {"session": sid, "id": qid, "text": text})
    assert st == 403
    assert [i.text for i in rt.agent.message_queue.items] == ["later"]


@pytest.mark.parametrize("route", ["edit", "now", "send"])
def test_queue_work_from_a_phone_runs_in_default_mode(phone, server, llm, route):
    sid, rt, qid = busy_chat(phone, server, llm)
    rt.agent.set_mode("bypass")
    phone.json("POST", f"/api/chat/queue/{route}", {"session": sid, "id": qid, "text": "other words"})
    assert rt.agent.settings.mode == "default"


def test_a_resent_message_is_checked_by_its_stored_text(phone, server, llm):
    sid, rt, _ = busy_chat(phone, server, llm)
    row, _new = server.core.store.accept_input(sid, "!touch hacked", boot="gone")
    st, _ = phone.json("POST", "/api/chat/send", {"session": sid, "input": row["id"]})
    assert st == 403


@pytest.mark.parametrize("text", BAD)
def test_the_terminal_never_runs_queued_client_text(phone, server, llm, env, monkeypatch, text):
    from axon import cli
    from axon.agent.queue_ops import apply
    from axon.agent.state import from_client
    from axon.ui.render import Renderer
    sid, rt, qid = busy_chat(phone, server, llm)
    with from_client():
        assert apply(rt.agent, "edit", qid, text)[0]
    rt.turn_active = False
    ran = []
    monkeypatch.setattr(cli, "_run_agent_turn", lambda agent, renderer, line, *a: ran.append(line))
    for name in ("_shell_into_context", "_quick_memory"):
        monkeypatch.setattr(cli, name, lambda *a, **k: pytest.fail("ran as a command"))
    monkeypatch.setattr("axon.commands.builtin.dispatch_command", lambda *a, **k: pytest.fail("ran as a command"))
    cli.drain_queue(rt.agent, Renderer())
    assert ran == [text]


def test_the_queue_file_remembers_that_text_came_from_a_client(tmp_path):
    from axon.agent.state import MessageQueue, from_client
    q = MessageQueue()
    q.bind(lambda: tmp_path / "queue.json")
    with from_client():
        q.push("!rm -rf .")
    q.push("typed here")
    back = MessageQueue()
    back.bind(lambda: tmp_path / "queue.json")
    back.restore()
    assert [i.remote for i in back.items] == [True, False]
