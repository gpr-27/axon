"""An idle lead is woken by its subagents: in the real terminal (without losing a half-typed line) and with ``-p``."""
from __future__ import annotations

import json
import re
import time
from typing import Any

import pytest

from fake_llm import FakeLLMServer, script_from_rules
from harness import create_axon_env
from test_e2e_d_helpers import open_repl, posix_only

SURVEY = {"description": "Survey", "prompt": "job survey", "subagent_type": "general-purpose", "name": "scout"}


def _rule(delay: float = 3.0, **task: Any) -> Any:
    def rule(req: Any) -> Any:
        if "Task" not in req.tool_names:
            return [{"delay": delay}, {"text": "SURVEY-REPORT: 7 files"}]
        if "SURVEY-REPORT" in (req.last_user_text() or ""):
            return [{"text": "LEAD-SAYS the survey found 7 files."}]
        if "start the survey" in (req.last_user_text() or "") and not req.tool_results():
            return [{"tool": "Task", "args": {**SURVEY, **task}}]
        return [{"text": "main idle now"}]
    return rule


@pytest.fixture()
def llm() -> Any:
    server = FakeLLMServer(model_ids=("gpt-4o",))
    server.start()
    yield server
    server.stop()


def _woken(llm: FakeLLMServer) -> list[Any]:
    return [r for r in llm.completion_requests() if "Task" in r.tool_names and "SURVEY-REPORT" in (r.last_user_text() or "")]


@posix_only
def test_an_idle_lead_answers_a_report_and_the_half_typed_line_is_kept(tmp_path, llm) -> None:
    llm.default_script = script_from_rules(_rule())
    s = open_repl(create_axon_env(tmp_path, llm), rows=40, cols=110)
    try:
        m = s.mark()
        s.send("start the survey\r")
        s.expect("main idle now", timeout=20, since=m)
        s.ready(since=m)
        m = s.mark()
        for ch in "half a tho":
            s.send(ch)
            s._pump(0.02)
        s.expect(r"subagent completed.*?#1 Survey", timeout=20, since=m)
        s.expect(r"LEAD-SAYS the survey found 7 files", timeout=20, since=m)
        shown = s.screen[m:]
        assert "0 tool calls" in shown and "subagents/1.report.md" in re.sub(r"\s+", "", shown)
        assert "carries no authority" not in shown                      # the model's wording is not shown as the user's
        s.expect(r"Done in", timeout=15, since=m)
        s._pump(1.0)
        s.send("ught\r")
        end = time.monotonic() + 15
        while time.monotonic() < end and not any("half a thought" in (r.last_user_text() or "") for r in llm.completion_requests()):
            s._pump(0.1)
        assert any("half a thought" in (r.last_user_text() or "") for r in llm.completion_requests()), "the draft was lost"
    finally:
        s.close()


def _write_rule(req: Any) -> Any:
    if "Task" in req.tool_names:
        if "start the writer" in (req.last_user_text() or "") and not req.tool_results():
            return [{"tool": "Task", "args": {"description": "Writer", "prompt": "job write", "subagent_type": "general-purpose"}}]
        return [{"text": "heard: WROTE" if "WROTE-IT" in (req.last_user_text() or "") else "main idle now"}]
    if req.tool_results():
        return [{"text": "WROTE-IT"}]
    return [{"delay": 2}, {"tool": "Write", "args": {"file_path": "notes.md", "content": "x\n"}}]


@posix_only
def test_a_background_agents_question_is_asked_at_the_idle_prompt(tmp_path, llm) -> None:
    llm.default_script = script_from_rules(_write_rule)
    env = create_axon_env(tmp_path, llm)
    s = open_repl(env, args=("--mode", "default"), rows=40, cols=110)
    try:
        m = s.mark()
        s.send("start the writer\r")
        s.expect("main idle now", timeout=20, since=m)
        s.expect(r"Allow Write", timeout=20, since=m)
        s.expect(r"subagent #1", timeout=5, since=m)               # it says who asks
        s._pump(0.5)
        s.send("y")
        s.expect(r"heard: WROTE", timeout=25, since=m)
        assert (env.workspace / "notes.md").exists()
    finally:
        s.close()


@posix_only
def test_typing_during_a_waited_for_agent_reaches_the_lead_at_once(tmp_path, llm) -> None:
    llm.default_script = script_from_rules(_rule(delay=8.0, run_in_background=False))
    s = open_repl(create_axon_env(tmp_path, llm), rows=40, cols=110)
    try:
        m = s.mark()
        s.send("start the survey\r")
        s.expect(r"◆ Subagents", timeout=15, since=m)
        for ch in "HURRY-NOTE":
            s.send(ch)
            s._pump(0.02)
        t0 = time.monotonic()
        s.send("\r")
        s.expect("main idle now", timeout=7, since=m)              # the agent itself needs 8 s
        assert time.monotonic() - t0 < 7
        lead = [r for r in llm.completion_requests() if "Task" in r.tool_names]
        assert "HURRY-NOTE" in lead[-1].all_text() and "Moved subagent #1" in lead[-1].all_text()
        s.expect(r"LEAD-SAYS the survey found 7 files", timeout=20, since=m)
    finally:
        s.close()


def test_print_mode_waits_for_its_agents_and_answers_once(tmp_path, llm) -> None:
    llm.default_script = script_from_rules(_rule(delay=1.0, run_in_background=True))
    env = create_axon_env(tmp_path, llm)
    res = env.run(["-p", "start the survey", "--output-format", "json"], timeout=60)
    out = json.loads(res.stdout)
    assert out["result"] == "LEAD-SAYS the survey found 7 files." and out["is_error"] is False
    assert out["iterations"] == 3 and out["tool_calls"] == 1
    assert len(_woken(llm)) == 1


def test_print_mode_stops_at_its_step_limit_and_says_a_report_was_not_read(tmp_path, llm) -> None:
    llm.default_script = script_from_rules(_rule(delay=1.0, run_in_background=True))
    env = create_axon_env(tmp_path, llm)
    res = env.run(["-p", "start the survey", "--output-format", "json", "--max-turns", "2"], timeout=60)
    out = json.loads(res.stdout)
    assert out["stop_reason"] == "max_iterations" and out["is_error"] is True and res.code == 1
    assert not _woken(llm)
