"""Phone access: a second, opt-in listener so a phone on the same network can open the app and chat.

The dashboard itself stays on loopback. ``/phone`` adds one more listening socket, bound to this machine's LAN
address only, that serves the *same* server (one session, shown live in the terminal, the browser and the phone).
docs/phone.md has the whole picture and the limits. In short:

  * off until asked for in each run, and closed again by ``/phone stop``; paired phones stay paired;
  * HTTPS only, with a certificate made on this computer (dash_tls.py). A plain HTTP request gets one line of text;
  * every phone has its own credential, which the computer can take back (dash_devices.py). A link or QR code carries a
    one-time code, and the credential works only after somebody on the computer pressed Allow;
  * what a phone may do is an allow-list, checked here on the computer (dash_phone_rules.py);
  * only private-network peers (home/office LAN, link-local, Tailscale/CGNAT) are accepted, and the ``Host`` header
    must be this machine's own address, so a web page cannot reach it by DNS rebinding;
  * when this computer gets on another network, the listener follows it there, with a new address and a new code;
  * without a usable IPv4 address (an IPv6-only phone hotspot) it listens on one IPv6 address instead. Such an address
    can be a public one, so only peers in the same /64 (the same link) are accepted.
"""
from __future__ import annotations

import contextlib
import errno
import ipaddress
import os
import re
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from axon.features import dash_tls
from axon.features.dash_devices import CODE_TTL as PAIR_TTL
from axon.features.dash_devices import Device, DeviceStore, Pairing

PREFERRED_PORT_OFFSET = 1
COOKIE = "__Host-axon_phone"             # the prefix makes browsers refuse it without Secure, or from another host or path
COOKIE_AGE_S = 180 * 86400               # how long a phone keeps it; the computer ends it after a week without use
HANDSHAKE_S = 5.0                        # one phone gets this long, in its own thread, to agree on encryption
WATCH_S = 0.3
LOOK_S = 2.0                             # how often the listener checks that its address is still this computer's
AWAY_S = 6.0                             # an address that is gone this long (not just a Mac that woke up) means another network
_CGNAT = ipaddress.ip_network("100.64.0.0/10")     # Tailscale and carrier-grade NAT
_PLACEHOLDER = ipaddress.ip_network("192.0.0.0/29")  # 464XLAT on IPv6-only networks: no other device can reach it
NO_ADDRESS = ("this computer has no address a phone can reach on this network. Connect the computer and the phone "
              "to the same ordinary Wi-Fi network, then type /phone again.")
_PLAIN = b"This address needs https://\n"
_PLAIN_ANSWER = (b"HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: " + str(len(_PLAIN)).encode()
                 + b"\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n" + _PLAIN)


def _hang_up(sock: socket.socket) -> None:
    """Close a listener. Linux keeps its port while another thread waits in accept(), unless it is shut down first."""
    with contextlib.suppress(OSError):      # a Mac says a listener is not connected: closing is enough there
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


@dataclass
class Network:
    """One network interface as the system lists it, with the addresses a phone could use, best first."""
    name: str
    tunnel: bool                         # a VPN: the other end is a server somewhere, not the phone next to the computer
    text: str
    own: list[str] = field(default_factory=list)       # every address on it
    ips: list[str] = field(default_factory=list)       # those a phone can reach


# Networks between this computer and its own virtual machines or containers.
_VIRTUAL = re.compile(r"docker|br-|veth|virbr|vmnet|vboxnet|vnic|lxc|cni|podman|awdl|llw|anpi")


def networks(listing: str) -> list[Network]:
    """The interfaces in what ``ifconfig`` or ``ip addr`` printed that are on. Loopback and virtual ones are left out."""
    out: list[Network] = []
    parts = re.split(r"(?m)^(?:\d+: )?([\w.\-]+)(?:@\S+)?: (?:flags=\w*)?<([^>\n]*)>", listing)
    for name, flags, text in zip(parts[1::3], parts[2::3], parts[3::3]):
        on = flags.split(",")
        if "UP" not in on or "LOOPBACK" in on or _VIRTUAL.match(name) or "status: inactive" in text:
            continue
        net = Network(name, "POINTOPOINT" in on, text)
        six: list[str] = []
        for ip in re.findall(r"\binet6? ([0-9a-fA-F:.]+)", text):
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            net.own.append(str(addr))
            if addr.version == 4 and is_private_peer(ip) and not addr.is_link_local and addr not in _PLACEHOLDER:
                net.ips.append(str(addr))
            elif addr.version == 6 and not (addr.is_link_local or addr.is_loopback):
                six.append(str(addr))
        net.ips += list(dict.fromkeys(stable_address(ip, text) for ip in six))
        out.append(net)
    return out


def _outgoing(family: Any, targets: tuple[str, ...]) -> list[str]:
    """The addresses this computer would send from. That is the VPN's while one is on."""
    out = []
    for target in targets:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((target, 9))              # UDP connect sends nothing; it only picks the outgoing interface
                out.append(str(s.getsockname()[0]).split("%")[0])
        except OSError:
            continue
    return out


def _reachable() -> tuple[list[Network], bool]:
    """The networks a phone could be on, the one in use first, and whether a VPN carries this computer's traffic."""
    nets = networks(_interfaces())
    used = [*_outgoing(socket.AF_INET, ("10.255.255.255", "192.168.255.255", "8.8.8.8")), *_outgoing(socket.AF_INET6, ("2001:4860:4860::8888",))]
    vpn = any(n.tunnel and ip in n.own for n in nets for ip in used)
    real = [n for n in nets if n.ips and not n.tunnel]
    # The one in use, then Wi-Fi and cable, then the rest: bridge100 is where this Mac shares its connection, or a virtual machine.
    real.sort(key=lambda n: (next((i for i, ip in enumerate(used) if ip in n.own), len(used)), n.name.startswith("bridge")))
    return real, vpn


def lan_address() -> str | None:
    """This machine's address on the local network (the one a phone would reach), or None when there is none. IPv4 when
    there is a usable one, else IPv6. Never a VPN's while there is a real network: a phone beside the computer is not in it."""
    nets, _ = _reachable()
    if nets:
        return nets[0].ips[0]
    for ip in _outgoing(socket.AF_INET, ("10.255.255.255", "192.168.255.255", "8.8.8.8")):         # nothing was listed
        if ip and not ip.startswith("127.") and ip != "0.0.0.0" and ipaddress.ip_address(ip) not in _PLACEHOLDER:
            return ip
    return ipv6_address()


def tailnet_address() -> str | None:
    """This computer's address in its Tailscale network, which the owner's other devices reach from anywhere; None while it is off."""
    for net in networks(_interfaces()):
        for raw in net.own if net.tunnel else ():
            with contextlib.suppress(ValueError):
                ip = ipaddress.ip_address(raw)
                if ip.version == 4 and ip in _CGNAT:
                    return raw
    return None


def ipv6_address() -> str | None:
    for raw in _outgoing(socket.AF_INET6, ("2001:4860:4860::8888", "fd00::1")):
        try:
            ip = ipaddress.IPv6Address(raw)
        except ValueError:
            continue
        if not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.ipv4_mapped):     # a browser can't open link-local
            return stable_address(str(ip), _interfaces())
    return None


def about_network(own: str) -> dict[str, Any]:
    """What to tell the person about the network of *own*: its kind in words, the other addresses to try, and what on this
    computer may keep a phone out."""
    nets, vpn = _reachable()
    net = next((n for n in nets if own in n.own), None)
    if own == tailnet_address():
        kind = "your Tailscale network, from any Wi-Fi or mobile data"
        vpn = False                       # it is the way in here
    elif ":" in own:
        kind = "a phone hotspot (or another network without IPv4)"
    elif own.startswith("172.20.10."):
        kind = "an iPhone hotspot"
    elif own.startswith("192.168.43."):
        kind = "an Android hotspot"
    elif net is not None and net.name.startswith("bridge"):
        kind = "the network this computer shares, or one of its virtual machines"
    else:
        kind = "this computer's Wi-Fi or cable network"
    notes = []
    if vpn:
        notes.append("A VPN is on here. If the phone can't open the link, pause the VPN and try again.")
    if blocked := firewall_blocks():
        notes.append(blocked)
    return {"network": kind, "others": [n.ips[0] for n in nets if n is not net and own not in n.own], "notes": notes}


def firewall_blocks() -> str:
    """Whether the Mac's own firewall keeps phones out, in words, or ""."""
    tool = "/usr/libexec/ApplicationFirewall/socketfilterfw"
    if sys.platform != "darwin":
        return ""

    def ask(*args: str) -> str:
        try:
            return subprocess.run([tool, *args], capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL).stdout.lower()
        except (OSError, ValueError, subprocess.SubprocessError):
            return ""
    if "enabled" not in ask("--getglobalstate"):
        return ""
    if "block all state set to enabled" in ask("--getblockall") or "is blocked" in ask("--getappblocked", os.path.realpath(sys.executable)):
        return ("The Mac's firewall blocks connections to Axon. In System Settings > Network > Firewall > Options, turn off \"Block all "
                f"incoming connections\" and set {os.path.basename(os.path.realpath(sys.executable))} to \"Allow incoming connections\".")
    return ""


def _is_mine(ip: str) -> bool:
    """Whether this computer still has the address."""
    try:
        with socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((ip, 0))
        return True
    except OSError as e:
        return e.errno != errno.EADDRNOTAVAIL


def _interfaces() -> str:
    """What the system lists as this computer's interfaces and addresses, or "" (then the address in use is taken as it is)."""
    for cmd in (["/sbin/ifconfig"],) if sys.platform == "darwin" else (["/usr/sbin/ip", "addr"], ["/sbin/ip", "addr"]):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return ""


def stable_address(ip: str, listing: str) -> str:
    """The long-lived address in the same /64 as *ip*, which is often a temporary one that changes within a day."""
    link = ipaddress.ip_network(f"{ip}/64", strict=False)
    good: list[tuple[bool, str]] = []
    for addr, flags in re.findall(r"inet6 ([0-9a-fA-F:]+)(.*)", listing):
        try:
            found = ipaddress.IPv6Address(addr)
        except ValueError:
            continue
        if found in link and not re.search(r"temporary|clat46|deprecated|tentative|detached|duplicated|dadfailed", flags):
            good.append(("secured" not in flags, str(found)))
    return min(good, key=lambda g: g[0])[1] if good else ip


def allowed_peer(own: str, peer: str) -> bool:
    """Whether *peer* may talk to the listener on *own*. An IPv6 address can be reachable from the internet, so there
    only the same /64 (and this computer) gets in."""
    if ":" not in own:
        return is_private_peer(peer)
    try:
        ip = ipaddress.ip_address(peer.split("%")[0])
    except ValueError:
        return False
    return ip.version == 6 and (ip.is_loopback or ip in ipaddress.ip_network(f"{own}/64", strict=False))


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
        self._left: set[str] = set()                  # addresses it moved away from: it goes back when one is there again
        self.about: dict[str, Any] = {}               # about_network() for the link shown last
        self._away = 0.0                              # since when its address is not this computer's

    # ── lifecycle ──
    def start(self, ip: str | None = None) -> str:
        """Open the LAN listener and return its base URL. An open one stays, unless this computer's address changed."""
        with self._lock:
            want = ip or (self.ip if self.active and self._chosen and _is_mine(self.ip) else lan_address())
            if not want:
                raise OSError(NO_ADDRESS)
            try:
                addr = ipaddress.ip_address(want if "%" not in want else "")
            except ValueError:
                raise OSError(f"{want[:60]} is not a network address such as 192.168.1.20") from None
            want = str(addr)
            if addr in _PLACEHOLDER:
                raise OSError(NO_ADDRESS)
            if addr.version == 4:
                usable = is_private_peer(want)
            else:
                usable = not (addr.is_link_local or addr.is_unspecified or addr.is_multicast or addr.ipv4_mapped)
            if not usable:
                raise OSError(f"{want} is not a private network address; phone access is for your own network")
            cert = dash_tls.ensure(want)              # first: without a certificate nothing listens
            ctx = dash_tls.server_context(cert)
            if self.active and self.ip == want:
                self.cert, self._ctx = cert, ctx      # a renewed certificate is used from the next connection on
                return self.url
            if self.active:
                self.stop()
            self._listen(want, self.port or int(self.server.port) + PREFERRED_PORT_OFFSET)      # the port it had: a phone keeps its link
            self.cert, self._ctx, self._chosen = cert, ctx, ip is not None
            return self.url

    def _listen(self, ip: str, port: int) -> None:
        sock = socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            try:
                sock.bind((ip, port))
            except (OSError, OverflowError):          # taken, or past the last port
                sock.bind((ip, 0))
            sock.listen(64)
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.5)
        self._sock, self.ip, self.port, self._away, self.active = sock, ip, sock.getsockname()[1], 0.0, True
        threading.Thread(target=self._serve, args=(sock,), name="axon-phone", daemon=True).start()
        threading.Thread(target=self._watch, args=(sock,), name="axon-phone-watch", daemon=True).start()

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
            _hang_up(sock)
        self.server.conns.close(phones_only=True)
        return True

    def _serve(self, sock: socket.socket) -> None:
        own = self.ip
        while self.active and self._sock is sock:
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not allowed_peer(own, addr[0]):               # before TLS: nothing of an outsider is read
                conn.close()
                continue
            try:
                self.server.process_request(conn, addr)      # its own thread, which also does the handshake
            except Exception:                                # no thread to be had: this phone tries again, the others go on
                with contextlib.suppress(OSError):
                    conn.close()

    def _watch(self, sock: socket.socket) -> None:
        """Cut off phones that were revoked or signed out, also when another Axon or a terminal command did it, and follow
        this computer to another network."""
        look = time.monotonic() + LOOK_S
        while self.active and self._sock is sock:
            if time.monotonic() >= look:
                look = time.monotonic() + LOOK_S
                with contextlib.suppress(OSError):           # nothing to listen on yet: the next look tries again
                    self._follow(sock)
            for did in self.server.conns.phones():
                if self.store.get(did) is None:
                    self.server.conns.close_phone(did)
            time.sleep(WATCH_S)

    def _follow(self, sock: socket.socket) -> None:
        """Keep the listener on an address this computer has. Wi-Fi to hotspot and back, or a Mac that woke up elsewhere."""
        mine, now = _is_mine(self.ip), time.monotonic()
        if mine and not self._away and not any(map(_is_mine, self._left)):
            return
        if not mine and not self._away:
            self._away = now
        want = None if self._chosen or (not mine and now - self._away < AWAY_S) else lan_address()
        with self._lock:
            if not self.active or self._sock is not sock:
                return
            if not mine:
                if want and want != self.ip:
                    self._left.add(self.ip)
                    self._move(want)
            elif want and want != self.ip and want in self._left:
                self._move(want)                             # home again: the phones that were paired there just go on
            elif self._away:                                 # it was gone and is back: a fresh socket, the old one may be deaf
                _hang_up(sock)
                self._listen(self.ip, self.port)

    def _move(self, ip: str) -> None:
        cert, old = dash_tls.ensure(ip), self._sock
        ctx = dash_tls.server_context(cert)
        self._listen(ip, self.port)      # if this fails, the next look tries again
        self.cert, self._ctx = cert, ctx
        self._left.discard(ip)
        if old is not None:
            _hang_up(old)
        self.pairing.clear()                                 # the code on the screen belongs to the old link
        self.server.conns.close(phones_only=True)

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
        host = f"[{self.ip}]" if ":" in self.ip else self.ip
        return f"https://{host}:{self.port}" if self.active else ""

    @property
    def fingerprint(self) -> str:
        return self.cert.fingerprint if self.cert is not None else ""

    def pairing_url(self) -> str:
        """A fresh one-time link (the QR code); older unused ones stop working. The code is behind the #, which a browser
        keeps to itself: it is in no request line, log or Referer header."""
        self.about = about_network(self.ip)
        with self._lock:                                     # not between a move to another network and the end of the old code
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
                "here": self.active and not self._away, "about": self.about,
                "online": self.server.conns.phones(), "waiting": [w.view() for w in self.pairing.waiting()]}


__all__ = ["PhoneAccess", "PAIR_TTL", "COOKIE", "about_network", "lan_address", "is_private_peer"]
