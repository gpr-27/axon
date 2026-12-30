"""An authorization server and MCP servers on 127.0.0.1 that behave like Google's: anyone may list the tools, a call
needs a token with a scope of that service. Used by the connector sign-in tests; nothing here is a test."""
from __future__ import annotations

import dataclasses
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from axon.marketplace import catalog


class FakeGoogle:
    def __init__(self) -> None:
        self.asked: list[dict[str, str]] = []             # the query of every sign-in page that was opened
        self.token_calls: list[dict[str, str]] = []       # the form of every request to the token endpoint
        self.revoked: list[str] = []
        self.calls: list[tuple[str, str, str]] = []       # (service, method, bearer token or "")
        self.tokens: dict[str, set[str]] = {}             # access token -> its scopes
        self.grants: dict[str, set[str]] = {}             # refresh token -> its scopes
        self.refuse: set[str] = set()                     # scopes the person does not allow
        self.invalid: set[str] = set()                    # scopes the server answers "invalid_scope" to
        self.forbid: set[str] = set()                     # services that answer 403 although the token is good
        self.dead = False                                 # every refresh token has ended
        self.no_agent = False                             # the client is not marked for an AI agent: every token is invalid
        self._codes: dict[str, set[str]] = {}
        world = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                pass

            def answer(self, status: int, data: Any, **headers: str) -> None:
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in headers.items():
                    self.send_header(name.replace("_", "-"), value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                world.on_get(self, urlsplit(self.path).path)

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                world.on_post(self, urlsplit(self.path).path, body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # ── the catalog and the person ──────────────────────────────────────
    def url(self, service: str) -> str:
        return f"{self.base}/{service}/mcp"

    def connectors(self) -> list[catalog.Connector]:
        """The real catalog with every Google address on this computer."""
        return [dataclasses.replace(c, url=self.url(c.id)) if c.url and "googleapis.com" in c.url else c for c in REAL_CATALOG]

    def browser(self, url: str) -> bool:
        """Plays the browser and the person: remembers what was asked and follows the redirect back to Axon."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.asked.append(query)
        wanted = set(query.get("scope", "").split())
        if wanted & self.invalid:
            back = {"error": "invalid_scope", "error_description": f"Some requested scopes were invalid: {sorted(wanted & self.invalid)[0]}"}
        else:
            code = f"code-{len(self.asked)}"
            self._codes[code] = wanted - self.refuse
            back = {"code": code}
        target = query["redirect_uri"] + "?" + urlencode({**back, "state": query["state"]})
        threading.Thread(target=lambda: urllib.request.urlopen(target).read(), daemon=True).start()
        return True

    # ── the servers ─────────────────────────────────────────────────────
    def on_get(self, http: Any, path: str) -> None:
        if path.startswith("/.well-known/oauth-protected-resource"):
            http.answer(200, {"resource": self.base + path.removeprefix("/.well-known/oauth-protected-resource"),
                              "authorization_servers": [self.base]})
        elif path == "/.well-known/oauth-authorization-server":
            http.answer(200, {"issuer": self.base, "authorization_endpoint": f"{self.base}/authorize",
                              "token_endpoint": f"{self.base}/token", "revocation_endpoint": f"{self.base}/revoke"})
        else:
            http.answer(405, {})

    def on_post(self, http: Any, path: str, body: str) -> None:
        if path == "/token":
            self.on_token(http, {k: v[0] for k, v in parse_qs(body).items()})
        elif path == "/revoke":
            self.revoked.append(parse_qs(body)["token"][0])
            http.answer(200, {})
        else:
            self.on_mcp(http, path.split("/")[1], json.loads(body))

    def on_token(self, http: Any, form: dict[str, str]) -> None:
        self.token_calls.append(form)
        if form["grant_type"] == "authorization_code":
            scopes = self._codes.pop(form["code"])
            refresh = f"refresh-{len(self.grants) + 1}"
            self.grants[refresh] = scopes
        else:
            refresh = form["refresh_token"]
            if self.dead or refresh not in self.grants:
                http.answer(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
                return
            scopes = self.grants[refresh]
        access = f"access-{len(self.token_calls)}"
        self.tokens[access] = scopes
        http.answer(200, {"access_token": access, "expires_in": 3599, "token_type": "Bearer", "scope": " ".join(sorted(scopes)),
                          **({"refresh_token": refresh} if form["grant_type"] == "authorization_code" else {})})

    def on_mcp(self, http: Any, service: str, msg: dict[str, Any]) -> None:
        token = (http.headers.get("Authorization") or "").removeprefix("Bearer ")
        self.calls.append((service, msg["method"], token))
        if "id" not in msg:
            http.answer(202, {})
            return
        result: dict[str, Any] = {}
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": service, "version": "1"}}
        elif msg["method"] == "tools/list":
            entry = next((c for c in REAL_CATALOG if c.id == service), None)
            names = ["read"] + ([entry.setup.try_tool] if entry and entry.setup and entry.setup.try_tool else [])
            result = {"tools": [{"name": n, "description": "r", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
                                for n in names]}
        elif msg["method"] == "tools/call":
            if token not in self.tokens or self.no_agent:
                http.answer(401, {"error": {"code": 401, "message": "Request had invalid authentication credentials."}})
                return
            if service in self.forbid:
                http.answer(403, {"error": {"code": 403, "message": "The caller does not have permission"}})
                return
            result = {"content": [{"type": "text", "text": f"{service} answered"}]}
        http.answer(200, {"jsonrpc": "2.0", "id": msg["id"], "result": result})


REAL_CATALOG = catalog.load_connectors()
