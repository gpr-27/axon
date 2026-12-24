"""The waiting messages: saved, held after a restart, never re-sent, and only the person's are listed or changed."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from axon.agent import queue_ops
from axon.agent.state import MessageQueue
from axon.ui.footer import PinnedFooter


def _queue(path):
    q = MessageQueue()
    q.bind(lambda: path)
    return q


def test_typed_messages_survive_a_restart_and_wait_for_the_person(tmp_path):
    path = tmp_path / "queue.json"
    q = _queue(path)
    q.push("one")
    q.push("report", origin="agent", sender="sub-1")
    q.push("kept by the runtime", stored=True)
    again = _queue(path)
    assert again.restore() == 1 and again.restore() == 0
    assert again.items[0].text == "one" and again.pop_turn() == [] and not again.has_steer()
    assert again.release() == 1
    assert [it.text for it in again.pop_turn()] == ["one"]
    assert path.exists()                      # until it is in the transcript
    again.commit()
    assert not path.exists()


def test_a_stop_before_the_transcript_is_written_puts_the_message_back(tmp_path):
    q = _queue(tmp_path / "queue.json")
    q.push("a", steer=True)
    assert [it.text for it in q.drain_steer()] == ["a"]
    q.requeue_uncommitted()
    assert [it.text for it in q.drain_steer()] == ["a"]
    q.commit()
    q.requeue_uncommitted()
    assert len(q) == 0


def test_edit_reorder_send_now_and_agent_items_are_left_alone(tmp_path):
    q = _queue(tmp_path / "queue.json")
    a, r, b = q.push("a"), q.push("report", origin="agent"), q.push("b", steer=True)
    stopped = []
    agent = SimpleNamespace(message_queue=q, cancel_current_turn=lambda: stopped.append(1), busy=True)
    assert queue_ops.command(agent, f"edit {a.id} new words") == (True, f"Changed #{a.id}")
    assert queue_ops.command(agent, f"up #{b.id}")[0]
    assert [it.text for it in q.yours()] == ["b", "new words"]
    assert not queue_ops.apply(agent, "drop", r.id)[0] and not q.edit(r.id, "mine now")
    assert queue_ops.apply(agent, "now", a.id)[0] and stopped and q.items[0] is a
    assert queue_ops.command(agent, "drop the tables") is None      # a message, not an action
    queue_ops.apply(agent, "clear")
    assert [it.text for it in q.items] == ["report"]


def test_footer_lists_the_persons_messages_with_clickable_actions():
    q = MessageQueue()
    a = q.push("first thing")
    q.push("SECRET REPORT", origin="agent")
    footer = PinnedFooter(SimpleNamespace(message_queue=q), lambda: "")
    footer.clickable = True
    rows = footer._queue_rows(80)
    text = "\n".join(rows)
    assert "first thing" in text and "SECRET REPORT" not in text and "1 message from subagents" in text
    row, (item_id, spots) = next(iter(footer.queue_hits.items()))
    assert item_id == a.id
    lo = next(lo for lo, _hi, op in spots if op == "drop")
    assert footer.click(row, lo) and not q.yours()


def test_resuming_another_session_does_not_mix_in_the_old_ones_messages(tmp_path):
    current = ["a"]
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    def queue():
        q = MessageQueue()
        q.bind(lambda: tmp_path / current[0] / "queue.json")
        return q

    queue().push("deploy project A")
    q = queue()
    q.restore()                      # A is resumed
    current[0] = "b"
    q.restore()                      # then /resume B
    q.push("note in B")

    assert [i.text for i in q.items] == ["note in B"]
    assert "deploy" not in (tmp_path / "b" / "queue.json").read_text()
    assert "deploy project A" in (tmp_path / "a" / "queue.json").read_text()


def test_a_new_session_leaves_the_old_queue_file_alone(tmp_path):
    q = _queue(tmp_path / "queue.json")
    q.push("still to do")
    assert q.pop_turn()              # "/clear" itself is handed out like this
    q.push("held one")

    q.detach()

    assert not q.items
    assert [r["text"] for r in __import__("json").loads((tmp_path / "queue.json").read_text())] == ["held one"]


def test_clear_keeps_the_old_sessions_held_messages(workspace, monkeypatch, tmp_path):
    from fakes import FakeProvider
    from test_core_helpers import make_agent

    from axon.agent.queue_ops import queue_path
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    agent = make_agent(FakeProvider([]), workspace, mode="bypass")
    agent.message_queue.push("for later")
    old = queue_path(agent)

    agent.reset_for_new_session()

    assert not agent.message_queue.items
    assert "for later" in old.read_text()


def test_a_queued_prompt_that_the_turn_never_wrote_down_is_held(workspace, monkeypatch, tmp_path):
    from fakes import FakeProvider
    from test_core_helpers import make_agent

    from axon import cli
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    agent = make_agent(FakeProvider([]), workspace, mode="bypass")
    blocked = SimpleNamespace(blocked=True, stop=False, message="no", session_title="", suppress_original_prompt=False,
                              additional_context="")
    monkeypatch.setattr(agent, "_hook", lambda event, *_a, **_k: blocked if event == "UserPromptSubmit" else None)
    agent.message_queue.push("first words")
    agent.message_queue.push("second words")

    assert cli.drain_queue(agent, MagicMock())

    assert [(i.text, i.held) for i in agent.message_queue.items] == [("first words", True), ("second words", True)]
