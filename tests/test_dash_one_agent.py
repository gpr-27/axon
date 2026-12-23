"""However many requests ask for a chat at the same time, one agent is built for it, and nobody else waits for that."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "e2e"))
sys.path.insert(0, str(Path(__file__).parent))

from test_dashboard import c, env, llm, server  # noqa: E402,F401


def _together(n, fn):
    go, out = threading.Barrier(n), []

    def run():
        go.wait(20)
        try:
            out.append(fn())
        except Exception as e:
            out.append(e)
    ts = [threading.Thread(target=run) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    return out


@pytest.fixture
def built(server, monkeypatch):
    """The sessions agents were built for; every build takes a moment, as a real one does."""
    log, real = [], server._build_runtime

    def build(ws, resume):
        log.append(resume)
        time.sleep(0.3)
        return real(ws, resume)
    monkeypatch.setattr(server, "_build_runtime", build)
    return log


def test_twenty_requests_for_a_stored_chat_build_one_agent(env, server, built):
    sid = env.ids["refactor"]
    got = _together(20, lambda: server.runtime(sid))
    assert len({id(r) for r in got}) == 1 and got[0].session_id == sid
    assert built == [sid]


def test_twenty_requests_for_the_current_chat_build_one_agent(server, built):
    got = _together(20, lambda: server.runtime(""))
    assert len({id(r) for r in got}) == 1 and built == [None]


def test_building_one_chat_does_not_hold_up_the_others(server, monkeypatch):
    gate, started = threading.Event(), threading.Event()
    rt = server.new_runtime()

    def slow(ws, resume):
        started.set()
        gate.wait(20)
        raise RuntimeError("not needed")
    monkeypatch.setattr(server, "_build_runtime", slow)
    server.default_rt = None
    threading.Thread(target=lambda: _together(1, lambda: server.runtime("")), daemon=True).start()
    assert started.wait(10)
    got = []
    t = threading.Thread(target=lambda: got.append(server.runtime(rt.key, create=False)), daemon=True)
    t.start()
    t.join(5)
    gate.set()
    assert got == [rt]


def test_a_reply_to_a_chat_that_is_open_here_goes_to_its_agent(c, env, server, monkeypatch):
    import axon.features.sdk as sdk
    sid = env.ids["refactor"]
    rt = server.runtime(sid)
    sent = []
    monkeypatch.setattr(rt, "send", lambda text, **k: sent.append(text) or {"queued": False})
    monkeypatch.setattr(sdk, "AxonSession", lambda *a, **k: pytest.fail("a second agent was built for the chat"))
    st, _, body = c.post(f"/api/session/{sid}/reply", {"text": "do it"})
    r = json.loads(body)
    assert st == 200 and r["live"] and sent == ["do it"]
