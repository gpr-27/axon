"""What waits for an answer is what the server says waits: after a reload, after Stop, and with two pages open."""
from app import BOX, idle, new_chat, send

CARD = ".pane.on .approve"


def _open_card(app, browser, text="TOUCH the files"):
    sid, p = new_chat(app, browser)
    send(p, text)
    p.wait(f"document.querySelectorAll('{CARD}').length === 1", what="the card")
    return sid, p


def _feed(p) -> str:
    return p.text(".pane.on .feed")


def test_a_reload_draws_only_the_request_that_still_waits(app, browser):
    sid, p = _open_card(app, browser)
    p.click(f"{CARD} button", "Allow once")
    p.wait(f"document.querySelectorAll('{CARD}').length === 1 && document.querySelector('{CARD}').innerText.includes('made2.txt')", what="the second request")
    p.reload()
    p.wait(f"document.querySelectorAll('{CARD}').length > 0", what="the card after the reload")
    p.pause(0.5)
    assert p.count(CARD) == 1 and "made2.txt" in p.text(CARD)
    p.click(f"{CARD} button", "Deny")
    p.wait(f"document.querySelectorAll('{CARD}').length === 0")
    idle(app, sid)
    assert not (app.ws / "made2.txt").exists()
    p.close()


def test_a_question_is_still_there_after_a_reload(app, browser):
    sid, p = _open_card(app, browser, "ASK me")
    p.reload()
    p.wait(f"document.querySelectorAll('{CARD} .q-own').length === 1", what="the question after the reload")
    p.click(f"{CARD} label", "SQLite")
    p.click(f"{CARD} button", "Answer")
    p.wait("document.querySelector('.pane.on .feed').innerText.includes('Answered: SQLite')")
    idle(app, sid)
    p.close()


def test_stop_removes_the_card_for_good(app, browser):
    sid, p = _open_card(app, browser)
    p.js(f"{BOX}.focus()")
    app.api("/api/chat/stop", {"session": sid})
    p.wait(f"document.querySelectorAll('{CARD}').length === 0")
    idle(app, sid)
    p.reload()
    p.pause(0.8)
    assert p.count(CARD) == 0 and p.count(".pane.on .mk.wait") == 0
    p.close()


def test_the_second_page_learns_who_answered(app, browser):
    sid, p = _open_card(app, browser)
    q = app.page(browser, f"/#/chat/{sid}")
    q.wait(f"document.querySelectorAll('{CARD}').length === 1", what="the card on the second page")
    (aid,) = app.api(f"/api/chat/state?session={sid}&create=0")["pending"]
    p.click(f"{CARD} button", "Deny")
    q.wait(f"document.querySelectorAll('{CARD}').length === 0 && document.querySelector('.pane.on .feed').innerText.includes('You denied this')")
    import json
    st, _, raw = app.http("POST", "/api/chat/approval", {"session": sid, "id": aid, "choice": "once"})
    d = json.loads(raw)
    assert st == 409 and (d["choice"], d["by"]) == ("deny", "this computer") and "already answered" in d["error"]
    idle(app, sid)
    p.close()
    q.close()
