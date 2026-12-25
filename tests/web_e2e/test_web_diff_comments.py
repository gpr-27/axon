"""Comments on the lines of a diff go to the chat as one message."""
from __future__ import annotations

from app import App, idle, new_chat
from cdp import Browser


def test_comments_on_diff_lines_are_sent_as_one_message(app: App, browser: Browser) -> None:
    (app.ws / "app.py").write_text("def main():\n    print('one')\n    print('two')\n", encoding="utf-8")
    sid, p = new_chat(app, browser)
    p.click("a, button", "Changes")
    p.wait("!!document.querySelector('.ch-file')")
    p.js("document.querySelector('.ch-file').click()")
    p.wait("document.querySelectorAll('.ch-line.add button.ln').length === 2")
    for i, text in enumerate(("first note", "second note")):
        p.js(f"document.querySelectorAll('.ch-line.add button.ln')[{i}].click()")
        p.wait("document.activeElement === document.querySelector('.ch-notes input')")
        p.type(text)
        p.key("Enter")
    p.click(".ch-send button", "Send to chat")
    p.wait("!!document.querySelector('.pane.on .feed .entry.a')")
    idle(app, sid)
    sent = app.llm.requests[-1].last_user_text()
    assert "app.py:2" in sent and "first note" in sent and "second note" in sent
    assert p.js("document.querySelector('.ch-notes').hidden")
