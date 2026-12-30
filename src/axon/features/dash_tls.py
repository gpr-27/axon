"""The certificate of the phone listener: a self-signed one, made on this computer, for this computer's own address.

Phone access is HTTPS or nothing. The key and the certificate are made with the system's ``openssl``, started by its full
path (never looked up through PATH), or with the ``cryptography`` package when that happens to be installed. With
neither, :class:`TLSUnavailable` says so and phone access stays off; there is no fallback to HTTP.

Both live in one file, ``AXON_HOME/state/phone-tls.pem`` (0600), written in one step, so two dashboards that start together
never end up with one's key and the other's certificate. Its first line says what the certificate is for. Nothing
here prints or logs the key.

Nobody vouches for a self-signed certificate, so a phone warns the first time. What it can be checked by is its
SHA-256 fingerprint, which the computer shows (:func:`fingerprint`).
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LIFETIME_DAYS = 397                      # iOS and Safari refuse server certificates that are valid for more than 398 days
RENEW_BEFORE_S = 30 * 86400.0
MAX_NAMES = 5                            # the addresses used last (home, office): going back to one is not a new certificate
_OPENSSL = ("/usr/bin/openssl", "/bin/openssl", "/usr/local/bin/openssl", "/usr/sbin/openssl")
_HEAD = "axon-phone-certificate "
_lock = threading.Lock()


class TLSUnavailable(OSError):
    """No way to make a certificate here. The message is for the person."""


@dataclass
class Certificate:
    path: Path
    sha256: str                          # of the certificate itself (DER), in lower-case hex
    names: list[str] = field(default_factory=list)
    not_after: float = 0.0

    @property
    def fingerprint(self) -> str:
        """The way phones and browsers write it: pairs of capital hex digits with colons."""
        s = self.sha256.upper()
        return ":".join(s[i:i + 2] for i in range(0, len(s), 2))


def cert_path() -> Path:
    from axon import storage
    return storage.state_path("phone-tls.pem")


def openssl_path() -> str:
    """The system's openssl, or "". On macOS only Apple's own; a copy from a package manager could be anyone's."""
    import sys
    for p in _OPENSSL[:1] if sys.platform == "darwin" else _OPENSSL:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def _der_sha256(pem: str) -> str:
    start = pem.index("-----BEGIN CERTIFICATE-----")
    end = pem.index("-----END CERTIFICATE-----") + len("-----END CERTIFICATE-----")
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem[start:end])).hexdigest()


def load(path: Path | None = None) -> Certificate | None:
    """The stored certificate, or None when there is none, it is damaged, or it could be read by other users."""
    path = path or cert_path()
    try:
        if os.name != "nt" and path.stat().st_mode & 0o077:
            return None                  # somebody else may have the key: a new one is made
        text = path.read_text(encoding="ascii")
        head = text.split("\n", 1)[0]
        if not head.startswith(_HEAD):
            return None
        meta = json.loads(head[len(_HEAD):])
        cert = Certificate(path, _der_sha256(text), [str(n) for n in meta["names"]], float(meta["not_after"]))
        _context(path)                   # the key and the certificate belong together
        return cert
    except (OSError, ValueError, KeyError, TypeError):      # ssl.SSLError is an OSError
        return None


def ensure(ip: str) -> Certificate:
    """The certificate for *ip*: the stored one while it names that address and has a month left, else a new one."""
    ip = str(ipaddress.ip_address(ip))   # goes into openssl's configuration: an address and nothing else
    with _lock:
        cur = load()
        if cur is not None and ip in cur.names and cur.not_after - time.time() > RENEW_BEFORE_S:
            return cur
        names = [ip, *[n for n in (cur.names if cur else []) if n != ip]][:MAX_NAMES]
        not_after = time.time() + LIFETIME_DAYS * 86400
        key, cert = _create(names)
        path = cert_path()
        text = _HEAD + json.dumps({"names": names, "not_after": int(not_after)}) + "\n" + key.strip() + "\n" + cert.strip() + "\n"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".phone-tls.pem.", dir=str(path.parent))       # mkstemp makes it 0600
            try:
                with os.fdopen(fd, "w", encoding="ascii") as f:
                    f.write(text)
                os.replace(tmp, path)
            except BaseException:
                os.unlink(tmp)
                raise
        except OSError as e:
            raise TLSUnavailable(f"The certificate for phone access could not be saved ({e.strerror or type(e).__name__}).") from None
        made = load(path)
        if made is None:
            raise TLSUnavailable("The certificate for phone access could not be made, so phone access stays off.")
        return made


def _create(names: list[str]) -> tuple[str, str]:
    """(key, certificate) as PEM text."""
    tool = openssl_path()
    if tool:
        made = _with_openssl(tool, names)
        if made is not None:
            return made
    made = _with_cryptography(names)
    if made is not None:
        return made
    raise TLSUnavailable("Phone access needs an encrypted connection, and this computer has no working openssl to make the certificate with. "
                         "Install OpenSSL from your system's packages, then try again. Phone access stays off until then.")


def _with_openssl(tool: str, names: list[str]) -> tuple[str, str] | None:
    from axon import childenv
    folder = Path(tempfile.mkdtemp(prefix="axon-cert-"))        # 0700: the key is never readable by others, not even here
    try:
        conf, key, cert = folder / "req.cnf", folder / "key.pem", folder / "cert.pem"
        conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n[dn]\nCN=Axon on this computer\n[ext]\n"
                        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                        "subjectAltName=" + ",".join(f"IP:{n}" for n in names) + "\n", encoding="ascii")
        env = {k: v for k, v in childenv.without_axon_secrets().items() if not k.upper().startswith("OPENSSL")}
        done = subprocess.run([tool, "req", "-x509", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                               "-pkeyopt", "ec_param_enc:named_curve", "-nodes", "-sha256", "-days", str(LIFETIME_DAYS),
                               "-set_serial", str(secrets.randbits(120) | 1), "-config", str(conf), "-keyout", str(key), "-out", str(cert)],
                              capture_output=True, timeout=30, stdin=subprocess.DEVNULL, env=env, cwd=str(folder))
        if done.returncode != 0:
            return None
        return key.read_text(encoding="ascii"), cert.read_text(encoding="ascii")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None                      # the caller tries the other way, then says that neither worked
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _with_cryptography(names: list[str]) -> tuple[str, str] | None:
    try:
        import datetime
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError:
        return None
    key = ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Axon on this computer")])
    now = datetime.datetime.now(datetime.timezone.utc)
    no = dict.fromkeys(("content_commitment", "key_encipherment", "data_encipherment", "key_agreement", "key_cert_sign", "crl_sign",
                        "encipher_only", "decipher_only"), False)
    cert = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=LIFETIME_DAYS))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, **no), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(n)) for n in names]), critical=False)
            .sign(key, hashes.SHA256()))
    return (key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
            cert.public_bytes(serialization.Encoding.PEM).decode())


def _context(path: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_cert_chain(str(path), password=lambda: b"")       # an encrypted key fails here instead of asking in the terminal
    return ctx


def server_context(cert: Certificate) -> Any:
    return _context(cert.path)
