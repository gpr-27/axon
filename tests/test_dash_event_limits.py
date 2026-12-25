"""Events are limited in bytes, a client that stops reading is cut off, and no part of a streamed secret reaches the disk."""
import json
import random
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "e2e"))

from axon.features import dash_runtime as dr  # noqa: E402
from axon.features.dash_runtime import EventHub, EventLog, Runtime, evict_idle  # noqa: E402
from test_dash_event_numbers import Agent  # noqa: E402
from test_dashboard import c, env, server  # noqa: E402,F401

SECRET = "sk-ant-api03-" + "A1b2C3d4E5f6" * 6


def test_the_buffer_is_limited_in_bytes():
    hub = EventHub(cap=100_000, max_bytes=1_000_000)
    for i in range(500):
        hub.emit("tool_result", {"content": "x" * 20_000, "i": i})
    assert hub.bytes <= 1_000_000 and 20 < len(hub.buf) < 60 and len(hub.buf) == len(hub.sizes) and hub.bytes == sum(hub.sizes)
    events, gap = hub.read(0, timeout=0)
    assert gap and events[-1][0] == 500
    hub.emit("tool_result", {"content": "x" * 3_000_000})            # one that is bigger than all of it is still sent
    assert len(hub.buf) == 1 and hub.read(500, timeout=0)[0][0][0] == 501


def test_a_reader_that_stops_is_dropped_and_no_event_is():
    hub, cut = EventHub(max_bytes=4_000_000, reader_bytes=500_000), []
    slow, quick = hub.follow(0, lambda: cut.append("slow")), hub.follow(0, lambda: cut.append("quick"))
    got = []
    for i in range(100):
        hub.emit("note", {"m": "x" * 10_000})
        got += [n for n, _ in quick.read(0)[0]]
    assert cut == ["slow"] and slow.dropped and not quick.dropped and hub.readers == {quick}
    assert got == list(range(1, 101)) and [n for n, _ in hub.buf] == got
    back, seen = hub.follow(80), []                                  # it comes back with its last number: nothing is missing
    while batch := back.read(0)[0]:
        seen += [n for n, _ in batch]
    assert seen == list(range(81, 101))


def test_a_reader_gets_big_backlogs_in_parts_and_each_event_once():
    hub = EventHub(max_bytes=8_000_000, reader_bytes=8_000_000)
    for i in range(300):
        hub.emit("note", {"m": "x" * 10_000})
    r, seen, most = hub.follow(0), [], 0
    while batch := r.read(0)[0]:
        most = max(most, len(batch))
        seen += [n for n, _ in batch]
    assert seen == list(range(1, 301)) and most < 150
    late = EventHub(max_bytes=8_000_000, reader_bytes=1_000_000)
    for i in range(300):
        late.emit("note", {"m": "x" * 10_000})
    events, gap = late.follow(0).read(0)
    assert gap and events[0][0] > 200                                # too far behind from the start: told so, and given the newest


def test_a_stalled_connection_is_closed_while_memory_stays_bounded(server, c, monkeypatch):
    rt = server.new_runtime()
    rt.hub.max_bytes, rt.hub.reader_bytes = 6_000_000, 2_000_000
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", server.port))
    s.sendall((f"GET /api/events?session={rt.key}&k={server.signins.page_key()} HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nCookie: axon_dash={c.cookie}\r\n\r\n").encode())
    assert s.recv(200).startswith(b"HTTP/1.1 200")
    end = time.monotonic() + 10
    while not rt.hub.readers and time.monotonic() < end:
        time.sleep(0.01)
    (reader,) = rt.hub.readers
    for i in range(1000):                                            # the client reads nothing of this
        rt.hub.emit("tool_result", {"content": "x" * 20_000})
        assert rt.hub.bytes <= 6_000_000
    assert reader.dropped and not rt.hub.readers
    s.settimeout(10)
    try:
        while s.recv(1 << 20):
            pass                                                     # what the kernel still held, and then the end
    except ConnectionResetError:
        pass
    s.close()


def test_an_old_number_gets_a_snapshot_and_then_live_events(server, c):
    rt = server.new_runtime()
    rt.hub.max_bytes = 100_000
    for i in range(50):
        rt.hub.emit("note", {"m": "x" * 10_000, "i": i})
    conn, r = c.raw("GET", f"/api/events?session={rt.key}&since=3&epoch={rt.hub.epoch}")
    body = r.read().decode()
    conn.close()
    assert "event: gap" in body and "data: {\"i\"" not in body       # the page reads the record again ...
    snap = c.json(f"/api/session/{rt.session_id}/events?tail=1")
    assert snap["seq"] == 50
    rt.hub.emit("note", {"m": "live"})
    assert [n for n, _ in rt.hub.follow(snap["seq"]).read(0)[0]] == [51]          # ... and goes on from its number


# ── secrets in streamed text ──

def _disk(rt):
    folder = rt.event_log().folder
    return "".join(p.read_text() for p in folder.rglob("*") if p.is_file()) + json.dumps(rt.core.store.rows("SELECT json FROM events"))


def _pieces(text, size):
    return [text[i:i + size] for i in range(0, len(text), size)]


def _leaks(text, secret=SECRET, n=12):
    return [secret[i:i + n] for i in range(len(secret) - n + 1) if secret[i:i + n] in text]


@pytest.mark.parametrize("size", [1, 3, 7, 40])
@pytest.mark.parametrize("roll", ["always", "never"])
def test_a_secret_split_across_deltas_is_not_stored(tmp_path, monkeypatch, size, roll):
    monkeypatch.setattr(EventLog, "ROLL_S", 0.0 if roll == "always" else 1e9)
    rt = Runtime("", Agent(tmp_path), tmp_path)
    text = f"Here is the key: {SECRET} and\npassword: hunter2hunter2 then more words. " + "Plain text goes on here. " * 20
    for piece in _pieces(text, size):
        rt.hub.emit("text_delta", {"text": piece})
        assert not _leaks(_disk(rt)) and not _leaks(json.dumps(rt.snapshot()), n=30)      # a start too short to be known as one may show live
    rt.hub.emit("turn_end", {})
    stored = "".join(e["data"]["text"] for e in rt.snapshot()["events"] if e["type"] == "text_delta")
    assert stored == EventLog._clean(text) and "hunter2" not in _disk(rt) and not _leaks(_disk(rt))
    assert stored.count("Plain text goes on here.") == 20


@pytest.mark.parametrize("cut", [5, 20, 60, 90])
def test_a_secret_with_an_event_in_its_middle_is_not_stored(tmp_path, cut):
    """The person sends a message while the model writes a key: the text is stored in two parts."""
    rt = Runtime("", Agent(tmp_path), tmp_path)
    text = f"The key is {SECRET} so take care."
    rt.hub.emit("text_delta", {"text": text[:cut]})
    rt.hub.emit("queued", {"id": 1, "text": "wait"})
    rt.hub.emit("text_delta", {"text": text[cut:]})
    rt.hub.emit("turn_end", {})
    assert not _leaks(_disk(rt), n=20) and "so take care." in _disk(rt)
    assert SECRET[-20:] not in _disk(rt)


def test_a_private_key_that_streams_for_long_is_not_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(EventLog, "ROLL_S", 0.0)
    rt = Runtime("", Agent(tmp_path), tmp_path)
    body = "\n".join("".join(random.Random(i).choices("ABCDEFGHabcdefgh0123456789+/", k=64)) for i in range(25))
    text = f"Look:\n-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----\nThat was it.\n"
    for piece in _pieces(text, 9):
        rt.hub.emit("text_delta", {"text": piece})
        assert not any(line in _disk(rt) for line in body.split("\n"))
    rt.hub.emit("turn_end", {})
    assert "That was it." in _disk(rt) and not any(line in _disk(rt) for line in body.split("\n"))


def test_text_without_an_end_is_stored_after_a_while(tmp_path, monkeypatch):
    monkeypatch.setattr(EventLog, "ROLL_S", 0.0)
    rt = Runtime("", Agent(tmp_path), tmp_path)
    for _ in range(80):
        rt.hub.emit("text_delta", {"text": "x" * 1000})             # one word: nowhere to cut it safely
    assert len(rt.event_log()._pending["data"]["text"]) <= dr.HELD_MOST and "xxxx" in _disk(rt)


# ── chats nobody looks at ──

class Srv:
    def __init__(self, rts):
        self.lock, self.rts, self.default_rt = threading.Lock(), rts, None


def test_only_chats_that_do_nothing_are_closed(tmp_path):
    rts = {}
    for i in range(8):
        a = Agent(tmp_path / str(i))
        rts[str(i)] = rt = Runtime(str(i), a, tmp_path)
        rt.hub.last -= 10_000 - i
    rts["0"].agent.busy = True
    rts["1"].hub.follow(0)
    rts["2"].pending["x"] = object()
    rts["3"].agent.message_queue = [1]
    rts["4"].hub.emit("note", {})
    srv = Srv(dict(rts))
    srv.default_rt = rts["5"]
    assert evict_idle(srv, keep=5) == []
    assert evict_idle(srv, keep=1) == ["6"] and rts["6"].hub.closed and "7" in srv.rts


def test_a_running_command_shows_its_last_lines_and_leaves_no_record(tmp_path):
    from types import SimpleNamespace

    from axon.features.dash_runtime import Runtime
    rt = Runtime("", SimpleNamespace(on_event=None, settings=SimpleNamespace(workspace=tmp_path)), tmp_path)
    rt.attach()
    for i in range(3000):
        rt.agent.on_tool_output("c1", f"line {i}\n")
    rt.agent.on_tool_output("c1", "10%\r55%")
    end = time.monotonic() + 5
    while time.monotonic() < end and not any("55%" in d.get("text", "") for _, d in rt.hub.buf):
        time.sleep(0.02)
    sent = [d for _, d in rt.hub.buf if d["type"] == "tool_output"]
    assert len(sent) <= 6 and all(len(d["text"]) <= Runtime.OUTPUT_TAIL for d in sent)      # not one event per line
    assert sent[-1]["text"].endswith("line 2999\n55%") and sent[-1]["lines"] == 3000
    log = EventLog(tmp_path / "log")
    log.append("tool_output", sent[-1])
    assert log.read() == []
    rt.detach()
    assert rt.agent.on_tool_output is None
