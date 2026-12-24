"""A phone for the tests: real TLS to the phone listener, and the pairing steps a person would do."""
from __future__ import annotations

import http.client
import json
import socket
import ssl
from typing import Any

from axon.features.dash_phone import COOKIE


def tls() -> ssl.SSLContext:
    """Like a person who went on after the certificate warning."""
    c = ssl.create_default_context()
    c.check_hostname, c.verify_mode = False, ssl.CERT_NONE
    return c


class Phone:
    def __init__(self, srv: Any, ip: str = "127.0.0.1") -> None:
        if not srv.phone.active:
            srv.phone.start(ip)
        self.srv, self.ip, self.port = srv, srv.phone.ip, srv.phone.port
        self.cookie = self.key = self.id = ""

    @property
    def origin(self) -> str:
        return f"https://[{self.ip}]:{self.port}" if ":" in self.ip else f"https://{self.ip}:{self.port}"

    def ask(self, method: str, path: str, body: Any = None, **head: str) -> tuple[int, dict[str, str], bytes]:
        """One request. A header given as "" is left out; ``cookie`` and ``key`` replace the phone's own."""
        cookie, key = head.pop("cookie", self.cookie), head.pop("key", self.key)
        h = {"Origin": self.origin, "Cookie": f"{COOKIE}={cookie}" if cookie else "", "X-Axon-Key": key}
        if body is not None:
            h["Content-Type"] = "application/json"
        h.update({k.replace("_", "-"): v for k, v in head.items()})
        c = http.client.HTTPSConnection(self.ip, self.port, timeout=15, context=tls())
        try:
            c.request(method, path, None if body is None else body if isinstance(body, bytes) else json.dumps(body), {k: v for k, v in h.items() if v})
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()

    def json(self, method: str, path: str, body: Any = None, **head: str) -> tuple[int, Any]:
        st, _, raw = self.ask(method, path, body, **head)
        return st, json.loads(raw)

    # ── pairing ──
    def start(self, code: str, name: str = "iPhone") -> tuple[int, Any]:
        return self.json("POST", "/pair/start", {"code": code, "name": name})

    def new_code(self) -> str:
        return self.srv.phone.pairing_url().split("#")[1]

    def pair(self, name: str = "iPhone", caps: Any = None) -> "Phone":
        st, w = self.start(self.new_code(), name)
        assert st == 200, w
        assert self.srv.phone.pairing.answer(w["digits"], True) is not None
        st, head, raw = self.ask("POST", "/pair/wait", {"ticket": w["ticket"]})
        got = json.loads(raw)
        assert st == 200 and got["state"] == "allowed", got
        self.cookie, self.key = head["set-cookie"].split(";")[0].split("=", 1)[1], got["key"]
        self.id = self.cookie.split(".")[0]
        if caps is not None:
            self.srv.phone.store.set_caps(self.id, caps)
        return self

    def stream(self, session: str = "chat") -> ssl.SSLSocket:
        """An open event stream that has already delivered something."""
        s = tls().wrap_socket(socket.create_connection((self.ip, self.port), timeout=5))
        s.sendall((f"GET /api/events?session={session}&k={self.key} HTTP/1.1\r\nHost: {self.ip}:{self.port}\r\n"
                   f"Cookie: {COOKIE}={self.cookie}\r\n\r\n").encode())
        seen = b""
        while b"retry:" not in seen:
            got = s.recv(4096)
            assert got, seen
            seen += got
        assert b" 200 " in seen
        return s
