"""A chat of the dashboard on the runtime store: approvals that fail closed, rules that release others, and many chats at once."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "e2e"))

from axon import storage  # noqa: E402
from axon.features import dash_runtime as dr  # noqa: E402
from axon.features.dash_common import DashError  # noqa: E402
from axon.features.dash_runtime import AlreadySettled, EventLog, Runtime  # noqa: E402
from axon.runtime import states as S  # noqa: E402
from axon.runtime.api import RuntimeCore, _owner  # noqa: E402
from axon.runtime.asking import asking  # noqa: E402
from axon.runtime.store import Store, StoreError  # noqa: E402
from test_dash_ask_once import Decision, _events, _open  # noqa: E402
from test_dashboard import c, env, llm, server  # noqa: E402,F401


@pytest.fixture
def rt(tmp_path):
    return Runtime("", None, tmp_path)


def _broken(*_a, **_k):
    raise StoreError("disk full")


def _wait(fn, what, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := fn():
            return got
        time.sleep(0.02)
    raise AssertionError(f"timed out: {what}")


# ── approvals ──

def test_a_request_that_cannot_be_stored_is_refused(rt, monkeypatch):
    monkeypatch.setattr(rt.core.store, "add_request", _broken)
    assert rt.approver("Bash", {"command": "ls"}, Decision()) == "deny"
    assert not rt.pending and not _events(rt, "approval_request") and "refused" in _events(rt, "note")[0]["message"]


def test_an_answer_that_cannot_be_stored_allows_nothing(rt, monkeypatch):
    t, box, aid = _open(rt, "approval")
    real = rt.core.store.settle_request
    monkeypatch.setattr(rt.core.store, "settle_request", _broken)
    with pytest.raises(DashError) as e:
        rt.answer(aid, "once")
    assert e.value.status == 503 and t.is_alive() and aid in rt.pending
    monkeypatch.setattr(rt.core.store, "settle_request", real)
    rt.answer(aid, "once")
    t.join(5)
    assert box["r"] == "once"


def test_an_answer_that_cannot_be_read_back_is_a_refusal(rt, monkeypatch):
    t, box, aid = _open(rt, "approval")
    monkeypatch.setattr(rt.core.store, "request", _broken)
    rt.answer(aid, "once")
    t.join(5)
    assert box["r"] == "deny"


def test_stop_ends_the_wait_even_when_the_store_is_broken(rt, monkeypatch):
    t, box, aid = _open(rt, "approval")
    monkeypatch.setattr(rt.core.store, "settle_request", _broken)
    rt.cancel()
    t.join(5)
    assert box["r"] == "deny" and not rt.pending and _events(rt, "approval_resolved")[0]["by"] == "stop"


def test_an_answer_counts_for_the_arguments_that_were_shown(rt):
    args, box = {"command": "ls"}, {}
    t = threading.Thread(target=lambda: box.update(r=rt.approver("Bash", args, Decision())), daemon=True)
    t.start()
    (shown,) = _wait(lambda: _events(rt, "approval_request"), "the request")
    aid = shown["id"]
    assert shown["args_hash"] == S.args_hash("Bash", {"command": "ls"})
    with pytest.raises(DashError) as e:
        rt.answer(aid, "once", args_hash=S.args_hash("Bash", {"command": "rm -rf /"}))
    assert e.value.status == 409 and not isinstance(e.value, AlreadySettled) and aid in rt.pending
    args["command"] = "rm -rf /"                                   # something changes them while the person reads
    rt.answer(aid, "once", args_hash=shown["args_hash"])
    t.join(5)
    assert box["r"] == "deny"


@pytest.mark.parametrize("choice", ["always", "rule"])
def test_a_hard_ask_cannot_be_allowed_for_good(rt, choice):
    class Hard(Decision):
        hard = True
    box = {}
    t = threading.Thread(target=lambda: box.update(r=rt.approver("Bash", {"command": "ls"}, Hard())), daemon=True)
    t.start()
    (shown,) = _wait(lambda: _events(rt, "approval_request"), "the request")
    assert shown["hard"] is True
    rt.answer(shown["id"], choice)
    t.join(5)
    assert box["r"] == "once"


def test_always_in_this_chat_covers_the_command_not_every_command(rt, tmp_path):
    from axon.config import Settings
    from axon.permissions import PermissionEngine
    rt.agent = SimpleNamespace(permissions=PermissionEngine(Settings(workspace=tmp_path)), settings=Settings(workspace=tmp_path))
    box = {}
    t = threading.Thread(target=lambda: box.update(r=rt.approver("Bash", {"command": "git push origin"}, Decision())), daemon=True)
    t.start()
    (shown,) = _wait(lambda: _events(rt, "approval_request"), "the request")
    assert shown["rule"] == shown["chat_rule"] == "Bash(git push:*)"
    rt.answer(shown["id"], "always")
    t.join(5)
    assert box["r"] == "once" and [str(e.rule) for e in rt.agent.permissions.session_rules] == ["Bash(git push:*)"]


def test_a_device_called_like_one_of_axons_own_words(rt):
    t, box, aid = _open(rt, "approval")
    rt.answer(aid, "once", by="stop")
    t.join(5)
    assert box["r"] == "once"
    with pytest.raises(AlreadySettled, match='answered on "stop"'):
        rt.answer(aid, "deny", by="Priya's tablet")


def test_a_new_rule_releases_only_the_requests_that_it_covers(rt):
    rules, box = set(), {}

    def ask(name, cmd):
        with asking(lambda: cmd in rules):
            box[name] = rt.approver("Bash", {"command": cmd}, Decision())
    ts = {n: threading.Thread(target=ask, args=(n, cmd), daemon=True) for n, cmd in (("a", "git status"), ("b", "git status"), ("c", "rm x"))}
    for t in ts.values():
        t.start()
    _wait(lambda: len(rt.pending) == 3, "three requests")
    rows = {r["id"]: r for r in rt.core.requests()}
    first = next(i for i, r in rows.items() if "git status" in r["input"])
    rules.add("git status")
    time.sleep(1.2)
    assert len(rt.pending) == 3                                    # a rule alone does nothing: the person's answer does
    rt.answer(first, "rule")
    _wait(lambda: len(rt.pending) == 1, "the other one")
    ts["a"].join(5), ts["b"].join(5)
    assert sorted([box["a"], box["b"]]) == ["once", "rule"] and "c" not in box
    assert [e["by"] for e in _events(rt, "approval_resolved")] == ["this computer", "rule"]
    (left,) = rt.pending
    rt.answer(left, "deny")
    ts["c"].join(5)
    assert box["c"] == "deny"


@pytest.mark.parametrize("by_hook", [False, True])
def test_the_agent_asks_its_own_permission_check(c, env, llm, server, by_hook, monkeypatch):
    """What the loop leaves for a waiting request is the normal check, and never for one that a hook asked for."""
    from fake_llm import script_from_rules
    llm.default_script = script_from_rules(lambda req: [{"text": "Done."}] if req.messages[-1].get("role") == "tool" else
                                           [{"tool": "Bash", "args": {"command": "touch a.txt", "description": "Create a file"}}])
    rt = server.new_runtime()
    agent, seen = rt.agent, []
    if by_hook:
        real = agent._hook
        monkeypatch.setattr(agent, "_hook", lambda event, *a, **k: SimpleNamespace(
            permission_decision="ask", permission_reason="look", updated_input=None, blocked=False, block=False, reason="", additional_context="",
            context="", message="", stop=False) if event == "PreToolUse" else real(event, *a, **k), raising=False)

    def approve(*_a):
        q = dr.allowed_now()
        seen.append(q())
        agent._grant_session("Bash", {"command": "touch a.txt"})
        seen.append(q())
        return "deny"
    monkeypatch.setattr(rt, "approver", approve)
    c.post("/api/chat/send", {"session": rt.session_id, "text": "go"})
    _wait(lambda: len(seen) == 2 and not rt.busy, "the request")
    assert seen == [False, not by_hook] and dr.allowed_now() is None


# ── sends ──

def test_a_message_that_cannot_be_stored_is_not_sent(c, env, llm, server, monkeypatch):
    rt = server.new_runtime()
    monkeypatch.setattr(server.core.store, "accept_input", _broken)
    st, _, raw = c.post("/api/chat/send", {"session": rt.session_id, "text": "hello", "client_id": "abcdefgh1"})
    assert st == 503 and "was not sent" in json.loads(raw)["error"] and not rt.busy and not llm.requests


def test_states_of_a_turn_are_stored_with_its_events(c, env, llm, server):
    rt = server.new_runtime()
    c.post("/api/chat/send", {"session": rt.session_id, "text": "hello", "client_id": "abcdefgh1"})
    _wait(lambda: not rt.busy, "the turn")
    (run,) = server.core.store.rows("SELECT * FROM runs WHERE session_id = ?", (rt.session_id,))
    assert run["state"] == S.COMPLETED and run["ended"] >= run["started"] >= run["created"]
    (inp,) = server.core.store.rows("SELECT * FROM inputs WHERE session_id = ?", (rt.session_id,))
    assert (inp["state"], inp["run_id"], inp["text"]) == (S.INPUT_DONE, run["id"], "")
    events, gap = server.core.store.events(rt.session_id)
    kinds = [e["type"] for e in events]
    assert not gap and kinds.index("user") < kinds.index("turn_start") < kinds.index("text_delta") < kinds.index("turn_end") < kinds.index("idle")
    log = {e["seq"]: e["type"] for e in rt.event_log().read()}
    assert log and all(next(x["type"] for x in events if x["seq"] == n) == t for n, t in log.items())        # one numbering
    assert [e["seq"] for e in events] == sorted({e["seq"] for e in events}) and server.core.snapshot(rt.session_id)["state"] == "idle"


def test_a_command_sent_twice_runs_once(c, env, llm, server):
    rt = server.new_runtime()
    body = {"session": rt.session_id, "text": "/help", "client_id": "command-1"}
    got = [json.loads(c.post("/api/chat/send", body)[2]) for _ in range(2)]
    assert got[0]["id"] == got[1]["id"] and got[1]["repeated"] and len(server.commands.jobs) == 1
    assert server.core.waiting(rt.session_id) == []


def test_stop_before_the_turn_begins_keeps_the_message(tmp_path, c, env, llm, server, monkeypatch):
    rt = server.new_runtime()
    go, there = threading.Event(), threading.Event()
    monkeypatch.setattr(rt.agent, "start_session", lambda *_: (there.set(), go.wait(20)), raising=False)
    c.post("/api/chat/send", {"session": rt.session_id, "text": "not yet"})
    assert there.wait(20)
    c.post("/api/chat/stop", {"session": rt.session_id})
    go.set()
    _wait(lambda: not rt.busy, "the turn to be dropped")
    assert not [r for r in llm.requests if "not yet" in r.last_user_text()]
    assert [r["state"] for r in server.core.store.rows("SELECT state FROM runs")] == [S.CANCELLED]
    (left,) = server.core.store.waiting_inputs(rt.session_id)
    assert left["text"] == "not yet"


def test_numbers_go_on_from_the_record_whoever_looks_first(tmp_path):
    from test_dash_event_numbers import Agent
    log = EventLog(tmp_path / "s1")
    for _ in range(5):
        log.append("note", {"message": "old"})
    rt = Runtime("", Agent(tmp_path), tmp_path)
    rt.event_log()                                                  # a page asks for the record before anything happens
    assert rt.hub.emit("note", {}) == 6


def test_a_chat_whose_program_died_later_is_cleaned_up_when_it_is_opened(tmp_path):
    from test_dash_event_numbers import Agent
    core = RuntimeCore(Store(clean=EventLog._clean))
    core.store.add_boot("gone", {**_owner("terminal"), "pid": 2 ** 22 + 12345})
    core.store.add_session("s1", str(tmp_path), str(tmp_path / "s1" / "session.jsonl"))
    run = core.store.add_run("s1", boot="gone", client="terminal")
    core.store.move_run(run, S.RUNNING, event=(None, "turn_start", {}))
    rt = Runtime("", Agent(tmp_path), tmp_path, core=core)
    said = rt.snapshot()["events"]
    assert core.store.run(run)["state"] == S.INTERRUPTED and [e["type"] for e in said] == ["interrupted"]


# ── many chats in one process ──

def test_what_a_thread_stores_goes_to_its_own_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("AXON_HOME", str(tmp_path / "home"))
    storage.set_active_session(tmp_path, "main-one")
    go, got = threading.Barrier(4), {}

    def work(sid):
        with storage.for_session(tmp_path, sid):
            go.wait(5)
            storage.set_active_session(tmp_path, sid)
            time.sleep(0.05)
            got[sid] = (storage.active_session_id(), storage.active_session_subdir("pastes").parent.name)
    ts = [threading.Thread(target=work, args=(f"chat-{i}",)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert got == {f"chat-{i}": (f"chat-{i}", f"chat-{i}") for i in range(4)}


def test_pasted_text_is_kept_with_the_chat_it_was_pasted_in(c, env, llm, server):
    a, b = server.new_runtime(), server.new_runtime()               # b is the newest: the process's "active" one
    text = "line of text\n" * 3000
    st, _, raw = c.post("/api/attach/text", {"session": a.session_id, "text": text})
    assert st == 200, raw
    found = [p for p in env.home.rglob("*") if p.is_file() and p.stat().st_size == len(text)]
    assert found and all(a.session_id in str(p) and b.session_id not in str(p) for p in found)


def test_a_command_gets_only_its_own_output(monkeypatch, capsys):
    out, real = dr._PageOut(), sys.stdout
    monkeypatch.setattr(sys, "stdout", dr._ByThread(real, out))
    t = threading.Thread(target=lambda: print("another chat"))
    print("mine")
    t.start()
    t.join(5)
    assert out.getvalue() == "mine\n" and "another chat" in capsys.readouterr().out


def test_an_mcp_question_goes_to_the_chat_whose_call_runs(tmp_path):
    core = RuntimeCore(Store(clean=EventLog._clean))
    one, two = (Runtime(k, None, tmp_path, core=core) for k in ("one", "two"))
    ev = SimpleNamespace(id="c1", server="tracker")
    two.server_calls[ev.id] = (ev.server, time.monotonic())
    box = {}
    t = threading.Thread(target=lambda: box.update(r=one.elicit("tracker", {"message": "Which?"})), daemon=True)
    t.start()
    (eid,) = _wait(lambda: list(two.pending), "the question in the other chat")
    assert not one.pending
    two.answer_elicit(eid, "decline", None)
    t.join(5)
    assert box["r"] == {"action": "decline"}


def _blocking_hook(monkeypatch, agent, word):
    real = agent._hook
    no = SimpleNamespace(blocked=True, stop=False, message="no", session_title="", suppress_original_prompt=False, additional_context="")
    monkeypatch.setattr(agent, "_hook", lambda event, data=None, *a, **k: no if event == "UserPromptSubmit" and word in data["prompt"]
                        else real(event, data, *a, **k))


def test_a_message_the_turn_never_wrote_down_keeps_its_text(c, env, llm, server, monkeypatch):
    rt = server.new_runtime()
    _blocking_hook(monkeypatch, rt.agent, "keep me")
    c.post("/api/chat/send", {"session": rt.session_id, "text": "keep me"})
    _wait(lambda: not rt.busy, "the turn")
    (left,) = server.core.store.waiting_inputs(rt.session_id)
    assert (left["text"], left["run_id"]) == ("keep me", None)


def test_a_queued_message_the_turn_never_wrote_down_waits_again(c, env, llm, server, monkeypatch):
    rt = server.new_runtime()
    _blocking_hook(monkeypatch, rt.agent, "second")
    go, there = threading.Event(), threading.Event()
    monkeypatch.setattr(rt.agent, "start_session", lambda *_: (there.set(), go.wait(20)), raising=False)
    c.post("/api/chat/send", {"session": rt.session_id, "text": "first"})
    assert there.wait(20)
    for text in ("second", "third"):
        c.post("/api/chat/send", {"session": rt.session_id, "text": text, "steer": False})
    go.set()
    _wait(lambda: not rt.busy, "the turns")
    assert [(i.text, i.held) for i in rt.agent.message_queue.items] == [("second", True), ("third", True)]
    assert [r["text"] for r in server.core.store.waiting_inputs(rt.session_id)] == ["second", "third"]
    assert not [r for r in llm.requests if "third" in r.last_user_text()]


def test_a_side_question_runs_while_a_turn_does(monkeypatch):
    from axon.features import dash_api
    from axon.features.dash_common import DashError
    ran = []
    monkeypatch.setattr(dash_api, "_job_answer", lambda rt, job: {})
    srv = SimpleNamespace(commands=SimpleNamespace(start=lambda rt, text, cards=False: ran.append(text)))
    busy = SimpleNamespace(busy=True)
    dash_api._command_send(srv, busy, {}, "/btw why?", None, "c")
    with pytest.raises(DashError, match="A turn is running"):
        dash_api._command_send(srv, busy, {}, "/clear", None, "c")
    assert ran == ["/btw why?"]
