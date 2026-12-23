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
from axon.features.dash_runtime import EventHub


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
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        h = {"Origin": f"http://127.0.0.1:{port}", **({"Cookie": f"{dash.COOKIE_NAME}={cookie}"} if cookie else {})}
        c.request(method, path, None if body is None else json.dumps(body), {**h, **({"Content-Type": "application/json"} if body is not None else {})})
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def cookie_of(headers) -> str:
    return headers["set-cookie"].split(";")[0].split("=", 1)[1]


def pair(srv) -> tuple[int, str]:
    srv.phone.start("127.0.0.1")
    st, h, _ = ask(srv.phone.port, "GET", "/?t=" + srv.phone.pairing_url().split("?t=")[1])
    assert st == 302
    return srv.phone.port, cookie_of(h)


def stream(srv, port: int, cookie: str) -> socket.socket:
    """An open event stream that has already delivered something."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(f"GET /api/events?session=chat HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nCookie: {dash.COOKIE_NAME}={cookie}\r\n\r\n".encode())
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
    port, cookie = pair(srv)
    streams = [stream(srv, port, cookie) for _ in range(3)]
    here = stream(srv, srv.port, srv.cookie)
    srv.phone.stop()
    srv.rts["chat"].hub.emit("text_delta", {"text": "after the stop"})
    for s in streams:
        assert b"after the stop" not in ended(s, 1.0)
    here.settimeout(5)
    assert b"after the stop" in here.recv(4096)                # this computer's own stream goes on
    here.close()


def test_a_connection_that_outlives_the_listener_is_never_this_computer(srv):
    """The listener is gone, but a request that was on its way still reaches a handler."""
    port, cookie = pair(srv)
    keep = srv.conns.close
    srv.conns.close = lambda **k: 0                            # the race: this connection was not closed
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    time.sleep(0.3)
    srv.phone.stop()
    for c in (cookie, srv.cookie):
        s.sendall(f"GET /api/info HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\nCookie: {dash.COOKIE_NAME}={c}\r\n\r\n".encode())
        assert s.recv(4096).split(b" ")[1] in (b"401", b"403")
        time.sleep(0.05)
    s.close()
    srv.conns.close = keep


def test_a_body_that_arrives_after_the_stop_is_not_acted_on(srv, monkeypatch):
    port, cookie = pair(srv)
    from axon.features import dash_api
    did = []
    monkeypatch.setattr(dash_api, "api_post", lambda *a, **k: did.append(a) or {"ok": True})
    monkeypatch.setattr(srv.conns, "close", lambda **k: 0)
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall((f"POST /api/chat/send HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
               f"Cookie: {dash.COOKIE_NAME}={cookie}\r\nContent-Length: 2\r\n\r\n").encode())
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
    port, _ = pair(srv)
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
    assert ask(port, "GET", "/")[0] == 401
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
               f"Cookie: {dash.COOKIE_NAME}={srv.cookie}\r\nContent-Length: 500\r\n\r\n{{").encode())
    assert b" 408 " in ended(s, 6)


def test_a_connection_is_used_again_for_the_next_request(srv):
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    for _ in range(3):
        c.request("GET", "/api/phone", headers={"Cookie": f"{dash.COOKIE_NAME}={srv.cookie}"})
        r = c.getresponse()
        assert r.status == 200 and r.read()
    c.close()
