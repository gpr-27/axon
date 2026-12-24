"""Network by destination for the Bash sandbox (macOS).

When ``sandbox.allowedHosts`` is set in the person's own settings.json, the sandbox lets a command reach one thing: this
proxy on the loopback address. A program that ignores the proxy variables has no network at all. The proxy connects to
listed hosts, asks the person once about any other, and never connects to a private or local address.

Only ``~/.axon/settings.json`` is read: a project must not be able to widen what its own commands can reach.
It speaks HTTP and HTTPS (CONNECT). Other protocols, such as ssh, do not get through.
"""
from __future__ import annotations

import contextlib
import ipaddress
import json
import re
import select
import socket
import socketserver
import threading
from typing import Any, Callable
from urllib.parse import urlsplit

_HOST = re.compile(r"[a-z0-9._:-]{1,253}")
_HEAD_LIMIT = 65536
_IDLE_S = 300.0
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Site-local IPv6, and the Azure host address every virtual machine reaches: both count as "global" to ipaddress.
_LOCAL_TOO = (ipaddress.ip_network("fec0::/10"), ipaddress.ip_network("168.63.129.16/32"))

Asker = Callable[[str, int], bool]


def configured_hosts() -> list[str] | None:
    """The person's ``sandbox.allowedHosts``, or None when network by destination is not set up."""
    from axon.storage import axon_home
    try:
        data = json.loads((axon_home() / "settings.json").read_text(encoding="utf-8-sig"))
        sandbox = data["sandbox"]
        if "allowedHosts" not in sandbox:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    hosts = sandbox["allowedHosts"]
    return [_clean(h) for h in hosts if isinstance(h, str) and h.strip()] if isinstance(hosts, list) else []


def _clean(host: str) -> str:
    return host.strip().lower().strip("[]").rstrip(".")


def listed(host: str, patterns: list[str]) -> bool:
    """``name`` exactly, ``*.name`` its subdomains, ``**.name`` both."""
    for p in patterns:
        if p.startswith("**."):
            if host == p[3:] or host.endswith(p[2:]):
                return True
        elif p.startswith("*."):
            if host.endswith(p[1:]):
                return True
        elif host == p:
            return True
    return False


def public_address(text: str) -> bool:
    """False for private, local, link-local, shared, reserved and multicast addresses, in any notation."""
    ip = ipaddress.ip_address(text.split("%", 1)[0])
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and not any(ip in net for net in _LOCAL_TOO)


class Refused(Exception):
    pass


class Proxy:
    def __init__(self) -> None:
        self.allowed: list[str] = []
        self.asker: Asker | None = None
        self.answers: dict[str, bool] = {}           # each host is asked about once
        self._ask_lock = threading.Lock()
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.proxy = self
        self.port: int = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, name="axon-sandbox-proxy", daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _permitted(self, host: str, port: int) -> bool:
        if listed(host, self.allowed):
            return True
        with self._ask_lock:
            if host not in self.answers:
                if self.asker is None:
                    return False                     # nobody to ask now; not remembered
                try:
                    self.answers[host] = bool(self.asker(host, port))
                except Exception:  # noqa: BLE001 - a question that fails is a no
                    return False
            return self.answers[host]

    def open(self, host: str, port: int) -> socket.socket:
        """A connection to *host*, or Refused. The name is looked up only after it is permitted (a lookup already
        sends the name out), and the connection goes to the very address that was checked."""
        host = _clean(host)
        if not _HOST.fullmatch(host) or not 0 < port < 65536:
            raise Refused("not a host name")
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None and not public_address(host):
            raise Refused(f"{host} is a private or local address")
        if not self._permitted(host, port):
            raise Refused(f"{host} is not an allowed host (sandbox.allowedHosts)")
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not found or not all(public_address(str(entry[4][0])) for entry in found):
            raise Refused(f"{host} resolves to a private or local address")
        error: OSError | None = None
        for family, kind, proto, _name, address in found:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(30)
            try:
                sock.connect(address)
                return sock
            except OSError as e:
                sock.close()
                error = e
        raise error or OSError("no address")


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False
    proxy: Proxy


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client: socket.socket = self.request
        client.settimeout(_IDLE_S)
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(4096)
                if not chunk or len(head) > _HEAD_LIMIT:
                    return
                head += chunk
            head, _, rest = head.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            if method == "CONNECT":
                host, _, port = target.rpartition(":")
                upstream = self.server.proxy.open(host, int(port))        # type: ignore[attr-defined]
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                url = urlsplit(target)
                if url.scheme != "http" or not url.hostname:
                    raise Refused("only http and https go through this proxy")
                upstream = self.server.proxy.open(url.hostname, url.port or 80)      # type: ignore[attr-defined]
                # The Host header names what was checked, and the connection carries this one request.
                kept = [ln for ln in lines[1:]
                        if not ln.split(":", 1)[0].strip().lower().startswith(("host", "proxy-", "connection", "keep-alive"))]
                netloc = url.netloc.rpartition("@")[2]
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                request = [f"{method} {path} {version}", f"Host: {netloc}", "Connection: close", *kept]
                upstream.sendall("\r\n".join(request).encode("latin-1") + b"\r\n\r\n")
            with upstream:
                if rest:
                    upstream.sendall(rest)
                _relay(client, upstream)
        except Refused as e:
            _answer(client, "403 Forbidden", f"[sandbox] {e}\n")
        except (OSError, ValueError) as e:
            _answer(client, "502 Bad Gateway", f"[sandbox] could not connect: {type(e).__name__}\n")


def _answer(client: socket.socket, status: str, text: str) -> None:
    body = text.encode("utf-8", "replace")
    try:
        client.sendall(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                       "Connection: close\r\n\r\n".encode("ascii") + body)
    except OSError:
        pass            # the program gave up waiting; there is nobody to tell


def _relay(a: socket.socket, b: socket.socket) -> None:
    b.settimeout(_IDLE_S)
    open_ends = {a: b, b: a}
    while open_ends:
        ready = select.select(list(open_ends), [], [], _IDLE_S)[0]
        if not ready:
            return
        for source in ready:
            data = source.recv(65536)
            target = open_ends[source]
            if data:
                target.sendall(data)
            else:
                del open_ends[source]
                try:
                    target.shutdown(socket.SHUT_WR)
                except OSError:
                    return


_proxy: Proxy | None = None
_start_lock = threading.Lock()


def proxy() -> Proxy:
    """The one proxy of this process, started on first use."""
    global _proxy
    with _start_lock:
        if _proxy is None:
            _proxy = Proxy()
        return _proxy


def environment(port: int) -> list[str]:
    url = f"http://127.0.0.1:{port}"
    pairs = [f"{n}={url}" for n in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")]
    return [*pairs, "NO_PROXY=", "no_proxy="]


def register_asker(agent: Any, pause: Callable[[], Any] = contextlib.nullcontext) -> None:
    """Let the proxy put its question to the person of *agent* while its command runs."""
    approve = getattr(agent, "on_approval", None)

    def ask(host: str, port: int) -> bool:
        from axon.permissions.engine import Decision
        if approve is None or getattr(agent.settings, "mode", "") == "dontAsk":
            return False
        decision = Decision("ask", f"A sandboxed command wants to reach {host} (port {port}), which is not in "
                                   "sandbox.allowedHosts. A yes holds for this session.", hard=True)
        with agent._approval_lock, pause():
            answer = approve("SandboxNetwork", {"host": host, "port": port}, decision)
        return answer in ("once", "always", "rule")

    if _proxy is not None or configured_hosts() is not None:
        proxy().asker = ask
