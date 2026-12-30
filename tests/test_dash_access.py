"""Who may connect to the dashboard, how long a connection may dawdle, and what signing out ends."""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon.features import dashboard as dash
from axon.features.dash_phone import COOKIE
from axon.features.dash_runtime import EventHub
from phone_client import Phone, tls


@pytest.fixture
def srv(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    s = dash.make_server(0, tmp_path)
    s.rts["chat"] = SimpleNamespace(hub=EventHub(), session_id="chat", busy=False, close=lambda: None)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield s
    s.phone.stop()
    s.shutdown()
    s.server_close()


def ask(port: int, method: str, path: str, cookie: str = "", body=None):
    """A request from this computer's page. It has the page key that belongs to its cookie."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        h = {"Origin": f"http://127.0.0.1:{port}", **({"Cookie": f"{dash.COOKIE_NAME}={cookie}", dash.KEY_HEADER: dash.SignIns().page_key()} if cookie else {})}
        c.request(method, path, None if body is None else json.dumps(body), {**h, **({"Content-Type": "application/json"} if body is not None else {})})
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def cookie_of(headers) -> str:
    return headers["set-cookie"].split(";")[0].split("=", 1)[1]


def stream(srv) -> socket.socket:
    """An open event stream of this computer's page that has already delivered something."""
    s = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
    s.sendall((f"GET /api/events?session=chat&k={srv.signins.page_key()} HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n"
               f"Cookie: {dash.COOKIE_NAME}={srv.cookie}\r\n\r\n").encode())
    seen = b""
    while b"retry:" not in seen:
        seen += s.recv(4096)
    assert b"200" in seen
    return s


def ended(s: socket.socket, within: float) -> bytes:
    """What still came before the connection closed; fails when it stays open."""
    got, end = b"", time.monotonic() + within
    while True:
        s.settimeout(max(0.01, end - time.monotonic()))
        try:
            data = s.recv(4096)
        except ConnectionResetError:
            return got
        if not data:
            return got
        got += data


# ── phone access ──

def test_turning_phone_access_off_ends_its_streams_at_once(srv):
    phone = Phone(srv).pair()
    streams = [phone.stream() for _ in range(3)]
    here = stream(srv)
    srv.phone.stop()
    srv.rts["chat"].hub.emit("text_delta", {"text": "after the stop"})
    for s in streams:
        assert b"after the stop" not in ended(s, 1.0)
    here.settimeout(5)
    assert b"after the stop" in here.recv(4096)                # this computer's own stream goes on
    here.close()


def test_a_connection_that_outlives_the_listener_is_never_this_computer(srv):
    """The listener is gone, but a request that was on its way still reaches a handler."""
    phone = Phone(srv).pair()
    keep = srv.conns.close
    srv.conns.close = lambda **k: 0                            # the race: this connection was not closed
    s = tls().wrap_socket(socket.create_connection(("127.0.0.1", phone.port), timeout=5))
    time.sleep(0.3)
    srv.phone.stop()
    for name, c in ((COOKIE, phone.cookie), (dash.COOKIE_NAME, srv.cookie)):
        s.sendall((f"GET /api/info HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\nCookie: {name}={c}\r\n"
                   f"X-Axon-Key: {srv.signins.page_key()}\r\n\r\n").encode())
        r = http.client.HTTPResponse(s)                        # the whole answer: headers and body may come separately
        r.begin()
        assert r.status in (401, 403) and r.read() is not None
    s.close()
    srv.conns.close = keep


def test_a_body_that_arrives_after_the_stop_is_not_acted_on(srv, monkeypatch):
    phone = Phone(srv).pair()
    port = phone.port
    from axon.features import dash_api
    did = []
    monkeypatch.setattr(dash_api, "api_post", lambda *a, **k: did.append(a) or {"ok": True})
    monkeypatch.setattr(srv.conns, "close", lambda **k: 0)
    s = tls().wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=5))
    s.sendall((f"POST /api/chat/send HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: https://127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
               f"Cookie: {COOKIE}={phone.cookie}\r\nX-Axon-Key: {phone.key}\r\nContent-Length: 2\r\n\r\n").encode())
    time.sleep(0.4)
    srv.phone.stop()
    s.sendall(b"{}")
    assert s.recv(4096).split(b" ")[1] == b"401" and did == []
    s.close()


# ── limits ──

def _idle(port: int) -> socket.socket:
    return socket.create_connection(("127.0.0.1", port), timeout=5)


def _open(s: socket.socket) -> bool:
    s.settimeout(0.05)
    try:
        return s.recv(1) != b""
    except TimeoutError:
        return True
    except OSError:
        return False


def _until(fn, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not fn():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


def test_one_phone_gets_so_many_connections_and_this_computer_still_works(srv, monkeypatch):
    phone = Phone(srv).pair()
    port = phone.port
    _until(lambda: not srv.conns.open)
    monkeypatch.setattr(dash.Connections, "PER_PHONE", 5)
    socks = [_idle(port) for _ in range(5)]
    _until(lambda: len(srv.conns.open) == 5)
    extra = _idle(port)
    assert ended(extra, 3) == b""                              # the sixth is refused
    assert all(_open(s) for s in socks)
    assert ask(srv.port, "GET", "/api/phone", srv.cookie)[0] == 200
    socks.pop().close()
    _until(lambda: len(srv.conns.open) == 4)                   # a closed one makes room again
    assert phone.ask("GET", "/", cookie="")[0] == 401
    for s in socks:
        s.close()


def test_there_is_a_limit_in_total(srv, monkeypatch):
    monkeypatch.setattr(dash.Connections, "TOTAL", 4)
    socks = [_idle(srv.port) for _ in range(4)]
    _until(lambda: len(srv.conns.open) == 4)
    assert ended(_idle(srv.port), 3) == b""
    for s in socks:
        s.close()
    _until(lambda: not srv.conns.open)
    assert ask(srv.port, "GET", "/api/phone", srv.cookie)[0] == 200


def test_slow_headers_are_cut_off_even_when_bytes_keep_coming(srv, monkeypatch):
    monkeypatch.setattr(dash._Handler, "HEAD_S", 0.8)
    silent, drip = _idle(srv.port), _idle(srv.port)
    drip.sendall(b"GET / HTTP/1.1\r\nX-Slow: ")
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < 8:
            drip.sendall(b"a")
            time.sleep(0.05)
    except OSError:
        pass
    assert time.monotonic() - t0 < 5
    ended(silent, 3)
    _until(lambda: not srv.conns.open)


def test_a_slow_body_is_cut_off_with_an_answer(srv, monkeypatch):
    monkeypatch.setattr(dash._Handler, "BODY_S", 0.8)
    s = _idle(srv.port)
    s.sendall((f"POST /api/chat/stop HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\nOrigin: http://127.0.0.1:{srv.port}\r\nContent-Type: application/json\r\n"
               f"Cookie: {dash.COOKIE_NAME}={srv.cookie}\r\nX-Axon-Key: {srv.signins.page_key()}\r\nContent-Length: 500\r\n\r\n{{").encode())
    assert b" 408 " in ended(s, 6)


def test_a_connection_is_used_again_for_the_next_request(srv):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    for _ in range(3):
        c.request("GET", "/api/phone", headers={"Cookie": f"{dash.COOKIE_NAME}={srv.cookie}", dash.KEY_HEADER: srv.signins.page_key()})
        r = c.getresponse()
        assert r.status == 200 and r.read()
    c.close()


# ── signing in and out ──

def _link(srv) -> str:
    return srv.open_url.split(str(srv.port), 1)[1]


def test_a_login_link_works_once_and_the_next_one_is_new(srv):
    link = _link(srv)
    assert _link(srv) == link                                  # not used yet: still the same one
    st, h, _ = ask(srv.port, "GET", link)
    assert st == 302 and ask(srv.port, "GET", "/api/phone", cookie_of(h))[0] == 200
    st, _, body = ask(srv.port, "GET", link)
    assert st == 403 and b"/open" in body and b"t=" not in body
    st, h2, _ = ask(srv.port, "GET", link, cookie_of(h))       # the browser it signed in may open it again
    assert st == 302 and h2["location"] == "/"
    assert _link(srv) != link


def test_two_browsers_racing_for_one_link_only_one_gets_in(srv):
    for _ in range(10):
        link, go, got = _link(srv), threading.Barrier(4), []

        def run():
            go.wait(5)
            got.append(ask(srv.port, "GET", link)[0])
        ts = [threading.Thread(target=run) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        assert sorted(got) == [302, 403, 403, 403]


def test_an_unused_login_link_expires(srv, monkeypatch):
    link, now = _link(srv), time.time()
    monkeypatch.setattr(dash.time, "time", lambda: now + dash.SignIns.LINK_S + 1)
    assert ask(srv.port, "GET", link)[0] == 403
    assert ask(srv.port, "GET", _link(srv))[0] == 302


def test_a_sign_in_ends_when_unused_and_lasts_while_it_is_used(srv, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(dash.time, "time", lambda: clock[0])
    cookie = first = srv.cookie
    for _ in range(4):                                         # used every few days: it is renewed on the way
        clock[0] += dash.SignIns.IDLE_S * 0.6
        st, h, _ = ask(srv.port, "GET", "/api/phone", cookie)
        assert st == 200
        cookie = cookie_of(h)
        assert "HttpOnly" in h["set-cookie"] and "SameSite=Strict" in h["set-cookie"]
    assert "set-cookie" not in ask(srv.port, "GET", "/api/phone", cookie)[1]      # not on every request
    assert ask(srv.port, "GET", "/api/phone", first)[0] == 401
    clock[0] += dash.SignIns.IDLE_S + 1
    assert ask(srv.port, "GET", "/api/phone", cookie)[0] == 401


def test_a_cookie_cannot_be_made_up_or_given_more_time(srv):
    when, sig = srv.cookie.split(".")
    for bad in ("", ".", when, f"{int(when) + 1}.{sig}", f"{when}.{sig[:-1]}", f"{when}.\u00e9", f"-1.{sig}", f"nan.{sig}"):
        assert not srv.signins.check(bad), bad
    assert srv.signins.check(f"{when}.{sig}")


def test_phones_have_an_idle_limit_too(srv, monkeypatch):
    from axon.features import dash_devices
    phone = Phone(srv).pair()
    assert phone.ask("GET", "/")[0] == 200
    now = time.time()
    monkeypatch.setattr(dash_devices.time, "time", lambda: now + dash_devices.IDLE_S + 1)
    assert phone.ask("GET", "/")[0] == 401 and srv.phone.status()["devices"] == []
    assert Phone(srv).pair().ask("GET", "/")[0] == 200         # pairing again works, and does not bring the old one back
    monkeypatch.undo()
    assert phone.ask("GET", "/")[0] == 401


def test_sign_out_everywhere_ends_every_other_sign_in(srv, tmp_path):
    other_app = dash.make_server(0, tmp_path)                  # a second dashboard of the same person
    threading.Thread(target=other_app.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        phone = Phone(srv).pair()
        mine = cookie_of(ask(srv.port, "GET", _link(srv))[1])
        theirs, link = srv.cookie, _link(srv)
        streams = [phone.stream(), stream(srv)]
        assert ask(other_app.port, "GET", "/api/phone", mine)[0] == 200
        st, h, _ = ask(srv.port, "POST", "/api/signout", mine, {})
        assert st == 200
        for s in streams:
            ended(s, 1.5)
        for old in (mine, theirs):
            assert ask(srv.port, "GET", "/api/phone", old)[0] == 401
            assert ask(other_app.port, "GET", "/api/phone", old)[0] == 401
        assert ask(srv.port, "GET", link)[0] == 403 and not srv.phone.active
        new = cookie_of(h)                                     # the browser that asked stays signed in
        assert ask(srv.port, "GET", "/api/phone", new)[0] == 200 and ask(other_app.port, "GET", "/api/phone", new)[0] == 200
    finally:
        other_app.shutdown()
        other_app.server_close()


def test_a_stream_of_another_dashboard_notices_the_sign_out(srv):
    s = stream(srv)
    dash.SignIns().sign_out_everywhere()                       # done in another process: only the shared file tells
    srv.rts["chat"].hub.emit("text_delta", {"text": "private"})
    assert b"private" not in ended(s, 3)


def test_a_phone_cannot_sign_others_out(srv):
    phone = Phone(srv).pair()
    assert phone.ask("POST", "/api/signout", {})[0] == 403
    assert srv.phone.active


def test_the_secret_file_is_private_and_holds_no_link(srv, tmp_path):
    import os
    link = srv.token
    f = tmp_path / "home" / "state" / "dashboard-secret.json"
    text = f.read_text("utf-8")
    assert link not in text and srv.cookie not in text
    if os.name != "nt":
        assert f.stat().st_mode & 0o777 == 0o600


def test_a_file_of_the_old_format_is_replaced_and_its_link_is_dead(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AXON_HOME", str(home))
    (home / "dashboard-secret.json").write_text(json.dumps({"token": "t" * 32, "cookie": "c" * 43}), "utf-8")
    s = dash.make_server(0, tmp_path)
    try:
        assert not s.signins.use_link("t" * 32) and not s.signins.check("c" * 43) and s.signins.check(s.cookie)
    finally:
        s.server_close()


# ── links stay out of what is kept ──

def test_links_are_masked_in_logs_and_on_the_page(srv):
    from axon.session.activity import redact_text as journal
    from axon.features.dash_phone import PhoneAccess  # noqa: F401
    srv.phone.start("127.0.0.1")
    for link in (srv.open_url, srv.phone.pairing_url()):
        token = link.split("?t=")[-1].split("#")[-1]
        for mask in (journal, dash.redact_text, dash.scrub_wire):
            assert token not in mask(f"open {link} now") and token not in mask(f"token is {token}")
    for foreign in ("http://127.0.0.1:8787/?t=" + "Zx9_" * 8, "http://127.0.0.1:8787/#k=" + "Zx9_" * 16):      # printed by another process
        assert "Zx9_" not in dash.redact_text(foreign) and "Zx9_" not in dash.scrub_wire(foreign)
    assert "ABCDE" not in dash.redact_text("https://192.168.1.7:8788/pair#ABCDE23456")
    assert dash.redact_text("https://youtu.be/abc?t=120") == "https://youtu.be/abc?t=120"


def test_the_terminal_shows_links_but_its_screen_log_does_not_keep_them(tmp_path, monkeypatch, capsys):
    import io
    import sys

    from axon.ui.screen_log import ScreenLog
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(dash, "open_browser", lambda url: False)
    from axon.features import dash_phone
    monkeypatch.setattr(dash_phone, "lan_address", lambda: "127.0.0.1")
    shown = io.StringIO()
    log = ScreenLog(shown, tmp_path / "screen.log")
    monkeypatch.setattr(sys, "stdout", log)
    agent = SimpleNamespace(settings=SimpleNamespace(workspace=tmp_path, api_key=SimpleNamespace(get_secret_value=lambda: "")), message_queue=None)
    try:
        dash._dash_command(agent, "0")
        s = dash._LIVE["server"]
        link = s.open_url
        dash._phone_command(agent, "")
        pairing = s.phone._token
        print("after")
    finally:
        dash._dash_command(agent, "stop")
        log.close()
    kept = (tmp_path / "screen.log").read_text("utf-8")
    assert link in shown.getvalue() and pairing in shown.getvalue()
    assert "?t=" not in kept and "/pair#" not in kept and pairing not in kept and "\u2588" not in kept and "\u2580" not in kept      # nor the QR code
    assert "Axon dashboard" in kept and "after" in kept


def test_the_phone_dialog_still_gets_a_link_that_works(srv):
    st, _, raw = ask(srv.port, "POST", "/api/phone", srv.cookie, {"action": "pair", "ip": "127.0.0.1"})
    link = json.loads(raw)["link"]
    assert st == 200 and Phone(srv).start(link.split("#")[1])[0] == 200
