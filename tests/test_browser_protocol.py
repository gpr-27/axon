"""What the bridge promises the agent about each command: which tab, how long, and what is known when it ends."""
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest
from fakes import FakeProvider, scripted

from axon.errors import ToolError
from axon.features import browser_bridge as bb


@pytest.fixture(autouse=True)
def bridge(monkeypatch):
    monkeypatch.setattr(bb, "_vault", lambda: None)
    monkeypatch.setattr(bb, "_BRIDGE", bb.Bridge())
    monkeypatch.setattr(bb, "AUTO_OBSERVE", False)
    yield bb.get_bridge()
    bb.TOOLS.clear()


def serve(**kw):
    s = bb.make_server(port=0, token="t0k", **kw)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    return s


@pytest.fixture
def server():
    s = serve()
    yield s
    s.shutdown()
    s.server_close()


def post(server, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=15)
    c.request("POST", path, json.dumps(body or {}), {"Authorization": "Bearer t0k", "Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    raw = r.read()
    c.close()
    return r.status, json.loads(raw) if raw and raw[:1] == b"{" else raw


class Call(threading.Thread):
    def __init__(self, bridge, action, params=None, **kw):
        super().__init__(daemon=True)
        self.out, self.err, self.t0 = None, "", time.monotonic()

        def run():
            try:
                self.out = bridge.call(action, params or {}, **kw)
            except ToolError as e:
                self.err = str(e)
            self.seconds = time.monotonic() - self.t0
        self.run = run
        self.start()

    def end(self, timeout=5):
        self.join(timeout)
        assert not self.is_alive()
        return self


def take(bridge, panel="tab1", have=(), wait=2.0):
    return bridge.next_command(wait=wait, panel=panel, page="pg", have=list(have), exact=True)


def seen(bridge, *panels):
    for p in panels:
        assert take(bridge, p, wait=0) is None


# ─── deadlines ────────────────────────────────────────────────────────────

def test_a_command_carries_its_tab_and_the_time_it_has_left(bridge):
    seen(bridge, "tab1")
    c = Call(bridge, "click", {"ref": "e1"}, owner="tab1", timeout=5)
    cmd = take(bridge)
    assert cmd["tab"] == 1 and 0 < cmd["deadline_ms"] <= 5000
    assert bridge.progress(cmd["id"], "acting") and bridge.deliver(cmd["id"], True, "ok", "")
    assert c.end().out == "ok"


def test_waiting_for_the_person_stops_the_clock_and_a_late_approval_is_refused(bridge):
    seen(bridge, "tab1")
    c = Call(bridge, "click", owner="tab1", timeout=0.5)
    cid = take(bridge)["id"]
    assert bridge.progress(cid, "waiting")
    time.sleep(1.0)
    assert c.is_alive()
    assert bridge.progress(cid, "running")
    assert "Nothing was done" in c.end().err
    assert bridge.progress(cid, "acting") is False                       # the panel must not act on it any more
    assert take(bridge) == {"type": "cancel", "ids": [cid]}              # and is told to close the card


def test_a_started_action_without_an_answer_is_unknown(bridge):
    seen(bridge, "tab1")
    c = Call(bridge, "click", owner="tab1", timeout=0.4)
    bridge.progress(take(bridge)["id"], "acting")
    assert "Check the page with BrowserRead before you try again" in c.end().err
    assert take(bridge)["type"] == "cancel"
    r = Call(bridge, "read", owner="tab1", timeout=0.4)
    bridge.progress(take(bridge)["id"], "acting")
    assert "Unknown" not in r.end().err                                  # reading twice does no harm


def test_an_older_panel_never_claims_that_nothing_happened(bridge):
    bridge.next_command(wait=0, panel="tab1")
    c = Call(bridge, "click", owner="tab1", timeout=0.4)
    assert bridge.next_command(wait=2, panel="tab1")["action"] == "click"
    assert "Unknown result" in c.end().err


# ─── panels that go away ──────────────────────────────────────────────────

def test_a_dead_poll_loses_nothing(server, bridge):
    s = socket.create_connection(server.server_address)
    body = json.dumps({"panel": "tab1", "proto": 2, "page": "pg", "have": []}).encode()
    s.sendall(b"POST /browser/poll HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer t0k\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    while not bridge.panel_connected("tab1"):
        time.sleep(0.01)
    s.close()
    c = Call(bridge, "read", owner="tab1", timeout=5)
    time.sleep(0.2)
    status, cmd = post(server, "/browser/poll", {"panel": "tab1", "proto": 2, "page": "pg", "have": []})
    assert status == 200 and cmd["action"] == "read"
    post(server, "/browser/result", {"id": cmd["id"], "ok": True, "result": "hello"})
    assert c.end().out == "hello"


def test_a_command_that_never_arrived_is_handed_over_again(bridge):
    seen(bridge, "tab1")
    c = Call(bridge, "read", owner="tab1", timeout=5)
    first = take(bridge)
    assert take(bridge, have=[first["id"]], wait=0) is None              # it has it: not twice
    assert take(bridge, have=[], wait=0)["id"] == first["id"]
    bridge.deliver(first["id"], True, "x", "")
    assert c.end().out == "x"


def test_a_command_whose_card_a_restarted_worker_lost_is_asked_again(bridge):
    seen(bridge, "tab1")
    threading.Thread(target=lambda: bridge.call("click", {"ref": "e1"}, owner="tab1", timeout=5), daemon=True).start()
    first = take(bridge)
    assert bridge.progress(first["id"], "waiting")                       # a card is open; then the worker is gone
    assert take(bridge, have=[])["id"] == first["id"]
    bridge.deliver(first["id"], True, "clicked", "")


def test_closing_the_tab_fails_its_commands_at_once_and_only_its_own(server, bridge):
    seen(bridge, "tab1", "tab2")
    a, b = Call(bridge, "read", owner="tab1", timeout=30), Call(bridge, "read", owner="tab2", timeout=30)
    time.sleep(0.1)
    post(server, "/browser/panel_closed", {"panel": "tab1", "page": "pg"})   # only the panel: the worker serves its tab on
    time.sleep(0.2)
    assert a.is_alive()
    post(server, "/browser/panel_closed", {"panel": "tab1"})                 # the tab is gone
    assert "closed" in a.end(1).err and a.seconds < 1.5 and b.is_alive()
    bridge.deliver(take(bridge, "tab2")["id"], True, "b", "")
    assert b.end().out == "b"


def test_an_old_page_that_closes_does_not_end_the_new_one(bridge):
    bridge.next_command(wait=0, panel="tab1", page="old", exact=True)
    bridge.next_command(wait=0, panel="tab1", page="new", exact=True)
    c = Call(bridge, "read", owner="tab1", timeout=5)
    assert bridge.next_command(wait=0.2, panel="tab1", page="old", exact=True) is None
    assert bridge.drop_panel("tab1", "old") is False and bridge.panel_connected("tab1")
    bridge.deliver(bridge.next_command(wait=2, panel="tab1", page="new", exact=True)["id"], True, "new", "")
    assert c.end().out == "new"


# ─── which tab ────────────────────────────────────────────────────────────

def test_a_terminal_session_stays_on_the_tab_it_started_in(bridge):
    seen(bridge, "tab1", "tab2")
    active = [2]
    stop = threading.Event()
    ran = []

    def panel(name):
        while not stop.is_set():
            cmd = take(bridge, name, wait=0.1)
            if cmd and cmd.get("id"):
                if cmd["action"] != "active_tab":
                    ran.append(name)
                bridge.deliver(cmd["id"], True, str(active[0]) if cmd["action"] == "active_tab" else name, "")
    for n in ("tab1", "tab2"):
        threading.Thread(target=panel, args=(n,), daemon=True).start()
    try:
        assert bridge.call("read", {}, session="s") == "tab2"
        active[0] = 1                                                    # the user looks at another tab meanwhile
        assert bridge.call("click", {}, session="s") == "tab2"
        assert bridge.call("read", {"tab_id": 1}, session="s") == "tab1"  # a named tab is that tab
        assert bridge.call("read", {}, session="other") == "tab1"
        active[0] = 7
        with pytest.raises(ToolError, match="several tabs"):
            bridge.call("read", {}, session="third")
        bridge.drop_panel("tab2")
        with bridge._cv:                                                 # the panel thread above would count as reopened
            bridge.panel_poll.pop("tab2", None)
            bridge._open["tab2"] = 0
            with pytest.raises(ToolError, match="is closed"):
                bridge.route("click", {}, "s")
    finally:
        stop.set()


# ─── Stop ─────────────────────────────────────────────────────────────────

def chat(server, prompt="click it", chat_id="c1", panel="tab1"):
    out = {}

    def run():
        out["reply"] = post(server, "/browser/chat", {"prompt": prompt, "chat_id": chat_id, "panel": panel, "observe": "off"})[1].decode()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


def test_stop_wakes_the_waiting_call_and_asks_the_model_nothing_more(tmp_path, bridge):
    defaults = bb.panel_defaults(tmp_path / "ws")
    defaults.provider_instance = model = FakeProvider(scripted(("BrowserClick", {"ref": "e1"}), "more", "even more"))
    server = serve(defaults=defaults)
    try:
        seen(bridge, "tab1")
        t, out = chat(server)
        cmd = take(bridge, wait=20)
        assert cmd["action"] == "click"
        t0 = time.monotonic()
        assert post(server, "/browser/cancel", {"chat_id": "c1", "panel": "tab1"})[1]["ok"]
        t.join(5)
        assert not t.is_alive() and time.monotonic() - t0 < 1.5
        time.sleep(0.3)
        assert len(model.requests) == 1 and not server.turns
    finally:
        server.shutdown()
        server.server_close()


def test_a_stopped_or_failed_turn_gets_no_second_try():
    for ev in ({"type": "result", "stop_reason": "interrupted", "is_error": True}, {"type": "result", "stop_reason": "error", "is_error": True}):
        assert bb._stream_turn(iter([ev]), lambda e: None, bb._Deeds("open it")) is True


def test_stop_before_the_model_is_asked(tmp_path, bridge, monkeypatch):
    defaults = bb.panel_defaults(tmp_path / "ws")
    defaults.provider_instance = model = FakeProvider(scripted("never"))
    server = serve(defaults=defaults)
    real = server.chat_session

    def slow(*a, **k):
        server.cancel_chat("c1")
        return real(*a, **k)
    monkeypatch.setattr(server, "chat_session", slow)
    try:
        t, out = chat(server)
        t.join(20)
        assert "Stopped." in out["reply"] and model.requests == []
    finally:
        server.shutdown()
        server.server_close()


# ─── approvals ────────────────────────────────────────────────────────────

def test_a_tool_that_needs_approval_asks_in_the_panel(bridge):
    agent = type("A", (), {"_axon_panel": "tab1"})()
    ask = bb._panel_approver(agent)
    for answer, want in (("Allow", "once"), ("Allow for this chat", "always"), ("Deny", "deny"), ("?", "deny")):
        seen(bridge, "tab1")
        got = []
        t = threading.Thread(target=lambda: got.append(ask("mcp__github__create_issue", {"title": "x"}, None)), daemon=True)  # noqa: B023
        t.start()
        cmd = take(bridge)
        assert cmd["action"] == "approve" and cmd["params"]["what"] == "use github: create issue" and cmd["params"]["lines"] == ["title: x"]
        bridge.deliver(cmd["id"], True, answer, "")
        t.join(5)
        assert got == [want]
    bridge.drop_panel("tab1")
    assert ask("WebFetch", {}, None) == "deny"                           # nobody to ask


# ─── pairing and the daemon ───────────────────────────────────────────────

EXT = {"Origin": f"chrome-extension://{bb.EXTENSION_ID}", "Authorization": ""}


def test_a_pairing_code_works_once_and_not_after_wrong_tries(server):
    code = post(server, "/browser/pair_code")[1]["code"]
    assert post(server, "/browser/pair_code", headers={"Authorization": ""})[0] == 401
    assert post(server, "/browser/pair", {"code": code}, {"Authorization": "", "Origin": "https://evil.example"})[0] == 403
    assert post(server, "/browser/pair", {"code": code.lower().replace("-", " ")}, EXT) == (200, {"token": "t0k"})
    assert post(server, "/browser/pair", {"code": code}, EXT)[0] == 403
    code = server.new_code()
    for _ in range(bb.CODE_TRIES):
        assert post(server, "/browser/pair", {"code": "WRONGONE"}, EXT)[0] == 403
    assert post(server, "/browser/pair", {"code": code}, EXT)[0] == 403
    server._code[1:] = [time.monotonic() - 1, 5]
    assert post(server, "/browser/pair", {"code": code}, EXT)[0] == 403


def test_the_token_is_kept_private_and_survives_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "h"))
    a = bb.make_server(port=0)
    b = bb.make_server(port=0)
    assert a.token == b.token and len(a.token) >= 20
    if os.name != "nt":
        assert bb.token_file().stat().st_mode & 0o077 == 0
    a.server_close(), b.server_close()


def test_the_native_host_gives_the_token_only_for_our_own_bridge(server, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "h"))
    port = server.server_address[1]
    answers = []
    monkeypatch.setattr(bb, "_write_native", answers.append)
    monkeypatch.setattr(bb, "_read_native", lambda: {"cmd": "pair", "port": port})
    bb.native_main()
    assert answers[-1]["ok"] is False and answers[-1]["need_code"] and "token" not in answers[-1]
    monkeypatch.setenv("AXON_BROWSER_TOKEN", "t0k")
    bb.native_main()
    assert answers[-1] == {"ok": True, "port": port, "token": "t0k"}


def test_stop_asks_the_daemon_and_never_signals_a_stored_pid(server, tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("AXON_BROWSER_TOKEN", "t0k")
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    port = server.server_address[1]
    info = {"pid": os.getpid(), "port": port, "version": "x"}
    bb._write_private(bb.daemon_file(), json.dumps({**info, "id": "another"}))
    assert bb.stop_daemon() is False and bb.bridge_alive(port)
    bb._write_private(bb.daemon_file(), json.dumps(info))                # an older format whose pid is now another program
    assert bb.stop_daemon() is False and not bb.daemon_file().exists()
    bb._write_private(bb.daemon_file(), json.dumps({**info, "id": server.instance}))
    assert bb.stop_daemon() is True and not bb.daemon_file().exists() and killed == []


RUN = """
import sys
from axon.features import vault
vault.api_keys_for_environ = lambda names: {}
from axon.features import browser_bridge as bb
bb._vault = lambda: None
sys.exit(bb.browser_main(["--daemon", "--port", sys.argv[1]]))
"""


@pytest.mark.skipif(os.name == "nt", reason="signals and owner-only files are for macOS and Linux")
def test_a_real_daemon_ends_on_request_and_on_a_signal_and_tidies_up(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "h"))
    for name in ("AXON_OFFLINE", "AXON_NO_UPDATE_CHECK"):
        monkeypatch.setenv(name, "1")
    monkeypatch.setenv("AXON_API_KEY", "sk-test")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    for stop in ("request", "signal"):
        proc = subprocess.Popen([sys.executable, "-c", RUN, str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            end = time.monotonic() + 60
            while not bb.daemon_file().exists():
                assert proc.poll() is None and time.monotonic() < end, proc.stderr.read()
                time.sleep(0.1)
            assert bb.daemon_file().stat().st_mode & 0o077 == 0
            while bb.own_token(port) is None:
                assert time.monotonic() < end
                time.sleep(0.1)
            assert bb.stop_daemon() if stop == "request" else proc.send_signal(signal.SIGTERM) is None
            assert proc.wait(20) == 0
            assert not bb.daemon_file().exists() and not bb.stop_daemon()
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.stderr.close()


def test_the_agent_cannot_add_files_it_may_upload(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "h"))
    for key in ("file:resume", " FILE:x"):
        with pytest.raises(ToolError, match="only be added by the user"):
            bb.BrowserProfileTool().run({"set": {key: "/etc/passwd"}}, None)
    assert "/etc/passwd" not in bb.BrowserProfileTool().run({}, None)
