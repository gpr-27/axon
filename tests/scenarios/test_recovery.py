"""S12 and scenario F: the background service is killed in the middle of work, and a new one takes over."""
from __future__ import annotations

import os

import pytest
from rig import bash, by_word, wait

pytestmark = pytest.mark.skipif(os.name != "posix", reason="uses SIGKILL")


def test_s12_and_f_killed_while_a_command_runs(svc, fake_llm):
    fake_llm.default_script = by_word(DEPLOY=[bash("echo deploy >> log.txt; sleep 8; echo after >> log.txt")])
    svc.start()
    term, _ = svc.terminal()
    sid = term.session
    term.send("DEPLOY it")
    wait(lambda: svc.state(sid).get("asks"), "the question")
    term.line("1")
    wait(lambda: (svc.ws / "log.txt").exists(), "the command to start")
    before = svc.events(sid)
    term.closed = True
    svc.kill()                                             # SIGKILL: no chance to tidy up
    svc.start()
    term2, out = svc.terminal(sid)
    assert "Axon stopped while this turn was running" in out.getvalue(), out.getvalue()
    state = svc.state(sid)
    assert not state["busy"] and not state.get("asks")
    events = svc.events(sid)
    assert events[: len(before)] == before                 # what was recorded stays as it was
    assert [e["data"].get("text") for e in events if e["type"] == "user"] == ["DEPLOY it"]
    term2.send("what happened?")
    wait(lambda: "OK, noted." in out.getvalue(), "the next turn")
    assert (svc.ws / "log.txt").read_text().count("deploy\n") == 1       # the uncertain command was not run again
    req = fake_llm.completion_requests()[-1]
    calls = [c["id"] for m in req.messages for c in (m.get("tool_calls") or [])]
    answered = [m["tool_call_id"] for m in req.messages if m.get("role") == "tool"]
    assert calls and calls == answered, req.messages       # the model is told, in a well-formed history
    assert any("not run again" in r or "unknown" in r.lower() or "stopped" in r.lower() or "interrupt" in r.lower()
               for r in req.tool_results()), req.tool_results()
