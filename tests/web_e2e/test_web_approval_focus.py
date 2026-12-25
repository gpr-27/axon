"""A card that appears by itself (permission, question, plan, MCP request) never takes the keyboard from someone typing,
and no key that was on its way to the message box can answer it."""
import pytest

from app import BOX, idle, new_chat, send

CARD = ".pane.on .approve"
KEYS = "Ctrl+Shift+Enter"


def _go_to_card(p) -> None:
    p.key("Enter", ctrl=True, shift=True)


def _wait_card(p, n: int = 1) -> None:
    p.wait(f"document.querySelectorAll('{CARD}').length === {n}", what="the card")


def _stop(app, sid: str, p) -> None:
    app.api("/api/chat/stop", {"session": sid})
    idle(app, sid)
    p.close()


def test_typing_while_approvals_arrive_answers_nothing(app, browser):
    sid, p = new_chat(app, browser)
    send(p, "TOUCH the files")
    text = "and also please add a docstring to it when you are done ok thanks"
    p.type(text, delay=0.06)
    _wait_card(p)
    p.type(" bye bye ", delay=0.02)
    p.pause(0.6)
    assert p.js(f"{BOX}.value") == text + " bye bye "
    assert p.js(f"document.activeElement === {BOX}")
    assert p.count(CARD) == 1 and not (app.ws / "made1.txt").exists()
    assert len(app.api(f"/api/chat/state?session={sid}&create=0")["pending"]) == 1
    # it is announced, and the announcement and the card both say how to get there
    assert "Bash" in p.text("[role=alert]") and KEYS in p.text("[role=alert]")
    assert KEYS in p.text(f"{CARD} .ap-key")
    # the shortcut goes to the card, not to a button, and types nothing into the box
    _go_to_card(p)
    assert p.js(f"document.activeElement === document.querySelector('{CARD}')")
    p.key("Enter")
    p.key("Space")
    p.pause(0.4)
    assert p.count(CARD) == 1 and p.js(f"{BOX}.value") == text + " bye bye "
    # then the keyboard answers it, on purpose: Tab passes the command and reaches the first button
    for _ in range(3):
        p.key("Tab")
        if p.js("document.activeElement.tagName") == "BUTTON":
            break
    assert p.js("document.activeElement.innerText") == "Allow once"
    p.key("Enter")
    p.wait("document.querySelector('.pane.on .feed').innerText.includes('You allowed this once')")
    p.wait(f"document.querySelector('{CARD}')?.innerText.includes('made2.txt')", what="the second request")
    _stop(app, sid, p)
    assert (app.ws / "made1.txt").exists() and not (app.ws / "made2.txt").exists()
    assert p.problems == []


def test_keys_are_ignored_just_after_a_card_takes_focus(app, browser):
    sid, p = new_chat(app, browser)
    # nobody is typing: focus is nowhere, so the card may take it; keys already on their way are dropped
    p.js(f"(() => {{ window.__hit = 0; new MutationObserver(() => {{ const b = document.querySelector('{CARD} button'); if (!b || window.__hit) return; "
         "window.__hit = 1; for (const k of ['Enter', ' ']) for (const t of ['keydown', 'keyup']) window.__free = b.dispatchEvent(new KeyboardEvent(t, "
         "{ key: k, bubbles: true, cancelable: true })) || window.__free; }).observe(document.body, { childList: true, subtree: true }); })()")
    send(p, "TOUCH now")
    p.wait(f"{BOX}.value === '' && !{BOX}.closest('.composer').querySelector('button:disabled')")
    p.js("document.activeElement.blur()")
    p.wait("window.__hit === 1")
    assert not p.js("window.__free")                   # every one of those keys was cancelled before it reached the button
    p.wait(f"document.activeElement === document.querySelector('{CARD}')")
    p.pause(0.7)
    p.key("Tab")
    p.key("Enter", repeat=True)                        # a key that is still held down is not an answer either
    p.pause(0.3)
    assert p.count(CARD) == 1
    _stop(app, sid, p)


def test_a_question_leaves_the_cursor_where_it_is(app, browser):
    sid, p = new_chat(app, browser)
    send(p, "ASK me")
    p.type("half a thought", delay=0.03)
    _wait_card(p)
    p.type(" and the rest", delay=0.02)
    p.key("Enter")                                     # sends the message; it does not answer the question
    p.pause(0.4)
    assert p.count(CARD) == 1 and p.text(CARD).count("Which database?") == 1
    assert p.js(f"document.activeElement === {BOX}") and "Which database?" in p.text("[role=alert]")
    _go_to_card(p)
    p.pause(0.6)
    p.js(f"document.querySelector('{CARD} .q-own').focus()")
    p.type("DuckDB")
    p.key("Enter")
    p.wait("document.querySelector('.pane.on .feed').innerText.includes('Answered: DuckDB')")
    _stop(app, sid, p)


@pytest.mark.parametrize("word, said", [("PLAN first", "plan is ready"), ("PICK one", "tracker")])
def test_plan_and_mcp_cards_behave_the_same(app, browser, word, said):
    sid, p = new_chat(app, browser)
    send(p, word)
    p.type("typing", delay=0.03)
    _wait_card(p)
    p.type(" on ")
    p.key("Space")
    assert p.js(f"{BOX}.value") == "typing on  " and p.count(CARD) == 1
    assert p.js(f"document.querySelector('{CARD}').getAttribute('role')") == "alertdialog"
    assert said in p.text("[role=alert]").lower() and KEYS in p.text("[role=alert]")
    _go_to_card(p)
    assert p.js(f"document.activeElement === document.querySelector('{CARD}')")
    _stop(app, sid, p)
