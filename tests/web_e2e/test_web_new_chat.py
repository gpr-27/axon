"""The page never says "New chat" while it is on another session, and a new chat is made once, when it is needed."""
from app import BOX, answers, idle, rules, send

FEED = "document.querySelector('.pane.on .feed')"



def test_the_plain_address_opens_the_current_chat_with_its_history(app, browser):
    app.script(rules)
    p = app.page(browser, "/")
    assert p.js("location.hash") in ("", "#/chat", "#/chat/")          # nothing is open yet: a new, empty chat
    p.wait("document.body.innerText.includes('New chat')")
    send(p, "remember the word pelican")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    sid = p.js("decodeURIComponent(location.hash.replace('#/chat/', ''))")
    assert sid.startswith("session_") and app.api(f"/api/chat/state?session={sid}&create=0")["session"] == sid
    idle(app, sid)
    q = app.page(browser, "/")                                          # a second visit to the plain address
    q.wait(f"{FEED}.innerText.includes('pelican')", what="the history of the current chat")
    assert q.js("decodeURIComponent(location.hash.replace('#/chat/', ''))") == sid
    send(q, "and the word heron")
    q.wait(f"{FEED}.innerText.split('OK, noted.').length === 3")
    p.wait(f"{FEED}.innerText.split('OK, noted.').length === 3", what="the same turn on the first page")
    assert len(answers(q)) == 2
    idle(app, sid)
    p.close()
    q.close()


def test_a_page_left_on_new_chat_never_joins_a_chat_opened_elsewhere(app, browser):
    app.script(rules)
    app.stop()
    app.start()                                                         # no chat is open in this server
    p = app.page(browser, "/")
    other = app.api("/api/chat/new", {})["session"]                     # opened from somewhere else meanwhile
    app.api("/api/chat/send", {"session": other, "text": "a secret plan"})
    idle(app, other)
    p.pause(4.5)                                                        # longer than the page's state poll
    send(p, "my own words")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    mine = p.js("decodeURIComponent(location.hash.replace('#/chat/', ''))")
    assert mine and mine != other and "secret plan" not in p.text(".pane.on .feed")
    idle(app, mine)
    assert p.count(".pane.on .feed .entry.u") == 1
    p.reload()
    p.wait(f"!!{BOX} && {FEED}.innerText.includes('my own words')")
    assert p.count(".pane.on .feed .entry.u") == 1 and len(answers(p)) == 1
    p.close()
