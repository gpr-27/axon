"""``axon -p`` into a pipe prints the model's answer and nothing else; the terminal names its permission mode at first
run; no total cost at exit unless ``usage_summary`` asks for it."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from axon import cli
from axon.ui import render
from axon.ui.theme import strip_ansi
from tests.fakes import FakeProvider, scripted
from tests.test_core_helpers import make_agent

CODE = "```python\n" + "value = 'code that runs past the edge' " * 6 + "\n```"


def piped(monkeypatch: pytest.MonkeyPatch, workspace: Path, provider: Any) -> None:
    """``cli.main`` with a fake provider: stdout is a pipe (capsys), stdin is closed."""
    def build(settings: Any, on_event: Any = None, **kw: Any) -> Any:
        agent = make_agent(provider, workspace)
        agent.on_event = on_event
        return agent
    monkeypatch.setattr(cli, "build_agent", build)
    monkeypatch.setattr(cli, "read_piped_stdin", lambda: "")
    monkeypatch.setenv("AXON_API_KEY", "test-key-12345")     # a fixture key; no request is made


def test_pipe_gets_exactly_the_answer(workspace, monkeypatch, capsys) -> None:
    piped(monkeypatch, workspace, FakeProvider(scripted([("Bash", {"command": "echo hi"})], CODE)))
    assert cli.main(["-p", "x"]) == 0
    assert capsys.readouterr().out == CODE + "\n"


def test_pipe_error_is_said_once_on_stderr(workspace, monkeypatch, capsys) -> None:
    class Boom(FakeProvider):
        def stream(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("the server said no")
            yield

    piped(monkeypatch, workspace, Boom([]))
    assert cli.main(["-p", "x"]) == 1
    got = capsys.readouterr()
    assert got.out == ""
    assert got.err.count("the server said no") == 1


def test_verbose_keeps_the_trace(workspace, monkeypatch, capsys) -> None:
    piped(monkeypatch, workspace, FakeProvider(scripted("answer text")))
    assert cli.main(["-p", "x", "--verbose"]) == 0
    out = strip_ansi(capsys.readouterr().out)
    assert "Done in" in out and "answer text" in out


def test_first_run_names_the_mode_once(workspace, monkeypatch, capsys) -> None:
    agent = make_agent(FakeProvider(scripted("a")), workspace)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    capsys.readouterr()
    cli._first_run_mode_notice(agent)
    first = " ".join(strip_ansi(capsys.readouterr().out).split())
    assert "Permission mode bypass: Axon runs commands and changes files without asking first." in first
    assert "Shift+Tab changes it for now" in first and "config.toml for good" in first
    cli._first_run_mode_notice(agent)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("on", [False, True])
def test_exit_names_the_cost_only_when_asked(on, workspace, monkeypatch, capsys) -> None:
    monkeypatch.setattr(render, "USAGE_SUMMARY", on)
    cli._say_goodbye(make_agent(FakeProvider([]), workspace))
    out = strip_ansi(capsys.readouterr().out)
    assert "Goodbye!" in out and ("Total cost" in out) is on
