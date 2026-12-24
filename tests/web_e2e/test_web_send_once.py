"""The page sends each message once, whatever the network does, and shows what a crash left unsent."""
import json
import signal

from app import Gate, idle, new_chat, rules, send

FEED = "document.querySelector('.pane.on .feed')"
# The server gets the message, the page does not get the answer, `n` times.
LOSE = """window.__sent = []; window.__lose = %d; const real = window.fetch;
window.fetch = async (url, o) => { const r = await real(url, o);
  if (String(url).includes('/api/chat/send')) { window.__sent.push(JSON.parse(o.body).client_id); if (window.__lose-- > 0) throw new TypeError('lost'); }
  return r; }; 0"""


def test_a_lost_answer_does_not_send_the_message_twice(app, browser):
    app.script(rules)
    sid, p = new_chat(app, browser)
    p.js(LOSE % 2)
    send(p, "only once please")
    p.wait(f"{FEED}.innerText.includes('OK, noted.')", timeout=60)
    p.wait("window.__sent.length === 3", timeout=30)     # the answer can show before the last retry is sent
    idle(app, sid)
    p.pause(0.6)
    ids = p.js("window.__sent")
    assert len(ids) == 3 and len(set(ids)) == 1 and len(ids[0]) >= 8
    assert p.count(".pane.on .feed .entry.u") == 1 and p.text(".pane.on .feed").count("OK, noted.") == 1
    # the page gives up, the person presses Send again: still the same message
    p.js("window.__sent = []; window.__lose = 4; 0")
    send(p, "a second one")
    p.wait(f"{FEED}.innerText.includes('Could not send this message')", timeout=60)
    p.key("Enter")
    p.wait("window.__sent.length === 5", timeout=30)
    idle(app, sid)
    p.pause(0.6)
    assert len(set(p.js("window.__sent"))) == 1
    users = [e for e in app.api(f"/api/session/{sid}/events")["events"] if e["type"] == "user"]
    assert [u["data"]["text"] for u in users] == ["only once please", "a second one"]
    # the same words again later are a new message
    send(p, "a second one")
    p.wait(f"{FEED}.innerText.split('OK, noted.').length === 4", timeout=60)
    p.close()


def test_a_message_that_a_crash_left_is_shown_and_sent_by_the_person(app, browser):
    gate = Gate()
    app.script(lambda req: [{"text": "Alpha one. "}, {"delay": gate}, {"text": "End."}])
    try:
        sid, p = new_chat(app, browser)
        send(p, "first")
        assert gate.reached.wait(60)
        for text in ("wait for me", "not me"):
            app.api("/api/chat/send", {"session": sid, "text": text, "steer": False})
        app.stop(signal.SIGKILL)
        app.start()
        app.script(rules)
        p.wait("document.querySelectorAll('.pane.on .heldbox .held').length === 2", timeout=60, what="the unsent messages")
        box = p.text(".pane.on .heldbox")
        assert "Waiting (not sent)" in box and "wait for me" in box and "not me" in box
        p.wait(f"{FEED}.innerText.includes('Nothing was run again')", what="what happened to the turn")
        p.js("[...document.querySelectorAll('.pane.on .heldbox .held')].find(e => e.innerText.includes('not me')).querySelectorAll('button')[1].click()")
        p.wait("document.querySelectorAll('.pane.on .heldbox .held').length === 1")
        assert app.api(f"/api/chat/state?session={sid}&create=0")["none"]              # nothing runs by itself
        p.js("document.querySelector('.pane.on .heldbox .held button').click()")
        p.wait(f"{FEED}.innerText.includes('OK, noted.')", timeout=60)
        idle(app, sid)
        p.wait("document.querySelector('.pane.on .heldbox').hidden", timeout=30)
        said = p.text(".pane.on .feed")
        assert said.count("wait for me") == 1 and "not me" not in said, json.dumps(said)
        p.close()
    finally:
        gate.open()
