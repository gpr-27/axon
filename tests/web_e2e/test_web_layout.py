"""The message box and the chat around it keep their places: on a desktop and on a phone, idle, while typing and while Axon works."""
import pytest

from app import BOX, Gate, idle, new_chat, rules, send

SIZES = pytest.mark.parametrize("size", [(1440, 900, False), (390, 844, True)], ids=["desktop", "phone"])
FEED = "document.querySelector('.pane.on .feed')"
TABLE = "| Setting | Where it is read | Changed by |\n|---|---|---|\n| `timeout_seconds` | `axon/net/client.py` | configuration |\n\n"
LONG = TABLE + "Some words to fill the page. " * 120 + "\n\nThe very last line."
LINES = "\n".join(f"line {i}" for i in range(1, 25))


def rect(p, sel):
    """x, y, right, bottom of the visible element."""
    return p.js(f"(() => {{ const r = [...document.querySelectorAll({sel!r})].filter(e => e.getClientRects().length).pop().getBoundingClientRect(); return [r.x, r.y, r.right, r.bottom]; }})()")


def put(p, text):
    p.js(f"{BOX}.focus(); {BOX}.select()")
    p.cdp("Input.insertText", {"text": text})
    p.pause(0.3)


def fits(p):
    """The box is inside the window, nothing sticks out sideways, and the end of the chat is above the box."""
    w, h, sw = p.js("[innerWidth, innerHeight, document.documentElement.scrollWidth]")
    bar, feed = rect(p, ".pane.on .composer"), rect(p, ".pane.on .feed")
    assert sw <= w and bar[0] >= 0 and bar[2] <= w and bar[3] <= h and feed[3] <= bar[1]
    assert p.js(f"{FEED}.scrollHeight - {FEED}.scrollTop - {FEED}.clientHeight") < 3
    kids = p.js("(() => { const b = document.querySelector('.pane.on .composer').getBoundingClientRect(); return [...document.querySelectorAll('.pane.on .cbar button')]"
                ".filter(e => e.getClientRects().length && !e.closest('.cfoot')).map(e => { const r = e.getBoundingClientRect(); return [e.innerText, r.x >= b.x && r.right <= b.right + 1 && r.bottom <= b.bottom + 1]; }); })()")
    assert all(ok for _, ok in kids), kids
    return bar


@pytest.fixture
def long_chat(app):
    app.script(lambda req: [{"text": LONG}])
    sid = app.api("/api/chat/new", {})["session"]
    app.api("/api/chat/send", {"text": "tell me", "session": sid})
    idle(app, sid)
    yield sid
    app.script(rules)


@SIZES
def test_the_box_grows_without_covering_the_chat(app, browser, long_chat, size):
    w, h, phone = size
    p = app.page(browser, f"/#/chat/{long_chat}", width=w, height=h, phone=phone)
    p.wait(f"{FEED}.innerText.includes('The very last line.')")
    p.pause(0.5)
    one = fits(p)
    assert not phone or one[3] - one[1] < 110, one                            # a phone keeps its room for the chat
    assert one[2] - rect(p, ".pane.on #send-btn")[2] < 20                    # Send is at the right edge
    put(p, "One line")
    assert abs(fits(p)[1] - one[1]) < 1                                      # the first letter does not move the box
    put(p, LINES)
    many = fits(p)
    assert many[1] < one[1] - 60 and many[3] - many[1] < h * 0.55
    assert p.js(f"{BOX}.scrollHeight > {BOX}.clientHeight + 100 && {BOX}.scrollTop > 0")          # the rest scrolls inside, at the caret
    put(p, "x" * 400)
    fits(p)
    p.cdp("Emulation.setDeviceMetricsOverride", {"width": w, "height": h // 2, "deviceScaleFactor": 1, "mobile": phone})     # a keyboard, or a turned phone
    p.pause(0.5)
    fits(p)
    p.close()


@SIZES
def test_the_turn_head_sticks_to_the_top_and_tables_keep_their_words(app, browser, long_chat, size):
    w, h, phone = size
    p = app.page(browser, f"/#/chat/{long_chat}", width=w, height=h, phone=phone)
    p.wait(f"{FEED}.innerText.includes('The very last line.')")
    p.pause(0.5)
    assert abs(rect(p, ".pane.on .thead")[1] - rect(p, ".pane.on .feed")[1]) < 3        # no text shows above it
    assert p.js("[...document.querySelectorAll('.pane.on .md td code')].every(c => c.getClientRects().length === 1)")
    p.close()


@SIZES
def test_the_buttons_while_axon_works(app, browser, size):
    w, h, phone = size
    gate = Gate()
    app.script(lambda req: [{"text": "Working on it. "}, {"delay": gate}, {"text": "Done."}])
    try:
        sid, p = new_chat(app, browser, width=w, height=h, phone=phone)
        send(p, "go")
        p.wait(f"{FEED}.innerText.includes('Working on it.')")
        put(p, "and the tests")
        p.wait("document.querySelector('.pane.on #send-btn').innerText === 'Add to this turn'")
        p.pause(0.3)
        bar, last = fits(p), rect(p, ".pane.on #send-btn")
        assert bar[2] - last[2] < 20
        three = [rect(p, f".pane.on .csend .btn:nth-child({i})") for i in (1, 2, 3)]
        if phone:
            assert abs(three[0][1] - three[1][1]) < 1 and last[1] >= three[0][3] and last[2] - last[0] > 300       # two side by side, the usual one under them
        else:
            assert len({round(r[1]) for r in three}) == 1                                                          # one row
        q = app.page(browser, f"/#/chat/{sid}", width=w, height=h, phone=phone)      # opened in the middle of the answer
        q.wait(f"{FEED}.innerText.includes('Working on it.')")
        assert q.js("getComputedStyle(document.querySelector('.pane.on .entry.a .mxa')).display") == "none"        # nothing to regenerate yet
        gate.open()
        idle(app, sid)
        q.wait("getComputedStyle(document.querySelector('.pane.on .entry.a .mxa')).display !== 'none'")
        q.close()
        p.close()
    finally:
        gate.open()
        app.script(rules)


@pytest.mark.parametrize("size", [(1440, 900, False), (768, 1024, True), (320, 568, True)], ids=["desktop", "tablet", "small-phone"])
def test_a_long_request_keeps_its_answers_in_sight(app, browser, size):
    w, h, phone = size
    cmd = "\n".join(f"echo line {i}" for i in range(40))
    app.script(lambda req: [{"tool": "Bash", "args": {"command": cmd, "description": "Many lines"}}] if req.messages[-1].get("role") != "tool" else [{"text": "Fine."}])
    try:
        sid, p = new_chat(app, browser, width=w, height=h, phone=phone)
        send(p, "go")
        p.wait("!!document.querySelector('.approve[id^=\"ap-\"]')")
        p.pause(0.4)
        fits(p)
        dock = rect(p, ".ax-dock")
        for sel in (".ax-dock .btn.primary", ".ax-dock .btn.danger"):
            r = rect(p, sel)
            assert r[1] >= dock[1] and r[3] <= dock[3] + 1, (sel, r, dock)
        cmd_at, acts_at = rect(p, ".ax-dock .approve pre"), rect(p, ".ax-dock .approve .acts")
        assert acts_at[1] - cmd_at[1] >= 30                                  # what is being allowed is readable without scrolling
        p.click(".ax-dock .btn.danger")
        idle(app, sid)
        p.pause(0.4)
        if phone:                                     # the actions of a message lie under it, not over it
            said, acts = rect(p, ".pane.on .entry.u .md"), rect(p, ".pane.on .entry.u .mxa")
            assert acts[1] >= said[3] - 1
        p.close()
    finally:
        app.script(rules)


def test_the_box_leaves_shell_mode_and_offers_files_and_waits_for_an_input_method(app, browser):
    app.script(rules)
    sid, p = new_chat(app, browser)
    put(p, "!true")
    assert p.js(f"{BOX}.classList.contains('shellmode')")
    p.key("Enter")
    p.wait(f"{BOX}.value === ''")
    assert not p.js(f"{BOX}.classList.contains('shellmode')") and not p.js("document.getElementById('cstatus').classList.contains('on')")
    p.wait(f"{FEED}.innerText.includes('exit 0')")
    idle(app, sid)
    put(p, "look at @")
    p.wait("document.querySelector('.pane.on .pop:not([hidden])')?.innerText.includes('app.py')", what="the files after a bare @")
    p.key("Escape")
    before = p.count(".pane.on .feed .entry.u")
    put(p, "nihongo")
    p.js(f"{BOX}.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', keyCode: 229, bubbles: true, cancelable: true }}))")       # Safari: Enter that ends a composition
    p.pause(0.4)
    assert p.js(f"{BOX}.value") == "nihongo" and p.count(".pane.on .feed .entry.u") == before
    p.close()


def test_the_box_stays_above_the_keyboard_and_the_home_indicator(app, browser, long_chat):
    p = app.page(browser, f"/#/chat/{long_chat}", width=390, height=844, phone=True)
    p.cdp("Emulation.setSafeAreaInsetsOverride", {"insets": {"top": 47, "bottom": 34}})
    p.wait(f"{FEED}.innerText.includes('The very last line.')")
    p.pause(0.5)
    assert fits(p)[3] <= 844 - 34 and rect(p, ".top .ctitle")[1] >= 47
    # iOS keeps the page height and only shrinks the visual viewport while its keyboard is open
    p.js("Object.defineProperty(visualViewport, 'height', { value: 480, configurable: true }); visualViewport.dispatchEvent(new Event('resize'))")
    p.wait("document.documentElement.classList.contains('kb-open')")
    put(p, LINES)
    bar = fits(p)
    assert bar[3] <= 480 and rect(p, ".pane.on .feed")[3] - rect(p, ".pane.on .feed")[1] > 90          # some of the chat stays in view
    p.close()


def test_phone_tabs_are_easy_to_hit_and_say_where_you_are(app, browser):
    sid, p = new_chat(app, browser, width=390, height=844, phone=True)
    assert p.js("[...document.querySelectorAll('.ax-tabs a')].every(a => a.getBoundingClientRect().height >= 44)")
    assert p.js("document.querySelector('.ax-tabs a[aria-current=page]').innerText") == "Chat"
    p.js(f"location.hash = '#/chat/{sid}/files'")
    p.wait("document.querySelector('.ax-tabs a[aria-current=page]')?.innerText === 'Files'")
    p.click('.wpb[aria-label="Close Files"]')                               # closing the panel gives the highlight back
    p.wait("document.querySelector('.ax-tabs a[aria-current=page]').innerText === 'Chat'")
    p.js("location.hash = '#/sessions'")
    p.wait("document.querySelector('.pane.on h1')?.innerText.includes('Sessions')")
    assert p.count(".ax-tabs a[aria-current=page]") == 0
    p.wait("[...document.querySelectorAll('.pane.on .helptip')].some(e => e.getClientRects().length)")
    r = rect(p, ".pane.on .helptip")
    assert r[2] - r[0] == r[3] - r[1]                                        # a circle
    p.close()


def test_the_chosen_tab_of_a_long_strip_is_in_sight(app, browser):
    sid, p = new_chat(app, browser, width=390, height=844, phone=True)
    p.js("location.hash = '#/extensions'")
    p.wait("[...document.querySelectorAll('.pane.on .tabs button')].some(b => b.innerText === 'Marketplace')")
    p.js("[...document.querySelectorAll('.pane.on .tabs button')].find(b => b.innerText === 'Marketplace').click()")
    seen = "(() => { const b = [...document.querySelectorAll('.pane.on .tabs button')].find(b => b.innerText === '%s'); if (!b || b.getAttribute('aria-selected') !== 'true') return false; const r = b.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; })()"
    p.wait(seen % "Marketplace")
    p.js("location.hash = '#/insights/compaction'")
    p.wait(seen % "Compaction")
    p.close()


@pytest.mark.parametrize("phone", [True, False])
def test_enter_is_a_new_line_on_a_phone_and_sends_on_a_computer(app, browser, phone):
    sid, p = new_chat(app, browser, width=390 if phone else 1280, height=844, phone=phone)
    put(p, "hello")
    kept = p.js(f"(() => {{ const e = new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true, cancelable: true }}); {BOX}.dispatchEvent(e); return !e.defaultPrevented; }})()")
    assert kept is phone                                              # not prevented: the browser puts the new line in
    assert ("Enter sends" in p.js("document.querySelector('.pane.on #cstatus').textContent")) is not phone
    p.close()


def test_send_stays_on_the_row_and_the_model_menu_names_its_provider(app, browser, long_chat):
    p = app.page(browser, f"/#/chat/{long_chat}", width=1440, height=900)
    p.wait("document.querySelector('.pane.on .composer .chat-head .steps-all')")
    p.pause(1)
    # the widest the row gets: a long model, the longest mode, and a page attached to a terminal session
    p.js("(() => { const q = s => document.querySelector('.pane.on .composer ' + s); q('.fw-model').textContent = 'deepseek-v4.1-flash-preview-thinking';"
         " q('.fw-mode').textContent = 'Runs without asking'; q('.fw-effort').textContent = 'Highest';"
         " q('.chat-status').replaceChildren(Object.assign(document.createElement('span'), {className: 'term-note', textContent: 'Terminal'})); q('.chat-head').classList.remove('idle'); })()")
    send_box, plus = rect(p, ".pane.on #send-btn"), rect(p, ".pane.on .cplus")
    assert abs((send_box[1] + send_box[3]) - (plus[1] + plus[3])) < 8, (send_box, plus)
    p.click(".pane.on .fw-model")
    p.wait("document.querySelector('.wbmenu.models .mm')")
    assert p.js("!!document.querySelector('.wbmenu.models .mh, .wbmenu.models [role=tab]')")
    p.close()
