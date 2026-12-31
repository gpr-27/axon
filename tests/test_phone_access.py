"""/phone: a second listener for devices on the LAN, guarded separately from the loopback dashboard.

These are attacks: each one worked, or had no answer, while phone access was plain HTTP with one cookie for all phones."""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from axon.features import dash_devices, dash_phone, dash_tls
from axon.features import dashboard as dash
from axon.features.dash_runtime import EventHub
from phone_client import Phone, tls


@pytest.fixture()
def srv(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    s = dash.make_server(0, tmp_path)
    s.rts["chat"] = SimpleNamespace(hub=EventHub(), session_id="chat", busy=False, close=lambda: None, pending={}, agent=SimpleNamespace(settings=SimpleNamespace(mode="default")))
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    yield s
    s.phone.stop()
    s.shutdown()
    s.server_close()


def here(srv, method: str, path: str, body=None, key: str | None = None, cookie: str | None = None):
    """A request from the page on this computer."""
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    h = {"Origin": f"http://127.0.0.1:{srv.port}", "Cookie": f"{dash.COOKIE_NAME}={srv.cookie if cookie is None else cookie}",
         dash.KEY_HEADER: srv.signins.page_key() if key is None else key, "Content-Type": "application/json"}
    try:
        c.request(method, path, None if body is None else json.dumps(body), {k: v for k, v in h.items() if v})
        r = c.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw[:1] in (b"{", b"[") else raw
    finally:
        c.close()


def cut(s: socket.socket, within: float) -> bool:
    s.settimeout(within)
    try:
        while s.recv(4096):
            pass
        return True
    except TimeoutError:
        return False
    except OSError:
        return True


def wait_until(what, within: float = 8) -> None:
    end = time.monotonic() + within
    while not what():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.02)


# ── the listener ──

def test_phone_is_off_by_default(srv):
    assert srv.phone.active is False and srv.phone.url == "" and srv.phone.status()["fingerprint"] == ""


def test_private_peer_rules():
    assert dash_phone.is_private_peer("192.168.1.20") and dash_phone.is_private_peer("10.0.0.5")
    assert dash_phone.is_private_peer("100.100.1.1") and dash_phone.is_private_peer("::ffff:192.168.0.9")
    assert not dash_phone.is_private_peer("8.8.8.8") and not dash_phone.is_private_peer("not-an-ip")


@pytest.mark.parametrize("ip", ["8.8.8.8", "0.0.0.0", "300.1.1.1", "1.2.3.4\nIP:9.9.9.9"])
def test_refuses_an_address_that_is_not_of_this_network(srv, ip):
    with pytest.raises(OSError):
        srv.phone.start(ip)
    assert not srv.phone.active


def test_plain_http_gets_no_cookie_and_no_data(srv):
    phone = Phone(srv).pair()
    code = phone.new_code()
    for path in ("/", "/pair", "/api/info", "/?t=" + srv.token):
        c = http.client.HTTPConnection("127.0.0.1", phone.port, timeout=5)
        c.request("GET", path, headers={"Cookie": f"{dash_phone.COOKIE}={phone.cookie}", "X-Axon-Key": phone.key})
        r = c.getresponse()
        assert r.status == 400 and r.getheader("Set-Cookie") is None and r.read() == b"This address needs https://\n"
        c.close()
    c = http.client.HTTPConnection("127.0.0.1", phone.port, timeout=5)
    c.request("POST", "/pair/start", json.dumps({"code": code, "name": "x"}), {"Content-Type": "application/json", "Origin": phone.srv.phone.url})
    assert c.getresponse().status == 400
    assert srv.phone.pairing.code == code and not srv.phone.pairing.waiting()


def test_a_stalled_handshake_holds_up_nobody_and_ends(srv, monkeypatch):
    monkeypatch.setattr(dash_phone, "HANDSHAKE_S", 1.5)
    phone = Phone(srv)
    silent = [socket.create_connection(("127.0.0.1", phone.port), timeout=5) for _ in range(5)]
    half = [socket.create_connection(("127.0.0.1", phone.port), timeout=5) for _ in range(5)]
    for s in half:
        s.sendall(b"\x16\x03\x01\x02\x00\x01")                 # the start of a ClientHello, and then nothing
    t0 = time.monotonic()
    assert phone.ask("GET", "/pair")[0] == 200
    assert time.monotonic() - t0 < 1.2
    assert here(srv, "GET", "/api/phone")[0] == 200
    for s in silent + half:
        assert cut(s, 4)
    end = time.monotonic() + 3
    while any(p for _, p in srv.conns.open.values()) and time.monotonic() < end:
        time.sleep(0.05)
    assert not any(p for _, p in srv.conns.open.values())


def test_a_broken_connection_prints_nothing_into_the_terminal(srv, capsys):
    phone = Phone(srv)
    for junk in (b"\x16\x03\x01\x00\x05hello", b"\x80\x01", b""):
        s = socket.create_connection(("127.0.0.1", phone.port), timeout=5)
        s.sendall(junk)
        s.close()
    s = tls().wrap_socket(socket.create_connection(("127.0.0.1", phone.port), timeout=5))
    s.sendall(b"GET /pair HTTP/1.1\r\n")
    s.close()
    time.sleep(0.5)
    assert phone.ask("GET", "/pair")[0] == 200
    out = capsys.readouterr()
    assert out.err == "" and out.out == ""


def test_old_tls_versions_are_refused(srv):
    phone = Phone(srv)
    c = tls()
    try:
        c.minimum_version = c.maximum_version = ssl.TLSVersion.TLSv1_1
    except ValueError:
        pytest.skip("this Python cannot speak TLS 1.1")
    with pytest.raises(OSError):
        c.wrap_socket(socket.create_connection(("127.0.0.1", phone.port), timeout=5))


def test_a_foreign_host_or_origin_is_refused(srv):
    phone = Phone(srv).pair()
    assert phone.ask("GET", "/", Host="evil.example.com")[0] == 403                    # DNS rebinding
    assert phone.ask("GET", "/pair", Host="evil.example.com")[0] == 403
    assert phone.ask("GET", "/", Host=f"127.0.0.1:{srv.port}")[0] == 403
    assert phone.ask("GET", "/api/info", Origin="https://evil.example.com")[0] == 403
    for origin in ("", "https://evil.example.com", f"http://127.0.0.1:{phone.port}", f"http://127.0.0.1:{srv.port}"):
        assert phone.ask("POST", "/api/chat/stop", {"session": "chat"}, Origin=origin)[0] == 403
        assert phone.ask("POST", "/pair/start", {"code": phone.new_code(), "name": "x"}, Origin=origin)[0] == 403


def test_a_changed_address_moves_the_listener(srv, monkeypatch):
    monkeypatch.setattr(dash_phone, "lan_address", lambda: "127.0.0.1")
    srv.phone.start()
    first = srv.phone._sock
    assert srv.phone.start() == srv.phone.url and srv.phone._sock is first               # the same address: nothing moves
    moved = []
    monkeypatch.setattr(srv.phone, "stop", lambda: moved.append(1) or dash_phone.PhoneAccess.stop(srv.phone))
    monkeypatch.setattr(dash_phone, "lan_address", lambda: "127.0.0.2")
    try:
        srv.phone.start()
    except OSError:
        pass                                                   # macOS has no 127.0.0.2 to listen on
    assert moved == [1]


# ── no usable IPv4: an IPv6-only hotspot ──

class _Udp:
    """The socket lan_address asks: IPv4 gets the 464XLAT placeholder, IPv6 gets *v6*."""
    def __init__(self, family, v6):
        self.ip = "192.0.0.2" if family == socket.AF_INET else v6

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def connect(self, target):
        if not self.ip:
            raise OSError("unreachable")

    def getsockname(self):
        return (self.ip, 1)


IFCONFIG = """
\tinet6 fe80::1%en0 prefixlen 64 secured scopeid 0xb
\tinet6 2001:db8:1:2:aaaa::1 prefixlen 64 autoconf temporary
\tinet6 2001:db8:1:2:cccc::1 prefixlen 64 clat46
\tinet6 2001:db8:1:2:bbbb::1 prefixlen 64 autoconf secured
\tinet6 2001:db8:9:9::1 prefixlen 64 autoconf secured
"""


def _network(monkeypatch, v6: str):
    monkeypatch.setattr(dash_phone, "socket", SimpleNamespace(AF_INET=socket.AF_INET, AF_INET6=socket.AF_INET6,
                                                              SOCK_DGRAM=socket.SOCK_DGRAM, socket=lambda family, kind: _Udp(family, v6)))
    monkeypatch.setattr(dash_phone, "_interfaces", lambda: IFCONFIG)


def test_an_ipv6_only_hotspot_uses_the_stable_ipv6_address(monkeypatch):
    _network(monkeypatch, "2001:db8:1:2:aaaa::1")
    assert dash_phone.lan_address() == "2001:db8:1:2:bbbb::1"


IFACE = "{0}: flags=8863<UP,{1},RUNNING> mtu 1500\n\tinet {2} netmask 0xffffff00\n{3}"
LOOP = "lo0: flags=8049<UP,LOOPBACK,RUNNING> mtu 1\n\tinet 127.0.0.1 netmask 0xff000000\n"
SIX = "\tinet6 2001:db8:1:2:aaaa::1 prefixlen 64 autoconf temporary\n\tinet6 2001:db8:1:2:bbbb::1 prefixlen 64 autoconf secured\n"


@pytest.mark.parametrize("listing,used,want,vpn,kind", [
    ([("en0", "BROADCAST", "192.168.1.20", "")], "192.168.1.20", "192.168.1.20", False, "Wi-Fi"),
    ([("en0", "BROADCAST", "172.20.10.3", "")], "172.20.10.3", "172.20.10.3", False, "iPhone hotspot"),
    ([("en0", "BROADCAST", "192.168.43.7", "")], "192.168.43.7", "192.168.43.7", False, "Android hotspot"),
    # a VPN that takes all traffic: the phone is on the Wi-Fi, not in the VPN
    ([("utun4", "POINTOPOINT", "10.2.0.2", ""), ("en0", "BROADCAST", "192.168.1.20", "")], "10.2.0.2", "192.168.1.20", True, "Wi-Fi"),
    # the same on a hotspot without IPv4
    ([("utun4", "POINTOPOINT", "10.2.0.2", ""), ("en0", "BROADCAST", "192.0.0.2", SIX)], "10.2.0.2", "2001:db8:1:2:bbbb::1", True, "hotspot (or"),
    # a virtual machine's network does not hide the hotspot, and a cable that is in use beats Wi-Fi
    ([("bridge100", "BROADCAST", "192.168.64.1", ""), ("en0", "BROADCAST", "192.0.0.2", SIX)], "192.0.0.2", "2001:db8:1:2:bbbb::1", False, "hotspot (or"),
    ([("en0", "BROADCAST", "192.168.1.20", ""), ("en7", "BROADCAST", "10.0.0.9", "")], "10.0.0.9", "10.0.0.9", False, "Wi-Fi or cable"),
    ([("en0", "BROADCAST", "192.168.1.20", "\tstatus: inactive\n"), ("bridge100", "BROADCAST", "192.168.2.1", "")], "192.168.2.1", "192.168.2.1", False, "shares"),
])
def test_the_address_is_one_the_phone_is_near(monkeypatch, listing, used, want, vpn, kind):
    monkeypatch.setattr(dash_phone, "_interfaces", lambda: LOOP + "".join(IFACE.format(*x) for x in listing))
    monkeypatch.setattr(dash_phone, "_outgoing", lambda family, targets: [used] if family == socket.AF_INET else [])
    monkeypatch.setattr(dash_phone, "firewall_blocks", lambda: "")
    assert dash_phone.lan_address() == want
    about = dash_phone.about_network(want)
    assert kind in about["network"] and any("VPN" in n for n in about["notes"]) == vpn and want not in about["others"]


def test_linux_interfaces_are_read_too():
    listing = ("1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536\n    inet 127.0.0.1/8 scope host lo\n"
               "3: docker0: <BROADCAST,MULTICAST,UP> mtu 1500\n    inet 172.17.0.1/16 scope global docker0\n"
               "4: wg0: <POINTOPOINT,NOARP,UP,LOWER_UP> mtu 1420\n    inet 10.2.0.2/32 scope global wg0\n"
               "2: wlan0@if5: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500\n    inet 192.168.1.5/24 brd 192.168.1.255 scope global wlan0\n")
    assert [(n.name, n.tunnel, n.ips) for n in dash_phone.networks(listing)] == [("wg0", True, ["10.2.0.2"]), ("wlan0", False, ["192.168.1.5"])]


def test_the_listener_follows_the_computer_to_another_network_and_back(srv, monkeypatch):
    """Wi-Fi to hotspot and home again: 127.0.0.1 is home, ::1 the hotspot."""
    mine, now = {"127.0.0.1"}, "127.0.0.1"
    monkeypatch.setattr(dash_phone, "_is_mine", lambda ip: ip in mine)
    monkeypatch.setattr(dash_phone, "lan_address", lambda: now)
    monkeypatch.setattr(dash_phone, "LOOK_S", 0.1)
    monkeypatch.setattr(dash_phone, "AWAY_S", 0.8)
    srv.phone.start()
    phone = Phone(srv).pair()
    home, code = srv.phone.url, phone.new_code()
    mine.clear()                                              # a short gap, as when the Mac wakes up: nothing changes
    wait_until(lambda: not srv.phone.status()["here"])
    mine.add("127.0.0.1")
    wait_until(lambda: srv.phone.status()["here"])
    assert srv.phone.url == home and srv.phone.pairing.code == code and phone.ask("GET", "/api/info")[0] == 200
    mine, now = {"::1"}, "::1"                                # the hotspot
    wait_until(lambda: srv.phone.ip == "::1" and not srv.phone.pairing.code)      # the old code goes a moment after the move
    assert "::1" in srv.phone.cert.names and srv.phone.status()["here"]
    assert Phone(srv, "::1").pair("Hotspot phone").ask("GET", "/api/info")[0] == 200
    mine, now = {"127.0.0.1"}, "127.0.0.1"                    # home again: the same link, and the phone is still paired
    wait_until(lambda: srv.phone.url == home)
    assert phone.ask("GET", "/api/info")[0] == 200


def test_an_address_given_by_hand_can_be_ipv6(srv, capsys):
    from axon.features import dash_phone_cmd
    dash_phone_cmd.run(srv, lambda: srv, "::1")
    assert srv.phone.ip == "::1" and "https://[::1]:" in capsys.readouterr().out


def test_without_a_reachable_address_there_is_no_code(srv, monkeypatch, capsys):
    from axon.features import dash_phone_cmd
    _network(monkeypatch, "")
    assert dash_phone.lan_address() is None
    dash_phone_cmd.run(srv, lambda: srv, "")
    out = capsys.readouterr().out
    assert "ordinary Wi-Fi" in out and "/pair" not in out and not srv.phone.active and not srv.phone.pairing.code
    with pytest.raises(OSError, match="ordinary Wi-Fi"):
        srv.phone.start("192.0.0.2")


def test_over_ipv6_only_the_same_link_gets_in(srv):
    own = "2001:db8:1:2:bbbb::1"
    assert dash_phone.allowed_peer(own, "2001:db8:1:2:1234::9") and dash_phone.allowed_peer(own, "::1")
    for outsider in ("2001:db8:1:3::1", "2606:4700::1", "fe80::1%en0", "192.168.1.5", "::ffff:192.168.1.5", "junk"):
        assert not dash_phone.allowed_peer(own, outsider), outsider

    handled, closed = [], []                    # an outsider's connection is closed before anything looks at it
    listener = SimpleNamespace()

    def accept():
        srv.phone._sock = None                  # one round only
        return SimpleNamespace(close=lambda: closed.append(1)), ("2606:4700::1", 5, 0, 0)
    listener.accept = accept
    srv.phone.active, srv.phone.ip, srv.phone._sock = True, own, listener
    srv.process_request = lambda *a: handled.append(a)
    srv.phone._serve(listener)
    srv.phone.active = False
    assert closed == [1] and handled == []


@pytest.mark.parametrize("ip", ["::1", "own"])
def test_a_phone_pairs_over_ipv6(srv, ip):
    if ip == "own":
        ip = dash_phone.ipv6_address()
        if not ip:
            pytest.skip("this computer has no IPv6 address")
    phone = Phone(srv, ip).pair()
    assert srv.phone.url == f"https://[{ip}]:{phone.port}" and phone.ask("GET", "/api/info")[0] == 200
    assert phone.ask("GET", "/pair", Host="[2001:db8::5]:1")[0] == 403
    assert phone.ask("POST", "/api/chat/stop", {"session": "chat"}, Origin=f"https://[2001:db8::5]:{phone.port}")[0] == 403
    ctx = ssl.create_default_context(cadata=ssl.DER_cert_to_PEM_cert(_served(phone)))       # the certificate names it
    with ctx.wrap_socket(socket.create_connection((ip, phone.port), timeout=5), server_hostname=ip):
        pass
    from axon.features.qr import qr_terminal
    assert qr_terminal(srv.phone.pairing_url())


# ── the certificate ──

def _served(phone: Phone) -> bytes:
    with tls().wrap_socket(socket.create_connection((phone.ip, phone.port), timeout=5)) as s:
        return s.getpeercert(binary_form=True)


def test_the_shown_fingerprint_is_the_one_a_phone_sees(srv):
    import hashlib
    phone = Phone(srv)
    want = hashlib.sha256(_served(phone)).hexdigest().upper()
    assert srv.phone.fingerprint.replace(":", "") == want
    assert here(srv, "GET", "/api/phone")[1]["fingerprint"].replace(":", "") == want


def test_the_certificate_names_the_address_and_phones_accept_its_lifetime(srv, tmp_path):
    """A client that trusts this one certificate connects with every check on."""
    phone = Phone(srv)
    ctx = ssl.create_default_context(cadata=ssl.DER_cert_to_PEM_cert(_served(phone)))
    with ctx.wrap_socket(socket.create_connection(("127.0.0.1", phone.port), timeout=5), server_hostname="127.0.0.1") as s:
        cert = s.getpeercert()
    assert ("IP Address", "127.0.0.1") in cert["subjectAltName"]
    days = (ssl.cert_time_to_seconds(cert["notAfter"]) - ssl.cert_time_to_seconds(cert["notBefore"])) / 86400
    assert 300 < days <= 398
    with pytest.raises(ssl.SSLCertVerificationError):
        ctx.wrap_socket(socket.create_connection(("127.0.0.1", phone.port), timeout=5), server_hostname="192.168.9.9")


def test_the_key_is_private_and_shown_nowhere(srv, tmp_path, capfd, monkeypatch):
    from axon import storage
    phone = Phone(srv).pair()
    f = tmp_path / "home" / "state" / "phone-tls.pem"
    text = f.read_text("ascii")
    assert "PRIVATE KEY" in text
    if os.name != "nt":
        assert f.stat().st_mode & 0o777 == 0o600 and (tmp_path / "home" / "state" / "phone-devices.json").stat().st_mode & 0o777 == 0o600
    body = text.split("-----")[2].strip().split("\n")[0]
    assert body not in json.dumps(srv.phone.status()) and "".join(capfd.readouterr()).find(body) < 0
    for name in ("phone-tls.pem", "phone-devices.json", ".phone-tls.pem.x1y2", ".phone-devices.json.x1y2"):
        assert storage.secret_home_kind(f"state/{name}") == "always"
        assert storage.secret_home_kind(name) == "always"
    assert not [p for p in (tmp_path / "home").rglob(".phone*")]
    assert phone.cookie.split(".")[1] not in (tmp_path / "home" / "state" / "phone-devices.json").read_text()


def test_the_certificate_is_kept_until_the_address_changes_or_it_runs_out(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    a = dash_tls.ensure("192.168.1.7")
    assert dash_tls.ensure("192.168.1.7").sha256 == a.sha256
    b = dash_tls.ensure("10.0.0.4")
    assert b.sha256 != a.sha256 and b.names == ["10.0.0.4", "192.168.1.7"]
    assert dash_tls.ensure("192.168.1.7").sha256 == b.sha256   # back home: the phone that accepted it is not asked again
    now = time.time()
    monkeypatch.setattr(dash_tls.time, "time", lambda: now + (dash_tls.LIFETIME_DAYS - 29) * 86400)
    assert dash_tls.ensure("10.0.0.4").sha256 != b.sha256
    monkeypatch.undo()
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    c = dash_tls.ensure("10.0.0.4")
    if os.name != "nt":
        c.path.chmod(0o644)                                    # somebody may have read the key
        assert dash_tls.ensure("10.0.0.4").sha256 != c.sha256
    c.path.write_text("damaged")
    assert dash_tls.ensure("10.0.0.4").names == ["10.0.0.4"]


def test_openssl_is_never_looked_up_through_path(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "openssl"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\ntouch " + str(tmp_path / "ran") + "\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    dash_tls.ensure("192.168.1.7")
    assert not (tmp_path / "ran").exists() and dash_tls.openssl_path() != shutil.which("openssl")


def test_without_a_certificate_there_is_no_phone_access_at_all(srv, monkeypatch, capsys):
    monkeypatch.setattr(dash_tls, "openssl_path", lambda: "")
    monkeypatch.setattr(dash_tls, "_with_cryptography", lambda names: None)
    with pytest.raises(OSError, match="stays off"):
        srv.phone.start("127.0.0.1")
    assert not srv.phone.active and srv.phone._sock is None
    st, out = here(srv, "POST", "/api/phone", {"action": "pair", "ip": "127.0.0.1"})
    assert st == 400 and "openssl" in out["error"]


def test_an_openssl_that_fails_leaves_no_key_behind(tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(dash_tls, "openssl_path", lambda: "/usr/bin/false")
    monkeypatch.setattr(dash_tls, "_with_cryptography", lambda names: None)
    with pytest.raises(dash_tls.TLSUnavailable):
        dash_tls.ensure("192.168.1.7")
    assert not list(tmp_path.rglob("*.pem")) and not list(tmp_path.glob("axon-cert-*"))


# ── pairing ──

def test_opening_the_link_does_not_use_the_code_up(srv):
    phone = Phone(srv)
    link = srv.phone.pairing_url()
    assert link.startswith("https://") and "?" not in link      # the code is behind the #: in no request, log or Referer
    code = link.split("#")[1]
    for _ in range(3):                                         # a preview, a scanner app, a reload
        st, head, body = phone.ask("GET", "/pair")
        assert st == 200 and "set-cookie" not in head and code.encode() not in body
        assert head["referrer-policy"] == "no-referrer" and head["cache-control"] == "no-store"
    assert phone.start(code)[0] == 200


def test_a_code_works_once_and_only_after_allow_on_the_computer(srv):
    phone, code = Phone(srv), None
    code = phone.new_code()
    st, w = phone.start(code, "My iPhone")
    assert st == 200 and re.fullmatch(r"\d{6}", w["digits"])
    assert [(x["digits"], x["name"]) for x in here(srv, "GET", "/api/phone")[1]["waiting"]] == [(w["digits"], "My iPhone")]
    assert phone.start(code)[0] == 403                         # reused
    st, head, raw = phone.ask("POST", "/pair/wait", {"ticket": w["ticket"]})
    assert json.loads(raw) == {"state": "waiting"} and "set-cookie" not in head        # not confirmed: nothing to use
    assert srv.phone.store.all() == []
    waiting = here(srv, "GET", "/api/phone")[1]["waiting"][0]
    assert here(srv, "POST", "/api/phone", {"action": "allow", "id": waiting["id"]})[0] == 200
    st, head, raw = phone.ask("POST", "/pair/wait", {"ticket": w["ticket"]})
    cookie = head["set-cookie"]
    assert cookie.startswith("__Host-") and all(x in cookie for x in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"))
    st, head, raw = phone.ask("POST", "/pair/wait", {"ticket": w["ticket"]})           # given once
    assert json.loads(raw) == {"state": "expired"} and "set-cookie" not in head
    assert [d.name for d in srv.phone.store.all()] == ["My iPhone"]


def test_a_denied_phone_gets_nothing(srv):
    phone = Phone(srv)
    _, w = phone.start(phone.new_code())
    assert srv.phone.pairing.answer(w["digits"], False)
    st, head, raw = phone.ask("POST", "/pair/wait", {"ticket": w["ticket"]})
    assert json.loads(raw) == {"state": "denied"} and "set-cookie" not in head and srv.phone.store.all() == []
    assert srv.phone.pairing.answer(w["digits"], True) is None


def test_codes_and_unanswered_requests_run_out(srv, monkeypatch):
    phone = Phone(srv)
    code, clock = phone.new_code(), [0.0]
    real = time.monotonic
    monkeypatch.setattr(dash_devices, "time", SimpleNamespace(monotonic=lambda: real() + clock[0], time=time.time))
    clock[0] = dash_devices.CODE_TTL + 1
    st, out = phone.start(code)
    assert st == 403 and "/phone" in out["error"]
    _, w = phone.start(phone.new_code())
    clock[0] += dash_devices.ANSWER_TTL + 1
    assert srv.phone.pairing.answer(w["digits"], True) is None
    assert phone.json("POST", "/pair/wait", {"ticket": w["ticket"]})[1] == {"state": "expired"}
    _, w = phone.start(phone.new_code())
    assert srv.phone.pairing.answer(w["digits"], True)
    clock[0] += dash_devices.ANSWER_TTL + 1                    # allowed, but the phone never came back for it
    assert phone.json("POST", "/pair/wait", {"ticket": w["ticket"]})[1] == {"state": "expired"} and srv.phone.store.all() == []


def test_guessing_is_limited(srv):
    phone, code = Phone(srv), None
    code = phone.new_code()
    for _ in range(dash_devices.PEER_TRIES):
        assert phone.start("AAAAAAAAAA")[0] == 403
    st, out = phone.start(code)                                # even the right one, for a while
    assert st == 429 and "ten minutes" in out["error"]
    p = srv.phone.pairing
    code = p.new_code()
    for n in range(dash_devices.CODE_TRIES):                   # from many addresses: the code dies instead
        with pytest.raises(dash_devices.PairError):
            p.begin("BBBBBBBBBB", "x", f"10.0.0.{n}")
    assert p.code == ""
    with pytest.raises(dash_devices.PairError):
        p.begin(code, "x", "10.0.1.1")


def test_the_wait_ticket_is_for_the_phone_that_asked(srv):
    w = srv.phone.pairing.begin(srv.phone.pairing.new_code(), "x", "10.0.0.5")
    srv.phone.pairing.answer(w.id, True)
    assert srv.phone.pairing.collect(w.ticket, "10.0.0.6")[0] == "expired"
    assert srv.phone.pairing.collect("", "10.0.0.5")[0] == "expired"
    assert srv.phone.pairing.collect(w.ticket, "10.0.0.5")[0] == "allowed"


def test_a_name_cannot_draw_on_the_screen_of_the_computer():
    assert dash_devices.clean_name("a\x1b[2J\r\nAllow\u202egnp") == "a [2J Allow gnp"
    assert dash_devices.clean_name("  ") == "Phone" and len(dash_devices.clean_name("x" * 500)) == 40


def test_the_pairing_page_takes_the_code_out_of_the_address(srv):
    phone = Phone(srv)
    js = phone.ask("GET", "/static/pair.js")[2].decode()
    assert "history.replaceState(null, '', location.pathname)" in js and js.index("replaceState") < js.index("fetch(")
    page = phone.ask("GET", "/pair")[2].decode()
    assert "<style" not in page and "onclick" not in page      # the page's own rules would refuse them


def test_what_is_served_before_signing_in_says_nothing_about_this_computer(srv, tmp_path):
    phone = Phone(srv)
    for path in ("/", "/pair", "/static/pair.js", "/static/signin.css", "/static/manifest.webmanifest", "/static/icon.svg", "/static/icon-192.png"):
        st, head, body = phone.ask("GET", path)
        assert st == (401 if path == "/" else 200) and "set-cookie" not in head
        assert tmp_path.name.encode() not in body and str(Path.home()).encode() not in body
    assert phone.ask("GET", "/static/app.js")[0] == 401
    signed_out = phone.ask("GET", "/")[2]
    assert b"/phone" in signed_out and b"axon open" not in signed_out                  # how to pair a phone, not how to open a tab
    assert json.loads(phone.ask("GET", "/static/manifest.webmanifest")[2])["display"] == "standalone"
    assert here(srv, "GET", "/pair")[0] == 404


# ── one credential per phone ──

def test_a_cookie_is_not_enough_and_works_for_its_own_phone_only(srv):
    a, b = Phone(srv).pair("A"), Phone(srv).pair("B")
    assert a.ask("GET", "/api/info")[0] == 200
    assert a.ask("GET", "/api/info", key="")[0] == 401                                 # a copied cookie alone
    assert a.ask("GET", "/api/info", key=b.key)[0] == 401                              # with the key of another phone
    assert a.ask("GET", "/api/info", key=srv.signins.page_key())[0] == 401
    assert a.ask("GET", "/", cookie=f"{a.id}.{b.cookie.split('.')[1]}")[0] == 401      # one phone's id, another's secret
    assert a.ask("GET", "/", cookie=srv.cookie)[0] == 401                              # this computer's cookie
    assert here(srv, "GET", "/api/info", cookie=a.cookie, key=a.key)[0] == 401         # and a phone's on this computer


def test_revoking_ends_one_phone_within_a_second_and_leaves_the_other(srv):
    a, b = Phone(srv).pair("A"), Phone(srv).pair("B")
    sa, sb = [a.stream(), a.stream()], b.stream()
    assert here(srv, "POST", "/api/phone", {"action": "revoke", "id": a.id})[0] == 200
    t0 = time.monotonic()
    assert all(cut(s, 1) for s in sa) and time.monotonic() - t0 < 1
    assert a.ask("GET", "/api/info")[0] == 401
    srv.rts["chat"].hub.emit("text_delta", {"text": "still here"})
    sb.settimeout(3)
    assert b"still here" in sb.recv(4096) and b.ask("GET", "/api/info")[0] == 200


def test_revoking_in_another_axon_cuts_the_stream_too(srv):
    a, b = Phone(srv).pair("A"), Phone(srv).pair("B")
    sa, sb = a.stream(), b.stream()
    dash_devices.DeviceStore(dash.SignIns()).revoke(a.id)      # another process: only the shared file tells
    t0 = time.monotonic()
    assert cut(sa, 1) and time.monotonic() - t0 < 1
    assert not cut(sb, 0.6)
    dash.SignIns().sign_out_everywhere()
    assert cut(sb, 1) and b.ask("GET", "/")[0] == 401


def test_a_revoked_phone_that_is_sending_is_not_listened_to(srv, monkeypatch):
    from axon.features import dash_api
    phone, did = Phone(srv).pair(), []
    monkeypatch.setattr(dash_api, "api_post", lambda *a, **k: did.append(a) or {"ok": True})
    monkeypatch.setattr(srv.conns, "close_phone", lambda d: 0)                         # the race: not cut off yet
    s = tls().wrap_socket(socket.create_connection(("127.0.0.1", phone.port), timeout=5))
    s.sendall((f"POST /api/chat/stop HTTP/1.1\r\nHost: 127.0.0.1:{phone.port}\r\nOrigin: https://127.0.0.1:{phone.port}\r\nContent-Type: application/json\r\n"
               f"Cookie: {dash_phone.COOKIE}={phone.cookie}\r\nX-Axon-Key: {phone.key}\r\nContent-Length: 2\r\n\r\n").encode())
    time.sleep(0.4)
    srv.phone.revoke(phone.id)
    s.sendall(b"{}")
    assert s.recv(4096).split(b" ")[1] == b"401" and did == []


def test_phones_come_back_after_phone_access_was_off(srv):
    phone = Phone(srv).pair()
    port = phone.port
    srv.phone.stop()
    with pytest.raises(OSError):
        phone.ask("GET", "/")
    srv.phone.start("127.0.0.1")
    assert srv.phone.port == port and phone.ask("GET", "/api/info")[0] == 200


def test_a_phone_keeps_its_link_when_the_usual_port_was_taken(srv, monkeypatch):
    monkeypatch.setattr(dash_phone, "PREFERRED_PORT_OFFSET", 70_000)        # no such port: like one that another program has
    phone = Phone(srv).pair()
    monkeypatch.setattr(dash_phone, "PREFERRED_PORT_OFFSET", phone.port + 1 - srv.port)         # the usual one is free now
    srv.phone.stop()
    srv.phone.start("127.0.0.1")
    assert srv.phone.port == phone.port and phone.ask("GET", "/api/info")[0] == 200


def test_a_phone_cannot_manage_phones_or_raise_its_own_rights(srv):
    for caps in (None, ["read", "chat", "approve", "files", "control"]):
        phone = Phone(srv).pair(caps=caps)
        before = [d.view()["caps"] for d in srv.phone.store.all()]
        for body in ({"action": "caps", "id": phone.id, "caps": ["control"]}, {"action": "pair"}, {"action": "stop"}, {"action": "revoke_all"}):
            assert phone.ask("POST", "/api/phone", body)[0] == 403
        assert phone.ask("GET", "/api/phone")[0] == 403
        for line in ("/phone can 1 +control", "/mobile can 1 +control", "/phone allow 123456", "/vault list", "/mode bypass"):
            assert phone.ask("POST", "/api/commands/run", {"session": "chat", "line": line})[0] == 403, line
            assert phone.ask("POST", "/api/chat/send", {"session": "chat", "text": line})[0] == 403, line
            assert phone.ask("POST", "/api/chat/send", {"session": "chat", "text": "| /" + line})[0] == 403, line
        assert [d.view()["caps"] for d in srv.phone.store.all()] == before
        srv.phone.revoke_all()


def test_rename_and_rights_from_the_page(srv):
    phone = Phone(srv).pair("A")
    st, out = here(srv, "POST", "/api/phone", {"action": "rename", "id": phone.id, "name": "Kitchen\x1b tablet"})
    assert st == 200 and out["devices"][0]["name"] == "Kitchen tablet" and "hash" not in out["devices"][0]
    here(srv, "POST", "/api/phone", {"action": "caps", "id": phone.id, "caps": []})
    assert phone.json("GET", "/api/info")[1]["device"] == {"name": "Kitchen tablet", "caps": ["read"]}
    assert phone.ask("POST", "/api/chat/stop", {"session": "chat"})[0] == 403          # in force on the next request
    assert here(srv, "POST", "/api/phone", {"action": "rename", "id": "nobody", "name": "x"})[0] == 404
    assert here(srv, "POST", "/api/phone", {"action": "explode"})[0] == 400


def test_records_survive_damage_and_writers_at_the_same_time(srv, tmp_path):
    a, b = dash_devices.DeviceStore(dash.SignIns()), dash_devices.DeviceStore(dash.SignIns())
    ts = [threading.Thread(target=lambda s=s: [s.add("p") for _ in range(8)]) for s in (a, b, a, b)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert len(a.all()) == 32 and len({d.name for d in b.all()}) == 32
    a.path.write_text("{")
    assert a.all() == [] and b.check("x.y") is None
    assert a.add("new")[0].name == "new"


# ── the page on this computer (SEC-9) ──

def test_a_cookie_that_another_server_on_this_computer_saw_opens_nothing(srv):
    """The browser sends the 127.0.0.1 cookie to every port. Whoever listens there has it, but not the page key."""
    assert here(srv, "GET", "/api/info")[0] == 200
    for key in ("", "x" * 64, srv.cookie, srv.cookie.split(".")[1]):
        assert here(srv, "GET", "/api/info", key=key)[0] == 401
        assert here(srv, "POST", "/api/phone", {"action": "pair"}, key=key)[0] == 401
        assert here(srv, "GET", f"/api/events?session=chat&k={key}", key="")[0] == 401
    assert srv.signins.page_key() not in srv.cookie
    st, page = here(srv, "GET", "/", key="")
    assert st == 200 and srv.signins.page_key().encode() not in page                   # nor does the page give it away
    old = srv.signins.page_key()
    srv.sign_out_everywhere()
    assert here(srv, "GET", "/api/info", key=old)[0] == 401


def test_a_refused_request_does_not_spoil_the_connection(srv):
    """The body of a refused POST must not be read as the next request."""
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    good = {"Cookie": f"{dash.COOKIE_NAME}={srv.cookie}", dash.KEY_HEADER: srv.signins.page_key(), "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{srv.port}"}
    smuggled = "GET /api/phone HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
    for bad in ({**good, dash.KEY_HEADER: "no"}, {**good, "Origin": "http://evil"}, {**good, "Cookie": ""}):
        c.request("POST", "/api/chat/stop", smuggled, bad)
        r = c.getresponse()
        assert r.status in (401, 403) and r.read()
        c.request("GET", "/api/phone", headers=good)
        r = c.getresponse()
        assert r.status == 200 and b"devices" in r.read()
    c.close()


# ── the command ──

def run_phone(srv, arg: str) -> None:
    from axon.features import dash_phone_cmd
    dash_phone_cmd.run(srv, lambda: srv, arg)


def test_the_command_manages_phones(srv, capsys):
    run_phone(srv, "127.0.0.1")
    out = capsys.readouterr().out
    assert srv.phone.pairing.code in out and srv.phone.fingerprint in out and "/phone allow" in out
    phone = Phone(srv)
    _, w = phone.start(srv.phone.pairing.code, "iPhone")
    run_phone(srv, "allow 000000" if w["digits"] != "000000" else "allow 111111")
    assert "nothing was allowed" in capsys.readouterr().out and srv.phone.pairing.waiting()
    run_phone(srv, f"allow {w['digits'][:3]} {w['digits'][3:]}")
    assert "iPhone is allowed" in capsys.readouterr().out
    assert phone.json("POST", "/pair/wait", {"ticket": w["ticket"]})[1]["state"] == "allowed"
    d = srv.phone.store.all()[0]
    run_phone(srv, "can 1 -approve +files")
    run_phone(srv, "rename 1 My phone")
    run_phone(srv, "devices")
    out = capsys.readouterr().out
    assert "My phone" in out and "read, chat, files" in out and d.hash not in out
    run_phone(None, "rename 1 Other")                          # no dashboard runs here: the file is enough
    assert srv.phone.store.all()[0].name == "Other"
    run_phone(srv, "revoke Other")
    assert srv.phone.store.all() == []
    run_phone(srv, "nonsense")
    assert "no 'nonsense'" in capsys.readouterr().out
    run_phone(srv, "stop")
    assert not srv.phone.active


def test_the_terminal_asks_and_its_answer_counts(srv, monkeypatch, capsys):
    from axon.features import dash_phone_cmd
    from axon.ui import menus
    asked = []
    monkeypatch.setattr(menus, "confirm", lambda q: asked.append(q) or True)
    phone = Phone(srv)
    code, got = phone.new_code(), {}
    t = threading.Thread(target=lambda: (time.sleep(0.3), got.update(phone.start(code, "iPhone")[1])))
    t.start()
    dash_phone_cmd._wait(srv.phone)
    t.join(5)
    assert len(asked) == 1 and got["digits"][:3] in asked[0] and "iPhone" in asked[0]
    assert phone.json("POST", "/pair/wait", {"ticket": got["ticket"]})[1]["state"] == "allowed"


@pytest.mark.skipif(not dash_tls.openssl_path(), reason="no system openssl")
def test_openssl_agrees_about_the_certificate(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    c = dash_tls.ensure("192.168.1.7")
    out = subprocess.run([dash_tls.openssl_path(), "x509", "-in", str(c.path), "-noout", "-text", "-fingerprint", "-sha256"],
                         capture_output=True, text=True, timeout=20).stdout
    assert c.fingerprint in out and "CA:FALSE" in out and "TLS Web Server Authentication" in out and "192.168.1.7" in out


def test_phone_anywhere_uses_the_tailnet_or_says_what_to_turn_on(monkeypatch, capsys):
    from axon.features import dash_phone_cmd
    wifi, tail = ("en0", "BROADCAST", "192.168.1.20", ""), ("utun5", "POINTOPOINT", "100.101.102.103", "")
    carrier = ("en1", "BROADCAST", "100.70.0.9", "")                       # a mobile network's own 100.x address is not a tailnet
    monkeypatch.setattr(dash_phone, "firewall_blocks", lambda: "")
    monkeypatch.setattr(dash_phone, "_outgoing", lambda *a: [])
    asked = []
    monkeypatch.setattr(dash_phone_cmd, "_pair", lambda srv, ip: asked.append(ip))
    monkeypatch.setattr(dash_phone, "_interfaces", lambda: LOOP + "".join(IFACE.format(*x) for x in (wifi, carrier)))
    dash_phone_cmd.run(None, lambda: None, "anywhere")
    assert asked == [] and "tailscale.com/download" in capsys.readouterr().out
    monkeypatch.setattr(dash_phone, "_interfaces", lambda: LOOP + "".join(IFACE.format(*x) for x in (wifi, carrier, tail)))
    dash_phone_cmd.run(None, lambda: None, "anywhere")
    assert asked == ["100.101.102.103"] and dash_phone.lan_address() == "192.168.1.20"
    assert "Tailscale" in dash_phone.about_network("100.101.102.103")["network"]


def test_the_page_makes_a_code_for_any_network_and_goes_back(srv, monkeypatch):
    monkeypatch.setattr(dash_phone, "tailnet_address", lambda: None)
    st, out = here(srv, "POST", "/api/phone", {"action": "pair", "network": "any"})
    assert st == 409 and "Tailscale" in out["error"] and not srv.phone.active
    monkeypatch.setattr(dash_phone, "tailnet_address", lambda: "127.0.0.1")
    monkeypatch.setattr(dash_phone, "lan_address", lambda: "127.0.0.1")
    st, out = here(srv, "POST", "/api/phone", {"action": "pair", "network": "any"})
    assert st == 200 and out["link"] and srv.phone._chosen
    assert here(srv, "POST", "/api/phone", {"action": "pair", "network": "here"})[0] == 200
    assert srv.phone.active and not srv.phone._chosen                      # it follows this computer's own network again
