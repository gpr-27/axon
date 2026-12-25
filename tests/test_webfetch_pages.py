"""WebFetch turns real pages into text that still has their lists, code and letters."""
import httpx
import pytest

from axon.agent.state import FileState, TodoState
from axon.config import Settings
from axon.permissions import PermissionEngine
from axon.tools import _http, create_default_registry
from axon.tools.base import ToolContext

FORM = b"<body><form><div><ol><li>Run:<pre>a\nb</pre></li><li>Done</li></ol><dl><dt>f</dt><dd><pre>x\ny</pre></dd></dl></div></form></body>"
PAGES = {
    "form": (FORM, "text/html", ["1. Run:", "a\nb", "2. Done", "x\ny"]),
    "charset": ('<meta charset="shift_jis"><p>日本語です</p>'.encode("shift_jis"), "text/html", ["日本語です"]),
    "list": (b"<body><article>one</article><article>two</article></body>", "text/html", ["one", "two"]),
    "yaml": (b"a: 1\n", "application/x-yaml", ["a: 1"]),
    "binary": (bytes(range(256)), "application/octet-stream", ["is binary"]),
    "deep": (b"<div>" * 3000 + b"deep" + b"</div>" * 3000, "text/html", ["deep"]),
}


@pytest.mark.parametrize("page", PAGES)
def test_pages(tmp_path, monkeypatch, page):
    body, kind, wanted = PAGES[page]
    monkeypatch.setattr(_http, "_TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(200, content=body, headers={"content-type": kind})))
    ctx = ToolContext(workspace=tmp_path, file_state=FileState(), todos=TodoState(), settings=Settings(workspace=tmp_path))
    out = create_default_registry().get("WebFetch").run({"url": "https://x.com/p"}, ctx)
    assert all(w in out for w in wanted), out


def test_a_domain_rule_covers_an_address_without_https(tmp_path):
    engine = PermissionEngine(Settings(workspace=tmp_path, mode="bypass"))
    engine.add_session_rule("deny", "WebFetch(domain:x.com)")
    assert engine.check(create_default_registry().get("WebFetch"), {"url": "x.com/a"}).outcome == "deny"
