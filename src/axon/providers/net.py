"""The connections model requests go over: they must survive a laptop that sleeps and a network that changes.

* An address that does not answer (a home router's broken IPv6, IPv4 on an IPv6-only hotspot) delays a connection by a
  quarter of a second, not by the whole connect timeout: the next address is tried beside it (Happy Eyeballs, RFC 8305).
* A connection that died silently (sleep, another Wi-Fi) is noticed within about half a minute, not at the 10-minute read timeout.
* A model on this computer is never asked through a proxy.
"""
from __future__ import annotations

import errno
import os
import selectors
import socket
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

from axon.providers.transport import host_of

NEXT_ADDRESS_S = 0.25
KEEP_S = 20.0             # a kept connection that was idle for longer is not trusted
_IDLE_S, _PROBE_S, _PROBES = 15, 5, 4
_STARTED = (0, errno.EINPROGRESS, errno.EWOULDBLOCK, getattr(errno, "WSAEWOULDBLOCK", errno.EWOULDBLOCK))


def is_loopback(url: str) -> bool:
    host = host_of(url)
    return host in ("localhost", "::1", "0.0.0.0") or host.startswith("127.") or host.endswith(".localhost")


def _interleave(found: list[Any]) -> list[Any]:
    """Addresses in the resolver's order, the two families taking turns."""
    first = [a for a in found if a[0] == found[0][0]]
    other = [a for a in found if a[0] != found[0][0]]
    out = []
    for i in range(max(len(first), len(other))):
        out += first[i:i + 1] + other[i:i + 1]
    return out


def dial(host: str, port: int, timeout: float | None = None, source: Any = None) -> socket.socket:
    """``socket.create_connection`` that tries the next address while an earlier one is still silent."""
    todo = _interleave(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
    end = None if timeout is None else time.monotonic() + timeout
    failed: OSError | None = None
    with selectors.DefaultSelector() as waiting:
        try:
            while todo or waiting.get_map():
                if todo:
                    family, kind, proto, _name, address = todo.pop(0)
                    sock = socket.socket(family, kind, proto)
                    try:
                        sock.setblocking(False)
                        if source:
                            sock.bind(source)
                        code = sock.connect_ex(address)
                        if code not in _STARTED:
                            raise OSError(code, f"{os.strerror(code)} ({address[0]})")
                        waiting.register(sock, selectors.EVENT_WRITE, address[0])
                    except OSError as e:
                        failed = e
                        sock.close()
                        continue
                left = None if end is None else end - time.monotonic()
                if left is not None and left <= 0:
                    raise socket.timeout("timed out")
                pause = left if not todo else NEXT_ADDRESS_S if left is None else min(NEXT_ADDRESS_S, left)
                for key, _events in waiting.select(pause):
                    sock = key.fileobj
                    waiting.unregister(sock)
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if code == 0:
                        sock.settimeout(timeout)
                        return sock
                    failed = OSError(code, f"{os.strerror(code)} ({key.data})")
                    sock.close()
        finally:
            for key in list(waiting.get_map().values()):
                key.fileobj.close()
    raise failed or OSError(f"no address found for {host}")


def notice_dead_peer(sock: socket.socket) -> None:
    """Let the system ask a quiet peer whether it is still there. A model that thinks for minutes answers; a dead link does not."""
    tcp = socket.IPPROTO_TCP
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", 0x10 if sys.platform == "darwin" else None)
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), (tcp, idle, _IDLE_S), (tcp, getattr(socket, "TCP_KEEPINTVL", None), _PROBE_S),
               (tcp, getattr(socket, "TCP_KEEPCNT", None), _PROBES)]
    if sys.platform == "darwin":
        options.append((tcp, 0x80, _IDLE_S + _PROBE_S * _PROBES))                       # TCP_RXT_CONNDROPTIME: unanswered data
    elif hasattr(socket, "TCP_USER_TIMEOUT"):
        options.append((tcp, socket.TCP_USER_TIMEOUT, (_IDLE_S + _PROBE_S * _PROBES) * 1000))
    for level, name, value in options:
        if name is not None:
            try:
                sock.setsockopt(level, name, value)
            except OSError:
                pass


def tune(client: Any, local: bool = False) -> Any:
    """Make every connection *client* (httpx, or the httpx2 of the Anthropic SDK) opens use :func:`dial`. A library whose
    insides look different keeps its own way of connecting. *local*: forget the proxies of the environment."""
    if local and getattr(client, "_mounts", None):
        client._mounts = {}
    transports = [getattr(client, "_transport", None), *list((getattr(client, "_mounts", None) or {}).values())]
    for transport in transports:
        pool = getattr(transport, "_pool", None)
        backend = getattr(pool, "_network_backend", None)
        names = getattr(getattr(type(backend), "connect_tcp", None), "__globals__", {})        # of httpcore's own module
        if type(backend).__name__ == "SyncBackend" and all(n in names for n in ("SyncStream", "map_exceptions", "ConnectTimeout", "ConnectError")):
            pool._network_backend = _backend(type(backend), SimpleNamespace(**names))
    return client


def _backend(base: type, lib: Any) -> Any:
    class Stream(lib.SyncStream):  # type: ignore[name-defined, misc]
        hurry: float | None = None       # the longest a read may take while it only waits for the end of an answer

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return super().read(max_bytes, self.hurry or timeout)

        def start_tls(self, *args: Any, **kw: Any) -> Any:
            stream = super().start_tls(*args, **kw)
            return Stream(stream._sock) if type(stream) is lib.SyncStream else stream

    class Backend(base):  # type: ignore[misc, valid-type]
        def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                        socket_options: Any = None) -> Any:
            with lib.map_exceptions({socket.timeout: lib.ConnectTimeout, OSError: lib.ConnectError}):
                sock = dial(host, port, timeout, (local_address, 0) if local_address else None)
                for option in socket_options or ():
                    sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                notice_dead_peer(sock)
            return Stream(sock)
    return Backend()


def finish(resp: Any, chunks: Any) -> None:
    """Read the few bytes after the last event of a streamed answer, so its connection can carry the next request. A
    server that keeps the stream open loses the connection instead, after a moment."""
    stream = getattr(resp, "extensions", {}).get("network_stream")
    if not hasattr(stream, "hurry"):
        return
    stream.hurry = 0.2
    try:
        for n, _ in enumerate(chunks):
            if n > 3:
                break
    except Exception:
        pass
    finally:
        stream.hurry = None


_shared: dict[bool, Any] = {}
_shared_lock = threading.Lock()
_last_use = 0.0


def shared_client(httpx: Any, url: str) -> Any:
    """The process-wide client for requests to *url*: consecutive model calls keep their connection, and the certificates
    are loaded once. Connections idle by the wall clock are dropped first: the steady clock stands still while a Mac sleeps."""
    global _last_use
    local = is_loopback(url)
    with _shared_lock:
        client = _shared.get(local)
        if client is None:
            client = _shared[local] = tune(httpx.Client(limits=httpx.Limits(keepalive_expiry=KEEP_S)), local)
        now = time.time()
        if not 0 <= now - _last_use <= KEEP_S:
            drop_idle(client)
        _last_use = now
    return client


def drop_idle(client: Any) -> None:
    """Close the kept connections of *client* nobody uses right now (another thread's answer goes on)."""
    for transport in [getattr(client, "_transport", None), *list((getattr(client, "_mounts", None) or {}).values())]:
        pool = getattr(transport, "_pool", None)
        try:
            for connection in list(getattr(pool, "connections", None) or []):
                if connection.is_idle():
                    connection.close()
        except Exception:
            pass
