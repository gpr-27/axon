"""An idle lead is woken by its subagents: in the real terminal (without losing a half-typed line) and with ``-p``."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fake_llm import FakeLLMServer, script_from_rules  # noqa: E402
from harness import create_axon_env  # noqa: E402
from test_dashboard_mirror import Web  # noqa: E402
from test_e2e_d_helpers import open_repl, posix_only  # noqa: E402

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
        s.expect(r'Background subagent "Survey" \(sub-1\) finished after', timeout=20, since=m)
        s.expect(r"LEAD-SAYS the survey found 7 files", timeout=20, since=m)
        s.expect(r"Done in", timeout=15, since=m)
        assert "carries no authority" not in s.screen[m:]               # the model's wording is not shown as the user's
        s._pump(1.0)
        s.send("ught\r")
        end = time.monotonic() + 15
        while time.monotonic() < end and not any("half a thought" in (r.last_user_text() or "") for r in llm.completion_requests()):
            s._pump(0.1)
        assert any("half a thought" in (r.last_user_text() or "") for r in llm.completion_requests()), "the draft was lost"
        s.drain(1.0)
        shown = re.sub(r"\s+", "", s.command("/agent 1", r"sub-1 has finished"))        # its facts and its report's file are asked for
        assert "Toolcalls0" in shown and "subagents/1.report.md" in shown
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


def test_the_web_app_wakes_its_lead_and_shows_the_facts_the_report_and_resume(tmp_path, llm) -> None:
    """The real ``axon dash`` server over HTTP: background by default, an answer nobody asked for by hand, the same facts
    as the terminal, the whole report, and a finished agent that goes on with its history."""
    def rule(req: Any) -> Any:
        if "Task" not in req.tool_names and "and the tests?" in (req.last_user_text() or ""):
            return [{"text": "SECOND-REPORT"}]
        return _rule(delay=2.0)(req)

    llm.default_script = script_from_rules(rule)
    env = create_axon_env(tmp_path, llm)
    log = tmp_path / "dash.log"
    with open(log, "w", encoding="utf-8") as out:
        server = subprocess.Popen([sys.executable, "-m", "axon", "dash", "--no-open", "--port", "0"], env=env.env, cwd=env.workspace,
                                  stdout=out, stderr=subprocess.STDOUT)
    try:
        def until(check: Any, timeout: float = 40.0) -> Any:
            end = time.monotonic() + timeout
            while not (got := check()):
                assert time.monotonic() < end and server.poll() is None, log.read_text(encoding="utf-8")
                time.sleep(0.1)
            return got

        url = until(lambda: re.search(r"http://127\.0\.0\.1:\d+/\?t=\S+", log.read_text(encoding="utf-8"))).group(0)
        web = Web(url)

        def api(path: str, body: dict[str, Any] | None = None) -> Any:
            status, out = web.req("GET" if body is None else "POST", path, body)
            assert status == 200, out
            return out

        sid = api("/api/chat/send", {"session": "", "text": "start the survey"})["session"]
        until(lambda: _woken(llm))
        until(lambda: not api(f"/api/chat/state?session={sid}")["busy"])
        first = next(r for r in llm.completion_requests() if "Task" in r.tool_names and r.tool_results())
        assert "SURVEY-REPORT" not in first.all_text(), "the lead waited for the agent instead of staying free"
        row = api(f"/api/subagents?session={sid}")["subagents"][0]
        assert row["outcome"] == "done" and row["elapsed"] >= 2 and row["tokens"] > 0 and row["report_path"].endswith("1.report.md")
        assert "SURVEY-REPORT: 7 files" in api(f"/api/subagent/detail?session={sid}&n=1")["report"]
        assert api("/api/subagent/say", {"session": sid, "n": 1, "text": "and the tests?"})["kind"] == "resumed"
        until(lambda: "SECOND-REPORT" in api(f"/api/subagent/detail?session={sid}&n=1")["report"])
        again = next(r for r in llm.completion_requests() if "and the tests?" in (r.last_user_text() or "") and "Task" not in r.tool_names)
        assert "job survey" in again.all_text() and "SURVEY-REPORT" in again.all_text()          # its own history
    finally:
        server.terminate()
        server.wait(15)
