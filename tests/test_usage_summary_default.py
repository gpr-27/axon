"""By default a turn ends with just "Done in Ns": no tokens, cost, call counts or per-step table."""
from __future__ import annotations

from axon.config import Settings
from axon.providers.base import Usage
from axon.ui import render
from axon.ui.render import Renderer, strip_ansi


def _footer(capsys) -> str:
    renderer = Renderer(trace_level="normal")
    renderer.turn_footer(tool_count=2, usage=Usage(input=1000, output=200), cost=0.0123, elapsed=1.5, llm_calls=2)
    return strip_ansi(capsys.readouterr().out)


def test_the_default_footer_has_no_accounting(monkeypatch, capsys) -> None:
    monkeypatch.setattr(render, "USAGE_SUMMARY", False)
    out = next(line for line in _footer(capsys).splitlines() if "Done" in line)   # not the random tip under it
    assert "Done in 1.5s" in out
    assert "$" not in out and "tool call" not in out and "LLM call" not in out and " in " not in out.replace("Done in", "")


def test_the_summary_comes_back_when_turned_on(monkeypatch, capsys) -> None:
    monkeypatch.setattr(render, "USAGE_SUMMARY", True)
    out = _footer(capsys)
    assert "$0.0123" in out and "2 tool calls" in out


def test_settings_default_to_no_summary_and_no_spending_limit() -> None:
    s = Settings()
    assert s.usage_summary is False
    assert float(s.session_cost_ceiling) == 0
