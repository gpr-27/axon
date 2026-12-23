"""A request that waits for the person (permission, question, MCP form) is settled exactly once, and says by whom."""
import threading
import time

import pytest

from axon.features.dash_common import DashError
from axon.features.dash_runtime import Runtime


class Decision:
    reason = ""


def _open(rt, kind):
    """Start a request in a thread; returns (thread, result box, id)."""
    box, known = {}, set(rt.pending)
    fn = {"approval": lambda: rt.approver("Bash", {"command": "ls"}, Decision()),
          "question": lambda: rt.ask({"question": "Which?", "options": []}, 1, 1),
          "elicit": lambda: rt.elicit("srv", {"message": "Name?", "requestedSchema": {"type": "object", "properties": {"n": {"type": "string"}}}})}[kind]
    t = threading.Thread(target=lambda: box.update(r=fn()), daemon=True)
    t.start()
    end = time.monotonic() + 10
    while not set(rt.pending) - known and time.monotonic() < end:
        time.sleep(0.0005)
    (aid,) = set(rt.pending) - known
    return t, box, aid


def _events(rt, kind):
    return [e for _, e in rt.hub.buf if e["type"] == kind]


@pytest.fixture
def rt(tmp_path):
    return Runtime("", None, tmp_path)


def test_two_answers_at_once_exactly_one_counts(rt):
    for _ in range(300):
        t, box, aid = _open(rt, "approval")
        go, got = threading.Barrier(2), []

        def answer(choice, by):
            go.wait(5)
            try:
                rt.answer(aid, choice, by=by)
                got.append((choice, by))
            except DashError as e:
                got.append(e)
        ts = [threading.Thread(target=answer, args=a) for a in (("once", "this computer"), ("deny", "a phone"))]
        for x in ts:
            x.start()
        for x in (*ts, t):
            x.join(10)
        won = [g for g in got if isinstance(g, tuple)]
        lost = [g for g in got if isinstance(g, DashError)]
        assert len(won) == 1 and len(lost) == 1
        assert lost[0].status == 409 and (lost[0].data["choice"], lost[0].data["by"]) == won[0]
        assert box["r"] == won[0][0]                       # the agent did what the winner said
        assert [(e["choice"], e["by"]) for e in _events(rt, "approval_resolved") if e["id"] == aid] == [won[0]]


def test_a_request_only_takes_an_answer_of_its_own_kind(rt):
    t, box, aid = _open(rt, "approval")
    q, qbox, qid = _open(rt, "question")
    for wrong in (lambda: rt.answer_question(aid, ["yes"]), lambda: rt.answer_elicit(aid, "accept", {}), lambda: rt.answer(qid, "once")):
        with pytest.raises(DashError) as e:
            wrong()
        assert e.value.status == 409
    assert set(rt.pending) == {aid, qid} and t.is_alive() and q.is_alive()
    rt.answer(aid, "once")
    rt.answer_question(qid, ["blue"])
    t.join(5)
    q.join(5)
    assert box["r"] == "once" and qbox["r"] == ["blue"]


def test_an_unknown_id_and_a_late_answer_are_told_apart(rt):
    with pytest.raises(DashError) as e:
        rt.answer("nope", "once")
    assert e.value.status == 404
    t, _, aid = _open(rt, "question")
    rt.answer_question(aid, ["red"], by="a phone")
    t.join(5)
    with pytest.raises(DashError) as e:
        rt.answer_question(aid, ["blue"])
    assert e.value.status == 409 and "a phone" in str(e.value)


def test_stop_ends_every_waiting_request_and_says_so(rt):
    class Agent:
        busy = False
    rt.agent = Agent()
    opened = [_open(rt, k) for k in ("approval", "question", "elicit")]
    rt.cancel()
    for t, _, _ in opened:
        t.join(5)
    assert not rt.pending
    assert [b.get("r") for _, b, _ in opened] == ["deny", None, {"action": "cancel"}]
    for kind in ("approval", "question", "elicit"):
        (ev,) = _events(rt, kind + "_resolved")
        assert ev["by"] == "stop"
    with pytest.raises(DashError) as e:
        rt.answer(opened[0][2], "once")
    assert e.value.status == 409 and e.value.data["by"] == "stop"


def test_an_interrupted_wait_leaves_nothing_pending(rt):
    """Esc in the terminal, or a Stop that lands just before the card opens, raises inside the waiting thread."""
    import ctypes
    done = threading.Event()

    def wait():
        try:
            rt.approver("Bash", {}, Decision())
        except KeyboardInterrupt:
            done.set()
    t = threading.Thread(target=wait, daemon=True)
    t.start()
    while not rt.pending:
        time.sleep(0.001)
    (aid,) = rt.pending
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(t.ident), ctypes.py_object(KeyboardInterrupt))
    assert done.wait(5) and not rt.pending
    (ev,) = _events(rt, "approval_resolved")
    assert (ev["id"], ev["choice"], ev["by"]) == (aid, "deny", "stop")


def test_the_state_lists_what_waits_so_a_reload_can_draw_it(rt):
    t, _, aid = _open(rt, "question")
    st = rt.asks_state()
    assert st["pending"] == [aid]
    (ask,) = st["asks"]
    assert ask["type"] == "question_request" and ask["id"] == aid and ask["question"] == "Which?" and ask["seq"] <= rt.hub.seq
    rt.answer_question(aid, None)
    t.join(5)
    assert rt.asks_state() == {"pending": [], "asks": []}
