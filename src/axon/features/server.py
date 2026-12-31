"""
`axon serve`: a local HTTP API over the SDK (stdlib ``http.server``).

    axon serve [--port 8765] [--host 127.0.0.1] [--token-file FILE] [--workspace DIR] [--mode M]

Binds to loopback by default. Any other address needs ``--allow-remote``, and because this server speaks plain HTTP,
``--behind-tls-proxy`` with it. Every request sends ``Authorization: Bearer <token>``: the token comes from
AXON_SERVE_TOKEN, ``--token-file`` ("-" reads stdin), or is made at random and printed.

The start options are a ceiling: the "options" of a request can ask for the same or less, never for more
(:class:`axon.features.sdk.OptionLimits`). The provider key goes only to the address the owner configured, and it is
cut out of every reply.

Endpoints
  GET  /health                 liveness + version
  GET  /v1/sessions?limit=N    recent sessions of the served workspace
  GET  /v1/usage?days=N        per-call usage log (~/.axon/usage.jsonl) with totals
  POST /v1/query               {"prompt": str, "options": {...}, "stream": true}
                               stream=true  -> text/event-stream of SDK events (`event: <type>`)
                               stream=false -> JSON {"result": {...}, "events": [...]?}
                               409 when the session to resume is in use: retry later, or set the option
                               "fork_if_busy": true to continue in a copy (the result has its session_id)

A stream carries a comment line every KEEPALIVE_S seconds. When the client leaves, its turn is cancelled.
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import ipaddress
import json
import re
import secrets
import selectors
import socket
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from axon.local_server import LocalServer

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
MAX_BODY_BYTES = 4 * 1024 * 1024
KEEPALIVE_S = 10.0
KEEPALIVE = b": keepalive\n\n"          # an SSE comment: clients ignore it
WATCH_S = 0.25                         # how often a running query looks whether its client is still there
_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


def is_loopback(host: str) -> bool:
    h = (host or "").strip().strip("[]").lower()
    if h in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _host_header_name(value: str) -> str:
    value = (value or "").strip()
    if value.startswith("["):
        return value[1:value.find("]")] if "]" in value else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class AxonServer(LocalServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], token: str, defaults: Any = None, *,
                 allow_remote: bool = False, max_concurrent: int = 4, verbose: bool = False,
                 allow_models: list[str] | None = None, allow_workspaces: list[str | Path] | None = None,
                 allow_system_prompt: bool = False) -> None:
        from axon.features.sdk import AxonOptions, OptionLimits
        from axon.features import load_packages
        load_packages()
        self.token = token
        self.defaults = defaults if defaults is not None else AxonOptions()
        self.limits = OptionLimits(self.defaults, models=allow_models, workspaces=allow_workspaces, system_prompt=allow_system_prompt)
        self.allow_remote = allow_remote
        self.verbose = verbose
        self.slots = threading.BoundedSemaphore(max(1, int(max_concurrent)))
        self.started_at = time.time()
        self._running: set[str] = set()          # sessions with a query in progress (one process, so one lease)
        self._running_lock = threading.Lock()
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, _Handler)

    @property
    def url(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        host_s = f"[{host}]" if ":" in str(host) else str(host)
        return f"http://{host_s}:{port}"

    def claim(self, session_id: str) -> bool:
        """Reserve a session for one query. False when another query of this server is using it."""
        with self._running_lock:
            if session_id in self._running:
                return False
            self._running.add(session_id)
            return True

    def unclaim(self, session_id: str) -> None:
        with self._running_lock:
            self._running.discard(session_id)

    def workspace(self) -> Path:
        return self.limits.workspace


REDACTED = "[REDACTED]"
_NO_KEY = {"sdk-provider-instance"}        # stand-ins that Axon puts where a key would be; the other ones are short


class _KeyFilter:
    """Cuts the owner's keys out of what one request sends. The text of an answer comes in small pieces, so the start of a
    possible key at the end of a piece waits for the next one."""

    def __init__(self, settings: Any = None) -> None:
        import os
        from axon.childenv import is_axon_secret
        found = {v for k, v in os.environ.items() if is_axon_secret(k, v)}
        key = getattr(settings, "api_key", None)
        if key is not None:
            found.add(key.get_secret_value())
        self.keys = sorted((k for k in found if len(k) >= 12 and k not in _NO_KEY), key=len, reverse=True)
        self._held: dict[str, Any] | None = None

    def clean(self, obj: Any) -> Any:
        if isinstance(obj, str):
            for key in self.keys:
                obj = obj.replace(key, REDACTED)
            return obj
        if isinstance(obj, dict):
            return {self.clean(k): self.clean(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.clean(v) for v in obj]
        return obj

    def events(self, events: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        for ev in events:
            held, self._held = self._held, None
            if ev.get("type") in ("text_delta", "thinking_delta"):
                if held is not None and held["type"] == ev["type"]:
                    ev, held = {**ev, "text": held["text"] + ev["text"]}, None
                ev = self.clean(ev)
                text = ev["text"]
                wait = max((n for key in self.keys for n in range(min(len(key) - 1, len(text)), 0, -1) if text.endswith(key[:n])),
                           default=0)
                if wait:
                    self._held = {**ev, "text": text[-wait:]}
                    ev = {**ev, "text": text[:-wait]}
                    if held is not None:
                        yield held
                    if ev["text"]:
                        yield ev
                    continue
            if held is not None:
                yield held
            yield self.clean(ev)
        if self._held is not None:
            yield self._held


class _Handler(BaseHTTPRequestHandler):
    server: AxonServer
    server_version = "axon-serve"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.server.verbose:
            sys.stderr.write("axon serve: %s - %s\n" % (self.address_string(), fmt % args))

    # ── helpers ─────────────────────────────────────────────────────
    _body_unread = False
    _replied = False
    _filter: _KeyFilter | None = None

    def parse_request(self) -> bool:
        ok = super().parse_request()
        self._replied, self._filter = False, None
        self._body_unread = ok and (self.headers.get("Transfer-Encoding") is not None
                                    or self.headers.get_all("Content-Length", ["0"]) != ["0"])
        return ok

    def _send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        payload = (self._filter or _KeyFilter(self.server.limits.settings)).clean(payload)
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._replied = True
        self.send_response(status)
        if self._body_unread:
            self.send_header("Connection", "close")     # what is left of this body must not be read as the next request
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        if self._body_unread:
            self._drop_body()

    def _drop_body(self) -> None:
        """Take in a little of the unread body: closing at once would reset the connection and could lose the reply."""
        self.close_connection = True
        end, left = time.monotonic() + 2.0, 1024 * 1024
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            while left > 0 and (wait := end - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                got = self.connection.recv(65536)
                if not got:
                    break
                left -= len(got)
        except OSError:
            pass            # the client is gone: nothing to wait for

    def _failed(self, error: BaseException) -> str:
        """Write the details to this server's own terminal. Returns what the client may know."""
        ref = secrets.token_hex(4)
        detail = _KeyFilter(self.server.limits.settings).clean(f"{type(error).__name__}: {error}")
        with contextlib.suppress(OSError, ValueError):      # no terminal to write to
            sys.stderr.write(f"axon serve: error {ref}: {' '.join(detail.split())}\n")
        return f"Something went wrong on the server. Error id: {ref}. The server's own output has the details."

    def _server_error(self, error: BaseException) -> None:
        message = self._failed(error)
        if self._replied:
            self.close_connection = True        # a reply is already on its way: end it
        else:
            self._error(500, message)

    def _error(self, status: int, message: str, headers: dict[str, str] | None = None) -> None:
        self._send_json(status, {"error": {"status": status, "message": message}}, headers)

    def _authorized(self) -> bool:
        if not self.server.allow_remote and not is_loopback(_host_header_name(self.headers.get("Host", ""))):
            self._error(403, "Host header must be a loopback address (DNS-rebinding protection)")
            return False
        auth = self.headers.get("Authorization", "")
        scheme, _, given = auth.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), self.server.token.encode()):
            self._error(401, "missing or invalid bearer token", {"WWW-Authenticate": 'Bearer realm="axon"'})
            return False
        return True

    def _query_params(self) -> dict[str, str]:
        return {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items()}

    @staticmethod
    def _int(value: str | None, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(value))) if value not in (None, "") else default
        except ValueError:
            return default

    # ── routing ─────────────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802
        if not self._authorized():
            return
        route = urlsplit(self.path).path.rstrip("/") or "/"
        try:
            if route == "/health":
                import axon
                self._send_json(200, {"status": "ok", "version": getattr(axon, "__version__", ""),
                                      "uptime_s": round(time.time() - self.server.started_at, 1),
                                      "workspace": str(self.server.workspace())})
            elif route == "/v1/sessions":
                self._send_json(200, {"sessions": list_sessions(self.server.workspace(),
                                                                self._int(self._query_params().get("limit"), 20, 1, 500))})
            elif route == "/v1/usage":
                p = self._query_params()
                self._send_json(200, usage_report(days=self._int(p.get("days"), 30, 0, 36500),
                                                  limit=self._int(p.get("limit"), 200, 0, 100_000)))
            else:
                self._error(404, f"no route for GET {route}")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._server_error(e)

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._server_error(e)

    def _post(self) -> None:
        if not self._authorized():
            return
        route = urlsplit(self.path).path.rstrip("/")
        if route != "/v1/query":
            self._error(404, f"no route for POST {route}")
            return
        body = self._read_json()
        if body is None:
            return
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            self._error(400, "'prompt' must be a non-empty string")
            return
        from axon.features.sdk import AxonSession, RequestError, SessionInUseError, fork_session, refresh_session
        try:
            options = self.server.limits.apply(body.get("options"))
        except RequestError as e:
            self._error(400, str(e))
            return
        if not self.server.slots.acquire(blocking=False):
            self._error(429, "too many concurrent queries", {"Retry-After": "2"})
            return
        try:
            try:
                session = AxonSession(options)
            except SessionInUseError as e:
                self._busy(str(e), e.session_id, {k: e.holder.get(k) for k in ("pid", "host", "owner")})
                return
            except RequestError as e:
                self._error(400, str(e))
                return
            self.server.limits.hold(session.agent)
            self._filter = _KeyFilter(session.agent.settings)
            claimed = ""
            try:
                sid = session.session_id
                if not self.server.claim(sid):
                    if not options.fork_if_busy:
                        self._busy(f"session {sid} is answering another request. Wait for it, or set fork_if_busy "
                                   "to continue in a copy.", sid, None)
                        return
                    sid = fork_session(session.agent)
                    self.server.claim(sid)
                claimed = sid
                refresh_session(session.agent)      # the query before this one may have ended after it was loaded
                if body.get("stream", True):
                    self._stream(session, prompt)
                else:
                    with self._watch_client(session.cancel):
                        events = list(self._events(session, prompt))
                    payload: dict[str, Any] = {"result": events[-1]}
                    if body.get("include_events"):
                        payload["events"] = events
                    self._send_json(200, payload)
            finally:
                session.close()
                if claimed:
                    self.server.unclaim(claimed)
        finally:
            self.server.slots.release()

    def _events(self, session: Any, prompt: str) -> Iterator[dict[str, Any]]:
        """The events of one turn as the client may see them: no keys, and no text of an internal error."""
        gen = session.query(prompt)
        try:
            for ev in (self._filter or _KeyFilter(session.agent.settings)).events(gen):
                if ev.get("type") == "result" and session.crash is not None:
                    message = self._failed(session.crash)
                    ev = {**ev, "result": message, "error": message}
                yield ev
        finally:
            gen.close()

    def _busy(self, message: str, session_id: str, holder: dict[str, Any] | None) -> None:
        self._send_json(409, {"error": {"status": 409, "message": message, "session_id": session_id, "holder": holder}})

    @contextlib.contextmanager
    def _watch_client(self, on_gone: Callable[[], None], write: Callable[[bytes], None] | None = None) -> Iterator[None]:
        """Call ``on_gone`` once when the client leaves while the block runs. ``write`` (a stream) also sends the
        keepalives. A client that only closed its sending side still waits for the answer, and looks the same from
        here: on a stream a few extra keepalives tell them apart, since writing to a client that left fails. A plain
        JSON answer has nothing to write yet, so there the closed side counts as gone."""
        done = threading.Event()

        def watch() -> None:
            beat, probes = time.monotonic(), 8
            with selectors.DefaultSelector() as sel:
                sel.register(self.connection, selectors.EVENT_READ)
                while not done.wait(WATCH_S):
                    try:
                        closed = probes > 0 and bool(sel.select(0)) and not self.connection.recv(1, socket.MSG_PEEK)
                        if closed and write is None:
                            raise ConnectionResetError
                        probes -= closed
                        if write is not None and (closed or time.monotonic() - beat >= KEEPALIVE_S):
                            write(KEEPALIVE)
                            beat = time.monotonic()
                    except (OSError, ValueError):       # ValueError: the connection object was closed
                        if not done.is_set():
                            on_gone()
                        return

        watcher = threading.Thread(target=watch, name="axon-serve-watch", daemon=True)
        watcher.start()
        try:
            yield
        finally:
            done.set()
            watcher.join(timeout=5)

    def _read_json(self) -> dict[str, Any] | None:
        given = self.headers.get_all("Content-Length") or ["0"]
        length = int(given[0]) if len(given) == 1 and re.fullmatch(r"[0-9]{1,12}", given[0].strip()) else -1
        if self.headers.get("Transfer-Encoding") is not None:
            length = 0                      # chunked bodies are not read here
        if length <= 0 or length > MAX_BODY_BYTES:
            self._error(411 if length == 0 else 413, "request body must be JSON with a valid Content-Length "
                        f"(max {MAX_BODY_BYTES} bytes)")
            return None
        raw = self.rfile.read(length)
        self._body_unread = False
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            self._error(400, "the request body is not valid JSON")
            return None
        if not isinstance(data, dict):
            self._error(400, "request body must be a JSON object")
            return None
        return data

    def _stream(self, session: Any, prompt: str) -> None:
        self._replied = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        lock = threading.Lock()         # events and keepalives come from two threads

        def write(data: bytes) -> None:
            with lock:
                self.wfile.write(data)
                self.wfile.flush()

        gen = self._events(session, prompt)
        try:
            with self._watch_client(session.cancel, write):
                for i, ev in enumerate(gen):
                    write(sse_frame(ev, i).encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, OSError):
            session.cancel()  # client went away: interrupt the turn
        finally:
            gen.close()


def sse_frame(event: dict[str, Any], event_id: int | None = None) -> str:
    """One Server-Sent-Events frame: ``id``, ``event: <type>`` and a single-line JSON ``data``."""
    kind = str(event.get("type", "message"))
    if kind == "system" and event.get("subtype"):
        kind = f"system/{event['subtype']}"
    data = json.dumps(event, ensure_ascii=False, default=str)  # JSON never contains raw newlines
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {kind}\ndata: {data}\n\n"


# ─── data endpoints ────────────────────────────────────────────────────────

def list_sessions(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    from axon.session.store import SessionStore
    store = SessionStore(workspace=workspace)
    out = []
    for m in store.list_recent(limit=limit):
        out.append({
            "session_id": m.session_id, "title": m.first_prompt, "model": m.model,
            "messages": m.message_count, "total_tokens": m.total_tokens, "cost_usd": m.total_cost,
            "updated_at": datetime.fromtimestamp(m.created_at, timezone.utc).isoformat(timespec="seconds"),
            "starred": m.is_starred, "tags": list(m.tags),
        })
    return out


def _parse_ts(value: Any) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def usage_report(days: int = 30, limit: int = 200) -> dict[str, Any]:
    """Records from ~/.axon/usage.jsonl within ``days`` (0 = all) plus totals by model and source."""
    from axon import storage
    records = storage.read_jsonl(storage.user_file("usage.jsonl"))
    if days > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        records = [r for r in records if (_parse_ts(r.get("ts")) or cutoff) >= cutoff]
    totals = {"calls": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0,
              "cache_read_tokens": 0, "cache_write_tokens": 0}
    by_model: dict[str, dict[str, Any]] = {}
    by_source: dict[str, dict[str, Any]] = {}

    def _n(v: Any) -> int:
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    for r in records:
        u = r.get("usage") if isinstance(r.get("usage"), dict) else {}
        try:
            cost = float(r.get("cost") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        row = {"input_tokens": _n(u.get("input")), "output_tokens": _n(u.get("output")),
               "cache_read_tokens": _n(u.get("cache_read")), "cache_write_tokens": _n(u.get("cache_write"))}
        for bucket in (totals, by_model.setdefault(str(r.get("model", "?")), {"calls": 0, "cost_usd": 0.0}),
                       by_source.setdefault(str(r.get("source", "?")), {"calls": 0, "cost_usd": 0.0})):
            bucket["calls"] += 1
            bucket["cost_usd"] += cost
            for k, v in row.items():
                bucket[k] = bucket.get(k, 0) + v
    for bucket in [totals, *by_model.values(), *by_source.values()]:
        bucket["cost_usd"] = round(bucket["cost_usd"], 6)
    return {"days": days, "totals": totals, "by_model": by_model, "by_source": by_source,
            "records": records[-limit:] if limit else []}


# ─── CLI ───────────────────────────────────────────────────────────────────

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="axon serve", description="Serve the Axon agent over a local HTTP API (SSE).")
    p.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default {DEFAULT_HOST})")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port (default {DEFAULT_PORT}; 0 = random)")
    p.add_argument("--allow-remote", action="store_true",
                   help="Accept requests for other addresses than this computer; needs --behind-tls-proxy")
    p.add_argument("--behind-tls-proxy", action="store_true",
                   help="You run a proxy in front that adds HTTPS: this server itself speaks plain HTTP")
    p.add_argument("--token-file", metavar="FILE", help="Read the bearer token from FILE ('-': standard input). "
                   "Without it: the AXON_SERVE_TOKEN variable, else a random token")
    p.add_argument("--token", help="Bearer token. Other users of this computer can see it in the process list: use --token-file instead")
    p.add_argument("--workspace", help="Workspace served (default: current directory)")
    limits = p.add_argument_group("limits", "A request can ask for these or less, never for more.")
    limits.add_argument("--mode", choices=["default", "acceptEdits", "plan", "dontAsk", "bypass"], default="acceptEdits",
                        help="Permission mode (default: acceptEdits; bypass must be explicit)")
    limits.add_argument("--allowed-tools", "--allowedTools", nargs="+", action="extend", default=[], metavar="RULE",
                        help='Tools or rules to allow without asking, e.g. "Bash(git *)"')
    limits.add_argument("--disallowed-tools", "--disallowedTools", nargs="+", action="extend", default=[], metavar="RULE",
                        help='Tools to remove or rules to deny, e.g. "WebFetch" "Bash(rm *)"')
    limits.add_argument("--max-turns", type=int, metavar="N", help="Most model calls in one query (default: your settings)")
    limits.add_argument("--max-budget-usd", type=float, metavar="USD", help="Most a session may cost (default: your settings)")
    limits.add_argument("--model", help="Model for queries")
    limits.add_argument("--allow-model", action="append", default=[], metavar="MODEL",
                        help="Another model a request may choose; * works as a wildcard. Repeat for more")
    limits.add_argument("--allow-workspace", action="append", default=[], metavar="DIR",
                        help="Another folder a request may choose. Repeat for more")
    limits.add_argument("--allow-system-prompt", action="store_true", help="Let a request replace Axon's system prompt")
    limits.add_argument("--mcp", action="store_true", help="Connect configured MCP servers for each query")
    p.add_argument("--max-concurrent", type=int, default=4, help="Concurrent queries (default 4)")
    p.add_argument("--verbose", action="store_true", help="Log every request to stderr")
    return p


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, token: str | None = None,
                defaults: Any = None, *, allow_remote: bool = False, max_concurrent: int = 4,
                verbose: bool = False, tls_proxy: bool = False, **limits: Any) -> AxonServer:
    """A server ready to run. ``defaults`` is also the ceiling for every request; ``limits`` widens it
    (``allow_models``, ``allow_workspaces``, ``allow_system_prompt``)."""
    if allow_remote and not tls_proxy:
        raise ValueError("this server speaks plain HTTP, so the token and the answers could be read on the way. "
                         "Put a proxy with HTTPS in front and add --behind-tls-proxy, or leave out --allow-remote")
    if not allow_remote and not is_loopback(host):
        raise ValueError(f"refusing to bind to non-loopback host {host!r} without --allow-remote")
    return AxonServer((host, port), token or secrets.token_urlsafe(32), defaults,
                      allow_remote=allow_remote, max_concurrent=max_concurrent, verbose=verbose, **limits)


def _read_token(args: argparse.Namespace) -> tuple[str | None, str]:
    """(token, where it came from); (None, "") for a random one. ValueError with a plain message when it cannot be used."""
    import os
    token, source = "", ""
    if args.token_file is not None:
        if args.token:
            raise ValueError("use --token-file or --token, not both")
        source = "standard input" if args.token_file == "-" else args.token_file
        try:
            if args.token_file == "-":
                token = sys.stdin.readline(4096).strip()
            else:
                path = Path(args.token_file).expanduser()
                with path.open(encoding="utf-8") as f:
                    token = f.read(4096).strip()
                if os.name != "nt" and path.stat().st_mode & 0o077:
                    sys.stderr.write(f"axon serve: warning: other users can read {path}. Run: chmod 600 \"{path}\"\n")
        except (OSError, UnicodeDecodeError, RuntimeError):
            raise ValueError(f"cannot read the token from {source}") from None
        if not token:
            raise ValueError(f"no token found in {source}")
    elif args.token:
        token, source = args.token.strip(), "--token"
        sys.stderr.write("axon serve: warning: other users of this computer can see --token in the process list. "
                         "Use --token-file or the AXON_SERVE_TOKEN variable.\n")
    else:
        token, source = os.environ.get("AXON_SERVE_TOKEN", "").strip(), "AXON_SERVE_TOKEN"
    if not token:
        return None, ""
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError(f"the token from {source} must be plain letters, digits and signs, without spaces")
    return token, source


def serve_main(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.max_turns is not None and args.max_turns < 1:
        parser.error("--max-turns must be 1 or more")
    if args.max_budget_usd is not None and not 0 < args.max_budget_usd < float("inf"):
        parser.error("--max-budget-usd must be above 0")
    from axon.features.sdk import AxonOptions, SDKError
    ws = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd()
    missing = next((d for d in args.allow_workspace if not Path(d).expanduser().is_dir()), None)
    if missing is not None:
        parser.error(f"--allow-workspace: no such folder: {missing}")
    defaults = AxonOptions(workspace=ws, model=args.model, mode=args.mode, connect_mcp=args.mcp, max_turns=args.max_turns,
                           max_budget_usd=args.max_budget_usd, allowed_tools=args.allowed_tools, disallowed_tools=args.disallowed_tools)
    try:
        # Reading the settings also loads ~/.axon/.env, which may hold AXON_SERVE_TOKEN: the token is read after it.
        from axon.features.sdk import build_settings
        settings = build_settings(defaults)  # fail fast on bad config
        token, token_from = _read_token(args)
        server = make_server(args.host, args.port, token, defaults, allow_remote=args.allow_remote,
                             max_concurrent=args.max_concurrent, verbose=args.verbose, tls_proxy=args.behind_tls_proxy,
                             allow_models=args.allow_model, allow_workspaces=args.allow_workspace,
                             allow_system_prompt=args.allow_system_prompt)
    except (SDKError, ValueError) as e:
        sys.stderr.write(f"axon serve: {e}\n")
        return 2
    except OSError as e:
        sys.stderr.write(f"axon serve: cannot bind {args.host}:{args.port}: {e}\n")
        return 2
    out = sys.stdout
    lines = [
        f"Axon API listening on {server.url}",
        f"  workspace : {ws}",
        f"  model     : {settings.model}   mode: {server.limits.mode} (a request can ask for less, not more)",
        f"  token     : {f'from {token_from}' if token_from else server.token}",
        "",
        "  curl -N -H \"Authorization: Bearer $AXON_TOKEN\" -H \"Content-Type: application/json\" \\",
        f"       -d '{{\"prompt\": \"hello\"}}' {server.url}/v1/query",
        "",
        "  Press Ctrl+C to stop.",
    ]
    if not is_loopback(args.host):
        lines.insert(1, "  WARNING: bound to a non-loopback address; anyone with the token can run tools. "
                        "Only your HTTPS proxy should be able to reach this port.")
    try:
        out.write("\n".join(lines) + "\n")
        out.flush()
    except Exception:
        pass
    def _graceful(*_a: Any) -> None:
        raise KeyboardInterrupt
    try:
        import signal
        if threading.current_thread() is threading.main_thread():
            if hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, _graceful)
            if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
                signal.signal(signal.SIGINT, _graceful)
    except (ImportError, ValueError, OSError):
        pass
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        try:
            out.write("\nStopping Axon API...\n")
        except Exception:
            pass
    finally:
        server.server_close()
    return 0


def _serve_command(agent: Any, arg: str) -> None:
    port = (arg or "").strip() or str(DEFAULT_PORT)
    ws = getattr(getattr(agent, "settings", None), "workspace", None) or Path.cwd()
    text = (
        "Run the Axon HTTP API in another terminal:\n"
        f"  axon serve --port {port} --workspace \"{ws}\"\n"
        "It binds to 127.0.0.1 and prints a bearer token. A request can ask for less than the start options, never for more\n"
        "(axon serve --help). Endpoints: GET /health, GET /v1/sessions,\n"
        "GET /v1/usage, POST /v1/query {\"prompt\": ..., \"options\": {...}, \"stream\": true} (SSE).\n"
        "Python: from axon.features.sdk import query, run, AxonOptions"
    )
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"))


CLI_SUBCOMMANDS = {"serve": serve_main}

try:
    from axon.features import FeatureCommand
    COMMANDS = [FeatureCommand(name="/serve", handler=_serve_command, category="Integrations",
                               description="Show how to run the local Axon HTTP/SSE API (axon serve)",
                               usage="/serve [port]")]
except (ImportError, AttributeError):
    COMMANDS = []

__all__ = ["AxonServer", "make_server", "serve_main", "sse_frame", "usage_report", "list_sessions",
           "is_loopback", "CLI_SUBCOMMANDS", "COMMANDS"]
