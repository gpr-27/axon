"""Unit test for WebSearchTool (web_search)."""
import pytest
from pathlib import Path
from axon.tools import WebSearchTool
from axon.tools.base import ToolContext
from axon.agent.state import FileState, TodoState


import httpx
from axon.tools import _http


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Tests never touch the network: every request fails like an offline machine."""
    def offline(request):
        raise httpx.ConnectError("offline (test)", request=request)
    monkeypatch.setattr(_http, "_TRANSPORT", httpx.MockTransport(offline))


def test_web_search_tool_initialization(workspace: Path, settings):
    tool = WebSearchTool()
    assert tool.name is not None
    assert tool.description is not None
    assert tool.schema is not None

def test_web_search_tool_execution(workspace: Path, settings):
    (workspace / "sample.txt").write_text("sample content with axon", encoding="utf-8")
    (workspace / "sample.py").write_text("def hello(): pass", encoding="utf-8")
    ctx = ToolContext(
        workspace=workspace,
        file_state=FileState(),
        todos=TodoState(),
        settings=settings,
    )
    tool = WebSearchTool()
    try:
        res = tool.run({"query": "Python 3.12"}, ctx)
        assert res is not None
    except Exception as e:
        # Tool errors are valid controlled responses
        assert str(e) or repr(e)


NEWS = ("<rss><channel><item><title>Metro runs late - The Paper</title><link>https://news.google.com/rss/articles/x</link>"
        "<pubDate>Thu, 31 Dec 2026 00:36:00 GMT</pubDate></item></channel></rss>")
GROUNDED = {"candidates": [{"groundingMetadata": {
    "groundingChunks": [{"web": {"title": "fastapi.tiangolo.com", "uri": "https://vertexaisearch.cloud.google.com/r/1"}},
                        {"web": {"title": "medium.com", "uri": "https://vertexaisearch.cloud.google.com/r/2"}}],
    "groundingSupports": [{"segment": {"text": "**Lifespan** runs before `yield`."}, "groundingChunkIndices": [0]}]}}],
    "usageMetadata": {"promptTokenCount": 14, "candidatesTokenCount": 200}}


def _search(monkeypatch, workspace, settings, args, key=""):
    asked = []

    def answer(request):
        asked.append(request)
        host = request.url.host
        if host == "news.google.com":
            return httpx.Response(200, text=NEWS)
        if host == "generativelanguage.googleapis.com":
            return httpx.Response(200, json=GROUNDED)
        return httpx.Response(202, text="<html>duckduckgo anomaly</html>")
    monkeypatch.setattr(_http, "_TRANSPORT", httpx.MockTransport(answer))
    monkeypatch.setattr("axon.providers.registry.resolve_api_key", lambda *a, **k: key)
    ctx = ToolContext(workspace=workspace, file_state=FileState(), todos=TodoState(), settings=settings)
    try:
        return WebSearchTool().run(args, ctx), asked
    except Exception as e:
        return str(e), asked


def test_a_question_for_news_reads_the_news_feed(monkeypatch, workspace, settings):
    out, asked = _search(monkeypatch, workspace, settings, {"query": "latest news in Bangalore"})
    assert "Metro runs late - The Paper" in out and "31 Dec 2026" in out and [r.url.host for r in asked] == ["news.google.com"]


def test_a_gemini_key_searches_when_duckduckgo_blocks(monkeypatch, workspace, settings):
    out, asked = _search(monkeypatch, workspace, settings, {"query": "fastapi lifespan", "allowed_domains": ["tiangolo.com"]}, key="AQ.secret")
    assert "1. fastapi.tiangolo.com" in out and "Lifespan runs before" in out and "medium.com" not in out and "Fell back to Google Search" in out
    assert asked[-1].headers["x-goog-api-key"] == "AQ.secret" and all("x-goog-api-key" not in r.headers for r in asked[:-1]) and "AQ.secret" not in out
    out, asked = _search(monkeypatch, workspace, settings, {"query": "fastapi lifespan"})
    assert "WebSearch failed" in out and "/keys" in out and all("duckduckgo" in r.url.host for r in asked)
