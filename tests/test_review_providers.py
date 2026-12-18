"""Regression tests for the providers / MCP review: stale stream state across retries, HTTP clients that were
never closed, and a JSON-RPC error with a non-numeric code that left a request waiting."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from axon.config import Settings
from axon.errors import ProviderError
from axon.providers import transport as _transport
from axon.providers.openai_compat import OpenAICompatProvider


# ── OpenAI-compatible: an end marker from a failed attempt must not finish a cut retry ─────────────────────────

def test_cut_retry_is_not_completed_by_the_failed_attempts_end_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_transport, "_sleep", lambda _s: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:   # a finish_reason (nothing shown), then a gateway error: retried like a 502
            body = (f"data: {json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
                    f"data: {json.dumps({'error': {'code': 502, 'message': 'upstream'}})}\n\n")
        else:                 # the retry is cut off: text, then the connection ends with no end marker
            body = f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': 'half an ans'}}]})}\n\n"
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    s = Settings(base_url="https://gw.example.com/v1", api_key=SecretStr("k"))
    prov = OpenAICompatProvider(s, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderError):
        list(prov.stream(model="m", system=[], messages=[{"role": "user", "content": "x"}], tools=[], max_tokens=50))
    assert calls["n"] == 2


# ── MCP OAuth: clients made for one request are closed ──────────────────────────────────────────────────────

def test_oauth_closes_the_http_clients_it_creates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from axon.mcp.config import ServerSpec
    from axon.mcp.oauth import OAuthManager, TokenStore

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/.well-known/oauth-authorization-server"):
            return httpx.Response(200, json={"authorization_endpoint": "https://auth.example/authorize",
                                             "token_endpoint": "https://auth.example/token"})
        if url.endswith("/token"):
            return httpx.Response(200, json={"access_token": "new", "expires_in": 3600})
        return httpx.Response(404)

    made: list[httpx.Client] = []

    def fresh_client(self: Any) -> httpx.Client:
        c = httpx.Client(transport=httpx.MockTransport(handler))
        made.append(c)
        return c

    monkeypatch.setattr(OAuthManager, "_client", fresh_client)
    spec = ServerSpec.from_dict("srv", {"type": "http", "url": "https://mcp.example/mcp"})
    mgr = OAuthManager(spec, store=TokenStore(tmp_path / "auth.json"))
    mgr.store.update(mgr.key, client={"client_id": "c"},
                     tokens={"access_token": "old", "refresh_token": "r-1", "expires_at": time.time() - 10})
    assert mgr.refresh() is True
    assert mgr.tokens()["access_token"] == "new"
    assert made and all(c.is_closed for c in made)


def test_oauth_keeps_a_shared_client_open(tmp_path: Path) -> None:
    from axon.mcp.config import ServerSpec
    from axon.mcp.oauth import OAuthManager, TokenStore

    shared = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    spec = ServerSpec.from_dict("srv", {"type": "http", "url": "https://mcp.example/mcp"})
    mgr = OAuthManager(spec, store=TokenStore(tmp_path / "auth.json"), http=shared)
    mgr.discover()
    assert not shared.is_closed


# ── Files API: the per-call client is closed ────────────────────────────────────────────────────────────────

def test_files_client_closes_its_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from axon.providers import files_api as fa

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"id": "file_1"})
        return httpx.Response(200, json={"data": []})

    made: list[httpx.Client] = []
    orig = fa.FilesClient._http

    def tracked(self: Any) -> Any:
        c = orig(self)
        made.append(c)
        return c

    monkeypatch.setattr(fa.FilesClient, "_http", tracked)
    fc = fa.FilesClient("https://api.anthropic.com", "sk-test", transport=httpx.MockTransport(handler))
    assert fc.upload("a.png", b"x", "image/png")["id"] == "file_1"
    assert fc.list() == []
    assert fc.delete("file_1")
    assert len(made) == 3 and all(c.is_closed for c in made)


# ── MCP client: a non-numeric error code still fails the request ────────────────────────────────────────────

class _ErrorTransport:
    kind = "stdio"

    def start(self, on_message: Any, on_close: Any) -> None:
        self.on_message = on_message

    def send(self, message: dict[str, Any]) -> None:
        if "id" in message:
            self.on_message({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": "SERVER_ERROR", "message": "boom"}})

    def close(self) -> None:
        pass


def test_mcp_error_with_a_string_code_fails_at_once() -> None:
    from axon.mcp.client import INTERNAL_ERROR, MCPClient, MCPError, MCPTimeout

    t = _ErrorTransport()
    client = MCPClient("srv", t, timeout=5.0)  # type: ignore[arg-type]
    t.start(client._on_message, lambda _r: None)
    start = time.monotonic()
    with pytest.raises(MCPError) as info:
        client.request("tools/list", {})
    assert not isinstance(info.value, MCPTimeout)
    assert info.value.code == INTERNAL_ERROR and "boom" in str(info.value)
    assert time.monotonic() - start < 2.0
