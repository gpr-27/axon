"""The ``/phone`` command: open phone access, let a phone in, and manage the paired ones from the terminal."""
from __future__ import annotations

import ipaddress
import sys
import time
from datetime import datetime
from typing import Any, Callable

from axon.features.dash_devices import CAPS, CODE_TTL, Device, DeviceStore, Waiting

HELP = "\n" + "\n".join((
    "If the phone does not open the page:",
    "  1. Network. The phone and this computer must be on the same Wi-Fi, or this computer on the phone's hotspot. Guest, hotel and office Wi-Fi often keep devices apart: use the phone's hotspot there.",
    "  2. VPN. Pause the VPN on this computer and on the phone. On an iPhone, also turn off iCloud Private Relay for this network.",
    "  3. Firewall. Allow incoming connections for Axon (it runs as Python). On a Mac: System Settings > Network > Firewall > Options.",
    '  4. Warning. The phone does not know this computer\'s certificate. In Safari: Show Details, then "visit this website", then Visit Website. In Chrome: Advanced, then Proceed.',
    "  5. The link starts with https:// and holds this computer's address. After a change of network it is a new one: show the QR code again.",
    "  6. This computer must be awake with Axon open.",
    "  7. A phone on another network, or on mobile data, needs \"From any other network\", the second choice of the phone menu.",
)) + "\n"
_HOW = "Use a number from the list of paired phones, a name or an id."


ANYWHERE = """To use Axon from a phone on another network (mobile data, another Wi-Fi), both devices join your own private network with Tailscale:
  1. On this computer: open Tailscale (tailscale.com/download) and turn it on. It is off or not installed now.
  2. On the phone: install the Tailscale app, sign in with the same account and turn it on.
  3. Choose "From any other network" once more and scan the code.
Only your own devices can reach it; Axon is never put on the public internet."""


def run(running: Any, ensure: Callable[[], Any], arg: str) -> None:
    """*running* is this terminal's dashboard server when it is up; *ensure* starts it when it is not."""
    toks = (arg or "").split()
    word = toks[0].lower() if toks else ""
    try:
        ip = str(ipaddress.ip_address(word.strip("[]")))
    except ValueError:
        ip = None
    if word in ("stop", "off"):
        if running is not None and running.phone.stop():
            print("Phone access is off. Paired phones stay paired and can come back after the next /phone. '/phone revoke all' ends that.")
        else:
            print("Phone access was not on.")
    elif word in ("devices", "list", "ls"):
        _list(running, _store(running))
    elif word in ("allow", "deny"):
        _answer(running, " ".join(toks[1:]), word == "allow")
    elif word in ("revoke", "remove"):
        _revoke(running, " ".join(toks[1:]))
    elif word == "rename":
        _rename(running, toks[1:])
    elif word == "can":
        _can(running, toks[1:])
    elif word in ("anywhere", "away", "remote", "tailscale"):
        from axon.features.dash_phone import tailnet_address
        away = tailnet_address()
        if away is None:
            print(ANYWHERE)
        else:
            _pair(ensure(), away)
    elif word == "help":
        print(HELP)
    elif word and ip is None and word not in ("on", "start"):
        print(f"/phone has no '{word[:40]}'. It knows: anywhere, devices, allow, deny, rename, can, revoke, stop, help.")
    else:
        _pair(ensure(), ip)


def _store(running: Any) -> DeviceStore:
    """The paired phones are in a file, so they can be managed while no dashboard runs here."""
    if running is not None:
        return running.phone.store
    from axon.features.dashboard import SignIns
    return DeviceStore(SignIns())


def _when(ts: float) -> str:
    s = max(0.0, time.time() - ts)
    if s < 600:
        return "in the last minutes"
    if s < 86400:
        return f"{int(s // 3600)} h ago" if s >= 3600 else f"{int(s // 60)} min ago"
    return datetime.fromtimestamp(ts).strftime("%d %b %H:%M")


def _list(running: Any, store: DeviceStore) -> None:
    devs = store.all()
    online = set(running.conns.phones()) if running is not None else set()
    if running is not None and running.phone.active:
        print(f"\nPhone access is on: {running.phone.url}")
        if not running.phone.status()["here"]:
            print("This computer is not on that network now. Phone access follows it to the next one; then type /phone for the new link.")
        print(f"Certificate fingerprint (SHA-256): {running.phone.fingerprint}")
    else:
        print("\nPhone access is off here.")
    if not devs:
        print("No phone is paired.\n")
        return
    print("\nPaired phones:")
    for n, d in enumerate(devs, 1):
        seen = "connected now" if d.id in online else f"last seen {_when(d.last_seen)}"
        print(f"  {n}. {d.name}  ({d.id})  {seen}\n     may: {', '.join(d.caps)}")
    print("\n  " + "\n  ".join(f"{k}: {v}" for k, v in CAPS.items()))
    print("  Change one with /phone can <phone> -approve or +files; take a phone off with /phone revoke <phone>.\n")


def _find(store: DeviceStore, word: str) -> Device | None:
    d = store.find(word)
    if d is None:
        print((f"No single paired phone matches '{word[:40]}'. " if word else "Which phone? ") + _HOW)
    return d


def _revoke(running: Any, word: str) -> None:
    store = _store(running)
    if word.lower() == "all":
        n = running.phone.revoke_all() if running is not None else store.revoke_all()
        print(f"{n} phone{'' if n == 1 else 's'} signed out. Each has to pair again." if n else "No phone was paired.")
        return
    d = _find(store, word)
    if d is not None:
        (running.phone if running is not None else store).revoke(d.id)
        print(f"{d.name} is signed out and has to pair again.")


def _rename(running: Any, toks: list[str]) -> None:
    if len(toks) < 2:
        print("Usage: /phone rename <phone> <new name>. " + _HOW)
        return
    store = _store(running)
    d = _find(store, toks[0])
    if d is not None and (new := store.rename(d.id, " ".join(toks[1:]))) is not None:
        print(f"{d.name} is now called {new.name}.")


def _can(running: Any, toks: list[str]) -> None:
    changes = [(t[:1] != "-", t.lstrip("+-").lower()) for t in toks[1:]]
    if not changes or any(c not in CAPS for _, c in changes):
        print("Usage: /phone can <phone> [+|-]" + "|".join(CAPS) + ". " + _HOW)
        return
    store = _store(running)
    d = _find(store, toks[0])
    if d is None:
        return
    caps = set(d.caps)
    for on, cap in changes:
        (caps.add if on else caps.discard)(cap)
    new = store.set_caps(d.id, caps)
    if new is not None:
        print(f"{new.name} may now: {', '.join(new.caps)}.")
        if "control" in new.caps and "control" not in d.caps:
            print("  Full control means whoever holds that phone can run programs on this computer.")


def _answer(running: Any, digits: str, allow: bool) -> None:
    waiting = running.phone.pairing.waiting() if running is not None else []
    if not waiting:
        print("No phone is waiting for an answer.")
        return
    if not digits:
        print("Which one? Compare the digits with the phone first:")
        for w in waiting:
            print(f"  {_digits(w)}  {w.name}  from {w.peer}")
        print("  /phone allow <six digits>   or   /phone deny <six digits>")
        return
    done = running.phone.pairing.answer(digits, allow)
    if done is None:
        print("No waiting phone shows those digits, so nothing was allowed. If the phone shows other digits than this computer, choose deny.")
    else:
        print(f"{done.name} is allowed. It signs in by itself now." if allow else f"{done.name} was turned away.")


def _digits(w: Waiting) -> str:
    return f"{w.digits[:3]} {w.digits[3:]}"


def _pair(srv: Any, ip: str | None) -> None:
    if srv is None:
        return                                       # it said why it could not start
    try:
        srv.phone.start(ip)
    except OSError as e:
        print(f"Could not open phone access: {e}")
        return
    _show(srv.phone)
    from axon.commands.common import is_tty
    if is_tty():
        _wait(srv.phone)
    else:
        print("  When the phone shows six digits, let it in with /phone allow <six digits>.")


def _show(phone: Any) -> None:
    """Print a new code and link, and for which network they are."""
    from axon.features.dashboard import _unrecorded
    link = phone.pairing_url()
    net = phone.about
    with _unrecorded(sys.stdout, "The phone pairing code was shown here (it is not kept in this log)."):
        # The notes come first: under the code they would push its top out of a small window.
        print("\n  The code works once and expires in 10 minutes; type /phone again for a new one.")
        print("  The first time, the phone warns that it does not know this certificate: this computer made it. To be sure "
              "it is the right one, open the certificate's details in that warning and compare its SHA-256 fingerprint "
              "with this one, then go on:")
        print(f"  {phone.fingerprint}")
        print("  '/phone devices' lists paired phones. '/phone stop' turns phone access off. Does it not open? '/phone help'.")
        for note in net["notes"]:
            print(f"  {note}")
        if net["others"]:
            print("  Phone on another network of this computer? " + " or ".join(f"/phone {ip}" for ip in net["others"][:3]))
        use = "The phone needs Tailscale on, with the same account." if "Tailscale" in net["network"] else "Use a phone on it, or the phone that gives the hotspot."
        print(f"\n  This link is for {net['network']}. {use}")
        print("Scan this with your phone's camera, or open the link under it:")
        try:
            from axon.features.qr import qr_terminal
            print(qr_terminal(link))
        except Exception:
            pass                                     # the link below does the same
        print(f"  {link}")


def _esc_pressed(secs: float) -> bool:
    """Wait *secs* for Esc; other keys are not echoed."""
    from axon import platform as plat
    try:
        with plat.raw_terminal(isig=True):
            return plat.read_key(timeout=secs) == "esc"
    except EOFError:
        time.sleep(secs)
        return False


def _wait(phone: Any) -> None:
    """Stay until a phone asked and somebody here answered, the code ran out, or Esc / Ctrl+C."""
    from axon.ui.menus import confirm
    print("  Waiting for the phone. Esc goes back; then /phone allow <six digits>.")
    end = time.monotonic() + CODE_TTL + 5
    before = {d.id for d in phone.store.all()}
    url, online = phone.url, set(phone.server.conns.phones())
    try:
        while time.monotonic() < end and phone.active:
            for d in phone.store.all():
                if d.id in before and d.id in set(phone.server.conns.phones()) - online:
                    online.add(d.id)
                    print(f"  {d.name} is paired already and is connected now.")
            if phone.url != url:
                print("\n  This computer is on another network now, so here is a new code.")
                _show(phone)
                url, end = phone.url, time.monotonic() + CODE_TTL + 5
            waiting = phone.pairing.waiting()
            if not waiting:
                if not phone.pairing.code:
                    break                            # used up and answered elsewhere, for example in the web page
                if _esc_pressed(0.3):
                    raise KeyboardInterrupt
                continue
            w = waiting[0]
            print(f"\n  {w.name} at {w.peer} wants to pair. Its screen shows: {_digits(w)}")
            yes = confirm(f"Allow {w.name}? Only if the phone in your hand shows {_digits(w)}")
            if phone.pairing.answer(w.id, yes) is None:
                print("  That phone stopped waiting. Type /phone for a new code.")
                return
            print(f"  {w.name} is allowed. It signs in by itself now.\n" if yes else f"  {w.name} was turned away.\n")
            return
    except KeyboardInterrupt:
        print("\n  Back to the prompt. Phone access stays on.\n")
        return
    if {d.id for d in phone.store.all()} - before:
        print("  The phone is paired.\n")
    elif phone.active:
        print("  No phone is waiting now. Type /phone for a new code.\n")


__all__ = ["run"]
