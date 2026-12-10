"""FreeLLMAPI as an Axon provider: the preset, and `/freellm` status/test against a fake router (nothing real is contacted)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from axon.features import freellm
from axon.providers import catalog

KEY = "freellmapi-test-key"


class _Fake(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, obj, headers=None):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(data)

    def _authed(self):
        return self.headers.get("Authorization") == f"Bearer {KEY}"

    def do_GET(self):
        if not self._authed():
            return self._send(401, {"error": {"message": "bad key"}})
        self._send(200, {"data": [{"id": "auto"}, {"id": "auto:fast"}, {"id": "gemini/gemini-2.5-flash"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self._authed():
            return self._send(401, {"error": {"message": "bad key"}})
        self._send(200, {"choices": [{"message": {"content": "ok"}}]}, {"X-Routed-Via": "groq/llama-3.3-70b"})


@pytest.fixture
def router(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(freellm, "base_url", lambda: f"http://127.0.0.1:{srv.server_address[1]}/v1")
    for name in ("FREELLMAPI_API_KEY", "FREELLMAPI_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(catalog, "read_env_file", lambda *a, **k: {}, raising=False)
    yield srv
    srv.shutdown(); srv.server_close()


def test_the_preset_is_registered_for_the_local_router():
    p = catalog.get_preset_by_id("freellmapi")
    assert p and p.base_url == "http://localhost:3001/v1" and p.default_model == "auto" and p.requires_key
    assert "FREELLMAPI_API_KEY" in p.env_vars and "auto:smart" in p.models


def test_it_counts_as_set_up_only_once_a_key_exists(monkeypatch):
    p = catalog.get_preset_by_id("freellmapi")
    for name in p.env_vars:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(catalog, "find_api_key", lambda names: None)
    assert not catalog.is_provider_linked(p)
    monkeypatch.setattr(catalog, "find_api_key", lambda names: "freellmapi-x")
    assert catalog.is_provider_linked(p)


def test_not_running_says_so_and_shows_the_setup_steps(monkeypatch):
    monkeypatch.setattr(freellm, "base_url", lambda: "http://127.0.0.1:9/v1")      # nothing listens there
    st = freellm.status()
    assert st["reachable"] is False
    text = freellm.render_status(st)
    assert "not running" in text and "install.sh" in text and "axon keys" in text


def test_running_without_a_key_tells_you_where_to_get_one(router):
    st = freellm.status()
    assert st["reachable"] and not st["key"] and st["auth_ok"] is False
    assert "unified key" in freellm.render_status(st)


def test_a_wrong_key_is_reported_and_the_right_one_lists_models(router, monkeypatch):
    monkeypatch.setenv("FREELLMAPI_API_KEY", "wrong")
    assert "refused" in freellm.render_status(freellm.status())
    monkeypatch.setenv("FREELLMAPI_API_KEY", KEY)
    st = freellm.status()
    assert st["auth_ok"] and st["models"] == 3
    text = freellm.render_status(st)
    assert "3 model(s) available" in text and "12,000 tokens" in text and "one account per provider" in text


def test_the_test_command_shows_which_provider_the_router_picked(router, monkeypatch):
    monkeypatch.setenv("FREELLMAPI_API_KEY", KEY)
    out = freellm.run_test()
    assert "Works" in out and "groq/llama-3.3-70b" in out


def test_command_usage_and_cli(capsys, router, monkeypatch):
    freellm._freellm_command(None, "nonsense")
    assert "Usage: freellm" in capsys.readouterr().out
    freellm._freellm_command(None, "setup")
    out = capsys.readouterr().out
    assert "Docker" in out and "unified key" in out and "axon freellm test" in out
    assert freellm.freellm_main(["setup"]) == 0
    assert "Set up FreeLLMAPI" in capsys.readouterr().out
