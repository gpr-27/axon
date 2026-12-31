"""The background service: one instance, a proven identity before any secret is sent, turns and approvals that outlive
the client that started them, clean stop and recovery after a kill. The daemon is a real process; the model is a fake."""
from __future__ import annotations

import http.server
import io
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "e2e"))

import axon  # noqa: E402
from axon.runtime import client as cl  # noqa: E402
from axon.runtime import daemon  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    from fake_llm import FakeLLMServer, script_from_rules
    llm = FakeLLMServer(model_ids=("gpt-4o",)).start()
    llm.default_script = script_from_rules(lambda req: [{"text": "Done."}] if req.messages[-1].get("role") == "tool" else
                                           [{"tool": "Bash", "args": {"command": "touch made.txt", "description": "Create a file"}}])
    for k, v in dict(HOME=str(tmp_path), AXON_HOME=str(tmp_path / "axon"), AXON_BASE_URL=llm.url, AXON_API_KEY="sk-test-key",
                     AXON_MODEL="gpt-4o", AXON_OFFLINE="1", AXON_NO_UPDATE_CHECK="1", AXON_TITLE_LLM="0", AXON_TIPS_LLM="0",
                     AXON_PROMPT_SUGGESTIONS="0", AXON_NO_NOTIFY="1", AXON_NO_SCHEDULER="1", AXON_NO_BROWSER="1", BROWSER="true",
                     PYTHONPATH=str(Path(axon.__file__).parents[1])).items():
        monkeypatch.setenv(k, v)
    work = tmp_path / "work"
    work.mkdir()
    yield work
    try:
        daemon.stop(force=True)
    finally:
        llm.stop()


def _wait(what, label: str, seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, f"timed out waiting for {label}"
        time.sleep(0.05)


def _attach(work: Path, resume: str = "") -> tuple[cl.Terminal, io.StringIO]:
    out = io.StringIO()
    term = cl.Terminal(cl.connect(), out, color=False)
    term.open(str(work), resume)
    threading.Thread(target=term.follow, daemon=True).start()
    return term, out


def test_opening_a_server_does_not_look_up_the_name_of_this_computer(tmp_path, monkeypatch):
    """Python's own web server does. Where that takes half a minute, the daemon was given up before it was open."""
    import socket

    from axon.features.browser_bridge import BridgeServer
    from axon.features.dashboard import DashServer
    from axon.features.server import AxonServer
    from axon.mcp.oauth import _CallbackServer
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "axon"))
    asked = []
    monkeypatch.setattr(socket, "getfqdn", lambda *a: asked.append(a) or "localhost")
    for server in (DashServer(0, tmp_path), BridgeServer(("127.0.0.1", 0), "t"), AxonServer(("127.0.0.1", 0), "t")):
        assert server.server_port == server.server_address[1]
        server.server_close()
    _CallbackServer(0).close()
    assert asked == []


def test_one_daemon_and_clients_share_a_turn(home):
    first = daemon.start(workspace=home, chrome=False)
    assert daemon.start(workspace=home, chrome=False).port == first.port
    assert daemon.serve(0, home, False) == 0                      # a second daemon does not take over
    a, a_out = _attach(home)
    a.line("make the file")
    _wait(lambda: a.asks, "the approval at the first client")
    a.closed = True                                                # the terminal that started it goes away
    b, b_out = _attach(home, a.session)
    assert b.asks, "a client that attaches later sees what waits"
    b.line("1")
    _wait(lambda: (home / "made.txt").exists() and "Done." in b_out.getvalue() and not b.busy, "the turn")
    c, c_out = _attach(home, a.session)                            # resume: the record is shown again
    assert "› make the file" in c_out.getvalue() and "Done." in c_out.getvalue()
    b.closed = c.closed = True
    assert daemon.stop() == "Daemon stopped."
    assert cl.connect() is None and not daemon.info_file().exists()


def test_only_a_daemon_that_knows_the_key_is_believed(home):
    seen: list[str] = []

    class Impostor(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(str(self.headers))
            body = json.dumps({"proof": "0" * 64}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Impostor)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        daemon.run_dir().mkdir(parents=True, exist_ok=True)
        daemon.info_file().write_text(json.dumps({"port": srv.server_address[1], "pid": os.getpid()}))
        assert cl.connect() is None
        assert seen and "Cookie" not in seen[0]
        assert daemon.stop() == "No daemon is running."            # a stale file: nothing is signalled
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(os.name == "nt", reason="uses SIGKILL")
def test_killed_daemon_is_recovered_by_the_next_one(home):
    daemon.start(workspace=home, chrome=False)
    a, _ = _attach(home)
    a.line("make the file")
    _wait(lambda: a.asks, "the approval")
    a.closed = True
    pid = a.client.post("/daemon/status", {})["pid"]
    os.kill(pid, signal.SIGKILL)                                   # the process this test started
    _wait(lambda: not daemon.locked(), "the lock to be free")
    daemon.start(workspace=home, chrome=False)
    b, out = _attach(home, a.session)
    assert not b.asks and not (home / "made.txt").exists()         # expired, and nothing ran again
    assert "Axon stopped while this turn was running" in out.getvalue()
    b.closed = True


def test_a_turn_sent_to_the_background_still_reaches_the_page():
    from types import SimpleNamespace

    from axon.agent.loop import Agent
    seen: list[object] = []
    event = object()
    Agent._background_sink(SimpleNamespace(background_mirror=seen.append), SimpleNamespace(add_log=lambda _: None))(event)
    assert seen == [event]
