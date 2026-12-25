"""
Optional at-rest encryption of saved chat text (AXON_SESSION_PASSPHRASE). Standard library only.

Format v2, one line: ``ENC:v2:<name>:<prev>:<base64(salt + nonce + ciphertext + tag)>``
- key: scrypt over the passphrase and a salt kept in ``AXON_HOME/encryption.salt`` (each line carries it too);
- SHAKE-256 keystream under a random nonce, then HMAC-SHA256 over the name, prev, salt, nonce and ciphertext;
- in a transcript, ``name`` is the chat the record belongs to and ``prev`` a digest of the line before it, so a record that
  was deleted, moved, repeated or copied from another chat is noticed. Records removed from the very end are not.
  "Seen earlier" rather than "directly before": two processes may add a label to one chat at the same moment.

The older ``ENC:v1:`` lines are still read.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import logging
import os
import re
from collections.abc import Iterator
from pathlib import Path

from axon.errors import AxonError

ENV = "AXON_SESSION_PASSPHRASE"


class PassphraseError(AxonError):
    """Saved text is encrypted and the passphrase is missing or does not open it."""


def passphrase() -> str:
    return os.environ.get(ENV, "")


@functools.lru_cache(maxsize=64)
def _keys(secret: str, salt: bytes) -> tuple[bytes, bytes]:
    d = hashlib.scrypt(secret.encode("utf-8"), salt=salt, n=2 ** 15, r=8, p=1, maxmem=2 ** 26, dklen=64)
    return d[:32], d[32:]


@functools.lru_cache(maxsize=8)
def _salt_of(path: Path) -> bytes:
    from axon import storage
    storage.make_dirs(path.parent)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(os.urandom(16))
    except FileExistsError:
        pass
    salt = path.read_bytes()
    return salt if len(salt) == 16 else os.urandom(16)        # a damaged file costs speed only: every line has its salt


def _xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    stream = hashlib.shake_256(key + nonce).digest(len(data))
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big")


def encrypt_session_record(data: str, secret: str, name: str = "", prev: str = "") -> str:
    if not secret or not data:
        return data
    from axon import storage
    salt, nonce = _salt_of(storage.axon_home() / "encryption.salt"), os.urandom(16)
    enc_key, mac_key = _keys(secret, salt)
    head = f"ENC:v2:{name.replace(':', '_')}:{prev}:"
    body = salt + nonce + _xor(enc_key, nonce, data.encode("utf-8", "surrogatepass"))
    tag = hmac.new(mac_key, head.encode("utf-8") + body, hashlib.sha256).digest()
    return head + base64.b64encode(body + tag).decode("ascii")


def _open_v1(payload: bytes, secret: str) -> str | None:
    d = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), payload[:16], 100_000, 64)
    salt, nonce, ct, tag = payload[:16], payload[16:32], payload[32:-32], payload[-32:]
    if not hmac.compare_digest(tag, hmac.new(d[32:], salt + nonce + ct, hashlib.sha256).digest()):
        return None
    stream = bytearray()
    for counter in range((len(ct) + 31) // 32):
        stream += hmac.new(d[:32], nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
    return bytes(a ^ b for a, b in zip(ct, stream)).decode("utf-8")


def open_record(line: str, secret: str | None = None) -> str | None:
    """The plain text of an ``ENC:`` line, or None when this passphrase does not open it (or the line is damaged)."""
    secret = passphrase() if secret is None else secret
    if not secret:
        return None
    try:
        head, _, b64 = line.rpartition(":")
        payload = base64.b64decode(b64, validate=True)
        if len(payload) < 64:
            return None
        if head == "ENC:v1":
            return _open_v1(payload, secret)
        if not head.startswith("ENC:v2:"):
            return None
        enc_key, mac_key = _keys(secret, payload[:16])
        tag = hmac.new(mac_key, (head + ":").encode("utf-8") + payload[:-32], hashlib.sha256).digest()
        if not hmac.compare_digest(tag, payload[-32:]):
            return None
        return _xor(enc_key, payload[16:32], payload[32:-32]).decode("utf-8", "surrogatepass")
    except (ValueError, UnicodeError):
        return None


def seal(text: str) -> str:
    """One stored value or line: encrypted when a passphrase is set, unchanged when not."""
    return encrypt_session_record(text, passphrase())


def unseal(text: str) -> str | None:
    """What :func:`seal` was given. Text that was never encrypted comes back as it is; None means it cannot be opened."""
    return open_record(text) if text.startswith("ENC:v") else text


def plain_value(value: object) -> object:
    """For a database row: an encrypted string is opened; one that cannot be opened stays as it is stored."""
    if isinstance(value, str) and value.startswith("ENC:v"):
        opened = open_record(value)
        return value if opened is None else opened
    return value


# ── transcripts ──
def record_name(path: str | Path) -> str:
    """The chat (or subagent run) a transcript belongs to, the same in every layout."""
    p = Path(path)
    if p.parent.name == "subagents":
        return f"{p.parent.parent.name}_sub_{p.stem}"
    name = p.parent.name if p.name == "session.jsonl" else p.stem
    return re.sub(r"_legacy\d*$", "", name).replace(":", "_")


def _digest(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8", "replace")).hexdigest()[:24]


def _last_line(path: Path) -> str:
    parts: list[bytes] = []                   # from the end of the file backwards; one record can be many megabytes
    try:
        with open(path, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            while pos > 0:
                step = min(65_536, pos)
                pos -= step
                f.seek(pos)
                chunk = f.read(step)
                if not parts and not (chunk := chunk.rstrip()):
                    continue
                head, newline, tail = chunk.rpartition(b"\n")
                parts.append(tail)
                if newline:
                    break
    except OSError:
        return ""
    return b"".join(reversed(parts)).decode("utf-8", "replace").strip()


_plain_to: dict[str, tuple[int, int]] = {}    # transcript -> (inode, bytes from its start that hold no encrypted record)


def _all_plain(path: Path) -> bool:
    """No record of this transcript is encrypted. What was looked at once is not read again: this runs at every append."""
    try:
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            inode, done = _plain_to.get(str(path), (0, 0))
            if inode == st.st_ino and done <= st.st_size:
                f.seek(done)
            else:
                done = 0
            for raw in f:
                if raw.lstrip().startswith(b"ENC:"):
                    return False
                if raw.endswith(b"\n"):       # a line still being written is looked at again
                    done += len(raw)
            _plain_to[str(path)] = (st.st_ino, done)
    except OSError:
        pass                                  # not there: nothing is encrypted
    return True


def _lines(path: Path) -> Iterator[str]:
    try:
        f = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with f:
        for raw in f:
            if line := raw.strip():
                yield line


def require_passphrase(path: Path, secret: str | None = None) -> None:
    """Raise PassphraseError when *path* holds encrypted records and none of them opens."""
    if _all_plain(path):
        return
    secret = passphrase() if secret is None else secret
    last = _last_line(path)
    if last.startswith("ENC:") and open_record(last, secret) is not None:
        return
    encrypted = False
    for line in _lines(path):
        if line.startswith("ENC:"):
            encrypted = True
            if not secret:
                break
            if open_record(line, secret) is not None:
                return
    if encrypted:
        raise PassphraseError(f"This chat is encrypted and {ENV} is wrong. Nothing was changed." if secret else
                              f"This chat is encrypted. Set {ENV} to open it. Nothing was changed.")


def transcript_line(path: Path, text: str) -> str:
    """The line to append to the transcript *path*. Refuses to add to a chat that this passphrase does not open."""
    require_passphrase(path)
    if not passphrase():
        return text
    last = _last_line(path)
    return encrypt_session_record(text, passphrase(), record_name(path), _digest(last) if last else "")


def read_lines(path: Path, secret: str | None = None) -> Iterator[str]:
    """The plain text of each record of a transcript. What was tampered with is reported, and left in the file."""
    if _all_plain(path):
        yield from _lines(path)
        return
    secret = passphrase() if secret is None else secret
    name = record_name(path)
    # a chat whose first v2 record says nothing came before it was encrypted from its first line: no plain line belongs in it
    first = next((ln for ln in _lines(path) if ln.startswith("ENC:v2:")), "")
    sealed = first.split(":")[3:4] == [""]
    seen: set[str] = set()
    v2 = False
    problems: dict[str, int] = {}

    def note(what: str) -> None:
        problems[what] = problems.get(what, 0) + 1

    for i, line in enumerate(_lines(path)):
        digest = _digest(line)
        repeated, before = digest in seen, len(seen)
        if line.startswith("ENC:"):
            text = open_record(line, secret)
            if text is None:
                if secret:
                    note("could not be read (damaged, changed or another passphrase)")
            elif line.startswith("ENC:v2:"):
                _, _, owner, prev, _ = line.split(":", 4)
                if owner != name:
                    note("belongs to another chat and was left out")
                    text = None
                elif repeated:
                    note("is a repeat and was left out")
                    text = None
                elif (prev not in seen) if prev else before > 0:
                    note("is out of order, or one before it was removed")
                v2 = True
            elif v2:
                note("is in the old format among newer records")
        elif secret and (v2 or sealed):
            note("is not encrypted and was left out")
            text = None
        else:
            text = line
        seen.add(digest)
        if text is not None:
            yield text
    if problems:
        from axon import notices
        said = "; ".join(f"{n} record(s): {what}" for what, n in problems.items())
        logging.getLogger("axon").warning("transcript %s: %s", path, said)
        notices.post(f"Chat {name} was changed outside Axon. {said}.")


def rebind(source: Path, target: Path) -> None:
    """Copy a transcript to another chat. Encrypted records are written again under the new name."""
    out: list[str] = []
    changed = False
    for line in _lines(source):
        if line.startswith("ENC:") and (text := open_record(line)) is not None:
            line = encrypt_session_record(text, passphrase(), record_name(target), _digest(out[-1]) if out else "")
            changed = True
        out.append(line)
    if not changed:
        import shutil
        shutil.copyfile(source, target)
        return
    from axon.storage import private_opener
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", opener=private_opener) as f:
        f.write("".join(ln + "\n" for ln in out))
    os.replace(tmp, target)


def decrypt_session_record(record_str: str, secret: str) -> str:
    """The plain text of one record; an unencrypted one is returned as it is. Raises PassphraseError."""
    if not record_str.startswith("ENC:"):
        return record_str
    text = open_record(record_str, secret)
    if text is None:
        raise PassphraseError("The record could not be decrypted: wrong passphrase, or the data is damaged.")
    return text
