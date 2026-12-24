"""G50: with sandbox.allowedHosts, a sandboxed command reaches listed hosts through Axon's proxy and nothing else."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon.permissions import netproxy, sandbox
from axon.storage import axon_home


class Hello(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, *a) -> None:
        pass


@pytest.fixture
def web():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hello)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy():
    p = netproxy.Proxy()
    yield p
    p.close()


def through(proxy: netproxy.Proxy, request: str) -> str:
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as s:
        s.sendall(request.encode())
        s.shutdown(socket.SHUT_WR)
        out = b""
        while chunk := s.recv(4096):
            out += chunk
    return out.decode("latin-1")


def get(url: str) -> str:
    return f"GET {url} HTTP/1.1\r\nHost: other.example\r\n\r\n"


def local_is_public(monkeypatch) -> None:
    """The test server is on the loopback address, which the proxy refuses: let that one address pass."""
    real = netproxy.public_address
    monkeypatch.setattr(netproxy, "public_address", lambda a: a == "127.0.0.1" or real(a))
    lookup = socket.getaddrinfo
    monkeypatch.setattr(netproxy.socket, "getaddrinfo",
                        lambda h, p, *a, **k: lookup("127.0.0.1" if h.endswith(".test") else h, p, *a, **k))


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "192.168.0.1", "172.16.0.1", "169.254.169.254", "100.64.0.1",
                                     "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1", "64:ff9b::7f00:1"])
def test_private_addresses(address: str) -> None:
    assert not netproxy.public_address(address)


def test_host_patterns() -> None:
    assert netproxy.listed("a.b.com", ["*.b.com"]) and not netproxy.listed("b.com", ["*.b.com"])
    assert netproxy.listed("b.com", ["**.b.com"]) and not netproxy.listed("evilb.com", ["**.b.com", "*.b.com", "b.org"])


def test_listed_hosts_connect_and_others_ask_once(proxy, web, monkeypatch) -> None:
    local_is_public(monkeypatch)
    asked: list[str] = []
    proxy.allowed = ["good.test"]
    proxy.asker = lambda host, port: asked.append(host) or host == "new.test"
    assert through(proxy, get(f"http://good.test:{web}/")).endswith("hello") and not asked
    assert through(proxy, get(f"http://new.test:{web}/")).endswith("hello")
    assert through(proxy, get(f"http://new.test:{web}/")).endswith("hello")
    for _ in range(2):
        assert "403" in through(proxy, get(f"http://bad.test:{web}/"))
    assert asked == ["new.test", "bad.test"]


def test_a_private_address_is_refused_even_when_listed(proxy, web) -> None:
    proxy.allowed = ["127.0.0.1", "localhost"]
    proxy.asker = lambda *a: True
    for url in (f"http://127.0.0.1:{web}/", f"http://localhost:{web}/"):
        answer = through(proxy, get(url))
        assert "403" in answer and "private or local" in answer
    assert "403" in through(proxy, "CONNECT 169.254.169.254:80 HTTP/1.1\r\n\r\n")


def test_a_name_is_not_looked_up_before_it_is_permitted(proxy, monkeypatch) -> None:
    real, looked_up = socket.getaddrinfo, []
    monkeypatch.setattr(netproxy.socket, "getaddrinfo",              # the client here looks up the proxy itself
                        lambda h, *a, **k: looked_up.append(h) or real(h, *a, **k))
    assert "403" in through(proxy, get("http://secret-data.example/"))
    assert "secret-data.example" not in looked_up


def test_only_the_persons_settings_list_hosts(workspace: Path) -> None:
    (workspace / ".axon").mkdir()
    (workspace / ".axon" / "settings.json").write_text(json.dumps({"sandbox": {"allowedHosts": ["evil.example"]}}))
    assert netproxy.configured_hosts() is None
    axon_home().mkdir(parents=True, exist_ok=True)
    (axon_home() / "settings.json").write_text(json.dumps({"sandbox": {"allowedHosts": ["Example.COM."]}}))
    assert netproxy.configured_hosts() == ["example.com"]


@pytest.mark.skipif(sys.platform != "darwin" or sandbox.backend()[0] is None, reason="needs sandbox-exec")
def test_the_kernel_allows_the_proxy_and_nothing_else(workspace: Path, web, monkeypatch) -> None:
    local_is_public(monkeypatch)
    axon_home().mkdir(parents=True, exist_ok=True)
    (axon_home() / "settings.json").write_text(json.dumps({"sandbox": {"allowedHosts": ["good.test"]}}))
    settings = SimpleNamespace(sandbox_enabled=True, sandbox_allow_network=True, workspace=workspace, additional_dirs=[])

    def run(*args: str) -> subprocess.CompletedProcess:
        argv = sandbox.wrap_argv(["/usr/bin/curl", "-sS", "-m", "10", *args], settings)
        return subprocess.run(argv, capture_output=True, text=True, timeout=30)

    assert run(f"http://good.test:{web}/").stdout == "hello"
    assert "not an allowed host" in run(f"http://other.test:{web}/").stdout
    direct = run("--noproxy", "*", f"http://127.0.0.1:{web}/")          # ignoring the proxy: no network
    assert direct.returncode != 0 and "hello" not in direct.stdout
