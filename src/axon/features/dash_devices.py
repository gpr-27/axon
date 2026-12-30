"""Paired phones: one record and one secret per device, and the steps that make one.

``AXON_HOME/state/phone-devices.json`` (0600) holds, for every phone: its id, name, the SHA-256 of its secret, what it may do,
when it was paired and when it was last seen. The secret itself exists only on the phone, in a cookie. Every check
reads the file again when it changed, so a phone revoked in one Axon is out in all of them.

:class:`Pairing` keeps the one-time code of a link and the phones that wait for an answer, in memory only:

  1. the computer makes a code (10 minutes, one use);
  2. the phone sends it with a name for itself, which uses the code up, and gets six digits and a private ticket;
  3. the computer shows the same digits and the name, and a person there presses Allow or Deny;
  4. the phone, asking with its ticket, gets its credential, once.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterator

IDLE_S = 7 * 86400.0                     # phones that did not use the page for this long have to pair again
SEEN_EVERY_S = 300.0                     # "last seen" is written at most this often
MAX_DEVICES = 50

CAPS: dict[str, str] = {                 # capability -> what it means, for the person who gives it
    "read": "See this project's chats, files and usage",
    "chat": "Send messages and stop work",
    "approve": "Answer waiting permission requests and questions",
    "files": "Save files and undo changes in the project",
    "control": "Full control: settings, any command, terminals and programs on this computer",
}
DEFAULT_CAPS = ("read", "chat", "approve")


def clean_name(raw: Any) -> str:
    """A device name that is safe to print in a terminal and a page: one line, no control or direction characters."""
    s = unicodedata.normalize("NFC", str(raw or ""))[:200]
    s = "".join(c if unicodedata.category(c)[0] not in "CZ" else " " for c in s)
    return " ".join(s.split())[:40].strip() or "Phone"


def clean_caps(raw: Any) -> list[str]:
    """The known capabilities in *raw*; every paired phone can read."""
    asked = {str(c) for c in raw} if isinstance(raw, (list, tuple, set)) else set()
    return [c for c in CAPS if c == "read" or c in asked]


@dataclass
class Device:
    id: str
    name: str
    hash: str
    caps: list[str]
    created: float
    last_seen: float
    signin: str = ""                     # which sign-in key it was paired under: a new key ends it too

    def view(self) -> dict[str, Any]:
        """What the page may know: everything but the hash."""
        return {"id": self.id, "name": self.name, "caps": list(self.caps), "created": self.created, "last_seen": self.last_seen}


def _sha(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "replace")).hexdigest()


class DeviceStore:
    def __init__(self, signins: Any) -> None:
        from axon import storage
        self.path = storage.state_path("phone-devices.json")
        self.signins = signins
        self.lock = threading.RLock()
        self._devices: dict[str, Device] = {}
        self._stamp: Any = None
        self._read = False

    # ── the file ──
    def stamp(self) -> Any:
        try:
            st = self.path.stat()
            return st.st_mtime_ns, st.st_ino, st.st_size
        except OSError:
            return None

    def _load(self) -> dict[str, Device]:
        """The records as they are now. A missing or damaged file means no phone is paired."""
        with self.lock:
            now = self.stamp()
            if self._read and now == self._stamp:
                return self._devices
            out: dict[str, Device] = {}
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                for r in data["devices"] if data.get("v") == 1 else []:
                    d = Device(str(r["id"]), clean_name(r["name"]), str(r["hash"]), clean_caps(r["caps"]), float(r["created"]),
                               float(r["last_seen"]), str(r.get("signin") or ""))
                    if re.fullmatch(r"[0-9a-f]{12}", d.id) and re.fullmatch(r"[0-9a-f]{64}", d.hash):
                        out[d.id] = d
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                out = {}
            self._devices, self._stamp, self._read = out, now, True
            return out

    @contextlib.contextmanager
    def _changing(self) -> Iterator[dict[str, Device]]:
        """Read, change and write the records as one step, also against another Axon that does the same."""
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except ImportError:                        # Windows: the write below is still one step
                    pass
                self._read = False
                devices = dict(self._load())
                yield devices
                tmpfd, tmp = tempfile.mkstemp(prefix=".phone-devices.json.", dir=str(self.path.parent))      # mkstemp makes it 0600
                try:
                    with os.fdopen(tmpfd, "w", encoding="utf-8") as f:
                        json.dump({"v": 1, "devices": [d.__dict__ for d in devices.values()]}, f, indent=1)
                    os.replace(tmp, self.path)
                except BaseException:
                    os.unlink(tmp)
                    raise
                self._devices, self._stamp, self._read = devices, self.stamp(), True
            finally:
                os.close(fd)

    def _signin(self) -> str:
        return hashlib.sha256(b"phones|" + self.signins.key().encode()).hexdigest()[:16]

    def _live(self, d: Device | None) -> bool:
        return d is not None and d.signin == self._signin() and time.time() - d.last_seen <= IDLE_S

    # ── reading ──
    def all(self) -> list[Device]:
        with self.lock:
            return sorted((d for d in self._load().values() if self._live(d)), key=lambda d: d.created)

    def get(self, did: str) -> Device | None:
        with self.lock:
            d = self._load().get(did)
            return d if self._live(d) else None

    def find(self, word: str) -> Device | None:
        """The one device a person means by its id, the start of it, its number in the list or its name."""
        devs, w = self.all(), word.strip().lower()
        if w.isdigit() and 1 <= int(w) <= len(devs) and len(w) < 4:
            return devs[int(w) - 1]
        hits = [d for d in devs if w and (d.id.startswith(w) or d.name.lower() == w)]
        return hits[0] if len(hits) == 1 else None

    def check(self, value: str) -> Device | None:
        """The device a cookie value belongs to. The secret is compared in constant time."""
        did, _, secret = value.partition(".")
        with self.lock:
            d = self._load().get(did)
            ok = hmac.compare_digest(_sha(secret), d.hash if d is not None else "0" * 64)
            if not ok or not self._live(d):
                return None
        assert d is not None
        if time.time() - d.last_seen > SEEN_EVERY_S:
            with contextlib.suppress(OSError):             # a full or read-only disk: the phone goes on, "last seen" stays old
                with self._changing() as devices:
                    if d.id in devices:                    # not revoked meanwhile
                        devices[d.id].last_seen = time.time()
                    else:
                        return None
        return d

    # ── changing ──
    def add(self, name: str, caps: Any = DEFAULT_CAPS) -> tuple[Device, str]:
        """A new device and its secret, which is kept nowhere here."""
        secret, now = secrets.token_urlsafe(32), time.time()
        d = Device(secrets.token_hex(6), clean_name(name), _sha(secret), clean_caps(caps), now, now, self._signin())
        with self._changing() as devices:
            for old in [x.id for x in devices.values() if not self._live(x)]:
                del devices[old]
            while len(devices) >= MAX_DEVICES:             # the one that was away longest makes room
                del devices[min(devices.values(), key=lambda x: x.last_seen).id]
            taken = {x.name for x in devices.values()}
            n, base = 2, d.name
            while d.name in taken:
                d.name, n = f"{base[:36]} {n}", n + 1
            devices[d.id] = d
        return d, secret

    def rename(self, did: str, name: str) -> Device | None:
        return self._edit(did, name=clean_name(name))

    def set_caps(self, did: str, caps: Any) -> Device | None:
        return self._edit(did, caps=clean_caps(caps))

    def _edit(self, did: str, **values: Any) -> Device | None:
        if self.get(did) is None:
            return None
        with self._changing() as devices:
            d = devices.get(did)
            if d is not None:
                devices[did] = d = Device(**{**d.__dict__, **values})
        return d

    def revoke(self, did: str) -> bool:
        if did not in self._load():
            return False
        with self._changing() as devices:
            return devices.pop(did, None) is not None

    def revoke_all(self) -> int:
        n = len(self.all())
        if self.path.exists():
            with self._changing() as devices:
                devices.clear()
        return n


# ─── pairing ────────────────────────────────────────────────────────────────

CODE_TTL = 600.0
CODE_CHARS = "ABCDEFGHJKMNPQRSTVWXYZ23456789"        # no I, L, O, U, 0, 1: it can be typed from the screen
CODE_LEN = 10
ANSWER_TTL = 180.0                       # how long the computer has to answer, and the phone to pick the answer up
PEER_TRIES = 5                           # wrong codes from one address in CODE_TTL
CODE_TRIES = 20                          # wrong codes from everyone together: then the code is dead
MAX_WAITING = 3

NO_CODE = "This code is not right, was already used or has expired. Check it, or make a new one on the computer: type /phone in Axon, or More > Open on your phone in its web page."
TOO_MANY = "Too many wrong codes. Wait ten minutes, or make a new code on the computer, then try again."


class PairError(Exception):
    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Waiting:
    id: str
    ticket: str
    digits: str
    name: str
    peer: str
    until: float
    state: str = "waiting"               # waiting | allowed | denied

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "digits": self.digits, "name": self.name, "address": self.peer, "expires_in": max(0, int(self.until - time.monotonic()))}


class Pairing:
    def __init__(self, store: DeviceStore) -> None:
        self.store = store
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self._code, self._code_until, self._code_wrong = "", 0.0, 0
        self._wrong: dict[str, list[float]] = {}
        self._waiting: dict[str, Waiting] = {}

    @property
    def code(self) -> str:
        return self._code if time.monotonic() < self._code_until else ""

    def new_code(self) -> str:
        """A fresh one-time code. The one before it stops working, and earlier wrong tries are forgiven."""
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(CODE_LEN))
        from axon.session.activity import add_secret
        add_secret(code)                 # masked wherever Axon writes text
        with self.lock:
            self._code, self._code_until, self._code_wrong = code, time.monotonic() + CODE_TTL, 0
            self._wrong.clear()
        return code

    def clear(self) -> None:
        with self.lock:
            self._code = ""
            self._waiting.clear()
            self.changed.notify_all()

    # ── the phone ──
    def begin(self, code: str, name: str, peer: str) -> Waiting:
        """The phone hands in the code. It is used up here, whatever the computer answers later."""
        given = re.sub(r"[\s\-]", "", str(code or ""))[:64].upper()
        now = time.monotonic()
        with self.lock:
            tries = self._wrong[peer] = [t for t in self._wrong.get(peer, []) if now - t < CODE_TTL]
            if len(tries) >= PEER_TRIES:
                raise PairError(TOO_MANY, 429)
            live = self.code
            if not hmac.compare_digest(given.encode(), (live or "-").encode()):
                tries.append(now)
                self._code_wrong += 1
                if self._code_wrong >= CODE_TRIES:
                    self._code = ""
                raise PairError(NO_CODE)
            self._sweep()
            if len(self._waiting) >= MAX_WAITING:
                raise PairError("Other phones are waiting for an answer on the computer. Answer them there first, then make a new code.", 429)
            self._code = ""
            taken = {w.digits for w in self._waiting.values()}
            digits = next(d for d in iter(lambda: f"{secrets.randbelow(10**6):06d}", None) if d not in taken)
            w = Waiting(secrets.token_hex(6), secrets.token_urlsafe(32), digits, clean_name(name), peer, now + ANSWER_TTL)
            self._waiting[w.id] = w
            self.changed.notify_all()
            return w

    def collect(self, ticket: str, peer: str) -> tuple[str, Device | None, str]:
        """(state, device, secret). The credential exists from the moment the waiting phone fetches it, and is given once."""
        with self.lock:
            self._sweep()
            w = next((x for x in self._waiting.values() if hmac.compare_digest(x.ticket.encode(), str(ticket or "").encode("utf-8", "replace"))), None)
            if w is None or w.peer != peer:
                return "expired", None, ""
            if w.state == "waiting":
                return "waiting", None, ""
            del self._waiting[w.id]
            if w.state != "allowed":
                return "denied", None, ""
            device, secret = self.store.add(w.name)
            return "allowed", device, secret

    # ── the computer ──
    def waiting(self) -> list[Waiting]:
        with self.lock:
            self._sweep()
            return [w for w in self._waiting.values() if w.state == "waiting"]

    def answer(self, which: str, allow: bool) -> Waiting | None:
        """Allow or deny the phone with this id or these six digits. None when it does not wait any more."""
        word = re.sub(r"\s", "", str(which or ""))
        with self.lock:
            w = next((x for x in self.waiting() if word and word in (x.id, x.digits)), None)
            if w is not None:
                w.state = "allowed" if allow else "denied"
                w.until = time.monotonic() + ANSWER_TTL
                self.changed.notify_all()
            return w

    def _sweep(self) -> None:
        now = time.monotonic()
        for k in [k for k, w in self._waiting.items() if w.until <= now]:
            del self._waiting[k]

