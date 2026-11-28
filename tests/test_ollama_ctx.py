"""Ollama cuts prompts longer than its context window (4096 by default): Axon must say so, with the real numbers."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from axon import notices
from axon.providers import ollama_ctx


class _FakeOllama(BaseHTTPRequestHandler):
    ctx = 4096

    def log_message(self, *a): pass

    def _send(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/api/version"):
            return self._send({"version": "0.24.0"})
        self._send({"models": [{"name": "qwen3-vl:2b", "model": "qwen3-vl:2b", "context_length": type(self).ctx}]})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send({"model_info": {"qwen3vl.context_length": 262144}})


@pytest.fixture
def ollama():
    _FakeOllama.ctx = 4096
    srv = HTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ollama_ctx._checked.clear()
    ollama_ctx._probed.clear()
    notices.drain()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown(); srv.server_close()


def test_detects_ollama_by_port_or_name():
    assert ollama_ctx.is_ollama("http://localhost:11434/v1")
    assert ollama_ctx.is_ollama("https://my-ollama.example.com/v1")
    assert not ollama_ctx.is_ollama("https://api.openai.com/v1") and not ollama_ctx.is_ollama("not a url")


def test_a_server_on_a_custom_port_is_recognised_by_asking_it(ollama):
    assert ollama_ctx.is_ollama_server(ollama, probe=True) and not ollama_ctx.is_ollama(ollama)
    assert not ollama_ctx.is_ollama_server(ollama)                      # no probe unless asked: normal requests send nothing extra
    assert not ollama_ctx.is_ollama_server("http://127.0.0.1:9/v1", probe=True)      # nothing there


def test_reads_the_context_window_the_model_really_runs_with(ollama):
    info = ollama_ctx.context_info(ollama, "qwen3-vl:2b")
    assert info == {"loaded": 4096, "max": 262144}


def test_hint_explains_the_cut_with_numbers_and_a_fix(ollama):
    text = ollama_ctx.hint(ollama, "qwen3-vl:2b", 12300)
    assert "4096-token context" in text and "12300" in text and "OLLAMA_CONTEXT_LENGTH" in text and "16384" in text


def test_no_hint_when_the_window_is_big_enough_or_it_is_not_ollama(ollama):
    _FakeOllama.ctx = 32768
    assert ollama_ctx.hint(ollama, "qwen3-vl:2b", 12300) == ""
    assert ollama_ctx.hint("https://api.openai.com/v1", "gpt-5", 12300) == ""
    assert ollama_ctx.hint(ollama, "qwen3-vl:2b", None) == ""


def test_check_once_posts_one_notice_then_stays_quiet(ollama, monkeypatch):
    monkeypatch.setattr(ollama_ctx, "is_ollama", lambda url: True)     # the fake server stands in for Ollama on its port
    ollama_ctx.check_once(ollama, "qwen3-vl:2b", 12300)
    ollama_ctx.check_once(ollama, "qwen3-vl:2b", 12300)
    lines = notices.drain()
    assert len(lines) == 1 and "4096-token context window" in lines[0]


def test_a_larger_window_suggests_a_size_with_headroom():
    assert ollama_ctx._suggest(12300) == 16384 and ollama_ctx._suggest(20000) == 32768 and ollama_ctx._suggest(10 ** 6) == 131072


def test_remote_providers_are_never_probed(monkeypatch):
    calls = []
    monkeypatch.setattr(ollama_ctx, "_get", lambda *a, **k: calls.append(a) or {})
    ollama_ctx._probed.clear()
    for url in ("https://api.openai.com/v1", "https://agentrouter.org/v1", "https://api.anthropic.com", "http://8.8.8.8:8000/v1"):
        assert not ollama_ctx.is_ollama_server(url, probe=True)
    assert calls == []                                            # no request was sent to any of them
    assert ollama_ctx._is_local_host("localhost") and ollama_ctx._is_local_host("192.168.1.20") and not ollama_ctx._is_local_host("example.com")
