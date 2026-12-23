"""The harness itself: a chat opens, a message is answered, and the page reports no script error."""
from app import answers, idle, new_chat, send


def test_a_message_is_answered_without_script_errors(app, browser):
    sid, p = new_chat(app, browser)
    send(p, "hello there")
    p.wait("document.querySelector('.pane.on .feed .entry.a[data-done]')")
    idle(app, sid)
    assert answers(p) == ["OK, noted."]
    assert p.text(".pane.on .feed .entry.u .md").strip() == "hello there"
    assert p.problems == []
    p.close()
