"""kill -9 at any point of a turn: the next start says what was cut, runs nothing again, and the chat can go on."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip("needs POSIX signals and terminals", allow_module_level=True)

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent / "e2e"), str(Path(__file__).parent / "web_e2e")]

from axon.features.dash_runtime import EventLog  # noqa: E402
from axon.providers.base import AssistantTurn, ToolUseBlock, Usage  # noqa: E402
from axon.runtime import states as S  # noqa: E402
from axon.runtime.api import open_core  # noqa: E402
from axon.session.store import SessionStore, iter_records  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="kill -9 is a POSIX thing")

CHILD = '''
import sys, time
from pathlib import Path
from axon.providers.base import AssistantTurn, ToolUseBlock, Usage
from axon.runtime.api import open_core
from axon.session.store import SessionStore
state, ws = sys.argv[1], Path(sys.argv[2])
core = open_core()
s = SessionStore(ws)
sid = s.open()
s.append_user("hello")
st = core.store
st.add_session(sid, str(ws), str(s._file(sid)))
row, _ = st.accept_input(sid, "the message", shown="the message", boot=core.boot_id, key="key-of-this-send", text_hash="h", run=True, event=(None, "input_state", {}))
run = row["run_id"]
def go(to):
    st.move_run(run, to, event=(None, "run_state", {"state": to}))
if state != "queued":
    go("starting")
if state in ("running", "waiting", "cancelling"):
    go("running")
    st.recorded(run)
    s.append_turn(AssistantTurn(blocks=[ToolUseBlock(id="c1", name="Bash", input={}), ToolUseBlock(id="c2", name="Bash", input={})], stop_reason="tool_use", usage=Usage()))
    for c in ("c1", "c2"):
        st.add_tool_call(sid, c, "Bash", "h", boot=core.boot_id, run_id=run)
    st.set_tool_call(sid, "c1", "in_progress")
if state == "waiting":
    st.add_request("ask1", sid, boot=core.boot_id, run_id=run, kind="approval", tool="Bash", args_hash="h", payload={}, expires=time.time() + 600, event=(None, "approval_request", {"id": "ask1"}))
if state == "cancelling":
    go("cancelling")
assert st.run(run)["state"] == state
print(sid, run, flush=True)
time.sleep(60)
'''


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    (tmp_path / "ws").mkdir()
    return tmp_path / "ws"


def _child(state, ws):
    p = subprocess.Popen([sys.executable, "-c", CHILD, state, str(ws)], stdout=subprocess.PIPE, text=True)
    return (p, *p.stdout.readline().split())


def _kill(p):
    p.send_signal(signal.SIGKILL)
    p.wait(10)
    p.stdout.close()


@pytest.mark.parametrize("state", S.LIVE)
def test_a_killed_process_leaves_an_interrupted_run(ws, state):
    p, sid, run = _child(state, ws)
    _kill(p)
    core = open_core()
    out = core.recover(EventLog)
    assert [(o["session"], o["runs"]) for o in out] == [(sid, [run])]
    assert core.store.run(run)["state"] == S.INTERRUPTED and not core.store.live_runs()
    s = SessionStore(ws)
    folder = s._file(sid).parent
    on_page = [json.loads(x) for x in (folder / "web-events.jsonl").read_text().splitlines()] if (folder / "web-events.jsonl").exists() else []
    if state in (S.QUEUED, S.STARTING):                      # the model never saw it: it waits for the person, once
        assert [w["text"] for w in core.waiting(sid)] == ["the message"] and out[0]["waiting"] == 1 and on_page == []
    else:
        assert core.waiting(sid) == [] and [e["type"] for e in on_page][-1] == "interrupted" and on_page[-1]["data"]["by"] == "restart"
        calls = {c["id"]: c["state"] for c in core.store.rows("SELECT id, state FROM tool_calls")}
        assert calls == {"c1": S.TOOL_UNKNOWN, "c2": S.TOOL_FAILED}
        last = list(iter_records(s._file(sid)))[-1]
        assert last["type"] == "tool_results" and [r["tool_use_id"] for r in last["data"]] == ["c1", "c2"]
        assert "may or may not have run" in last["data"][0]["content"] and "waiting to start, so it may not have run" in last["data"][1]["content"]
        said = s.read_conversation(sid).messages             # what the next request sends: every call has its result
        assert json.dumps(said).count("waiting to start") == 1 and json.dumps(said).count('"c2"') == 2
    if state == S.WAITING:
        row = core.store.request("ask1")
        assert (row["state"], row["choice"], row["answered_by"]) == (S.EXPIRED, "deny", "restart")
    again, new = core.store.accept_input(sid, "the message", boot=core.boot_id, key="key-of-this-send", text_hash="h", run=True)
    assert not new and not core.store.live_runs()            # the page sends it again: still nothing runs
    assert core.recover(EventLog) == []                      # and a second look changes nothing
    core.close()


def test_a_session_that_a_live_process_holds_is_left_alone(ws):
    p, sid, run = _child(S.WAITING, ws)
    core = open_core()
    try:
        assert core.recover(EventLog) == []
        # its start is called dead, but it still holds the lease
        with core.store.tx() as db:
            db.execute("UPDATE boots SET ended = 1 WHERE id != ?", (core.boot_id,))
        assert core.recover(EventLog) == []
        assert core.store.run(run)["state"] == S.WAITING and core.store.request("ask1")["state"] == S.PENDING
    finally:
        _kill(p)
        core.close()


def test_a_result_that_was_saved_early_is_kept(ws):
    from axon.providers.base import ToolResultBlock
    from axon.session.store import close_open_calls
    s = SessionStore(ws)
    sid = s.open()
    s.append_user("hi")
    s.append_turn(AssistantTurn(blocks=[ToolUseBlock(id="c1", name="Read", input={}), ToolUseBlock(id="c2", name="Bash", input={})],
                                stop_reason="tool_use", usage=Usage()))
    s.append_early_result(ToolResultBlock(tool_use_id="c1", content="the file"))
    path = s._file(sid)
    assert not close_open_calls(path, {})                    # this process has it open
    s.release()
    assert close_open_calls(path, {"c2": "not run"}) and close_open_calls(path, {})
    results = [r for r in iter_records(path) if r["type"] == "tool_results"]
    assert len(results) == 1 and [r["content"] for r in results[0]["data"]] == ["the file", "not run"]


# ── a real `axon dash`, killed in the middle of a turn ──

@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from app import App
    a = App(tmp_path_factory.mktemp("dash"))
    yield a
    a.close()


def _until(fn, what, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := fn():
            return got
        time.sleep(0.05)
    raise AssertionError(f"timed out: {what}")


def _wellformed(messages):
    """Every tool call has exactly one result, right after it."""
    for i, m in enumerate(messages):
        want = [c["id"] for c in m.get("tool_calls") or []]
        got = [x["tool_call_id"] for x in messages[i + 1:i + 1 + len(want)] if x.get("role") == "tool"]
        assert got == want
    return True


def test_killed_while_a_command_runs_it_is_not_run_again(app):
    def script(req):
        u = req.last_user_text()
        if "RUNIT" in u and not any(m.get("role") == "tool" for m in req.messages[-1:]):
            return [{"tool": "Bash", "args": {"command": "echo x >> ran.txt; sleep 30", "description": "Count"}}]
        return [{"text": "Went on."}]
    app.script(script)
    sid = app.api("/api/chat/new", {})["session"]
    app.api("/api/chat/send", {"text": "RUNIT", "session": sid, "client_id": "send-number-1"})
    ask = _until(lambda: app.api(f"/api/chat/state?session={sid}&create=0")["asks"], "the permission request")[0]
    assert app.http("POST", "/api/chat/approval", {"session": sid, "id": ask["id"], "choice": "once", "args_hash": "0" * 64})[0] == 409
    app.api("/api/chat/approval", {"session": sid, "id": ask["id"], "choice": "once", "args_hash": ask["args_hash"]})
    _until(lambda: (app.ws / "ran.txt").exists(), "the command to start")
    app.api("/api/chat/send", {"text": "a second message", "session": sid, "client_id": "send-number-2"})
    app.stop(signal.SIGKILL)
    app.start()
    st = app.api(f"/api/chat/state?session={sid}&create=0")
    assert st["none"] and [w["text"] for w in st["unsent"]] == ["a second message"]      # shown, not run
    again = app.api("/api/chat/send", {"text": "RUNIT", "session": sid, "client_id": "send-number-1"})
    assert again["repeated"] and app.api(f"/api/chat/state?session={sid}&create=0").get("none")
    assert app.http("POST", "/api/chat/approval", {"session": sid, "id": ask["id"], "choice": "deny"})[0] == 409
    events = app.api(f"/api/session/{sid}/events")["events"]
    assert any(e["type"] == "interrupted" and e["data"].get("by") == "restart" for e in events)
    sent = app.api("/api/chat/send", {"session": sid, "input": st["unsent"][0]["input"]})
    assert sent["queued"] is False
    assert app.http("POST", "/api/chat/send", {"session": sid, "input": st["unsent"][0]["input"]})[0] == 409
    end = _until(lambda: (s := app.api(f"/api/chat/state?session={sid}&create=0")) and not s["busy"] and s, "the next turn")
    assert end["unsent"] == [] and (app.ws / "ran.txt").read_text() == "x\n"
    req = app.llm.requests[-1]
    assert _wellformed(req.messages) and "may or may not have run" in json.dumps(req.messages) and "a second message" in req.last_user_text()


def test_killed_while_it_waits_for_an_answer(app):
    from app import rules
    app.script(rules)
    sid = app.api("/api/chat/new", {})["session"]
    app.api("/api/chat/send", {"text": "TOUCH", "session": sid})                       # an old page: no key
    ask = _until(lambda: app.api(f"/api/chat/state?session={sid}&create=0")["asks"], "the permission request")[0]
    app.stop(signal.SIGKILL)
    app.start()
    st, _, raw = app.http("POST", "/api/chat/approval", {"session": sid, "id": ask["id"], "choice": "once"})
    assert st == 409 and "restarted" in json.loads(raw)["error"]
    assert not (app.ws / "made1.txt").exists()
    app.api("/api/chat/send", {"text": "hello", "session": sid})
    _until(lambda: not app.api(f"/api/chat/state?session={sid}&create=0")["busy"], "the next turn")
    assert _wellformed(app.llm.requests[-1].messages) and not (app.ws / "made1.txt").exists()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_a_polite_stop_ends_the_turn_and_its_commands(app, sig):
    marks = app.ws / f"pid{int(sig)}.txt"
    app.script(lambda req: [{"tool": "Bash", "args": {"command": f"echo $$ > {marks.name}; sleep 300", "description": "Wait"}}])
    sid = app.api("/api/chat/new", {})["session"]
    app.api("/api/chat/send", {"text": "go", "session": sid})
    ask = _until(lambda: app.api(f"/api/chat/state?session={sid}&create=0")["asks"], "the permission request")[0]
    app.api("/api/chat/approval", {"session": sid, "id": ask["id"], "choice": "once"})
    pid = int(_until(lambda: marks.exists() and marks.read_text().strip(), "the command to start"))
    proc = app.proc
    app.stop(sig)
    assert proc.returncode == 0, (app.root / "dash.log").read_text()[-1500:]

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    _until(gone, "the command to end", 10)
    app.start()
    events = app.api(f"/api/session/{sid}/events")["events"]
    assert [e["data"].get("by") for e in events if e["type"] == "interrupted"] == [None]        # the turn said so itself


def test_two_sends_at_once_with_one_key_start_one_turn(app):
    from app import rules
    app.script(rules)
    sid = app.api("/api/chat/new", {})["session"]
    before, got = len(app.llm.requests), []
    ts = [threading.Thread(target=lambda: got.append(app.api("/api/chat/send", {"text": "one time", "session": sid, "client_id": "same-key-9"}))) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert len(got) == 6 and sum("repeated" not in g for g in got) == 1 and {g["session"] for g in got} == {sid}
    _until(lambda: not app.api(f"/api/chat/state?session={sid}&create=0")["busy"], "the turn")
    users = [e for e in app.api(f"/api/session/{sid}/events")["events"] if e["type"] == "user"]
    assert len(users) == 1 and len([r for r in app.llm.requests[before:] if "one time" in r.last_user_text()]) == 1
    st, _, raw = app.http("POST", "/api/chat/send", {"text": "other", "session": sid, "client_id": "same-key-9"})
    assert st == 409 and app.http("POST", "/api/chat/send", {"text": "x", "session": sid, "client_id": "short"})[0] == 400
