"""Sessions that move between the terminal, the computer's page and a phone: S9, S10, S11, S13, S18, S19, A, mobile continuity."""
from __future__ import annotations

import os
import ssl

import pytest
from rig import bash, by_word, frames, wait

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX only")


def _asks(who, sid):
    return who.state(sid).get("asks") or []


def test_continuity_s10_s11_terminal_to_phone_and_back(svc, fake_llm):
    """Also scenario A: the terminal process is killed, the phone approves and follows up, the task goes on without the phone."""
    fake_llm.default_script = by_word(BUILD=[bash("echo one >> built.txt")], AGAIN=[bash("echo two >> built.txt")])
    svc.start()
    term = svc.env.pty(["--daemon"])                      # a real `axon --daemon` in a real terminal
    term.expect("Attached to the Axon daemon", 60)
    sid = term.screen.split("Chat ")[1].split()[0]
    term.sendline("please BUILD")
    wait(lambda: svc.state(sid).get("asks"), "the question in the daemon")
    term.proc.kill()                                       # the terminal is gone
    term.proc.wait(20)
    phone = svc.phone()
    st, listed = phone.json("GET", "/api/sessions")
    assert st == 200 and sid in str(listed)
    stream = phone.stream(sid)
    ask = _asks(phone, sid)[0]
    assert "echo one" in str(ask)
    assert phone.approve(sid, ask)[0] == 200
    wait(lambda: not phone.state(sid)["busy"], "the first turn")
    assert phone.send(sid, "now AGAIN", "follow-up-000001")[0] == 200
    ask = wait(lambda: _asks(phone, sid), "the second question")[0]
    assert phone.approve(sid, ask)[0] == 200
    stream.close()                                         # the phone leaves
    wait(lambda: not svc.state(sid)["busy"], "the task without any client")
    assert (svc.ws / "built.txt").read_text() == "one\ntwo\n"
    assert phone.send(sid, "now AGAIN", "follow-up-000001")[0] == 200       # the phone repeats a send whose answer it lost
    svc.idle(sid)
    assert (svc.ws / "built.txt").read_text() == "one\ntwo\n"
    users = [e["data"].get("text") for e in svc.events(sid) if e["type"] == "user"]
    assert users == ["please BUILD", "now AGAIN"]
    st, page = phone.json("GET", f"/api/session/{sid}/events?tail=1&limit=500")
    assert st == 200 and [e["data"].get("text") for e in page["events"] if e["type"] == "user"] == users
    desk, out = svc.terminal(sid)                          # back on the computer
    assert "Done BUILD." in out.getvalue() and "Done AGAIN." in out.getvalue()
    assert out.getvalue().count("› now AGAIN") == 1


def test_s9_a_terminal_session_goes_on_in_the_desktop_page(svc, fake_llm, browser):
    from app import BOX, ready, send
    fake_llm.default_script = by_word()
    svc.start()
    term = svc.env.pty(["--daemon"])
    term.expect("Attached to the Axon daemon", 60)
    sid = term.screen.split("Chat ")[1].split()[0]
    term.sendline("remember the word PELICAN")
    term.expect("OK, noted", 60)
    term.sendline("/exit")
    assert term.wait(30) == 0
    p = browser.page()
    p.goto(svc.client.post("/daemon/link", {})["url"])
    p.wait(f"!!{BOX}", what="the page")
    p.js(f"location.hash = '#/chat/{sid}'")
    p.wait("document.querySelector('.pane.on .feed') && document.querySelector('.pane.on .feed').innerText.includes('PELICAN')", what="the history")
    ready(p)
    send(p, "and from the desktop")
    svc.idle(sid)
    wait(lambda: "from the desktop" in str(fake_llm.completion_requests()[-1].messages), "the model to get it")
    assert "PELICAN" in str(fake_llm.completion_requests()[-1].messages)
    assert [e["data"].get("text") for e in svc.events(sid) if e["type"] == "user"] == ["remember the word PELICAN", "and from the desktop"]
    p.close()


def test_s13_a_lost_network_loses_and_repeats_nothing(svc, fake_llm):
    fake_llm.default_script = by_word(COUNT=[bash("echo x >> n.txt; sleep 2"), bash("echo y >> n.txt")])
    svc.start()
    term, _ = svc.terminal()
    sid = term.session
    phone = svc.phone()
    st, state = phone.json("GET", f"/api/chat/state?session={sid}&create=0")
    seq, epoch = state["seq"], state["epoch"]
    stream = ssl_stream(phone, sid, seq, epoch)       # reads nothing itself, so no event is swallowed
    assert phone.send(sid, "COUNT", "count-0000000001")[0] == 200
    ask = wait(lambda: _asks(phone, sid), "a question")[0]
    first = frames(stream, lambda got: any(e.get("type") == "approval_request" for _, e in got))
    assert phone.approve(sid, ask)[0] == 200
    stream.close()                                          # the network drops while the command runs
    assert phone.send(sid, "COUNT", "count-0000000001")[0] == 200          # the send whose answer "was lost"
    ask = wait(lambda: _asks(phone, sid), "the next question")[0]
    assert phone.approve(sid, ask)[0] == 200
    wait(lambda: not phone.state(sid)["busy"], "the turn")
    last = first[-1][0]
    s = ssl_stream(phone, sid, last, epoch)
    rest = frames(s, lambda got: any(e.get("type") == "turn_end" for _, e in got))
    s.close()
    s = ssl_stream(phone, sid, seq, epoch)                  # what a reader that never dropped would have had
    whole = frames(s, lambda got: any(e.get("type") == "turn_end" for _, e in got))
    s.close()
    assert [n for n, _ in first + rest] == [n for n, _ in whole]           # nothing lost, nothing twice
    assert (svc.ws / "n.txt").read_text() == "x\ny\n"
    assert [e["data"].get("text") for e in svc.events(sid) if e["type"] == "user"] == ["COUNT"]


def ssl_stream(phone, sid, since, epoch):
    import socket

    from phone_client import tls

    from axon.features.dash_phone import COOKIE
    s = tls().wrap_socket(socket.create_connection((phone.ip, phone.port), timeout=10))
    s.sendall((f"GET /api/events?session={sid}&k={phone.key}&since={since}&epoch={epoch} HTTP/1.1\r\nHost: {phone.ip}:{phone.port}\r\n"
               f"Cookie: {COOKIE}={phone.cookie}\r\n\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        head += s.recv(1)
    assert b" 200 " in head, head
    return s


def test_s18_no_shell_for_whoever_may_not(svc, fake_llm):
    """Nobody without a pairing, and no phone without the right to run on the computer, gets a command run."""
    fake_llm.default_script = by_word()
    svc.start()
    term, _ = svc.terminal()
    sid = term.session
    phone = svc.phone()                                     # what a phone gets by default
    stranger = type(phone)(f"https://{phone.ip}:{phone.port}/")
    forged = type(phone)(f"https://{phone.ip}:{phone.port}/")
    forged.cookie, forged.key = f"{phone.id}.{'0' * 40}", phone.key
    marks = []
    for n, who in enumerate((stranger, forged, phone)):
        mark = svc.ws / f"ran{n}"
        marks.append(mark)
        for method, path, body in (("POST", "/api/chat/send", {"session": sid, "text": f"!touch {mark}"}),
                                   ("POST", "/api/commands/run", {"session": sid, "line": f"!touch {mark}"}),
                                   ("POST", "/api/shell/run", {"session": sid, "command": f"touch {mark}"}),
                                   ("POST", "/api/term/open", {"cwd": str(svc.ws)}),
                                   ("POST", "/daemon/shutdown", {"force": True})):
            st, _, said = who.ask(method, path, body)
            assert st in (400, 401, 403, 404), (n, path, st, said)
            if st == 400:
                print(n, path, said)
    for who in (stranger, forged):
        assert who.ask("GET", "/api/sessions")[0] == 401
    import time
    time.sleep(1)
    assert not [m for m in marks if m.exists()] and svc.proc.poll() is None


def test_s19_a_revoked_phone_loses_everything_at_once(svc, fake_llm):
    fake_llm.default_script = by_word(WRITE=[bash("touch never.txt")])
    svc.start()
    term, _ = svc.terminal()
    sid = term.session
    phone, other = svc.phone("Old"), svc.phone("Kept")
    stream = phone.stream(sid)
    term.line("WRITE")
    ask = wait(lambda: _asks(phone, sid), "a question")[0]
    svc.client.post("/api/phone", {"action": "revoke", "id": phone.id})
    assert phone.approve(sid, ask)[0] == 401
    assert phone.send(sid, "hello")[0] == 401
    assert phone.ask("GET", "/api/sessions")[0] == 401
    stream.settimeout(15)
    while True:                                             # the open stream is closed by the computer
        try:
            if not stream.recv(4096):
                break
        except (ssl.SSLError, ConnectionError):
            break
    assert not (svc.ws / "never.txt").exists()
    assert other.ask("GET", "/api/sessions")[0] == 200      # only that phone
    st, _ = phone.start("0000000000")
    assert st != 200
