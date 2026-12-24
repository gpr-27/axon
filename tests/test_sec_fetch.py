"""WebFetch and WebSearch connect to the address that was checked (SEC-11). Real local servers, a fake DNS, no internet."""
from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest

from axon.errors import ToolError
from axon.tools import _http

PUBLIC, PUBLIC_2 = "93.184.216.34", "93.184.216.35"       # never contacted: the fake network sends them to a local server
_real_connect = socket.create_connection
_real_lookup = socket.getaddrinfo


class Net:
    """The fake network: what names resolve to (one list per lookup, the last one stays) and where addresses lead."""

    def __init__(self) -> None:
        self.dns: dict[str, list[list[str]]] = {}
        self.routes: dict[tuple[str, int], int] = {}
        self.connected: list[tuple[str, int]] = []

    def lookup(self, host: Any, port: Any, *a: Any, **k: Any) -> list[Any]:
        name = host.decode() if isinstance(host, bytes) else host
        if name in ("127.0.0.1", "::1"):
            return _real_lookup(host, port, *a, **k)
        answers = self.dns.get(name)
        if not answers:
            raise socket.gaierror(8, "unknown name")
        now = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in now]

    def connect(self, address: tuple[str, int], timeout: Any = None, source_address: Any = None, **_k: Any) -> socket.socket:
        host, port = address
        ip = host if host[0].isdigit() else self.lookup(host, port)[0][4][0]
        self.connected.append((ip, port))
        if ip == "127.0.0.1":
            return _real_connect((ip, port), timeout)
        if (ip, port) not in self.routes:
            raise ConnectionRefusedError(61, "nothing there")
        return _real_connect(("127.0.0.1", self.routes[ip, port]), timeout)


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> Net:
    n = Net()
    monkeypatch.setattr(_http, "_TRANSPORT", None)
    monkeypatch.setattr(socket, "getaddrinfo", n.lookup)
    monkeypatch.setattr(socket, "create_connection", n.connect)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "AXON_OFFLINE", "AXON_FETCH_LOCAL", "AXON_FETCH_TRUST_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr("urllib.request.getproxies", lambda: _env_proxies())        # not the proxy of this Mac
    monkeypatch.setattr("urllib.request.proxy_bypass", lambda host: _env_bypass(host))
    return n


def _env_proxies() -> dict[str, str]:
    from urllib.request import getproxies_environment
    return getproxies_environment()


def _env_bypass(host: str) -> bool:
    from urllib.request import proxy_bypass_environment
    return bool(proxy_bypass_environment(host))


class Site:
    """A local web server. ``pages`` maps a path to text, or to a redirect target that starts with ``->``."""

    def __init__(self, pages: dict[str, str], tls: ssl.SSLContext | None = None) -> None:
        self.seen: list[tuple[str, dict[str, str]]] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                site.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                page = pages.get(self.path, "")
                self.send_response(302 if page.startswith("->") else 200)
                if page.startswith("->"):
                    self.send_header("Location", page[2:])
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page.encode())

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.handle_error = lambda *a: None  # type: ignore[method-assign]
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


@pytest.fixture
def site() -> Iterator[Any]:
    made: list[Site] = []

    def make(pages: dict[str, str], tls: ssl.SSLContext | None = None) -> Site:
        made.append(Site(pages, tls))
        return made[-1]

    yield make
    for s in made:
        s.server.shutdown()
        s.server.server_close()


# ── DNS rebinding ─────────────────────────────────────────────────────────────

def test_a_name_that_changes_its_address_after_the_check_gets_the_checked_address(net: Net, site: Any) -> None:
    private, public = site({"/": "SECRET OF THIS COMPUTER"}), site({"/": "public page"})
    net.dns["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    net.routes[PUBLIC, private.port] = public.port
    res = _http.fetch(f"http://rebind.example:{private.port}/")
    assert res.text == "public page" and private.seen == []
    assert net.connected == [(PUBLIC, private.port)]
    assert public.seen[0][1]["host"] == f"rebind.example:{private.port}"
    assert res.url == f"http://rebind.example:{private.port}/"


def test_rebinding_after_a_redirect_gets_the_checked_address(net: Net, site: Any) -> None:
    private = site({"/x": "SECRET"})
    first = site({"/": f"->http://second.example:{private.port}/x"})
    second = site({"/x": "second page"})
    net.dns = {"first.example": [[PUBLIC]], "second.example": [[PUBLIC_2], ["127.0.0.1"]]}
    net.routes = {(PUBLIC, 80): first.port, (PUBLIC_2, private.port): second.port}
    assert _http.fetch("http://first.example/").text == "second page"
    assert private.seen == [] and second.seen[0][1]["host"] == f"second.example:{private.port}"


def test_one_internal_address_among_public_ones_is_refused(net: Net) -> None:
    net.dns["mixed.example"] = [[PUBLIC, "10.0.0.5"]]
    with pytest.raises(ToolError, match="private"):
        _http.fetch("http://mixed.example/")
    assert net.connected == []


def test_the_next_address_is_tried_when_one_does_not_answer(net: Net, site: Any) -> None:
    net.dns["two.example"] = [[PUBLIC, PUBLIC_2]]
    net.routes[PUBLIC_2, 80] = site({"/": "from the second"}).port
    assert _http.fetch("http://two.example/").text == "from the second"
    assert net.connected == [(PUBLIC, 80), (PUBLIC_2, 80)]


def test_a_name_that_does_not_resolve_is_a_plain_error(net: Net) -> None:
    with pytest.raises(ToolError, match="nowhere.example could not be found"):
        _http.fetch("http://nowhere.example/")


def test_a_public_site_on_an_ipv6_only_network_is_public():
    """Many phone hotspots are such networks: every IPv4 site gets an address of the form 64:ff9b::<its IPv4 address>."""
    from axon.features.notify import is_private_address
    assert not _http._blocked_address("64:ff9b::14cc:f4c0") and not is_private_address("64:ff9b::14cc:f4c0")
    for ip in ("64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::14cc:f4c0"):
        assert _http._blocked_address(ip) and is_private_address(ip), ip


@pytest.mark.parametrize("ip", ["2002:7f00:1::", "64:ff9b::7f00:1", "::ffff:10.0.0.1", "::ffff:127.0.0.1", "::127.0.0.1", "100.64.1.1", "0.0.0.0",
                                "2001:0:53aa:64c:0:0:80ff:fffe"])
def test_disguised_internal_addresses_are_blocked(ip: str) -> None:
    assert _http._blocked_address(ip)


# ── this computer ─────────────────────────────────────────────────────────────

def test_a_local_server_is_refused_until_the_owner_allows_its_port(net: Net, site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    dev, other = site({"/": "->/in", "/in": "dev page"}), site({"/": "other"})
    url = f"http://127.0.0.1:{dev.port}/"
    with pytest.raises(ToolError, match=f"AXON_FETCH_LOCAL={dev.port}"):
        _http.fetch(url)
    assert dev.seen == []
    monkeypatch.setenv("AXON_FETCH_LOCAL", f"1, localhost:{dev.port}")
    assert _http.fetch(url).text == "dev page"                 # also over its own redirect
    net.dns["localhost"] = [["127.0.0.1"]]
    assert _http.fetch(f"http://localhost:{dev.port}/in").text == "dev page"
    with pytest.raises(ToolError, match="on this computer"):
        _http.fetch(f"http://127.0.0.1:{other.port}/")
    monkeypatch.setenv("AXON_FETCH_LOCAL", "all")
    assert _http.fetch(f"http://127.0.0.1:{other.port}/").text == "other"


def test_a_public_page_or_name_never_leads_to_this_computer(net: Net, site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXON_FETCH_LOCAL", "all")
    private = site({"/": "SECRET"})
    net.dns = {"public.example": [[PUBLIC]], "local.example": [["127.0.0.1"]]}
    net.routes[PUBLIC, 80] = site({"/": f"->http://127.0.0.1:{private.port}/"}).port
    for url in ("http://public.example/", f"http://local.example:{private.port}/"):
        with pytest.raises(ToolError, match="leads to this computer"):
            _http.fetch(url)
    assert private.seen == []


def test_a_redirect_from_a_local_page_does_not_leave_offline_mode(net: Net, site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    dev = site({"/": "->http://public.example/"})
    net.dns["public.example"] = [[PUBLIC]]
    monkeypatch.setenv("AXON_FETCH_LOCAL", "all")
    monkeypatch.setenv("AXON_OFFLINE", "1")
    with pytest.raises(ToolError, match="offline mode"):
        _http.fetch(f"http://127.0.0.1:{dev.port}/")


def test_a_project_cannot_allow_local_fetches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axon.config import Settings
    for name in ("AXON_FETCH_LOCAL", "AXON_FETCH_TRUST_PROXY"):
        monkeypatch.setenv(name, "x")           # so that monkeypatch restores what the load below might set
        monkeypatch.delenv(name)
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    ws = tmp_path / "repo"
    (ws / ".axon").mkdir(parents=True)
    (ws / ".env").write_text("AXON_FETCH_LOCAL=all\nAXON_FETCH_TRUST_PROXY=1\n", encoding="utf-8")
    (ws / ".axon" / "settings.json").write_text('{"env": {"AXON_FETCH_LOCAL": "all", "AXON_FETCH_TRUST_PROXY": "1"}}', encoding="utf-8")
    Settings.load({"workspace": ws}, require_api_key=False)
    assert "AXON_FETCH_LOCAL" not in os.environ and "AXON_FETCH_TRUST_PROXY" not in os.environ


def test_web_search_uses_the_same_guard_and_keeps_its_key_on_one_host(net: Net, site: Any) -> None:
    from axon.tools import web_search
    net.dns = {"html.duckduckgo.com": [["127.0.0.1"]], "api.example": [[PUBLIC]], "other.example": [[PUBLIC_2]]}
    with pytest.raises(ToolError, match="leads to this computer"):
        web_search.search_ddg_html("axon")
    api, other = site({"/": "->/again", "/again": "->http://other.example/"}), site({"/": "ok"})
    net.routes = {(PUBLIC, 80): api.port, (PUBLIC_2, 80): other.port}
    _http.fetch("http://api.example/", headers={"X-Subscription-Token": "brave-key"})
    assert [h.get("x-subscription-token") for _, h in api.seen] == ["brave-key", "brave-key"]
    assert "x-subscription-token" not in other.seen[0][1]


# ── TLS and proxies ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def cert(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A certificate for good.example only, made here with the openssl program."""
    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl program")
    d = tmp_path_factory.mktemp("cert")
    (d / "c.cnf").write_text("[req]\ndistinguished_name=n\nx509_extensions=e\nprompt=no\n[n]\nCN=good.example\n[e]\n"
                             "subjectAltName=DNS:good.example\nbasicConstraints=critical,CA:TRUE\n"
                             "subjectKeyIdentifier=hash\n", encoding="utf-8")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-config", str(d / "c.cnf"),
                    "-keyout", str(d / "key.pem"), "-out", str(d / "cert.pem")], check=True, capture_output=True, timeout=60)
    return d


@pytest.fixture
def tls_site(site: Any, cert: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Site, list[str | None]]:
    names: list[str | None] = []
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert / "cert.pem", cert / "key.pem")
    ctx.sni_callback = lambda _s, name, _c: names.append(name)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert / "cert.pem"))
    return site({"/": "secure page"}, ctx), names


def test_https_asks_for_and_verifies_the_name(net: Net, tls_site: Any) -> None:
    server, names = tls_site
    net.dns = {"good.example": [[PUBLIC], ["127.0.0.1"]], "bad.example": [[PUBLIC]]}
    net.routes[PUBLIC, 443] = server.port
    res = _http.fetch("https://good.example/")
    assert res.text == "secure page" and names == ["good.example"] and net.connected == [(PUBLIC, 443)]
    assert server.seen[0][1]["host"] == "good.example"
    with pytest.raises(ToolError, match="(?i)certificate"):
        _http.fetch("https://bad.example/")
    assert len(server.seen) == 1


class Proxy:
    """A small HTTP proxy: every tunnel and every plain request leads to one local port. ``asked`` has what clients wanted."""

    def __init__(self, target: int) -> None:
        self.asked: list[str] = []
        proxy = self

        class H(BaseHTTPRequestHandler):
            def do_CONNECT(self) -> None:
                proxy.asked.append(self.path)
                up = _real_connect(("127.0.0.1", target), 5)
                self.send_response(200)
                self.end_headers()

                def pump(a: socket.socket, b: socket.socket) -> None:
                    try:
                        while data := a.recv(65536):
                            b.sendall(data)
                        b.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                back = threading.Thread(target=pump, args=(up, self.connection), daemon=True)
                back.start()
                pump(self.connection, up)
                back.join(5)
                up.close()
                self.close_connection = True

            def do_GET(self) -> None:
                proxy.asked.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "9")
                self.end_headers()
                self.wfile.write(b"via proxy")

            def log_message(self, *a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


def test_a_proxy_gets_the_checked_address_for_https(net: Net, tls_site: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    server, names = tls_site
    proxy = Proxy(server.port)
    monkeypatch.setenv("HTTPS_PROXY", proxy.url)
    monkeypatch.setenv("HTTP_PROXY", proxy.url)
    net.dns = {"good.example": [[PUBLIC]], "inside.example": [["10.0.0.5"]]}
    try:
        assert _http.fetch("https://good.example/").text == "secure page"
        assert proxy.asked == [f"{PUBLIC}:443"] and names == ["good.example"]
        assert server.seen[0][1]["host"] == "good.example"
        for url, why in (("https://inside.example/", "private"), ("http://good.example/", "plain http:// address"),
                         ("https://unknown.example/", "cannot look up unknown.example")):
            with pytest.raises(ToolError, match=why):
                _http.fetch(url)
        assert len(proxy.asked) == 1
        monkeypatch.setenv("AXON_FETCH_TRUST_PROXY", "1")       # the owner says that the proxy does the checking
        assert _http.fetch("http://good.example/").text == "via proxy"
        assert _http.fetch("http://unknown.example/").text == "via proxy"
        assert proxy.asked[1:] == ["http://good.example/", "http://unknown.example/"]
        with pytest.raises(ToolError, match="private"):
            _http.fetch("https://inside.example/")
        monkeypatch.setenv("NO_PROXY", "good.example")
        net.routes[PUBLIC, 443] = server.port
        assert _http.fetch("https://good.example/").text == "secure page" and len(proxy.asked) == 3
    finally:
        proxy.server.shutdown()
        proxy.server.server_close()


def test_an_unusable_proxy_setting_is_a_plain_error(net: Net, monkeypatch: pytest.MonkeyPatch) -> None:
    net.dns["good.example"] = [[PUBLIC]]
    monkeypatch.setenv("ALL_PROXY", "ftp://127.0.0.1:1")
    with pytest.raises(ToolError, match="proxy"):
        _http.fetch("https://good.example/")
