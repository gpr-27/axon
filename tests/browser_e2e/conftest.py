"""One private Chrome per test session; a fresh bridge, site and fake model per test."""
from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import browser_harness as bh
from fakes import FakeProvider


@pytest.fixture(scope="session")
def chrome(tmp_path_factory):
    why = bh.why_not()
    if why:
        pytest.skip(why)
    c = bh.Chrome(tmp_path_factory.mktemp("chrome"))
    yield c
    c.close()


@pytest.fixture
def world(chrome, tmp_path, monkeypatch):
    from axon.features import browser_bridge as bb
    for name in ("AXON_TIPS_LLM", "AXON_TITLE_LLM", "AXON_PROMPT_SUGGESTIONS"):
        monkeypatch.setenv(name, "0")
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "axon"))
    monkeypatch.setattr(bb, "_vault", lambda: None)              # never the real keychain
    monkeypatch.setattr(bb, "_BRIDGE", bb.Bridge())
    model = FakeProvider()
    defaults = bb.panel_defaults(tmp_path / "ws")
    defaults.provider_instance = model
    server = bb.make_server(port=0, token=bh.TOKEN, defaults=defaults)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    site = bh.Site()
    w = bh.World(chrome, bb, server, site, model)
    w.reset()
    yield w
    w.reset()
    server.shutdown()
    server.server_close()
    site.close()
    from axon.mcp.bridge import shutdown_mcp_bridge
    shutdown_mcp_bridge()
    bb.TOOLS.clear()
