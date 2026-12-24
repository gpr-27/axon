"""Final security review, items 2 to 4: nothing secret to a port that was taken over, no plain text behind a passphrase's back."""
from __future__ import annotations

import http.server
import json
import threading

import pytest

from axon.runtime import client as cl
from axon.runtime import daemon
from test_daemon import home  # noqa: F401  (the fixture: a temporary HOME and a daemon that is stopped afterwards)


def test_a_client_sends_nothing_secret_to_whoever_took_the_daemons_port(home):
    seen: list[str] = []

    class Impostor(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(f"{self.path}\n{self.headers}")
            body = json.dumps({"proof": "0" * 64}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Impostor)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = cl.Client(srv.server_address[1])                  # believed once; the daemon has gone since
        for send in (lambda: client.post("/api/chat/send", {"text": "private"}), lambda: list(client.stream("s", 0, "e"))):
            with pytest.raises(cl.DaemonError):
                send()
        assert seen and all(s.startswith("/daemon/hello") and "Cookie" not in s for s in seen)
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_daemon_without_the_passphrase_is_refused(home, monkeypatch):
    monkeypatch.delenv("AXON_SESSION_PASSPHRASE", raising=False)
    daemon.start(workspace=home, chrome=False, wait=90)
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse")
    with pytest.raises(cl.DaemonError, match="AXON_SESSION_PASSPHRASE"):
        daemon.start(workspace=home, chrome=False, wait=90)
    daemon.stop(force=True)                                        # stopping it needs no matching passphrase
    assert daemon.start(workspace=home, chrome=False, wait=90).same_passphrase


def test_queue_and_traces_are_sealed_under_a_passphrase(tmp_path, monkeypatch):
    from axon.agent import trace
    from axon.agent.state import MessageQueue
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse")
    path = tmp_path / "queue.json"
    q = MessageQueue()
    q.bind(lambda: path)
    q.push("secret plan")
    assert path.read_text("utf-8").startswith("ENC:") and "secret plan" not in path.read_text("utf-8")

    monkeypatch.delenv("AXON_SESSION_PASSPHRASE")                  # without it the file is neither read nor destroyed
    other = MessageQueue()
    other.bind(lambda: path)
    assert other.restore() == 0
    other.push("x")
    other.clear()
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse")
    back = MessageQueue()
    back.bind(lambda: path)
    assert back.restore() == 1 and back.items[0].text == "secret plan"

    t = trace.TurnTrace.from_dict({"prompt": "secret plan"})
    trace.save_trace(tmp_path, "s1", t)
    raw = trace.trace_file(tmp_path, "s1").read_text("utf-8")
    assert raw.startswith("ENC:") and "secret plan" not in raw
    assert len(trace.load_traces(tmp_path, "s1")) == 1


def test_no_screen_log_under_a_passphrase(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from axon import cli
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AXON_SESSION_PASSPHRASE", "correct horse")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    agent = SimpleNamespace(settings=SimpleNamespace(screen_log=True, workspace=tmp_path), session=SimpleNamespace(active_session_id="s1"))
    monkeypatch.setattr("axon.ui.screen_log.click_expand_enabled", lambda s: False)
    assert cli._start_screen_log(agent) is None
