"""Phone access: a second, opt-in listener so a phone on the same network can open the app and chat.

The dashboard itself stays on loopback. ``/phone`` adds one more listening socket, bound to this machine's LAN
address only, that serves the *same* server (one session, shown live in the terminal, the browser and the phone).
docs/engineering/MOBILE_AND_REMOTE_ACCESS.md has the whole picture and the limits. In short:

  * off until asked for in each run, and closed again by ``/phone stop``; paired phones stay paired;
  * HTTPS only, with a certificate made on this computer (dash_tls.py). A plain HTTP request gets one line of text;
  * every phone has its own credential, which the computer can take back (dash_devices.py). A link or QR code carries a
    one-time code, and the credential works only after somebody on the computer pressed Allow;
  * what a phone may do is an allow-list, checked here on the computer (dash_phone_rules.py);
  * only private-network peers (home/office LAN, link-local, Tailscale/CGNAT) are accepted, and the ``Host`` header
    must be this machine's own address, so a web page cannot reach it by DNS rebinding.
"""
from __future__ import annotations

import contextlib
import ipaddress
import socket
import threading
import time
from typing import Any, Callable

from axon.features import dash_tls
from axon.features.dash_devices import CODE_TTL as PAIR_TTL
from axon.features.dash_devices import Device, DeviceStore, Pairing

PREFERRED_PORT_OFFSET = 1
COOKIE = "__Host-axon_phone"             # the prefix makes browsers refuse it without Secure, or from another host or path
COOKIE_AGE_S = 180 * 86400               # how long a phone keeps it; the computer ends it after a week without use
HANDSHAKE_S = 5.0                        # one phone gets this long, in its own thread, to agree on encryption
WATCH_S = 0.3
_CGNAT = ipaddress.ip_network("100.64.0.0/10")     # Tailscale and carrier-grade NAT
_PLAIN = b"This address needs https://\n"
_PLAIN_ANSWER = (b"HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: " + str(len(_PLAIN)).encode()
                 + b"\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n" + _PLAIN)


def lan_address() -> str | None:
    """This machine's address on the local network (the one a phone would reach), or None when offline."""
    for target in ("10.255.255.255", "192.168.255.255", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 9))              # UDP connect sends nothing; it only picks the outgoing interface
                ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and ip != "0.0.0.0":
                return ip
        except OSError:
            continue
    return None


def is_private_peer(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return bool(ip.is_private or ip.is_link_local or (ip.version == 4 and ip in _CGNAT)) and not ip.is_unspecified


class PhoneAccess:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.active = False
        self.ip = ""
        self.port = 0
        self.store = DeviceStore(server.signins)
        self.pairing = Pairing(self.store)
        self.cert: dash_tls.Certificate | None = None
        self._ctx: Any = None
        self._chosen = False                          # the address was given by hand, so a new LAN address does not replace it
        self._sock: socket.socket | None = None
        self._lock = threading.RLock()

    # ── lifecycle ──
    def start(self, ip: str | None = None) -> str:
        """Open the LAN listener and return its base URL. An open one stays, unless this computer's address changed."""
        with self._lock:
            want = ip or (self.ip if self.active and self._chosen else lan_address())
            if not want:
                raise OSError("no network address found: connect to Wi-Fi or a LAN first")
            try:
                want = str(ipaddress.IPv4Address(want))
            except ValueError:
                raise OSError(f"{want[:60]} is not a network address such as 192.168.1.20") from None
            if not is_private_peer(want):
                raise OSError(f"{want} is not a private network address; phone access is for your own network")
            cert = dash_tls.ensure(want)              # first: without a certificate nothing listens
            ctx = dash_tls.server_context(cert)
            if self.active and self.ip == want:
                self.cert, self._ctx = cert, ctx      # a renewed certificate is used from the next connection on
                return self.url
            if self.active:
                self.stop()
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                try:
                    sock.bind((want, int(self.server.port) + PREFERRED_PORT_OFFSET))
                except (OSError, OverflowError):      # taken, or past the last port
                    sock.bind((want, 0))
                sock.listen(64)
            except OSError:
                sock.close()
                raise
            sock.settimeout(0.5)
            self._sock, self.ip, self.port, self.cert, self._ctx = sock, want, sock.getsockname()[1], cert, ctx
            self._chosen = ip is not None
            self.active = True
            threading.Thread(target=self._serve, args=(sock,), name="axon-phone", daemon=True).start()
            threading.Thread(target=self._watch, args=(sock,), name="axon-phone-watch", daemon=True).start()
            return self.url

    def stop(self) -> bool:
        """Close the listener and everything open on it. Phones stay paired: they can come back when it is opened again."""
        with self._lock:
            if not self.active:
                return False
            self.active = False
            self._ctx = None
            sock, self._sock = self._sock, None
        self.pairing.clear()
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        self.server.conns.close(phones_only=True)
        return True

    def _serve(self, sock: socket.socket) -> None:
        while self.active and self._sock is sock:
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not is_private_peer(addr[0]):
                conn.close()
                continue
            try:
                self.server.process_request(conn, addr)      # its own thread, which also does the handshake
            except Exception:                                # no thread to be had: this phone tries again, the others go on
                with contextlib.suppress(OSError):
                    conn.close()

    def _watch(self, sock: socket.socket) -> None:
        """Cut off phones that were revoked or signed out, also when another Axon or a terminal command did it."""
        while self.active and self._sock is sock:
            for did in self.server.conns.phones():
                if self.store.get(did) is None:
                    self.server.conns.close_phone(did)
            time.sleep(WATCH_S)

    def secure(self, sock: socket.socket, wrapped: Callable[[Any], None]) -> Any | None:
        """The encrypted side of a new connection, or None when it did not get that far. Runs in the connection's own
        thread, so a phone that stalls here holds up nobody. *wrapped* hears of the new socket before the handshake."""
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            end = time.monotonic() + HANDSHAKE_S
            sock.settimeout(HANDSHAKE_S)
            first = sock.recv(1, socket.MSG_PEEK)
            if first and first != b"\x16":                   # not the start of TLS: most likely http:// typed by hand
                sock.sendall(_PLAIN_ANSWER)
                sock.shutdown(socket.SHUT_WR)
                sock.settimeout(0.5)
                left = 65536
                while left > 0 and (got := sock.recv(4096)):   # read what was sent, or closing would take the answer with it
                    left -= len(got)
                return None
            if not first:
                return None
            tls = ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        except OSError:
            return None
        wrapped(tls)
        try:
            tls.settimeout(max(0.1, end - time.monotonic()))
            tls.do_handshake()                               # the timeout covers all of it, not each byte
            tls.settimeout(None)
            return tls
        except (OSError, ValueError):                        # ValueError: closed from another thread meanwhile
            with contextlib.suppress(OSError):
                tls.close()
            return None

    # ── addresses and pairing ──
    @property
    def url(self) -> str:
        return f"https://{self.ip}:{self.port}" if self.active else ""

    @property
    def fingerprint(self) -> str:
        return self.cert.fingerprint if self.cert is not None else ""

    def pairing_url(self) -> str:
        """A fresh one-time link (the QR code); older unused ones stop working. The code is behind the #, which a browser
        keeps to itself: it is in no request line, log or Referer header."""
        return f"{self.url}/pair#{self.pairing.new_code()}"

    @property
    def _token(self) -> str:
        """The unused code, which CommandRunner hides from command output."""
        return self.pairing.code

    # ── devices ──
    def revoke(self, did: str) -> bool:
        gone = self.store.revoke(did)
        self.server.conns.close_phone(did)
        return gone

    def revoke_all(self) -> int:
        self.pairing.clear()
        n = self.store.revoke_all()
        self.server.conns.close(phones_only=True)
        return n

    # ── per-request checks ──
    def host_ok(self, host: str, port: int | None) -> bool:
        return self.active and host == self.ip and (port is None or port == self.port)

    def origins(self) -> set[str]:
        return {self.url} if self.active else set()

    def device(self, cookie: str) -> Device | None:
        return self.store.check(cookie) if self.active else None

    def status(self) -> dict[str, Any]:
        return {"active": self.active, "url": self.url, "ip": self.ip, "port": self.port, "fingerprint": self.fingerprint if self.active else "",
                "code_open": bool(self.pairing.code), "devices": [d.view() for d in self.store.all()],
                "online": self.server.conns.phones(), "waiting": [w.view() for w in self.pairing.waiting()]}


__all__ = ["PhoneAccess", "PAIR_TTL", "COOKIE", "lan_address", "is_private_peer"]
