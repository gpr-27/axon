"""A phone, from the link to the chat and out again: a real browser at phone size, over real TLS, against a real server."""
from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest
from app import BOX, answers, new_chat, send

SHOTS = os.environ.get("AXON_TEST_SHOTS", "")          # a folder to keep screenshots in, for looking at them
FEED = "document.querySelector('.pane.on .feed')"


def shot(p, name: str) -> None:
    if SHOTS:
        p.shot(Path(SHOTS) / f"{name}.png")


@pytest.fixture
def link(app):
    """Phone access on loopback, not on the network this computer happens to be in."""
    r = app.api("/api/phone", {"action": "pair", "ip": "127.0.0.1"})
    assert r["link"].startswith("https://127.0.0.1:")
    yield r["link"]
    app.api("/api/phone", {"action": "revoke_all"})
    app.api("/api/phone", {"action": "stop"})


def phone_page(browser, url: str):
    p = browser.page(390, 844, phone=True)
    p.cdp("Security.setIgnoreCertificateErrors", {"ignore": True})        # what "visit this website" does on a phone
    p.goto(url)
    return p


def fits(p) -> bool:
    return p.js("document.documentElement.scrollWidth <= innerWidth")


def test_a_phone_pairs_chats_and_is_signed_out(app, browser, link):
    sid, desk = new_chat(app, browser)
    p = phone_page(browser, link)
    p.wait("document.getElementById('code') && document.getElementById('code').value.length === 10")
    assert "#" not in p.js("location.href") and fits(p)                   # the code is gone from the address
    shot(p, "phone-1-pair")
    p.js("document.getElementById('name').value = 'Test phone'")
    p.click(".go")
    p.wait("!document.getElementById('match').hidden")
    digits = p.text("#digits").strip()
    shot(p, "phone-2-digits")
    # the computer: the same digits and the name
    desk.js("document.querySelector('.tbicons [aria-label=\"More\"]').click()")
    desk.wait("[...document.querySelectorAll('button')].some(b => /Open on your phone/.test(b.innerText))")
    desk.js("[...document.querySelectorAll('button')].find(b => /Open on your phone/.test(b.innerText)).click()")
    desk.wait("!!document.querySelector('.phone-box .phone-digits')")
    assert desk.text(".phone-box .phone-digits").strip() == digits and "Test phone wants to pair" in desk.text(".phone-box")
    assert "goes to this request" not in desk.text(".phone-box")          # only a press on Allow lets a phone in, no shortcut
    shot(desk, "desk-1-ask")
    desk.click(".phone-box .approve .btn", "Allow")
    # the phone goes on by itself
    p.wait(f"!!{BOX}", what="the chat on the phone")
    assert p.js("location.pathname") == "/" and "#k=" not in p.js("location.href") and fits(p)
    assert p.js("document.documentElement.classList.contains('no-control')")
    p.wait("!document.querySelector('.pane.on .composer textarea').placeholder.includes('shell')")
    p.js("document.querySelector('.tbicons [aria-label=\"More\"]').click()")
    p.wait("!!document.querySelector('.wbmenu')")
    menu = p.text(".wbmenu")                                              # nothing that would need the computer's say
    assert "Progress" in menu and "Terminal" not in menu and "Browser (preview" not in menu
    p.key("Escape")
    p.js(f"location.hash = '#/chat/{sid}'")
    p.wait(f"document.querySelector('.pane.on') && !!{BOX}")
    send(p, "hello from the phone")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    shot(p, "phone-3-chat")
    p.wait("!!document.querySelector('.pane.on .mxa')")        # a change of model is refused from a phone: no visible button offers it
    assert p.js("[...document.querySelectorAll('.pane.on .mxa button[aria-haspopup]')].every(b => getComputedStyle(b).display === 'none')")
    desk.wait("document.querySelector('.phone-box .phone-dev') && document.querySelector('.phone-box').innerText.includes('connected now')")
    desk.click(".phone-dev summary")
    shot(desk, "desk-2-devices")
    assert not [x for x in p.problems if "exception" in x]
    # signed out: the phone says so and how to pair again, and says nothing about terminals or tabs
    desk.click(".phone-dev .mini", "Sign out")
    desk.wait("[...document.querySelectorAll('button')].some(b => b.innerText.trim() === 'Sign out' && !b.closest('.phone-box'))")
    desk.js("[...document.querySelectorAll('button')].filter(b => b.innerText.trim() === 'Sign out' && !b.closest('.phone-box')).pop().click()")
    p.wait("location.pathname === '/pair' && document.body.innerText.includes('This phone is signed out')", what="the signed-out page")
    text = p.js("document.body.innerText")
    assert "Open on your phone" in text and "This tab" not in text and fits(p)
    shot(p, "phone-4-signed-out")
    p.close()
    desk.close()


def test_answers_on_a_phone(app, browser, link):
    """Allow once and Deny are there; the choices that make a standing rule are not, because the server refuses them."""
    p = phone_page(browser, link)
    p.wait("document.getElementById('code') && document.getElementById('code').value.length === 10")
    p.click(".go")
    p.wait("!document.getElementById('match').hidden")
    w = app.api("/api/phone")["waiting"][0]
    app.api("/api/phone", {"action": "allow", "id": w["id"]})
    p.wait(f"!!{BOX}")
    send(p, "TOUCH")
    p.wait("!!document.querySelector('.approve[id^=\"ap-\"]')")
    shown = p.js("[...document.querySelectorAll('.approve[id^=\"ap-\"] .acts .btn')].filter(b => b.getClientRects().length).map(b => b.innerText.trim())")
    assert len(shown) == 2 and not any("lways" in s for s in shown), shown
    shot(p, "phone-5-approve")
    p.click(".approve[id^=\"ap-\"] .btn.primary")
    app_root = app.ws / "made1.txt"
    p.wait("[...document.querySelectorAll('.approve[id^=\"ap-\"]')].length > 0")
    for _ in range(200):
        if app_root.exists():
            break
        p.pause(0.05)
    assert app_root.exists()
    for route in ("terminal", "settings", "extensions"):                  # no dead ends: a plain word, not an endless spinner
        p.js(f"location.hash = '#/{route}'")
        p.pause(0.8)
        assert fits(p), route
        shot(p, f"phone-6-{route}")
    assert not [x for x in p.problems if "exception" in x], p.problems
    p.close()


def test_a_refused_and_a_used_code_say_what_to_do(app, browser, link):
    p = phone_page(browser, link)
    p.wait("document.getElementById('code') && document.getElementById('code').value.length === 10")
    p.click(".go")
    p.wait("!document.getElementById('match').hidden")
    app.api("/api/phone", {"action": "deny", "id": app.api("/api/phone")["waiting"][0]["id"]})
    p.wait("document.getElementById('say').innerText.includes('The computer said no')")
    assert p.js("!document.getElementById('pair').hidden")                # and the form is back for another code
    q = phone_page(browser, link)                                         # the same link once more
    q.wait("document.getElementById('code') && document.getElementById('code').value.length === 10")
    q.click(".go")
    q.wait("document.getElementById('say').innerText.includes('already used')")
    shot(q, "phone-7-used")
    p.close()
    q.close()


def paired(app, browser, link):
    p = phone_page(browser, link)
    p.wait("document.getElementById('code') && document.getElementById('code').value.length === 10")
    p.click(".go")
    p.wait("!document.getElementById('match').hidden")
    app.api("/api/phone", {"action": "allow", "id": app.api("/api/phone")["waiting"][0]["id"]})
    p.wait(f"!!{BOX}")
    return p


def test_back_closes_what_is_open_and_leaves_the_chat_alone(app, browser, link):
    sid = app.api("/api/chat/new", {})["session"]
    p = paired(app, browser, link)
    p.js(f"location.hash = '#/chat/{sid}'")
    p.wait(f"location.hash.includes('{sid}') && !!{BOX}")
    for button, layer in (('.tbicons [aria-label="More"]', ".wbmenu"), (".top .ctitle", ".wbmenu")):
        p.js(f"document.querySelector('{button}').click()")
        p.wait(f"!!document.querySelector('{layer}') && history.state && history.state.axLayer")
        p.js("history.back()")
        p.wait(f"!document.querySelector('{layer}') && !history.state")
        assert sid in p.js("location.hash")
    p.js("[...document.querySelectorAll('.tbicons button')].find(b => b.getAttribute('aria-label') === 'More').click()")
    p.click(".wbmenu button", "Progress")                                 # a menu that opens a panel: one step for both
    p.wait("document.body.classList.contains('drawer-right')")
    p.js("history.back()")
    p.wait("!document.body.classList.contains('drawer-right')")
    assert sid in p.js("location.hash")
    p.close()


def test_a_sleeping_computer_is_named_and_nothing_is_lost_or_doubled(app, browser, link):
    p = paired(app, browser, link)
    p.js(f"location.hash = '#/chat/{app.api('/api/chat/new', {})['session']}'")
    p.pause(1)
    send(p, "hello")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    app.proc.send_signal(signal.SIGSTOP)
    try:
        p.wait("!document.querySelector('.ax-down').hidden", timeout=20)
        assert fits(p)
        shot(p, "phone-8-lost")
        p.js(f"{BOX}.value = 'typed meanwhile'")
    finally:
        app.proc.send_signal(signal.SIGCONT)
    p.wait("document.querySelector('.ax-down').hidden", timeout=30)
    p.reload()
    p.wait(f"{BOX} && {BOX}.value === 'typed meanwhile'")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')")
    assert len(answers(p)) == 1
    p.goto("about:blank")                                                 # the code scanned again: straight to the chat
    p.goto(app.api("/api/phone", {"action": "pair", "ip": "127.0.0.1"})["link"])
    p.wait(f"location.pathname === '/' && !!{BOX}")
    p.close()
